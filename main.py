import argparse
import functools
import http.server
import json
import pathlib
import re
import threading
import webbrowser

from agent import tools

LIVE_RELOAD_JS = """
<script>
(function () {
  let version = null;
  async function poll() {
    try {
      const r = await fetch('/__version', { cache: 'no-store' });
      const t = await r.text();
      if (version === null) { version = t; }
      else if (t !== version) { version = t; setTimeout(() => location.reload(), 600); }
    } catch (e) {}
  }
  setInterval(poll, 1000);
  poll();
})();
</script>
"""


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "project"


def unique_dir(root: pathlib.Path, slug: str) -> pathlib.Path:
    d, n = root / slug, 2
    while d.exists():
        d = root / f"{slug}-{n}"
        n += 1
    return d


def latest_mtime(folder: str) -> int:
    root = pathlib.Path(folder)
    return max((f.stat().st_mtime_ns for f in root.rglob("*") if f.is_file()), default=0)


class LiveReloadHandler(http.server.SimpleHTTPRequestHandler):
    """Static server that auto-reloads the page whenever project files change."""

    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _send(self, body: bytes, content_type: str):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/__version":
            self._send(str(latest_mtime(self.directory)).encode(), "text/plain")
            return
        if path in ("/", "/index.html"):
            index = pathlib.Path(self.directory) / "index.html"
            if index.exists():
                html = index.read_text(encoding="utf-8", errors="replace")
                html = (html.replace("</body>", LIVE_RELOAD_JS + "</body>")
                        if "</body>" in html else html + LIVE_RELOAD_JS)
                self._send(html.encode("utf-8"), "text/html; charset=utf-8")
                return
        super().do_GET()


def load_memory(path: pathlib.Path) -> list:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []


def save_memory(path: pathlib.Path, history: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")


def memory_path(project_dir: pathlib.Path) -> pathlib.Path:
    return project_dir.parent / f"{project_dir.name}.memory.json"


def main() -> None:
    parser = argparse.ArgumentParser(description="Coder Buddy - prompt to working app")
    parser.add_argument("prompt", nargs="?", help="What do you want to build?")
    parser.add_argument("--edit", help="Path of an existing generated project to keep editing")
    parser.add_argument("--out", default="generated_projects", help="Output root folder")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-demo", action="store_true", help="Skip launching the preview")
    args = parser.parse_args()

    out_root = pathlib.Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    from agent.graph import agent  # needs GROQ_API_KEY, so import after arg parsing
    config = {"recursion_limit": 100}

    session = {"dir": None, "history": [], "httpd": None, "opened": False}

    def stop_server():
        if session["httpd"]:
            session["httpd"].shutdown()
            session["httpd"].server_close()
            session["httpd"] = None

    def activate(project_dir: pathlib.Path, history: list):
        """Make `project_dir` the current project and point the live preview at it."""
        stop_server()
        session["dir"], session["history"] = project_dir, history
        tools.set_project_root(project_dir)
        if args.no_demo or not (project_dir / "index.html").exists():
            return
        try:
            handler = functools.partial(LiveReloadHandler, directory=str(project_dir))
            httpd = http.server.ThreadingHTTPServer(("", args.port), handler)
        except OSError:
            print(f"⚠️  Port {args.port} is busy. Re-run with --port 8001")
            return
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        session["httpd"] = httpd
        url = f"http://localhost:{args.port}"
        print(f"\n🚀 Live preview: {url}  (auto-reloads on every change)")
        if not session["opened"]:  # open the browser tab only once; it follows the server
            session["opened"] = True
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    def build_new(prompt: str):
        project_dir = unique_dir(out_root, slugify(prompt))
        tools.set_project_root(project_dir)
        result = agent.invoke({"mode": "build", "user_prompt": prompt, "history": []}, config)
        history = result.get("history", [])
        save_memory(memory_path(project_dir), history)
        print(f"\n✅ Built! Project saved in: {project_dir}")
        activate(project_dir, history)
        if session["httpd"] and session["opened"]:
            print("   (If your browser tab still shows the old project, refresh it.)")

    def list_projects():
        names = sorted(p.name for p in out_root.iterdir() if p.is_dir())
        if not names:
            print("No projects yet.")
        for n in names:
            marker = "  <- current" if session["dir"] and session["dir"].name == n else ""
            print(f"  - {n}{marker}")

    # ---- Start: continue an old project or build a new one ----
    if args.edit:
        project_dir = pathlib.Path(args.edit).resolve()
        if not project_dir.exists():
            raise SystemExit(f"Project folder not found: {project_dir}")
        activate(project_dir, load_memory(memory_path(project_dir)))
    else:
        prompt = args.prompt or input("🤖 Coder Buddy - what should I build?\n> ").strip()
        if not prompt:
            raise SystemExit("No prompt given.")
        build_new(prompt)

    # ---- Review loop ----
    print("\nReview the app in your browser, then tell me what to change.")
    print("Commands: 'new <idea>' | 'projects' | 'open <name>' | 'exit'")
    while True:
        try:
            text = input(f"\n✏️  [{session['dir'].name}] What would you like to change?\n> ").strip()
        except (KeyboardInterrupt, EOFError):
            break
        if not text:
            continue
        low = text.lower()

        if low in {"exit", "quit", "q"}:
            break

        if low == "projects":
            list_projects()
            continue

        if low == "new" or low.startswith("new "):
            idea = text[3:].strip() or input("🆕 What should I build?\n> ").strip()
            if idea:
                try:
                    build_new(idea)
                except Exception as e:
                    print(f"❌ Could not build the new project: {e}")
            continue

        if low.startswith("open "):
            target = out_root / text[5:].strip()
            if target.is_dir():
                activate(target.resolve(), load_memory(memory_path(target)))
                print(f"📂 Switched to: {target.name}")
            else:
                print("Project not found. Type 'projects' to see the list.")
            continue

        # Anything else = a change request for the current project
        try:
            result = agent.invoke(
                {"mode": "edit", "user_prompt": text, "history": session["history"]}, config
            )
            session["history"] = result.get("history", session["history"])
            save_memory(memory_path(session["dir"]), session["history"])
            print("✅ Updated! Your browser will refresh automatically.")
        except Exception as e:
            print(f"❌ Could not apply that change: {e}")

    stop_server()
    print("\n👋 Bye! Your projects are in:", out_root)


if __name__ == "__main__":
    main()