#!/usr/bin/env python3
"""
main.py - Agent 主入口

启动流程：
  1. 加载所有模块实例（记忆、权限、Hook、调度、MCP、插件）
  2. 注册 Hook（日志、审计）
  3. 启动 MCP Server、加载插件
  4. 进入 REPL 主循环

REPL 命令：
  /compact          手动压缩对话上下文
  /tasks            列出所有持久化任务
  /team             列出所有队友状态
  /inbox            查看 lead inbox
  /memory [query]   查看记忆库，可选语义搜索
  /short            查看短期记忆缓冲
  /skills           列出可用技能
  /role <role>      切换权限角色 (guest/user/admin/lead)
  /hooks            查看注册的 hook
  /schedule         查看调度任务列表
  /mcp              查看 MCP server 状态
  /plugins          查看已加载插件
  /help             显示所有命令
  q / exit          退出
"""

import json
import sys
from pathlib import Path

# ── 配置加载（最先执行，设置环境变量）─────────────────────────────────────────
from config.settings import (
    WORKDIR, SKILLS_DIR,
    POLL_INTERVAL, IDLE_TIMEOUT,
)

# ── 核心模块 ──────────────────────────────────────────────────────────────────
from core.llm           import get_client          # noqa: F401  确保 Anthropic 客户端初始化
from core               import tools as tool_registry
from core.agent         import AgentLoop

# ── 功能模块 ──────────────────────────────────────────────────────────────────
from memory             import MemoryManager
from modules.auth       import PermissionManager
from modules.hooks      import HookManager
from modules.io         import BackgroundManager, MessageBus
from modules.agent      import TeammateManager
from modules.tasks      import TaskManager, TodoManager
from modules.runtime    import SkillLoader, ErrorRecovery, Scheduler, auto_compact
from modules.mcp        import MCPManager, PluginManager


# ═══════════════════════════════════════════════════════════════════════════════
# 初始化所有模块实例
# ═══════════════════════════════════════════════════════════════════════════════

def _build_instances():
    """构建并返回所有依赖实例。"""

    print("[init] Loading memory system (embedding model)...")
    memory   = MemoryManager()

    print("[init] Initializing modules...")
    perm     = PermissionManager(role="lead")
    hook     = HookManager()
    bg       = BackgroundManager()
    bus      = MessageBus()
    task_mgr = TaskManager()
    todo     = TodoManager()
    skills   = SkillLoader(SKILLS_DIR)
    er       = ErrorRecovery(memory_manager=memory)
    team     = TeammateManager(bus, task_mgr)

    return memory, perm, hook, bg, bus, task_mgr, todo, skills, er, team


def _register_hooks(hook: HookManager, memory: MemoryManager) -> None:
    """注册内置 Hook：日志 + 写操作审计。"""

    # 所有工具调用打印日志
    logger = HookManager.make_logger(prefix="[tool]")
    for tool_name in ("bash", "write_file", "edit_file", "background_run",
                      "spawn_teammate", "task_create"):
        hook.register_before(tool_name, logger)

    # write_file / edit_file 的 after hook：自动将写操作摘要存入短期记忆
    @hook.after("write_file")
    def _remember_write(tool_name: str, kwargs: dict, result: str):
        path = kwargs.get("path", "?")
        memory.add_session(f"Wrote file: {path}", tags=["file", "write"])
        return result

    @hook.after("bash")
    def _remember_bash(tool_name: str, kwargs: dict, result: str):
        cmd = kwargs.get("command", "")[:80]
        # 仅记录非平凡命令
        if len(cmd) > 10:
            memory.add_session(f"Ran: {cmd}", tags=["bash"])
        return result


def _setup_mcp_and_plugins() -> tuple[MCPManager, PluginManager]:
    """启动 MCP Server 并加载插件。"""
    print("[init] Starting MCP servers...")
    mcp = MCPManager()
    msg = mcp.load_and_start()
    print(f"  {msg}")

    print("[init] Loading plugins...")
    plugins = PluginManager()
    pmsg    = plugins.list_plugins()
    if pmsg != "No plugins loaded.":
        print(f"  {pmsg}")

    return mcp, plugins


def _register_dynamic_tools(mcp: MCPManager, plugins: PluginManager) -> None:
    """将 MCP / Plugin 工具注入 tool_registry。"""
    handlers = {}
    schemas  = []

    handlers.update(mcp.get_tool_handlers())
    schemas.extend(mcp.get_tool_schemas())

    handlers.update(plugins.get_tool_handlers())
    schemas.extend(plugins.get_tool_schemas())

    if handlers:
        tool_registry.register_extra_tools(handlers, schemas)
        print(f"[init] Registered {len(handlers)} dynamic tools "
              f"(MCP + plugins).")

    # 更新 mcp_list / plugin_list handler
    tool_registry._extra_handlers["mcp_list"]    = lambda **kw: mcp.list_servers()
    tool_registry._extra_handlers["plugin_list"] = lambda **kw: plugins.list_plugins()


# ═══════════════════════════════════════════════════════════════════════════════
# REPL 命令处理
# ═══════════════════════════════════════════════════════════════════════════════

HELP_TEXT = """
Available REPL commands:
  /compact          Compress conversation context (save tokens)
  /tasks            List all persistent tasks
  /team             List all teammates and status
  /inbox            Show lead's message inbox
  /memory [query]   Show memory. Optionally search by query
  /short            Show short-term memory buffer
  /skills           List available skills
  /role <role>      Switch role: guest | user | admin | lead
  /hooks            Show registered hooks
  /schedule         List scheduled jobs
  /mcp              List MCP servers and tools
  /plugins          List loaded plugins
  /help             Show this help
  q / exit          Quit
"""


