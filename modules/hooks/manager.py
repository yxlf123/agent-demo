"""
modules/hooks/manager.py - Hook 系统

提供工具调用前后的钩子机制，用于日志、审计、参数改写、结果过滤等横切关注点。

Hook 类型：
  before_tool  - 工具调用前触发，可修改 kwargs 或提前返回结果（短路）
  after_tool   - 工具调用后触发，可修改/记录输出结果
  on_error     - 工具抛出异常时触发

注册方式：
  hook_mgr = HookManager()

  @hook_mgr.before("bash")
  def log_bash(tool_name, kwargs):
      print(f"[HOOK] bash called: {kwargs['command'][:60]}")
      return None  # 返回 None 表示不短路，继续正常执行

  @hook_mgr.after("write_file")
  def audit_write(tool_name, kwargs, result):
      print(f"[AUDIT] wrote to {kwargs['path']}")
      return result  # 必须返回（可能被修改的）result

调用方式（由 core/tools.py 的 dispatch 封装）：
  result = hook_mgr.dispatch(tool_name, handler, **kwargs)
"""

from __future__ import annotations
from typing import Callable, Any


class HookManager:
    def __init__(self):
        self._before:   dict[str, list[Callable]] = {}
        self._after:    dict[str, list[Callable]] = {}
        self._on_error: dict[str, list[Callable]] = {}

    # ── 注册装饰器 ────────────────────────────────────────────────────────
    def before(self, tool_name: str):
        """注册 before hook（可作装饰器使用）。"""
        def decorator(fn: Callable):
            self._before.setdefault(tool_name, []).append(fn)
            return fn
        return decorator

    def after(self, tool_name: str):
        """注册 after hook（可作装饰器使用）。"""
        def decorator(fn: Callable):
            self._after.setdefault(tool_name, []).append(fn)
            return fn
        return decorator

    def on_error(self, tool_name: str):
        """注册 error hook（可作装饰器使用）。"""
        def decorator(fn: Callable):
            self._on_error.setdefault(tool_name, []).append(fn)
            return fn
        return decorator

    def register_before(self, tool_name: str, fn: Callable) -> None:
        self._before.setdefault(tool_name, []).append(fn)

    def register_after(self, tool_name: str, fn: Callable) -> None:
        self._after.setdefault(tool_name, []).append(fn)

    def register_on_error(self, tool_name: str, fn: Callable) -> None:
        self._on_error.setdefault(tool_name, []).append(fn)

    # ── 核心调度 ──────────────────────────────────────────────────────────
    def dispatch(self, tool_name: str, handler: Callable, **kwargs) -> Any:
        """
        执行工具调用全流程：
        1. 依次运行 before hooks（若返回非 None 则短路）
        2. 调用 handler(**kwargs)
        3. 依次运行 after hooks
        4. 若有异常，运行 on_error hooks 后重新抛出
        """
        # before hooks
        for hook in self._before.get(tool_name, []):
            early = hook(tool_name, kwargs)
            if early is not None:
                return early  # 短路返回

        # 执行工具
        try:
            result = handler(**kwargs)
        except Exception as exc:
            for hook in self._on_error.get(tool_name, []):
                hook(tool_name, kwargs, exc)
            raise

        # after hooks
        for hook in self._after.get(tool_name, []):
            result = hook(tool_name, kwargs, result)

        return result

    # ── 内置常用 Hook 工厂 ────────────────────────────────────────────────
    @staticmethod
    def make_logger(prefix: str = "[HOOK]") -> Callable:
        """生成一个打印工具调用日志的 before hook。"""
        def _log(tool_name: str, kwargs: dict):
            summary = str(kwargs)[:120]
            print(f"{prefix} {tool_name}({summary})")
            return None
        return _log

    @staticmethod
    def make_readonly_guard(readonly_tools: set[str]) -> Callable:
        """
        生成一个 before hook，拦截只读工具集之外的写操作。
        返回错误字符串（短路）而不是 None。
        """
        def _guard(tool_name: str, kwargs: dict):
            if tool_name not in readonly_tools:
                return f"Error: Tool '{tool_name}' is blocked by readonly guard."
            return None
        return _guard

    def describe(self) -> str:
        lines = ["Registered hooks:"]
        for t, hooks in self._before.items():
            lines.append(f"  before[{t}]: {[h.__name__ for h in hooks]}")
        for t, hooks in self._after.items():
            lines.append(f"  after[{t}]: {[h.__name__ for h in hooks]}")
        for t, hooks in self._on_error.items():
            lines.append(f"  on_error[{t}]: {[h.__name__ for h in hooks]}")
        return "\n".join(lines) if len(lines) > 1 else "No hooks registered."
