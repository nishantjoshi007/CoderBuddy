import hmac
import io
import json
import os
import queue
import re
import shutil
import threading
import time
import uuid
import zipfile
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

import auth
from agent import tools
from agent.graph import agent

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = auth.DATA_DIR
ACCESS_CODE = os.getenv("ACCESS_CODE", "")                  # optional invite code for sign-up
ALLOW_SIGNUP = os.getenv("ALLOW_SIGNUP", "true").lower() != "false"
RATE_LIMIT = int(os.getenv("RATE_LIMIT_PER_HOUR", "20"))    # chat requests per user per hour
MAX_MESSAGE_CHARS = 2000
SESSION_COOKIE = "cb_session"
PID_RE = re.compile(r"^[a-f0-9]{12}$")
TOKEN_RE = re.compile(r"^[a-f0-9]{32}$")

app = FastAPI(title="Coder Buddy")
JOB_LOCK = threading.Lock()   # one build at a time (tools use a global project root)
_hits: dict = defaultdict(deque)
auth.init_db()


# ---------- helpers ----------
def paths(pid: str):
    root = DATA_DIR / "projects" / pid
    return root, root / "site", root / "memory.json", root / "chat.json"


def valid_pid(pid: str) -> str:
    if not PID_RE.match(pid or ""):
        raise HTTPException(400, "Invalid project id")
    return pid


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def sse(obj: dict) -> str:
    return f"data: {json.dumps(obj)}\n\n"


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return fwd or (request.client.host if request.client else "unknown")


def hit(key: str, limit: int, window: int, msg: str = "Too many requests. Please try again later.") -> None:
    now, q = time.time(), _hits[key]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, msg)
    q.append(now)


def friendly(e: Exception) -> str:
    s = str(e)
    if "429" in s or "rate limit" in s.lower():
        return "Groq rate limit reached. Wait a minute and try again."
    return f"Something went wrong: {s[:300]}"


def list_project_files(site: Path, max_chars: int = 200_000) -> list:
    out = []
    if not site.exists():
        return out
    for f in sorted(site.rglob("*")):
        if f.is_file():
            try:
                text = f.read_text(encoding="utf-8")
            except Exception:
                continue
            out.append({"path": f.relative_to(site).as_posix(), "content": text[:max_chars]})
    return out


# ---------- auth plumbing ----------
@app.middleware("http")
async def origin_check(request: Request, call_next):
    """Block cross-site state-changing requests (CSRF defence, on top of SameSite cookies)."""
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin:
            allowed = {request.headers.get("host", ""), request.headers.get("x-forwarded-host", "")}
            if urlparse(origin).netloc not in allowed:
                return JSONResponse({"detail": "Cross-origin request blocked"}, status_code=403)
    return await call_next(request)


def current_user(request: Request) -> dict:
    token = request.cookies.get(SESSION_COOKIE)
    user = auth.user_for_token(token) if token else None
    if not user:
        raise HTTPException(401, "Please sign in")
    return user


def owned_project(user: dict, pid: str) -> dict:
    valid_pid(pid)
    row = auth.get_project(user["id"], pid)
    if not row:
        raise HTTPException(404, "Project not found")
    return row


def set_session_cookie(request: Request, response: Response, token: str) -> None:
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie(
        SESSION_COOKIE, token, max_age=auth.SESSION_DAYS * 86400,
        httponly=True, samesite="lax", secure=secure, path="/",
    )


class Creds(BaseModel):
    email: str
    password: str
    invite_code: str = ""


@app.get("/api/config")
def config():
    return {"invite_code_required": bool(ACCESS_CODE), "signup_open": ALLOW_SIGNUP}


@app.post("/api/auth/register")
def register(body: Creds, request: Request, response: Response):
    hit(f"reg:{client_ip(request)}", 5, 3600, "Too many sign-ups from this network. Try later.")
    if not ALLOW_SIGNUP:
        raise HTTPException(403, "Sign-ups are closed")
    if ACCESS_CODE and not hmac.compare_digest(body.invite_code or "", ACCESS_CODE):
        raise HTTPException(403, "Invalid invite code")
    email = body.email.strip().lower()
    if not auth.valid_email(email):
        raise HTTPException(400, "Enter a valid email address")
    if not 8 <= len(body.password) <= 128:
        raise HTTPException(400, "Password must be 8-128 characters")
    try:
        uid = auth.create_user(email, body.password)
    except auth.UserExists:
        raise HTTPException(409, "An account with this email already exists")
    set_session_cookie(request, response, auth.create_session(uid))
    return {"email": email}


