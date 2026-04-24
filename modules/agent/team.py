"""
modules/agent/team.py - 团队（Teammate）管理器

每个队友运行在独立线程，支持 idle→auto-claim 和 shutdown 握手。
"""
import json
import time
import threading

from config.settings import (
    WORKDIR, TEAM_DIR, TASKS_DIR, MODEL,
    POLL_INTERVAL, IDLE_TIMEOUT,
)
from core.llm import get_client
from modules.tool import run_bash, run_read, run_write, run_edit


class TeammateManager:
    def __init__(self, bus, task_mgr):
        TEAM_DIR.mkdir(exist_ok=True)
        self.bus         = bus
        self.task_mgr    = task_mgr
        self.config_path = TEAM_DIR / "config.json"
        self.config      = self._load()

    # ── 持久化 ────────────────────────────────────────────
    def _load(self) -> dict:
        if self.config_path.exists():
            return json.loads(self.config_path.read_text())
        return {"team_name": "default", "members": []}

    def _save(self):
        self.config_path.write_text(json.dumps(self.config, indent=2))

    def _find(self, name: str) -> dict | None:
        for m in self.config["members"]:
            if m["name"] == name:
                return m
        return None

    def _set_status(self, name: str, status: str):
        member = self._find(name)
        if member:
            member["status"] = status
            self._save()

    # ── 公开 API ──────────────────────────────────────────
    def spawn(self, name: str, role: str, prompt: str) -> str:
        member = self._find(name)
        if member:
            if member["status"] not in ("idle", "shutdown"):
                return f"Error: '{name}' is currently {member['status']}"
            member["status"] = "working"
            member["role"]   = role
        else:
            member = {"name": name, "role": role, "status": "working"}
            self.config["members"].append(member)
        self._save()
        threading.Thread(
            target=self._loop, args=(name, role, prompt), daemon=True
        ).start()
        return f"Spawned '{name}' (role: {role})"

    def list_all(self) -> str:
        if not self.config["members"]:
            return "No teammates."
        lines = [f"Team: {self.config['team_name']}"]
        for m in self.config["members"]:
            lines.append(f"  {m['name']} ({m['role']}): {m['status']}")
        return "\n".join(lines)

    def member_names(self) -> list:
        return [m["name"] for m in self.config["members"]]

    # ── 内部工作循环 ──────────────────────────────────────
    def _loop(self, name: str, role: str, prompt: str):
        client     = get_client()
        team_name  = self.config["team_name"]
        sys_prompt = (
            f"You are '{name}', role: {role}, team: {team_name}, at {WORKDIR}. "
            "Use idle when done with current work. You may auto-claim tasks."
        )
        messages = [{"role": "user", "content": prompt}]
        tools = [
            {"name": "bash",         "description": "Run command.",       "input_schema": {"type": "object", "properties": {"command": {"type": "string"}},                                                           "required": ["command"]}},
            {"name": "read_file",    "description": "Read file.",         "input_schema": {"type": "object", "properties": {"path": {"type": "string"}},                                                              "required": ["path"]}},
            {"name": "write_file",   "description": "Write file.",        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},                               "required": ["path", "content"]}},
            {"name": "edit_file",    "description": "Edit file.",         "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"]}},
            {"name": "send_message", "description": "Send message.",      "input_schema": {"type": "object", "properties": {"to": {"type": "string"}, "content": {"type": "string"}},                                 "required": ["to", "content"]}},
            {"name": "idle",         "description": "Signal no more work.", "input_schema": {"type": "object", "properties": {}}},
            {"name": "claim_task",   "description": "Claim task by ID.",  "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}},                                                          "required": ["task_id"]}},
        ]
        dispatch = {
            "bash":       lambda **kw: run_bash(kw["command"]),
            "read_file":  lambda **kw: run_read(kw["path"]),
            "write_file": lambda **kw: run_write(kw["path"], kw["content"]),
            "edit_file":  lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
        }

        while True:
            # ── 工作阶段 ──────────────────────────────────
            for _ in range(50):
                inbox = self.bus.read_inbox(name)
                for msg in inbox:
                    if msg.get("type") == "shutdown_request":
                        self._set_status(name, "shutdown")
                        return
                    messages.append({"role": "user", "content": json.dumps(msg)})
                try:
                    response = client.messages.create(
                        model=MODEL, system=sys_prompt,
                        messages=messages, tools=tools, max_tokens=8000,
                    )
                except Exception:
                    self._set_status(name, "shutdown")
                    return
                messages.append({"role": "assistant", "content": response.content})
                if response.stop_reason != "tool_use":
                    break
                results        = []
                idle_requested = False
                for block in response.content:
                    if block.type != "tool_use":
                        continue
                    if block.name == "idle":
                        idle_requested = True
                        output = "Entering idle phase."
                    elif block.name == "claim_task":
                        output = self.task_mgr.claim(block.input["task_id"], name)
                    elif block.name == "send_message":
                        output = self.bus.send(name, block.input["to"], block.input["content"])
                    else:
                        output = dispatch.get(block.name, lambda **kw: "Unknown")(**block.input)
                    print(f"  [{name}] {block.name}: {str(output)[:120]}")
                    results.append({
                        "type":        "tool_result",
                        "tool_use_id": block.id,
                        "content":     str(output),
                    })
                messages.append({"role": "user", "content": results})
                if idle_requested:
                    break

            # ── Idle 阶段：轮询消息 & 无主任务 ────────────
            self._set_status(name, "idle")
            resume = False
            for _ in range(IDLE_TIMEOUT // max(POLL_INTERVAL, 1)):
                time.sleep(POLL_INTERVAL)
                inbox = self.bus.read_inbox(name)
                if inbox:
                    for msg in inbox:
                        if msg.get("type") == "shutdown_request":
                            self._set_status(name, "shutdown")
                            return
                        messages.append({"role": "user", "content": json.dumps(msg)})
                    resume = True
                    break
                # 自动认领无主任务
                unclaimed = []
                for f in sorted(TASKS_DIR.glob("task_*.json")):
                    t = json.loads(f.read_text())
                    if t.get("status") == "pending" and not t.get("owner") and not t.get("blockedBy"):
                        unclaimed.append(t)
                if unclaimed:
                    task = unclaimed[0]
                    self.task_mgr.claim(task["id"], name)
                    if len(messages) <= 3:
                        messages.insert(0, {
                            "role":    "user",
                            "content": f"<identity>You are '{name}', role: {role}, team: {team_name}.</identity>",
                        })
                        messages.insert(1, {
                            "role":    "assistant",
                            "content": f"I am {name}. Continuing.",
                        })
                    messages.append({
                        "role":    "user",
                        "content": f"<auto-claimed>Task #{task['id']}: {task['subject']}\n{task.get('description', '')}</auto-claimed>",
                    })
                    messages.append({
                        "role":    "assistant",
                        "content": f"Claimed task #{task['id']}. Working on it.",
                    })
                    resume = True
                    break
            if not resume:
                self._set_status(name, "shutdown")
                return
            self._set_status(name, "working")
