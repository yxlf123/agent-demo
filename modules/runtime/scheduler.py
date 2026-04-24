"""
modules/runtime/scheduler.py - 定时调度系统

支持定时触发 agent 任务，调度配置持久化到 .schedules/ 目录。

调度类型：
  interval  - 每隔 N 秒执行一次
  cron      - 类 cron 表达式（分 时 日 月 周，支持 * 通配）
  once      - 指定时间戳只执行一次

用法：
  sched = Scheduler(agent_loop_fn=my_fn, history_provider=lambda: history)
  sched.add("cleanup", "interval", interval=3600, prompt="清理临时文件")
  sched.add("daily_report", "cron", cron="0 9 * * 1-5", prompt="生成日报")
  sched.start()   # 启动后台线程
  sched.stop()
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Callable, Optional

from config.settings import SCHEDULE_DIR


# ── Cron 简易解析器 ─────────────────────────────────────────────────────────
def _cron_matches(expr: str) -> bool:
    """
    检查当前时间是否匹配 cron 表达式（分 时 日 月 周）。
    支持 * 通配和 a-b 范围。
    """
    now    = time.localtime()
    fields = expr.strip().split()
    if len(fields) != 5:
        return False
    checks = [
        (now.tm_min,  fields[0]),
        (now.tm_hour, fields[1]),
        (now.tm_mday, fields[2]),
        (now.tm_mon,  fields[3]),
        (now.tm_wday, fields[4]),  # 0=Monday in Python
    ]
    for value, pattern in checks:
        if not _field_match(value, pattern):
            return False
    return True


def _field_match(value: int, pattern: str) -> bool:
    if pattern == "*":
        return True
    if "-" in pattern:
        lo, hi = pattern.split("-", 1)
        return int(lo) <= value <= int(hi)
    if "," in pattern:
        return value in [int(x) for x in pattern.split(",")]
    return value == int(pattern)


# ── 调度器 ──────────────────────────────────────────────────────────────────
class Scheduler:
    def __init__(
        self,
        agent_loop_fn: Optional[Callable] = None,
        history_provider: Optional[Callable[[], list]] = None,
    ):
        """
        agent_loop_fn:    接受 messages list 并执行一轮 agent 循环的函数
        history_provider: 返回当前 history list 的可调用对象（供注入 prompt 使用）
        """
        SCHEDULE_DIR.mkdir(parents=True, exist_ok=True)
        self._agent_loop   = agent_loop_fn
        self._history_prov = history_provider
        self._jobs: dict[str, dict] = {}
        self._running      = False
        self._thread: Optional[threading.Thread] = None
        self._lock         = threading.Lock()
        self._load_all()

    # ── 持久化 ────────────────────────────────────────────────────────────
    def _load_all(self):
        for path in SCHEDULE_DIR.glob("*.json"):
            try:
                job = json.loads(path.read_text())
                self._jobs[job["id"]] = job
            except Exception:
                pass

    def _save_job(self, job: dict):
        (SCHEDULE_DIR / f"{job['id']}.json").write_text(
            json.dumps(job, ensure_ascii=False, indent=2)
        )

    def _delete_job_file(self, job_id: str):
        (SCHEDULE_DIR / f"{job_id}.json").unlink(missing_ok=True)

    # ── 公开 API ──────────────────────────────────────────────────────────
    def add(
        self,
        name: str,
        schedule_type: str,
        prompt: str,
        interval: int = 3600,
        cron: str = "0 * * * *",
        run_at: Optional[float] = None,
        enabled: bool = True,
    ) -> str:
        """
        添加一个调度任务。
          name          - 任务名称（唯一标识）
          schedule_type - "interval" | "cron" | "once"
          prompt        - 触发时注入 agent 的提示词
          interval      - interval 模式下的间隔秒数
          cron          - cron 模式下的表达式（"分 时 日 月 周"）
          run_at        - once 模式下的 Unix 时间戳
        """
        if schedule_type not in ("interval", "cron", "once"):
            return f"Error: Unknown schedule_type '{schedule_type}'"
        existing = next((j for j in self._jobs.values() if j["name"] == name), None)
        job_id   = existing["id"] if existing else str(uuid.uuid4())[:8]
        job = {
            "id":            job_id,
            "name":          name,
            "schedule_type": schedule_type,
            "prompt":        prompt,
            "interval":      interval,
            "cron":          cron,
            "run_at":        run_at or (time.time() + interval),
            "last_run":      None,
            "next_run":      self._calc_next(schedule_type, interval, cron, run_at),
            "enabled":       enabled,
            "run_count":     0,
        }
        with self._lock:
            self._jobs[job_id] = job
        self._save_job(job)
        return f"Scheduled '{name}' ({schedule_type})"

    def remove(self, name: str) -> str:
        with self._lock:
            job = next((j for j in self._jobs.values() if j["name"] == name), None)
            if not job:
                return f"Error: Job '{name}' not found"
            del self._jobs[job["id"]]
        self._delete_job_file(job["id"])
        return f"Removed job '{name}'"

    def enable(self, name: str, enabled: bool = True) -> str:
        job = next((j for j in self._jobs.values() if j["name"] == name), None)
        if not job:
            return f"Error: Job '{name}' not found"
        job["enabled"] = enabled
        self._save_job(job)
        return f"Job '{name}' {'enabled' if enabled else 'disabled'}"

    def list_jobs(self) -> str:
        if not self._jobs:
            return "No scheduled jobs."
        lines = []
        for j in sorted(self._jobs.values(), key=lambda x: x["name"]):
            status   = "ON" if j["enabled"] else "OFF"
            next_run = (
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(j["next_run"]))
                if j.get("next_run") else "N/A"
            )
            lines.append(
                f"[{status}] {j['name']} ({j['schedule_type']}) "
                f"next={next_run} runs={j['run_count']}"
            )
        return "\n".join(lines)

    # ── 调度线程 ──────────────────────────────────────────────────────────
    def start(self):
        if self._running:
            return
        self._running = True
        self._thread  = threading.Thread(target=self._tick, daemon=True)
        self._thread.start()
        print("[scheduler] started")

    def stop(self):
        self._running = False
        print("[scheduler] stopped")

    def _tick(self):
        while self._running:
            now = time.time()
            with self._lock:
                jobs_snapshot = list(self._jobs.values())
            for job in jobs_snapshot:
                if not job["enabled"]:
                    continue
                if self._should_run(job, now):
                    threading.Thread(
                        target=self._run_job, args=(job,), daemon=True
                    ).start()
            time.sleep(30)  # 每 30 秒检查一次

    def _should_run(self, job: dict, now: float) -> bool:
        stype = job["schedule_type"]
        if stype == "interval":
            return now >= job["next_run"]
        if stype == "cron":
            return _cron_matches(job["cron"])
        if stype == "once":
            return now >= job["run_at"] and job["run_count"] == 0
        return False

    def _run_job(self, job: dict):
        print(f"[scheduler] running job '{job['name']}'")
        job["last_run"]   = time.time()
        job["run_count"] += 1
        job["next_run"]   = self._calc_next(
            job["schedule_type"], job["interval"], job["cron"], job["run_at"]
        )
        self._save_job(job)
        if self._agent_loop and self._history_prov is not None:
            history = self._history_prov()
            history.append({"role": "user", "content": f"<scheduled-task>{job['prompt']}</scheduled-task>"})
            try:
                self._agent_loop(history)
            except Exception as e:
                print(f"[scheduler] job '{job['name']}' error: {e}")

    @staticmethod
    def _calc_next(stype: str, interval: int, cron: str, run_at: Optional[float]) -> float:
        if stype == "interval":
            return time.time() + interval
        if stype == "cron":
            return time.time() + 60  # 下一整分钟（简化）
        if stype == "once":
            return run_at or (time.time() + interval)
        return time.time() + 3600
