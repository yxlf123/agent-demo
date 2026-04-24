"""
modules/runtime/error_recovery.py - 错误恢复系统

在工具调用或 LLM 调用失败时提供：
  1. 指数退避重试（Retry with exponential backoff）
  2. 错误分类（网络 / 权限 / 语法 / 超时 / 未知）
  3. 错误记忆写入（将已知错误和解法存入 MemoryManager）
  4. 上下文回滚建议（在不可恢复错误时截断消息历史）

用法：
  from modules.runtime import ErrorRecovery
  er = ErrorRecovery(memory_manager)
  result = er.retry(lambda: some_tool_call(), tool_name="bash", max_attempts=3)
"""

from __future__ import annotations

import time
import traceback
from typing import Callable, Any, Optional


# ── 错误分类 ───────────────────────────────────────────────────────────────
class ErrorCategory:
    NETWORK    = "network"       # 连接超时、API 不可达
    PERMISSION = "permission"    # 权限拒绝
    SYNTAX     = "syntax"        # 参数错误、解析失败
    TIMEOUT    = "timeout"       # 执行超时
    UNKNOWN    = "unknown"       # 未分类


def classify_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if any(k in msg for k in ("connection", "timeout", "network", "unreachable", "api")):
        return ErrorCategory.NETWORK
    if any(k in msg for k in ("permission", "denied", "forbidden", "not allowed")):
        return ErrorCategory.PERMISSION
    if any(k in msg for k in ("syntax", "parse", "invalid", "json", "schema")):
        return ErrorCategory.SYNTAX
    if "timeout" in msg:
        return ErrorCategory.TIMEOUT
    return ErrorCategory.UNKNOWN


# ── 重试策略配置 ────────────────────────────────────────────────────────────
RETRY_CONFIG: dict[str, dict] = {
    ErrorCategory.NETWORK:    {"max_attempts": 4, "base_delay": 2.0, "backoff": 2.0},
    ErrorCategory.TIMEOUT:    {"max_attempts": 2, "base_delay": 5.0, "backoff": 1.5},
    ErrorCategory.PERMISSION: {"max_attempts": 1, "base_delay": 0,   "backoff": 1.0},
    ErrorCategory.SYNTAX:     {"max_attempts": 1, "base_delay": 0,   "backoff": 1.0},
    ErrorCategory.UNKNOWN:    {"max_attempts": 2, "base_delay": 1.0, "backoff": 2.0},
}


class ErrorRecovery:
    def __init__(self, memory_manager=None):
        """
        memory_manager: 可选，传入 MemoryManager 实例以持久化错误记录。
        """
        self.memory    = memory_manager
        self.error_log: list[dict] = []   # 内存中的错误历史

    # ── 核心：带重试的执行 ──────────────────────────────────────────────────
    def retry(
        self,
        fn: Callable,
        tool_name: str = "unknown",
        max_attempts: Optional[int] = None,
        context: Optional[dict] = None,
    ) -> Any:
        """
        执行 fn()，失败时按错误类别决定重试次数和退避延迟。
        返回执行结果；若全部重试失败则返回格式化的错误字符串。
        """
        last_exc = None
        category = ErrorCategory.UNKNOWN
        for attempt in range(1, 10):  # 最多 9 次（由 category 配置限制）
            try:
                return fn()
            except Exception as exc:
                last_exc = exc
                category = classify_error(exc)
                cfg      = RETRY_CONFIG[category]
                _max     = max_attempts if max_attempts is not None else cfg["max_attempts"]
                if attempt >= _max:
                    break
                delay = cfg["base_delay"] * (cfg["backoff"] ** (attempt - 1))
                print(
                    f"[error_recovery] {tool_name} failed (attempt {attempt}/{_max}), "
                    f"category={category}, retrying in {delay:.1f}s…"
                )
                time.sleep(delay)

        # 记录错误
        err_record = {
            "tool":     tool_name,
            "category": category,
            "error":    str(last_exc),
            "trace":    traceback.format_exc()[-500:],
            "context":  context or {},
        }
        self.error_log.append(err_record)
        self._persist_error(err_record)
        return f"Error [{category}]: {last_exc}"

    # ── 上下文回滚建议 ─────────────────────────────────────────────────────
    @staticmethod
    def suggest_rollback(messages: list, keep_last: int = 4) -> list:
        """
        当对话进入不可恢复状态时，截断历史到最近 keep_last 条，
        并插入一条提示让 LLM 重新规划。
        """
        truncated = messages[-keep_last:] if len(messages) > keep_last else messages[:]
        truncated.insert(0, {
            "role":    "user",
            "content": (
                "[系统：对话历史因错误已被截断。请根据当前上下文重新规划任务，"
                "不要重复刚才失败的操作。]"
            ),
        })
        return truncated

    # ── 持久化 ────────────────────────────────────────────────────────────
    def _persist_error(self, record: dict) -> None:
        if self.memory is None:
            return
        try:
            self.memory.save(
                content=f"Tool '{record['tool']}' failed: {record['error'][:200]}",
                kind="error",
                tags=[record["tool"], record["category"]],
                source="error_recovery",
            )
        except Exception:
            pass  # 记忆写入失败不应影响主流程

    def render_log(self) -> str:
        if not self.error_log:
            return "No errors recorded."
        lines = []
        for i, e in enumerate(self.error_log[-10:], 1):
            lines.append(f"[{i}] {e['tool']} ({e['category']}): {e['error'][:80]}")
        return "\n".join(lines)
