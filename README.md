# Agent Demo

一个基于 Anthropic Claude API 构建的全功能自主 AI Agent 框架，实现了 AI Agent 工程中的核心机制。

## 项目结构

```
agent-demo/
├── main.py                  # REPL 入口，组装所有模块
├── config/
│   └── settings.py          # 全局配置（路径、模型、阈值）
├── core/
│   ├── agent.py             # AgentLoop 主循环
│   ├── llm.py               # Anthropic 客户端单例
│   ├── system_prompt.py     # 动态系统提示词构建
│   └── tools.py             # 工具调度中心（30+ 工具 schema）
├── memory/
│   └── manager.py           # RAG 记忆系统（短期 + 长期）
├── modules/
│   ├── agent/
│   │   ├── subagent.py      # 子 Agent（Explore / general-purpose）
│   │   └── team.py          # 团队协作（TeammateManager）
│   ├── auth/
│   │   └── manager.py       # RBAC 权限控制
│   ├── hooks/
│   │   └── manager.py       # Hook 系统（before/after/on_error）
│   ├── io/
│   │   ├── background.py    # 后台异步任务
│   │   └── messaging.py     # 消息总线（文件 inbox）
│   ├── mcp/
│   │   ├── client.py        # MCP 协议客户端（JSON-RPC 2.0 stdio）
│   │   └── plugin.py        # 本地插件加载器
│   ├── runtime/
│   │   ├── compression.py   # 上下文压缩（microcompact + auto_compact）
│   │   ├── error_recovery.py# 错误恢复（分类重试 + 指数退避）
│   │   ├── scheduler.py     # 定时调度（interval/cron/once）
│   │   └── skills.py        # 技能加载器（SKILL.md）
│   └── tasks/
│       ├── task_manager.py  # 持久化任务（文件 JSON + 依赖链）
│       └── todo_manager.py  # 内存 Todo 清单
└── skills/                  # 技能文件目录（放置 SKILL.md）
```

## 快速开始

### 1. 环境准备

```bash
# 创建虚拟环境
python -m venv claude-env
source claude-env/bin/activate

# 安装依赖
pip install -r requirements.txt
```

### 2. 配置环境变量

```bash
# .env 文件
MODEL_ID=claude-opus-4-5
ANTHROPIC_API_KEY=sk-ant-...

# 如使用中转 API
ANTHROPIC_BASE_URL=https://your-proxy.com
```

### 3. 启动

```bash
source claude-env/bin/activate
python main.py
```

## 功能模块详解

### RAG 记忆系统

**双层架构**：

| 层次 | 实现 | 特点 |
|---|---|---|
| 短期记忆 | 内存滑动窗口（20 条） | 会话级，自动晋升，低延迟 |
| 长期记忆 | ChromaDB + sentence-transformers | 持久化，语义检索，时间衰减 |

**语义检索原理**：
- Embedding 模型：`all-MiniLM-L6-v2`（384 维，~80MB）
- 相似度计算：余弦距离（ChromaDB HNSW 索引）
- 综合排分：`score = relevance×0.7 + time_decay×0.3`
- 时间衰减：半衰期 7 天，越新的记忆权重越高

```python
# 使用示例
mem.save("用户偏好 pytest", kind="preference", tags=["test"])
results = mem.search("单元测试框架")   # 语义匹配，无需精确关键词
# → [preference] rel=0.73  用户偏好 pytest
```

### RBAC 权限控制

四级角色，工具调用前自动拦截越权：

```
guest  → read_file, bash (只读)
user   → + write_file, edit_file, TodoWrite, task
admin  → + background_run, spawn_teammate, shutdown_request
lead   → 全部工具（默认）
```

### Hook 系统

工具调用的横切关注点，支持短路和结果改写：

```python
@hook.before("bash")
def audit(tool_name, kwargs):
    print(f"[audit] {kwargs['command'][:60]}")
    return None  # 继续执行

@hook.after("write_file")
def remember_write(tool_name, kwargs, result):
    memory.add_session(f"Wrote: {kwargs['path']}")
    return result  # 可改写结果
```

### 错误恢复

按错误类别自动重试，指数退避：

| 类别 | 最多重试 | 初始延迟 |
|---|---|---|
| network | 4 次 | 2s |
| timeout | 2 次 | 5s |
| permission | 1 次 | 0s |
| syntax | 1 次 | 0s |

### 定时调度

```python
# interval: 每小时执行
scheduler.add("hourly_clean", "interval", interval=3600, prompt="清理临时文件")

# cron: 工作日 9:00 执行
scheduler.add("daily_report", "cron", cron="0 9 * * 1-5", prompt="生成日报")

# once: 一次性任务
scheduler.add("deploy", "once", run_at=timestamp, prompt="部署新版本")
```

### MCP 与插件

**MCP Server** 配置 (`config/mcp_servers.json`)：

```json
[
  {"name": "filesystem", "command": ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."]},
  {"name": "git",        "command": ["uvx", "mcp-server-git"]}
]
```

**本地插件** (`plugins/my_plugin/`):

```
plugin.json  → {"name": "my_plugin", "tools": ["do_thing"], "schemas": {...}}
plugin.py    → def do_thing(**kwargs): ...
```

### 团队协作

```
Lead Agent (main.py)
├── spawn_teammate "alice" → 独立线程，自动认领任务
├── spawn_teammate "bob"   → 独立线程，idle 轮询
└── broadcast "message"   → 发送给所有队友
```

### 上下文压缩

- **microcompact**：清除历史 `tool_result` 内容（保留最近 3 条），快速释放 token
- **auto_compact**：token 超过阈值（100K）时，调用 LLM 生成摘要替换对话历史

## REPL 命令

```
agent >> /memory pytest     语义搜索记忆
agent >> /memory            显示全部记忆
agent >> /short             查看短期记忆缓冲
agent >> /tasks             列出持久化任务
agent >> /team              查看队友状态
agent >> /inbox             查看消息 inbox
agent >> /skills            列出可用技能
agent >> /role user         切换权限角色
agent >> /hooks             查看注册的 Hook
agent >> /schedule          查看调度任务
agent >> /mcp               查看 MCP server
agent >> /plugins           查看已加载插件
agent >> /compact           手动压缩上下文
agent >> /help              显示帮助
```

## 技术亮点

1. **RAG 记忆**：sentence-transformers + ChromaDB，语义检索准确，完全本地运行
2. **双层记忆**：短期（内存滑动窗口）→ 自动晋升 → 长期（向量数据库），无需手动管理
3. **模块化架构**：每个功能独立包，`__init__.py` 只做 re-export，依赖注入避免全局状态
4. **Hook 系统**：before/after/on_error 三层拦截，日志、审计、内存自动写入解耦
5. **MCP 标准协议**：JSON-RPC 2.0 + stdio，兼容任意 MCP Server
6. **错误自愈**：分类重试 + 指数退避 + 错误写入记忆（下次避免同样错误）
