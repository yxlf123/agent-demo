"""
core/system_prompt.py - 动态系统提示词构建 (s10)

系统提示词不是硬编码字符串，而是由多个组件在运行时动态组装：
  1. 基础角色定义（工作目录、工具使用规范）
  2. 技能列表（来自 SkillLoader）
  3. 长期记忆注入（来自 MemoryManager，按当前任务相关性检索）
  4. 权限说明（当前角色的工具限制）
  5. 团队上下文（当前队友状态摘要）

所有组件均为可选，按需启用。
"""

from __future__ import annotations

from config.settings import WORKDIR


def build_system_prompt(
    skills_desc: str = "(no skills)",
    memory_snippet: str = "",
    role_desc: str = "",
    team_summary: str = "",
    extra_instructions: str = "",
) -> str:
    """
    动态构建系统提示词。

    参数：
      skills_desc       - 可用技能列表（来自 SkillLoader.descriptions()）
      memory_snippet    - 相关记忆片段（来自 MemoryManager.context_snippet()）
      role_desc         - 当前权限角色说明（来自 PermissionManager.describe()）
      team_summary      - 当前团队状态（来自 TeammateManager.list_all()）
      extra_instructions - 任意附加指令（运行时动态追加）
    """
    sections = []

    # ── 1. 基础角色 ────────────────────────────────────────────────────────
    sections.append(f"""\
You are a coding agent working at {WORKDIR}.
Use tools to solve tasks step by step.
Prefer task_create/task_update/task_list for multi-step work.
Use TodoWrite for short checklists (≤20 items).
Use `task` tool to spawn subagents for isolated exploration or heavy work.""")

    # ── 2. 技能 ────────────────────────────────────────────────────────────
    sections.append(f"Available skills (use load_skill to activate):\n{skills_desc}")

    # ── 3. 记忆（仅在有内容时注入）────────────────────────────────────────
    if memory_snippet:
        sections.append(memory_snippet)

    # ── 4. 权限角色 ────────────────────────────────────────────────────────
    if role_desc:
        sections.append(f"Your current permissions:\n{role_desc}")

    # ── 5. 团队状态 ────────────────────────────────────────────────────────
    if team_summary and team_summary != "No teammates.":
        sections.append(f"Current team:\n{team_summary}")

    # ── 6. 附加指令 ────────────────────────────────────────────────────────
    if extra_instructions:
        sections.append(extra_instructions)

    return "\n\n".join(sections)
