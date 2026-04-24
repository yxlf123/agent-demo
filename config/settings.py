"""
config/settings.py - 全局配置
所有路径、阈值、常量统一在此管理，避免散落各处。
"""
import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(override=True)

# 如果设置了自定义 BASE_URL，移除可能冲突的 AUTH_TOKEN
if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)

# ── 工作目录 ──────────────────────────────────────────────
WORKDIR = Path.cwd()

# ── 模型配置 ──────────────────────────────────────────────
MODEL = os.environ.get("MODEL_ID", "claude-opus-4-5")
ANTHROPIC_BASE_URL = os.getenv("ANTHROPIC_BASE_URL")

# ── 目录结构 ──────────────────────────────────────────────
TEAM_DIR       = WORKDIR / ".team"
INBOX_DIR      = TEAM_DIR / "inbox"
TASKS_DIR      = WORKDIR / ".tasks"
SKILLS_DIR     = WORKDIR / "skills"
TRANSCRIPT_DIR = WORKDIR / ".transcripts"
MEMORY_DIR     = WORKDIR / ".memory"
SCHEDULE_DIR   = WORKDIR / ".schedules"
PLUGINS_DIR    = WORKDIR / "plugins"

# ── Agent 行为阈值 ────────────────────────────────────────
TOKEN_THRESHOLD = 100_000   # 超过此 token 数触发 auto-compact
POLL_INTERVAL   = 5         # 队友 idle 轮询间隔（秒）
IDLE_TIMEOUT    = 60        # 队友 idle 超时秒数（超时后自动 shutdown）

# ── 消息类型白名单 ────────────────────────────────────────
VALID_MSG_TYPES = {
    "message",
    "broadcast",
    "shutdown_request",
    "shutdown_response",
    "plan_approval_response",
}

# ── 危险命令黑名单（bash 工具使用）────────────────────────
DANGEROUS_PATTERNS = ["rm -rf /", "sudo", "shutdown", "reboot", "> /dev/"]
