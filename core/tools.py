"""
core/tools.py - 工具定义与调度中心

职责：
  1. 定义所有 Anthropic tool schema（TOOLS 列表）
  2. 构建 TOOL_HANDLERS 映射（tool_name → callable）
  3. 通过 HookManager 和 PermissionManager 透明包装每次调用
  4. 支持 MCP / Plugin 动态注册额外工具

对外暴露：
  init_tools(...)      - 注入所有全局单例（由 main.py 调用一次）
  get_tools()          - 返回当前 TOOLS schema 列表（含动态工具）
  dispatch(name, **kw) - 执行工具调用（含权限检查 + hook）
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Callable

from config.settings import VALID_MSG_TYPES
from modules.tool import run_bash, run_read, run_write, run_edit

# 延迟引用的类型注解（避免循环导入）
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from modules.tasks       import TodoManager
    from modules.runtime     import SkillLoader
    from modules.io          import BackgroundManager
    from modules.io          import MessageBus
    from modules.tasks       import TaskManager
    from modules.agent       import TeammateManager
    from modules.auth        import PermissionManager
    from modules.hooks       import HookManager


# ── 全局单例（由 init_tools 注入）────────────────────────────────────────────
_TODO:   "TodoManager | None"    = None
_SKILLS: "SkillLoader | None"    = None
_BG:     "BackgroundManager | None" = None
_BUS:    "MessageBus | None"     = None
_TASK:   "TaskManager | None"    = None
_TEAM:   "TeammateManager | None" = None
_PERM:   "PermissionManager | None" = None
_HOOK:   "HookManager | None"    = None

# shutdown / plan 协议状态
shutdown_requests: dict[str, dict] = {}
plan_requests:     dict[str, dict] = {}

# 动态工具（MCP + Plugin 注册后追加）
_extra_handlers: dict[str, Callable] = {}
_extra_schemas:  list[dict]          = []


def init_tools(
    todo:   "TodoManager",
    skills: "SkillLoader",
    bg:     "BackgroundManager",
    bus:    "MessageBus",
    task:   "TaskManager",
    team:   "TeammateManager",
    perm:   "PermissionManager",
    hook:   "HookManager",
) -> None:
    """一次性注入所有依赖单例，main.py 启动时调用。"""
    global _TODO, _SKILLS, _BG, _BUS, _TASK, _TEAM, _PERM, _HOOK
    _TODO, _SKILLS, _BG, _BUS = todo, skills, bg, bus
    _TASK, _TEAM, _PERM, _HOOK = task, team, perm, hook


def register_extra_tools(
    handlers: dict[str, Callable],
    schemas:  list[dict],
) -> None:
    """MCP / Plugin 调用此函数动态注册额外工具。"""
    _extra_handlers.update(handlers)
    _extra_schemas.extend(schemas)


# ── 协议处理函数 ──────────────────────────────────────────────────────────────
def _handle_shutdown_request(teammate: str) -> str:
    req_id = str(uuid.uuid4())[:8]
    shutdown_requests[req_id] = {"target": teammate, "status": "pending"}
    _BUS.send("lead", teammate, "Please shut down.", "shutdown_request",
              {"request_id": req_id})
    return f"Shutdown request {req_id} sent to '{teammate}'"


def _handle_plan_review(request_id: str, approve: bool, feedback: str = "") -> str:
    req = plan_requests.get(request_id)
    if not req:
        return f"Error: Unknown plan request_id '{request_id}'"
    req["status"] = "approved" if approve else "rejected"
    _BUS.send("lead", req["from"], feedback, "plan_approval_response",
              {"request_id": request_id, "approve": approve, "feedback": feedback})
    return f"Plan {req['status']} for '{req['from']}'"


# ── 原始处理器（无权限/hook包装）────────────────────────────────────────────
def _raw_handlers() -> dict[str, Callable]:
    return {
        "bash":             lambda **kw: run_bash(kw["command"]),
        "read_file":        lambda **kw: run_read(kw["path"], kw.get("limit")),
        "write_file":       lambda **kw: run_write(kw["path"], kw["content"]),
        "edit_file":        lambda **kw: run_edit(kw["path"], kw["old_text"], kw["new_text"]),
        "TodoWrite":        lambda **kw: _TODO.update(kw["items"]),
        "task":             lambda **kw: __import__("modules.agent.subagent", fromlist=["run_subagent"])
                                         .run_subagent(kw["prompt"], kw.get("agent_type", "Explore")),
        "load_skill":       lambda **kw: _SKILLS.load(kw["name"]),
        "compress":         lambda **kw: "Compressing...",   # 由 agent_loop 特殊处理
        "background_run":   lambda **kw: _BG.run(kw["command"], kw.get("timeout", 120)),
        "check_background": lambda **kw: _BG.check(kw.get("task_id")),
        "task_create":      lambda **kw: _TASK.create(kw["subject"], kw.get("description", "")),
        "task_get":         lambda **kw: _TASK.get(kw["task_id"]),
        "task_update":      lambda **kw: _TASK.update(
                                kw["task_id"], kw.get("status"),
                                kw.get("add_blocked_by"), kw.get("remove_blocked_by")),
        "task_list":        lambda **kw: _TASK.list_all(),
        "spawn_teammate":   lambda **kw: _TEAM.spawn(kw["name"], kw["role"], kw["prompt"]),
        "list_teammates":   lambda **kw: _TEAM.list_all(),
        "send_message":     lambda **kw: _BUS.send(
                                "lead", kw["to"], kw["content"],
                                kw.get("msg_type", "message")),
        "read_inbox":       lambda **kw: json.dumps(_BUS.read_inbox("lead"), indent=2),
        "broadcast":        lambda **kw: _BUS.broadcast("lead", kw["content"], _TEAM.member_names()),
        "shutdown_request": lambda **kw: _handle_shutdown_request(kw["teammate"]),
        "plan_approval":    lambda **kw: _handle_plan_review(
                                kw["request_id"], kw["approve"], kw.get("feedback", "")),
        "idle":             lambda **kw: "Lead does not idle.",
        "claim_task":       lambda **kw: _TASK.claim(kw["task_id"], "lead"),
        # 记忆工具
        "memory_save":      lambda **kw: "(no memory instance)",
        "memory_search":    lambda **kw: "[]",
        "memory_update":    lambda **kw: "(no memory instance)",
        "memory_delete":    lambda **kw: "(no memory instance)",
        # 错误日志工具
        "error_log":        lambda **kw: "(no error recovery instance)",
        # 调度工具
        "schedule_add":     lambda **kw: "(no scheduler instance)",
        "schedule_list":    lambda **kw: "(no scheduler instance)",
        "schedule_remove":  lambda **kw: "(no scheduler instance)",
        # 权限工具
        "set_role":         lambda **kw: _PERM.set_role(kw["role"]) if _PERM else "No perm manager",
        "perm_describe":    lambda **kw: _PERM.describe() if _PERM else "No perm manager",
        # Hook 工具
        "hook_describe":    lambda **kw: _HOOK.describe() if _HOOK else "No hook manager",
        # MCP 工具
        "mcp_list":         lambda **kw: "(no mcp manager)",
        # Plugin 工具
        "plugin_list":      lambda **kw: "(no plugin manager)",
    }


def dispatch(name: str, **kwargs) -> Any:
    """
    统一工具调用入口：
      1. 权限检查（PermissionManager）
      2. Hook 前置（HookManager.before）
      3. 执行 handler
      4. Hook 后置（HookManager.after）
    """
    # 1. 权限检查
    if _PERM is not None:
        try:
            _PERM.check(name)
        except Exception as e:
            return f"PermissionDenied: {e}"

    # 2. 查找 handler（内置 > 动态扩展）
    handlers = _raw_handlers()
    handlers.update(_extra_handlers)
    handler = handlers.get(name)
    if handler is None:
        return f"Unknown tool: {name}"

    # 3. 通过 HookManager 执行
    if _HOOK is not None:
        return _HOOK.dispatch(name, handler, **kwargs)
    return handler(**kwargs)


# ── Tool Schema 定义 ──────────────────────────────────────────────────────────
_BUILTIN_TOOLS: list[dict] = [
    {"name": "bash",
     "description": "Run a shell command in the workspace.",
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},

    {"name": "read_file",
     "description": "Read file contents. Optionally limit to first N lines.",
     "input_schema": {"type": "object", "properties": {
         "path":  {"type": "string"},
         "limit": {"type": "integer", "description": "Max lines to read"}
     }, "required": ["path"]}},

    {"name": "write_file",
     "description": "Write content to a file (creates parent dirs if needed).",
     "input_schema": {"type": "object", "properties": {
         "path":    {"type": "string"},
         "content": {"type": "string"}
     }, "required": ["path", "content"]}},

    {"name": "edit_file",
     "description": "Replace exact text in a file (first occurrence only).",
     "input_schema": {"type": "object", "properties": {
         "path":     {"type": "string"},
         "old_text": {"type": "string"},
         "new_text": {"type": "string"}
     }, "required": ["path", "old_text", "new_text"]}},

    {"name": "TodoWrite",
     "description": "Update the in-session task checklist (≤20 items, one in_progress).",
     "input_schema": {"type": "object", "properties": {"items": {"type": "array", "items": {
         "type": "object",
         "properties": {
             "content":    {"type": "string"},
             "status":     {"type": "string", "enum": ["pending", "in_progress", "completed"]},
             "activeForm": {"type": "string"}
         }, "required": ["content", "status", "activeForm"]
     }}}, "required": ["items"]}},

    {"name": "task",
     "description": "Spawn a subagent for isolated exploration or code changes.",
     "input_schema": {"type": "object", "properties": {
         "prompt":     {"type": "string"},
         "agent_type": {"type": "string", "enum": ["Explore", "general-purpose"]}
     }, "required": ["prompt"]}},

    {"name": "load_skill",
     "description": "Load specialized knowledge by skill name.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},

    {"name": "compress",
     "description": "Manually compress conversation context to save tokens.",
     "input_schema": {"type": "object", "properties": {}}},

    {"name": "background_run",
     "description": "Run a shell command in a background thread.",
     "input_schema": {"type": "object", "properties": {
         "command": {"type": "string"},
         "timeout": {"type": "integer"}
     }, "required": ["command"]}},

    {"name": "check_background",
     "description": "Check status of a background task (or list all).",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "string"}}}},

    {"name": "task_create",
     "description": "Create a persistent file-backed task.",
     "input_schema": {"type": "object", "properties": {
         "subject":     {"type": "string"},
         "description": {"type": "string"}
     }, "required": ["subject"]}},

    {"name": "task_get",
     "description": "Get details of a task by ID.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}}, "required": ["task_id"]}},

    {"name": "task_update",
     "description": "Update task status or blocked-by dependencies.",
     "input_schema": {"type": "object", "properties": {
         "task_id":          {"type": "integer"},
         "status":           {"type": "string", "enum": ["pending", "in_progress", "completed", "deleted"]},
         "add_blocked_by":   {"type": "array", "items": {"type": "integer"}},
         "remove_blocked_by":{"type": "array", "items": {"type": "integer"}}
     }, "required": ["task_id"]}},

    {"name": "task_list",
     "description": "List all persistent tasks.",
     "input_schema": {"type": "object", "properties": {}}},

    {"name": "spawn_teammate",
     "description": "Spawn a persistent autonomous teammate thread.",
     "input_schema": {"type": "object", "properties": {
         "name":   {"type": "string"},
         "role":   {"type": "string"},
         "prompt": {"type": "string"}
     }, "required": ["name", "role", "prompt"]}},

    {"name": "list_teammates",
     "description": "List all teammates and their current status.",
     "input_schema": {"type": "object", "properties": {}}},

    {"name": "send_message",
     "description": "Send a message to a teammate.",
     "input_schema": {"type": "object", "properties": {
         "to":       {"type": "string"},
         "content":  {"type": "string"},
         "msg_type": {"type": "string", "enum": list(VALID_MSG_TYPES)}
     }, "required": ["to", "content"]}},

    {"name": "read_inbox",
     "description": "Read and drain the lead's message inbox.",
     "input_schema": {"type": "object", "properties": {}}},

    {"name": "broadcast",
     "description": "Send a message to all current teammates.",
     "input_schema": {"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"]}},

    {"name": "shutdown_request",
     "description": "Request a teammate to gracefully shut down.",
     "input_schema": {"type": "object", "properties": {"teammate": {"type": "string"}}, "required": ["teammate"]}},

    {"name": "plan_approval",
     "description": "Approve or reject a teammate's submitted plan.",
     "input_schema": {"type": "object", "properties": {
         "request_id": {"type": "string"},
         "approve":    {"type": "boolean"},
         "feedback":   {"type": "string"}
     }, "required": ["request_id", "approve"]}},

    {"name": "claim_task",
     "description": "Claim an unclaimed task from the board.",
     "input_schema": {"type": "object", "properties": {"task_id": {"type": "integer"}}, "required": ["task_id"]}},

    {"name": "idle",
     "description": "Enter idle state (lead agent only: no-op).",
     "input_schema": {"type": "object", "properties": {}}},

    # ── 记忆工具 (s09) ────────────────────────────────────────────────────
    {"name": "memory_save",
     "description": "Save a fact, summary, preference or error to long-term memory (semantic vector store).",
     "input_schema": {"type": "object", "properties": {
         "content": {"type": "string", "description": "The memory content to store"},
         "kind":    {"type": "string", "enum": ["fact", "summary", "preference", "error"],
                     "description": "Memory category"},
         "tags":    {"type": "array", "items": {"type": "string"},
                     "description": "Optional topic tags for filtering"}
     }, "required": ["content"]}},

    {"name": "memory_search",
     "description": "Semantic search in long-term memory using natural language query.",
     "input_schema": {"type": "object", "properties": {
         "query":         {"type": "string", "description": "Natural language search query"},
         "kind":          {"type": "string", "enum": ["fact", "summary", "preference", "error"],
                           "description": "Filter by memory kind (optional)"},
         "limit":         {"type": "integer", "description": "Max results to return (default 10)"},
         "min_relevance": {"type": "number",
                           "description": "Minimum cosine similarity threshold 0~1 (default 0.25)"}
     }, "required": ["query"]}},

    {"name": "memory_update",
     "description": "Update an existing long-term memory entry by its ID.",
     "input_schema": {"type": "object", "properties": {
         "mem_id":  {"type": "string", "description": "Memory ID (8-char hex)"},
         "content": {"type": "string", "description": "New content (optional)"},
         "tags":    {"type": "array", "items": {"type": "string"},
                     "description": "New tags (optional, replaces existing)"}
     }, "required": ["mem_id"]}},

    {"name": "memory_delete",
     "description": "Delete a long-term memory entry by its ID.",
     "input_schema": {"type": "object", "properties": {
         "mem_id": {"type": "string", "description": "Memory ID to delete"}
     }, "required": ["mem_id"]}},

    # ── 调度工具 (s14) ────────────────────────────────────────────────────
    {"name": "schedule_add",
     "description": "Add a scheduled recurring or one-time agent task.",
     "input_schema": {"type": "object", "properties": {
         "name":          {"type": "string"},
         "schedule_type": {"type": "string", "enum": ["interval", "cron", "once"]},
         "prompt":        {"type": "string"},
         "interval":      {"type": "integer", "description": "Seconds between runs (interval mode)"},
         "cron":          {"type": "string",  "description": "Cron expression: 'min hr day mon dow'"},
         "run_at":        {"type": "number",  "description": "Unix timestamp for once mode"}
     }, "required": ["name", "schedule_type", "prompt"]}},

    {"name": "schedule_list",
     "description": "List all scheduled jobs.",
     "input_schema": {"type": "object", "properties": {}}},

    {"name": "schedule_remove",
     "description": "Remove a scheduled job by name.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},

    # ── 权限工具 (s07) ────────────────────────────────────────────────────
    {"name": "set_role",
     "description": "Switch the agent's permission role (guest/user/admin/lead).",
     "input_schema": {"type": "object", "properties": {
         "role": {"type": "string", "enum": ["guest", "user", "admin", "lead"]}
     }, "required": ["role"]}},

    {"name": "perm_describe",
     "description": "Describe current role and allowed tools.",
     "input_schema": {"type": "object", "properties": {}}},

    # ── Hook 工具 (s08) ───────────────────────────────────────────────────
    {"name": "hook_describe",
     "description": "List all registered before/after/error hooks.",
     "input_schema": {"type": "object", "properties": {}}},

    # ── MCP 工具 (s19) ────────────────────────────────────────────────────
    {"name": "mcp_list",
     "description": "List all connected MCP servers and their tools.",
     "input_schema": {"type": "object", "properties": {}}},

    # ── Plugin 工具 (s19) ─────────────────────────────────────────────────
    {"name": "plugin_list",
     "description": "List all loaded plugins and their tools.",
     "input_schema": {"type": "object", "properties": {}}},

    # ── 错误日志 (s11) ────────────────────────────────────────────────────
    {"name": "error_log",
     "description": "Show recent error recovery log.",
     "input_schema": {"type": "object", "properties": {}}},
]


def get_tools() -> list[dict]:
    """返回完整工具列表（内置 + 动态注册的 MCP/Plugin 工具）。"""
    return _BUILTIN_TOOLS + _extra_schemas
