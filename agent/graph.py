import json
import os
import re
import time
from pathlib import Path
from typing import TypedDict

from dotenv import load_dotenv

# Load .env from the project root (the folder containing main.py)
ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(ENV_PATH, override=True)

from langchain_groq import ChatGroq
from langgraph.graph import StateGraph, START, END
from pydantic import BaseModel, Field

from agent import tools as project_tools
from agent.states import Plan, TaskPlan, ImplementationTask
from agent.prompts import planner_prompt, architect_prompt, change_planner_prompt
from agent.tools import snapshot_project

if not os.getenv("GROQ_API_KEY"):
    raise SystemExit(
        f"GROQ_API_KEY not found.\nLooked for a .env file at: {ENV_PATH}\n"
        f"File exists: {ENV_PATH.exists()}\n"
        "Create a file named exactly '.env' next to main.py containing:\n"
        "GROQ_API_KEY=gsk_..."
    )

MODEL = os.getenv("CODER_BUDDY_MODEL", "openai/gpt-oss-120b")
# Seconds to wait between files (helps with Groq free-tier rate limits). 0 disables.
STEP_DELAY = int(os.getenv("CODER_BUDDY_STEP_DELAY", "8"))

llm = ChatGroq(model=MODEL, temperature=0, max_retries=6)


class StepsOnly(BaseModel):
    """Lean schema shown to the model (the full TaskPlan also carries the Plan, which it doesn't need)."""
    implementation_steps: list[ImplementationTask] = Field(
        description="Ordered list of per-file implementation tasks"
    )


JSON_RULES = """

OUTPUT FORMAT RULES (important):
- Keep every task_description under 120 words, as plain prose in a single paragraph.
- Do NOT include code, code blocks or long snippets. Name functions, element ids and classes instead.
- Do not use double-quote characters or line breaks inside text values.
"""

CODER_SYSTEM = """You are the CODER agent. You write ONE complete file.

Rules:
- Reply with ONLY the full contents of the file inside a single fenced code block. No text before or after it.
- Never output partial snippets, placeholders or TODOs.
- If existing content is provided, apply the task to it and keep all unrelated code intact.
- Names (functions, element ids, classes, file links) must match the other project files shown to you.
- Write clean, working, well-styled code.
"""


# ---------- helpers ----------
def structured_call(schema, prompt: str, attempts: int = 3):
    """Structured output with retries, then a plain-JSON fallback."""
    last = None
    for i in range(attempts):
        try:
            result = llm.with_structured_output(schema).invoke(prompt)
            if result is not None:
                return result
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"   (structured output failed, retry {i + 1}/{attempts})")
            time.sleep(2)
    try:
        hint = (
            "\n\nReturn ONLY one valid JSON object matching this JSON schema. No markdown, "
            "no commentary. Escape any line breaks inside strings as \\n.\nSchema:\n"
            + json.dumps(schema.model_json_schema())
        )
        raw = llm.invoke(prompt + hint).content
        raw = raw if isinstance(raw, str) else str(raw)
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        return schema.model_validate(json.loads(m.group(0), strict=False))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Model returned invalid output after retries: {last or e}") from e


def extract_code(text: str) -> str:
    """Pull the file contents out of a fenced code block (or return the text as-is)."""
    m = re.search(r"```[^\n]*\n(.*)\n```", text, re.DOTALL)
    return m.group(1) if m else text.strip("\n")