@app.post("/api/auth/login")
def login(body: Creds, request: Request, response: Response):
    email = body.email.strip().lower()
    hit(f"login-ip:{client_ip(request)}", 30, 900, "Too many attempts. Try again in a few minutes.")
    hit(f"login-email:{email}", 10, 900, "Too many attempts. Try again in a few minutes.")
    uid = auth.check_login(email, body.password)
    if uid is None:
        raise HTTPException(401, "Incorrect email or password")
    set_session_cookie(request, response, auth.create_session(uid))
    return {"email": email}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        auth.delete_session(token)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.get("/api/me")
def me(user: dict = Depends(current_user)):
    return {"email": user["email"]}


@app.get("/health")
def health():
    return {"ok": True}


# ---------- the build / edit job ----------
def job(pid: str, msg: str, mode: str, q: "queue.Queue") -> None:
    _, site, mem_f, chat_f = paths(pid)
    if not JOB_LOCK.acquire(blocking=False):
        q.put({"type": "status", "text": "Another build is running. You're queued..."})
        JOB_LOCK.acquire()
    chat = None
    try:
        site.mkdir(parents=True, exist_ok=True)
        tools.set_project_root(site)
        history = read_json(mem_f, [])
        chat = read_json(chat_f, {"title": "Untitled project", "messages": []})
        chat["messages"].append({"role": "user", "text": msg})

        q.put({"type": "status", "text": "Planning your app..." if mode == "build"
               else "Reviewing the project and your request..."})
        steps, touched = [], []
        state_in = {"mode": mode, "user_prompt": msg, "history": history}

        for chunk in agent.stream(state_in, {"recursion_limit": 100}, stream_mode="updates"):
            for node, upd in chunk.items():
                if not upd:
                    continue
                if "history" in upd:
                    history = upd["history"]
                if node == "planner":
                    plan = upd["plan"]
                    chat["title"] = plan.name
                    auth.set_title(pid, plan.name)
                    q.put({"type": "title", "text": plan.name})
                    q.put({"type": "status", "text":
                           f"Planned {plan.name}: {len(plan.features)} features, {len(plan.files)} files"})
                elif node in ("architect", "change_planner"):
                    steps = upd["task_plan"].implementation_steps
                    names = ", ".join(s.filepath for s in steps) or "no files"
                    verb = "Designed" if node == "architect" else "Will change"
                    q.put({"type": "status", "text": f"{verb} {len(steps)} file(s): {names}"})
                elif node == "coder" and "current_step_idx" in upd:
                    i = upd["current_step_idx"]
                    if 0 < i <= len(steps):
                        path = steps[i - 1].filepath
                        touched.append(path)
                        q.put({"type": "file", "path": path, "index": i, "total": len(steps)})

        if mode == "build":
            summary = f"Built {chat['title']}. Created: {', '.join(touched) or 'no files'}."
        elif touched:
            summary = f"Updated {', '.join(dict.fromkeys(touched))}."
        else:
            summary = "I didn't find anything that needed changing."
        chat["messages"].append({"role": "assistant", "text": summary})
        write_json(mem_f, history)
        write_json(chat_f, chat)
        auth.touch_project(pid)
        q.put({"type": "done", "summary": summary})
    except Exception as e:  # noqa: BLE001
        text = friendly(e)
        if chat is not None:
            chat["messages"].append({"role": "assistant", "text": text})
            write_json(chat_f, chat)
        q.put({"type": "error", "text": text})
    finally:
        JOB_LOCK.release()
        q.put(None)


