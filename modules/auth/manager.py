"""
modules/auth/manager.py - 权限系统 (RBAC)

基于角色的工具访问控制，在工具调用前检查当前角色是否有权执行。

角色层级：
  guest   → read_file, bash (只读命令)
  user    → + write_file, edit_file, TodoWrite, task, load_skill
  admin   → + background_run, spawn_teammate, broadcast, shutdown_request
  lead    → 全部工具（默认主 agent 角色）

用法：
  from modules.auth import PermissionManager
  perm = PermissionManager(role="user")
  perm.check("write_file")       # OK
  perm.check("spawn_teammate")   # raises PermissionError
"""

from __future__ import annotations

# ── 角色 → 允许工具集 ──────────────────────────────────────────────────────
_READ_ONLY = {
    "bash", "read_file", "task", "load_skill",
    "check_background", "task_get", "task_list",
    "list_teammates", "read_inbox",
}

_USER_EXTRA = {
    "write_file", "edit_file", "TodoWrite",
    "task_create", "task_update", "claim_task",
    "send_message",
}

_ADMIN_EXTRA = {
    "background_run", "compress",
    "spawn_teammate", "broadcast",
    "shutdown_request", "plan_approval",
}

ROLE_PERMISSIONS: dict[str, set[str]] = {
    "guest": _READ_ONLY,
    "user":  _READ_ONLY | _USER_EXTRA,
    "admin": _READ_ONLY | _USER_EXTRA | _ADMIN_EXTRA,
    "lead":  {"*"},  # 通配：允许所有工具
}


class PermissionError(Exception):
    """工具调用权限不足。"""


class PermissionManager:
    def __init__(self, role: str = "lead"):
        if role not in ROLE_PERMISSIONS:
            raise ValueError(f"Unknown role '{role}'. Valid: {list(ROLE_PERMISSIONS)}")
        self.role = role
        self._allowed = ROLE_PERMISSIONS[role]

    # ── 核心接口 ──────────────────────────────────────────────────────────
    def check(self, tool_name: str) -> None:
        """检查是否允许调用指定工具，不允许则抛出 PermissionError。"""
        if "*" in self._allowed:
            return
        if tool_name not in self._allowed:
            raise PermissionError(
                f"Role '{self.role}' is not allowed to call tool '{tool_name}'. "
                f"Allowed: {sorted(self._allowed)}"
            )

    def is_allowed(self, tool_name: str) -> bool:
        """检查是否允许，返回布尔值（不抛异常）。"""
        if "*" in self._allowed:
            return True
        return tool_name in self._allowed

    def allowed_tools(self, all_tools: list[str]) -> list[str]:
        """从工具列表中过滤出当前角色允许的工具。"""
        if "*" in self._allowed:
            return all_tools
        return [t for t in all_tools if t in self._allowed]

    def set_role(self, role: str) -> str:
        """动态切换角色（需 lead 权限的场景下使用）。"""
        if role not in ROLE_PERMISSIONS:
            return f"Error: Unknown role '{role}'"
        self.role     = role
        self._allowed = ROLE_PERMISSIONS[role]
        return f"Role switched to '{role}'"

    def describe(self) -> str:
        if "*" in self._allowed:
            return f"Role: {self.role} (all tools allowed)"
        return f"Role: {self.role}, allowed tools: {sorted(self._allowed)}"
