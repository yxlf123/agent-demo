"""
modules/agent/subagent.py - 子 Agent 执行器

支持 Explore（只读）和 general-purpose（读写）两种模式。
"""
from config.settings import MODEL
from core.llm import get_client
from modules.tool import run_bash, run_read, run_write, run_edit

_SUB_TOOLS_EXPLORE = [
    {
        "name": "bash",
        "description": "Run command.",
        "input_schema": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    },
    {
        "name": "read_file",
        "description": "Read file.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
]

_SUB_TOOLS_WRITE = _SUB_TOOLS_EXPLORE + [
    {
        "name": "write_file",
        "description": "Write file.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path":    {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": "Edit file.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path":     {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
]

_HANDLERS = {
    "bash":       lambda **kw: run_bash(kw["command"]),
    "read_file":  lambda **kw: run_read(kw["path"]),
    "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
    "edit_file":  lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
}


def run_subagent(prompt: str, agent_type: str = "Explore") -> str:
    client = get_client()
    tools  = _SUB_TOOLS_EXPLORE if agent_type == "Explore" else _SUB_TOOLS_WRITE
    msgs   = [{"role": "user", "content": prompt}]
    resp   = None
    for _ in range(30):
        resp = client.messages.create(
            model=MODEL, messages=msgs, tools=tools, max_tokens=8000
        )
        msgs.append({"role": "assistant", "content": resp.content})
        if resp.stop_reason != "tool_use":
            break
        results = []
        for b in resp.content:
            if b.type == "tool_use":
                h = _HANDLERS.get(b.name, lambda **kw: "Unknown tool")
                results.append({
                    "type":        "tool_result",
                    "tool_use_id": b.id,
                    "content":     str(h(**b.input))[:50000],
                })
        msgs.append({"role": "user", "content": results})
    if resp:
        return (
            "".join(b.text for b in resp.content if hasattr(b, "text"))
            or "(no summary)"
        )
    return "(subagent failed)"