def _handle_repl_command(
    cmd:     str,
    history: list,
    *,
    memory:   MemoryManager,
    task_mgr: TaskManager,
    team:     TeammateManager,
    bus:      MessageBus,
    skills:   SkillLoader,
    perm:     PermissionManager,
    hook:     HookManager,
    scheduler: "Scheduler | None",
    mcp:      MCPManager,
    plugins:  PluginManager,
) -> bool:
    """
    处理 / 命令。返回 True 表示已处理（跳过 agent_loop）。
    """
    parts = cmd.strip().split(maxsplit=1)
    verb  = parts[0].lower()
    arg   = parts[1] if len(parts) > 1 else ""

    if verb == "/compact":
        if history:
            print("[manual compact]")
            history[:] = auto_compact(history)
        return True

    if verb == "/tasks":
        print(task_mgr.list_all())
        return True

    if verb == "/team":
        print(team.list_all())
        return True

    if verb == "/inbox":
        msgs = bus.read_inbox("lead")
        print(json.dumps(msgs, indent=2, ensure_ascii=False))
        return True

    if verb == "/memory":
        if arg:
            results = memory.search(arg, limit=10)
            if results:
                print(f"Search results for '{arg}':")
                for r in results:
                    tag_str = f" [{', '.join(r['tags'])}]" if r.get("tags") else ""
                    print(f"  [{r['id']}] ({r['kind']}{tag_str}) "
                          f"rel={r['relevance']:.2f}  {r['content'][:100]}")
            else:
                print(f"No memories found for '{arg}'.")
        else:
            print(memory.render())
        return True

    if verb == "/short":
        print(memory.short.render())
        return True

    if verb == "/skills":
        print(f"Skills:\n{skills.descriptions()}")
        return True

    if verb == "/role":
        if not arg:
            print(perm.describe())
        else:
            print(perm.set_role(arg.strip()))
        return True

    if verb == "/hooks":
        print(hook.describe())
        return True

    if verb == "/schedule":
        if scheduler:
            print(scheduler.list_jobs())
        else:
            print("Scheduler not enabled.")
        return True

    if verb == "/mcp":
        print(mcp.list_servers())
        return True

    if verb == "/plugins":
        print(plugins.list_plugins())
        return True

    if verb == "/help":
        print(HELP_TEXT)
        return True

    return False


# ═══════════════════════════════════════════════════════════════════════════════
# 主函数
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    print("=" * 60)
    print("  Agent Demo  —  Anthropic Claude Agent")
    print(f"  Workspace: {WORKDIR}")
    print("=" * 60)

    # 1. 初始化所有模块
    memory, perm, hook, bg, bus, task_mgr, todo, skills, er, team = _build_instances()

    # 2. 注入 core/tools.py 所需的所有单例
    tool_registry.init_tools(
        todo=todo, skills=skills, bg=bg, bus=bus,
        task=task_mgr, team=team, perm=perm, hook=hook,
    )

    # 3. 注册 Hook
    _register_hooks(hook, memory)

    # 4. MCP + 插件
    mcp, plugins = _setup_mcp_and_plugins()
    _register_dynamic_tools(mcp, plugins)

    # 5. 定时调度（可选）
    history   = []    # 全局对话历史（调度器注入任务时共享）
    scheduler = Scheduler(
        agent_loop_fn    = None,   # 稍后绑定（避免循环引用）
        history_provider = lambda: history,
    )

    # 6. 构建 AgentLoop（注入所有依赖）
    agent = AgentLoop(
        todo=todo, skills=skills, bg=bg, bus=bus,
        perm=perm, team=team, error_recovery=er,
        memory=memory, scheduler=scheduler,
    )

    # 绑定调度器的 agent_loop_fn
    scheduler._agent_loop = agent.run

    # 启动调度器后台线程
    scheduler.start()

    print(f"\n[ready] Type your message, or /help for commands.")
    print(f"[ready] Skills: {skills.descriptions()}")
    print(f"[ready] Long-term memories: {memory.long.count()}")
    print()

    # 7. REPL 主循环
    try:
        while True:
            try:
                query = input("\033[36magent >> \033[0m").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n[exit] Shutting down...")
                break

            if not query:
                continue

            if query.lower() in ("q", "exit", "quit"):
                print("[exit] Shutting down...")
                break

            # 处理 / 命令
            if query.startswith("/"):
                handled = _handle_repl_command(
                    query, history,
                    memory=memory, task_mgr=task_mgr, team=team,
                    bus=bus, skills=skills, perm=perm, hook=hook,
                    scheduler=scheduler, mcp=mcp, plugins=plugins,
                )
                if handled:
                    continue

            # Agent 对话
            history.append({"role": "user", "content": query})

            # 对话内容也写入短期记忆
            memory.add_session(f"User: {query[:120]}", tags=["conversation"])

            try:
                agent.run(history)
            except KeyboardInterrupt:
                print("\n[interrupted]")
                continue
            except Exception as e:
                print(f"[error] Agent loop error: {e}")
                continue

            # 打印 assistant 最后回复
            last = history[-1]["content"] if history else None
            if isinstance(last, list):
                for block in last:
                    if hasattr(block, "text"):
                        print(block.text)
                    elif isinstance(block, dict) and block.get("type") == "text":
                        print(block["text"])
            elif isinstance(last, str):
                print(last)
            print()

    finally:
        # 会话结束：晋升短期记忆到长期记忆
        promoted = memory.promote_session()
        if promoted:
            print(f"[memory] Promoted {promoted} short-term memories to long-term.")

        # 停止调度器
        scheduler.stop()

        # 停止 MCP server
        mcp.stop_all()

        print("[exit] Bye.")


if __name__ == "__main__":
    main()
