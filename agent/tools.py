import pathlib
from langchain_core.tools import tool

PROJECT_ROOT = pathlib.Path.cwd() / "generated_project"


def set_project_root(path: pathlib.Path) -> None:
    global PROJECT_ROOT
    PROJECT_ROOT = path
    PROJECT_ROOT.mkdir(parents=True, exist_ok=True)


def safe_path(rel: str) -> pathlib.Path:
    p = (PROJECT_ROOT / rel).resolve()
    if PROJECT_ROOT.resolve() not in p.parents and p != PROJECT_ROOT.resolve():
        raise ValueError("Attempt to access a path outside the project folder")
    return p


def snapshot_project(max_per_file: int = 6000, max_total: int = 18000) -> str:
    """Return all text files in the project as one string (size-limited for token budgets)."""
    parts, total = [], 0
    for f in sorted(PROJECT_ROOT.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(PROJECT_ROOT).as_posix()
        try:
            text = f.read_text(encoding="utf-8")
        except Exception:
            continue  # skip binary files
        if len(text) > max_per_file:
            text = text[:max_per_file] + "\n... [truncated]"
        block = f"=== {rel} ===\n{text}\n"
        if total + len(block) > max_total:
            parts.append(f"=== {rel} === (omitted: size limit)\n")
            continue
        parts.append(block)
        total += len(block)
    return "\n".join(parts) or "(empty project)"


@tool
def write_file(path: str, content: str) -> str:
    """Write (create or overwrite) a file in the project. `path` is relative to the project root."""
    p = safe_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"WROTE {path}"


@tool
def read_file(path: str) -> str:
    """Read a file from the project. Returns empty string if it does not exist."""
    p = safe_path(path)
    return p.read_text(encoding="utf-8") if p.exists() else ""


@tool
def list_files() -> str:
    """List all files currently in the project."""
    files = [f.relative_to(PROJECT_ROOT).as_posix() for f in PROJECT_ROOT.rglob("*") if f.is_file()]
    return "\n".join(sorted(files)) or "(empty)"


coder_tools = [write_file, read_file, list_files]