# Coder Buddy

Prompt in the terminal → complete working project + live browser demo.

**Stack:** LangChain · LangGraph · GPT-OSS-120B · Groq Cloud

## Flow
```
user prompt → Planner → Architect → Coder (loops per file) → END → live demo
```
| Agent | Job |
|-------|-----|
| Planner | Produces name, tech stack, features (Jira-style stories) and file list |
| Architect | Turns each file into a detailed, ordered implementation task |
| Coder | ReAct agent with read/write/list tools; writes one complete file per step |

## Setup
```bash
python -m venv venv && source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # add your GROQ_API_KEY
python main.py "a pomodoro timer with dark mode"
```
Output goes to `generated_projects/<slug>/` and opens at http://localhost:8000.

Options: `--no-demo`, `--port 9000`, `--out my_folder`.
