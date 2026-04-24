"""
core/agent.py - Agent 主循环

每次 LLM 调用前执行完整的预处理流水线：
  1. microcompact    - 清除旧 tool_result 节省 token
  2. auto_compact    - token 超阈值时 LLM 摘要压缩
  3. drain_bg        - 消费后台任务完成通知
  4. check_inbox     - 消费消息总线 lead inbox
  5. inject_memory   - 根据最近用户消息检索相关记忆注入上下文
  6. build_system    - 动态构建系统提示词（技能/记忆/权限/团队）

LLM 调用后执行后处理：
  - tool dispatch    - 通过 core/tools.py 的 dispatch() 执行
  - compress tool    - 触发 manual compact
  - todo nag         - 连续 3 轮未更新 todo 时插入提醒
  - error recovery   - 工具异常时通过 ErrorRecovery 重试
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from config.settings import MODEL, TOKEN_THRESHOLD
from core.llm import get_client
from core.system_prompt import build_system_prompt
from core import tools as tool_registry
from modules.runtime import microcompact, auto_compact, estimate_tokens

if TYPE_CHECKING:
    from modules.tasks         import TodoManager
    from modules.runtime       import SkillLoader
    from modules.io            import BackgroundManager
    from modules.io            import MessageBus
    from modules.auth          import PermissionManager
    from modules.agent         import TeammateManager
    from modules.runtime       import ErrorRecovery
    from memory                import MemoryManager
    from modules.runtime       import Scheduler


class AgentLoop:
    """
    封装完整的 agent 执行循环。
    所有依赖通过构造函数注入，便于测试和替换。
    """

    def __init__(
        self,
        todo:           "TodoManager",
        skills:         "SkillLoader",
        bg:             "BackgroundManager",
        bus:            "MessageBus",
        perm:           "PermissionManager",
        team:           "TeammateManager",
        error_recovery: "ErrorRecovery",
        memory:         "MemoryManager",
        scheduler:      "Scheduler | None" = None,
    ):
        self.todo           = todo
        self.skills         = skills
        self.bg             = bg
        self.bus            = bus
        self.perm           = perm
        self.team           = team
        self.er             = error_recovery
        self.memory         = memory
        self.scheduler      = scheduler
        self.client         = get_client()

        # 将 memory/scheduler 实例绑定到 tool_registry 的动态 handler
        self._patch_dynamic_handlers()

    # ── 动态 handler 绑定 ────────────────────────────────────────────────
    def _patch_dynamic_handlers(self):
        """将运行时实例注入 tool_registry 的动态占位 handler。"""
        mem = self.memory
        sched = self.scheduler
        er = self.er

        # 覆盖 tool_registry 内的 _extra_handlers 中的动态工具
        tool_registry._extra_handlers.update({
            "memory_save":   lambda **kw: mem.save(
                kw["content"], kw.get("kind", "fact"), kw.get("tags")),
            "memory_search": lambda **kw: json.dumps(
                mem.search(kw["query"], kw.get("kind"),
                           limit=kw.get("limit", 10),
                           min_relevance=kw.get("min_relevance", 0.25)),
                ensure_ascii=False, indent=2),
            "memory_update": lambda **kw: mem.update(
                kw["mem_id"], kw.get("content"), kw.get("tags")),
            "memory_delete": lambda **kw: mem.delete(kw["mem_id"]),
            "error_log":     lambda **kw: er.render_log(),
        })
        if sched:
            tool_registry._extra_handlers.update({
                "schedule_add":    lambda **kw: sched.add(
                    kw["name"], kw["schedule_type"], kw["prompt"],
                    kw.get("interval", 3600), kw.get("cron", "0 * * * *"),
                    kw.get("run_at")),
                "schedule_list":   lambda **kw: sched.list_jobs(),
                "schedule_remove": lambda **kw: sched.remove(kw["name"]),
            })

    # ── 系统提示词构建 ────────────────────────────────────────────────────
    def _build_system(self, last_user_query: str = "") -> str:
        return build_system_prompt(
            skills_desc    = self.skills.descriptions(),
            memory_snippet = self.memory.context_snippet(last_user_query, limit=4),
            role_desc      = self.perm.describe(),
            team_summary   = self.team.list_all(),
        )

    # ── 主循环 ────────────────────────────────────────────────────────────
    def run(self, messages: list) -> None:
        """
        执行一轮完整的 agent 循环（直到 LLM 停止 tool_use）。
        messages 列表在原地修改，调用方持有同一引用。
        """
        rounds_without_todo = 0

        while True:
            # ── 1. 压缩流水线 ─────────────────────────────────────────────
            microcompact(messages)
            if estimate_tokens(messages) > TOKEN_THRESHOLD:
                print("[auto-compact triggered]")
                messages[:] = auto_compact(messages)

            # ── 2. 消费后台通知 ───────────────────────────────────────────
            notifs = self.bg.drain()
            if notifs:
                txt = "\n".join(
                    f"[bg:{n['task_id']}] {n['status']}: {n['result']}"
                    for n in notifs
                )
                messages.append({
                    "role":    "user",
                    "content": f"<background-results>\n{txt}\n</background-results>",
                })

            # ── 3. 消费 inbox ─────────────────────────────────────────────
            inbox = self.bus.read_inbox("lead")
            if inbox:
                messages.append({
                    "role":    "user",
                    "content": f"<inbox>{json.dumps(inbox, indent=2)}</inbox>",
                })

            # ── 4. 提取最近用户消息（用于记忆检索）────────────────────────
            last_query = ""
            for m in reversed(messages):
                if m["role"] == "user" and isinstance(m.get("content"), str):
                    last_query = m["content"][:200]
                    break

            # ── 5. LLM 调用 ───────────────────────────────────────────────
            system = self._build_system(last_query)
            response = self.client.messages.create(
                model=MODEL,
                system=system,
                messages=messages,
                tools=tool_registry.get_tools(),
                max_tokens=8000,
            )
            messages.append({"role": "assistant", "content": response.content})

            # ── 6. 非工具调用 → 循环结束 ──────────────────────────────────
            if response.stop_reason != "tool_use":
                return

            # ── 7. 工具执行 ───────────────────────────────────────────────
            results         = []
            used_todo       = False
            manual_compress = False

            for block in response.content:
                if block.type != "tool_use":
                    continue

                if block.name == "compress":
                    manual_compress = True

                # 通过 error recovery 包装的重试执行
                output = self.er.retry(
                    lambda b=block: tool_registry.dispatch(b.name, **b.input),
                    tool_name=block.name,
                )

                print(f"> {block.name}:")
                print(str(output)[:200])

                results.append({
                    "type":        "tool_result",
                    "tool_use_id": block.id,
                    "content":     str(output),
                })

                if block.name == "TodoWrite":
                    used_todo = True

            # ── 8. Todo nag 提醒 ──────────────────────────────────────────
            rounds_without_todo = 0 if used_todo else rounds_without_todo + 1
            if self.todo.has_open_items() and rounds_without_todo >= 3:
                results.append({
                    "type": "text",
                    "text": "<reminder>You have open todos. Please update them.</reminder>",
                })

            messages.append({"role": "user", "content": results})

            # ── 9. 手动压缩 ───────────────────────────────────────────────
            if manual_compress:
                print("[manual compact]")
                messages[:] = auto_compact(messages)
                return