def other_files_context(exclude: str, max_per_file: int = 2500, max_total: int = 7000) -> str:
    root = project_tools.PROJECT_ROOT
    parts, total = [], 0
    for f in sorted(root.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(root).as_posix()
        if rel == exclude:
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            continue
        if len(text) > max_per_file:
            text = text[:max_per_file] + "\n... [truncated]"
        block = f"=== {rel} ===\n{text}\n"
        if total + len(block) > max_total:
            parts.append(f"=== {rel} === (omitted: size limit)\n")
            continue
        parts.append(block)
        total += len(block)
    return "\n".join(parts) or "(no other files yet)"


class BuddyState(TypedDict, total=False):
    """Shared graph state. Each key persists until a node overwrites it."""
    mode: str              # "build" or "edit"
    user_prompt: str       # the build prompt or the change request
    history: list          # memory: earlier requests and changes
    plan: Plan
    task_plan: TaskPlan
    current_step_idx: int
    status: str


# ---------- nodes ----------
def planner_agent(state: BuddyState) -> dict:
    print("[Planner] creating project plan...")
    prompt = state["user_prompt"]
    plan = structured_call(Plan, planner_prompt(prompt))
    print(f"   -> {plan.name}: {len(plan.features)} features, {len(plan.files)} files")
    entry = (
        f"BUILD: '{prompt}' -> {plan.name} ({plan.techstack}); "
        f"features: {', '.join(plan.features)}"
    )
    return {"plan": plan, "history": state.get("history", []) + [entry]}


def architect_agent(state: BuddyState) -> dict:
    print("[Architect] designing implementation tasks...")
    plan: Plan = state["plan"]
    out = structured_call(StepsOnly, architect_prompt(plan.model_dump_json(indent=2)) + JSON_RULES)
    task_plan = TaskPlan(implementation_steps=out.implementation_steps, plan=plan)
    print(f"   -> {len(task_plan.implementation_steps)} implementation steps")
    return {"task_plan": task_plan, "current_step_idx": 0}


def change_planner_agent(state: BuddyState) -> dict:
    print("[Change Planner] reviewing the project and your request...")
    request = state["user_prompt"]
    history = state.get("history", [])
    out = structured_call(
        StepsOnly, change_planner_prompt(request, snapshot_project(), history) + JSON_RULES
    )
    task_plan = TaskPlan(implementation_steps=out.implementation_steps)
    files = ", ".join(s.filepath for s in task_plan.implementation_steps) or "none"
    print(f"   -> {len(task_plan.implementation_steps)} file(s) to change: {files}")
    return {
        "task_plan": task_plan,
        "current_step_idx": 0,
        "history": history + [f"CHANGE: {request} (files: {files})"],
    }


def coder_agent(state: BuddyState) -> dict:
    steps = state["task_plan"].implementation_steps
    idx = state.get("current_step_idx", 0)
    if idx >= len(steps):
        return {"status": "DONE"}

    step = steps[idx]
    print(f"[Coder {idx + 1}/{len(steps)}] {step.filepath}")
    target = project_tools.safe_path(step.filepath)   # blocks paths outside the project
    existing = target.read_text(encoding="utf-8") if target.exists() else ""

    user_msg = (
        f"Other project files (stay consistent with these):\n{other_files_context(step.filepath)}\n\n"
        f"File to write: {step.filepath}\n"
        f"Task: {step.task_description}\n\n"
        f"Existing content of {step.filepath} (empty if the file is new):\n{existing[:12000]}"
    )

    code, last = "", None
    for attempt in range(3):
        try:
            resp = llm.invoke([("system", CODER_SYSTEM), ("user", user_msg)])
            content = resp.content if isinstance(resp.content, str) else str(resp.content)
            code = extract_code(content)
            if code.strip():
                break
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"   (coder call failed, retry {attempt + 1}/3)")
            time.sleep(3)
    if not code.strip():
        raise RuntimeError(f"Coder produced nothing for {step.filepath}: {last or 'empty response'}")

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(code.rstrip() + "\n", encoding="utf-8")

    if STEP_DELAY > 0:
        time.sleep(STEP_DELAY)
    return {"current_step_idx": idx + 1}


def route_start(state: BuddyState) -> str:
    return "change_planner" if state.get("mode") == "edit" else "planner"


def build_graph():
    g = StateGraph(BuddyState)
    g.add_node("planner", planner_agent)
    g.add_node("architect", architect_agent)
    g.add_node("change_planner", change_planner_agent)
    g.add_node("coder", coder_agent)

    g.add_conditional_edges(
        START, route_start, {"planner": "planner", "change_planner": "change_planner"}
    )
    g.add_edge("planner", "architect")
    g.add_edge("architect", "coder")
    g.add_edge("change_planner", "coder")
    g.add_conditional_edges(
        "coder",
        lambda s: "END" if s.get("status") == "DONE" else "coder",
        {"END": END, "coder": "coder"},
    )
    return g.compile()


agent = build_graph()