def event_stream(pid: str, msg: str, mode: str):
    q: "queue.Queue" = queue.Queue()
    threading.Thread(target=job, args=(pid, msg, mode, q), daemon=True).start()
    yield sse({"type": "project", "project_id": pid})
    while True:
        try:
            ev = q.get(timeout=15)
        except queue.Empty:
            yield ": ping\n\n"          # keep proxies from closing idle streams
            continue
        if ev is None:
            break
        yield sse(ev)


# ---------- projects API (all require login + ownership) ----------
class ChatIn(BaseModel):
    project_id: str | None = None
    message: str


@app.post("/api/chat")
def chat(body: ChatIn, user: dict = Depends(current_user)):
    msg = body.message.strip()
    if not msg:
        raise HTTPException(400, "Message is empty")
    if len(msg) > MAX_MESSAGE_CHARS:
        raise HTTPException(400, f"Message too long (max {MAX_MESSAGE_CHARS} characters)")
    hit(f"chat:{user['id']}", RATE_LIMIT, 3600, "Hourly limit reached. Please try again later.")

    if body.project_id:
        pid = owned_project(user, body.project_id)["id"]
    else:
        pid = uuid.uuid4().hex[:12]
        auth.create_project(user["id"], pid)
    _, site, _, _ = paths(pid)
    mode = "edit" if site.exists() and any(site.iterdir()) else "build"
    return StreamingResponse(
        event_stream(pid, msg, mode),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/projects")
def projects(user: dict = Depends(current_user)):
    return auth.list_projects(user["id"])


@app.get("/api/projects/{pid}")
def get_project(pid: str, user: dict = Depends(current_user)):
    row = owned_project(user, pid)
    _, site, _, chat_f = paths(pid)
    chat = read_json(chat_f, {"title": row["title"], "messages": []})
    return {
        "id": pid,
        "title": row["title"],
        "messages": chat["messages"],
        "files": list_project_files(site),
        "preview_url": f"/preview/{pid}/{row['preview_token']}/",
    }


@app.get("/api/projects/{pid}/download")
def download(pid: str, user: dict = Depends(current_user)):
    row = owned_project(user, pid)
    _, site, _, _ = paths(pid)
    if not site.exists():
        raise HTTPException(404, "Nothing to download yet")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in site.rglob("*"):
            if f.is_file():
                z.write(f, f.relative_to(site).as_posix())
    name = re.sub(r"[^a-z0-9]+", "-", row["title"].lower()).strip("-") or "project"
    return Response(
        buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}.zip"'},
    )


@app.delete("/api/projects/{pid}")
def delete_project(pid: str, user: dict = Depends(current_user)):
    owned_project(user, pid)
    if not JOB_LOCK.acquire(blocking=False):
        raise HTTPException(409, "A build is running right now. Try again in a moment.")
    try:
        auth.delete_project(user["id"], pid)
        shutil.rmtree(paths(pid)[0], ignore_errors=True)
    finally:
        JOB_LOCK.release()
    return {"ok": True}


# ---------- preview of generated sites ----------
# Unlisted link: /preview/<project id>/<secret token>/ . No cookie needed, because the sandboxed
# iframe loads its CSS/JS without our session cookie. Anyone with the link can view (not edit).
PREVIEW_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "sandbox allow-scripts allow-forms allow-modals allow-popups",
}


@app.get("/preview/{pid}/{token}")
def preview_redirect(pid: str, token: str):
    return RedirectResponse(f"/preview/{valid_pid(pid)}/{token}/")


@app.get("/preview/{pid}/{token}/{path:path}")
def preview(pid: str, token: str, path: str = ""):
    valid_pid(pid)
    if not TOKEN_RE.match(token) or not auth.preview_ok(pid, token):
        raise HTTPException(404)
    _, site, _, _ = paths(pid)
    base = site.resolve()
    target = (base / (path or "index.html")).resolve()
    if target != base and base not in target.parents:
        raise HTTPException(404)
    if target.is_dir():
        target = target / "index.html"
    if not target.is_file():
        raise HTTPException(404)
    return FileResponse(target, headers=PREVIEW_HEADERS)


# ---------- frontend ----------
@app.get("/")
def index():
    return FileResponse(BASE_DIR / "static" / "index.html", headers={"Cache-Control": "no-store"})
