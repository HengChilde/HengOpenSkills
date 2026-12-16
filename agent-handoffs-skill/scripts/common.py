"""多 Agent 派工公共设施：防递归、目录快照、脏目录检查、进程组清理、原子写入与心跳监控。"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, TextIO

# 注入给被派工子进程的防递归标记，避免子 Agent 再次套娃派工
RECURSION_ENV = "AGENT_HANDOFF_ACTIVE"

# 派工前需要从子进程环境中移除的宿主会话标识，防止子工具误判运行上下文
HOST_SESSION_VARS: tuple[str, ...] = (
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_LS_ADDRESS",
    "ANTIGRAVITY_CSRF_TOKEN",
    "ANTIGRAVITY_PROJECT_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "CODEX_SANDBOX",
)

# 非 Git 目录做快照时跳过的常见构建/缓存目录
SNAPSHOT_SKIP_DIRS: frozenset[str] = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache"}
)

# 任意交接任务下的并发运行日志目录（docs/agent-handoffs/<任务ID>/runs/...）
HANDOFF_RUNS_RE = re.compile(r"(?:^|/)docs/agent-handoffs/[^/]+/runs(?:/|$)")


class RecursionBlockedError(RuntimeError):
    """当前进程本身已被派工，禁止再次向下派工。"""


def check_recursion() -> None:
    """检查当前是否处于被派工子进程中；若是则直接阻断。"""
    if os.environ.get(RECURSION_ENV):
        raise RecursionBlockedError(
            "当前处于被派工的子 Agent 环境中，禁止再次向下派工；请直接完成本轮任务并在回复中汇报结果。"
        )


def build_child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """构造干净的子进程环境变量：清理宿主会话标识并设置防递归标记。"""
    env = dict(os.environ)
    for var in HOST_SESSION_VARS:
        env.pop(var, None)
    env[RECURSION_ENV] = "1"
    if extra:
        env.update(extra)
    return env


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """原子写入 JSON 文件，保证读取方不会读到半截内容。"""
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def find_previous_cwd(run_dir: Path, session_id: str, fallback: Path) -> Path:
    """续接时从同任务的历史 run.json 恢复原会话根目录，兼容旧会话。"""
    if not run_dir.parent.is_dir():
        return fallback
    for path in sorted(run_dir.parent.glob("*/run.json"), reverse=True):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(state, dict) and state.get("sessionId") == session_id:
            recorded = state.get("cwd")
            if isinstance(recorded, str) and recorded:
                return Path(recorded).resolve()
    return fallback


def _file_stat(directory: Path, relative_path: str) -> tuple[int, int] | None:
    try:
        info = (directory / relative_path).stat()
        return info.st_size, info.st_mtime_ns
    except OSError:
        return None


def snapshot_directory(directory: Path) -> dict[str, Any]:
    """采集目录快照；Git 仓库使用 status+HEAD，非 Git 目录遍历文件元数据。"""
    git_cmd = [
        "git",
        "--no-optional-locks",
        "-C",
        str(directory),
        "-c",
        "core.quotePath=false",
    ]
    try:
        listed = subprocess.run(
            git_cmd + ["status", "--porcelain", "-uall", "-z"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        listed = None

    if listed is not None and listed.returncode == 0:
        try:
            head_proc = subprocess.run(
                git_cmd + ["rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            head = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            head = ""

        entries: dict[str, tuple[str, tuple[int, int] | None]] = {}
        tokens = listed.stdout.split("\0")
        idx = 0
        while idx < len(tokens):
            entry = tokens[idx]
            idx += 1
            if len(entry) <= 3:
                continue
            status, rel = entry[:2], entry[3:]
            entries[rel] = (status, _file_stat(directory, rel))
            if ("R" in status or "C" in status) and idx < len(tokens):
                old_rel = tokens[idx]
                idx += 1
                if old_rel:
                    entries[old_rel] = (status + "<-", _file_stat(directory, old_rel))
        return {"isGit": True, "head": head, "entries": entries}

    # 非 Git 目录回退到文件列表元数据快照
    files: dict[str, tuple[str, tuple[int, int] | None]] = {}
    for root, dirs, names in os.walk(directory):
        dirs[:] = [d for d in dirs if d not in SNAPSHOT_SKIP_DIRS]
        for name in names:
            if name == ".DS_Store":
                continue
            rel = os.path.relpath(os.path.join(root, name), directory)
            files[rel] = ("", _file_stat(directory, rel))
    return {"isGit": False, "head": "", "entries": files}


def dirty_file_count(snapshot: dict[str, Any]) -> int:
    """在 Git 仓库中返回未提交改动文件数量；非 Git 目录返回 0。"""
    if not snapshot.get("isGit"):
        return 0
    return len(snapshot.get("entries") or {})


def diff_snapshots(
    before: dict[str, Any],
    after: dict[str, Any],
    ignore_prefixes: tuple[str, ...] = (),
    ignore_patterns: tuple[re.Pattern[str], ...] = (),
) -> dict[str, Any]:
    """比对运行前后的目录快照，返回 HEAD 变更与变动文件清单。"""
    before_entries = before.get("entries") or {}
    after_entries = after.get("entries") or {}
    changed: list[str] = []
    for rel in sorted(set(before_entries) | set(after_entries)):
        if before_entries.get(rel) == after_entries.get(rel):
            continue
        # 跳过本次运行及同任务/交接目录并发 runs/ 产生的运行日志，仍保留业务文件与 HANDOFF.md 审计
        norm = rel.replace("\\", "/")
        if any(norm == p or norm.startswith(p + "/") for p in ignore_prefixes):
            continue
        if any(pattern.search(norm) for pattern in ignore_patterns):
            continue
        changed.append(rel)

    head_before = before.get("head") or ""
    head_after = after.get("head") or ""
    head_changed = bool(before.get("isGit") and head_before != head_after)
    return {
        "headChanged": head_changed,
        "headBefore": head_before,
        "headAfter": head_after,
        "changedFiles": changed,
    }


def terminate_process_group(proc: subprocess.Popen[Any]) -> None:
    """终止子进程及其派生进程组，防止超时或中断后残留孤儿进程。"""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        return

    # POSIX 下配合 start_new_session=True 整组发送 SIGTERM，超时再强杀
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


class HeartbeatMonitor:
    """带三层兜底的心跳提示线程：
    1. Event + try/finally 保证主流程结束或异常时立即退出；
    2. 绑定总超时上限，提示已耗时/上限，不无限空转；
    3. 支持传入 activity_fn 汇报最近一次收到事件/日志输出的间隔，便于识别真卡死。
    """

    def __init__(
        self,
        agent_name: str,
        timeout_seconds: float,
        *,
        interval_seconds: float = 60.0,
        activity_fn: Callable[[], float | None] | None = None,
        extra_hint: str = "",
        stream: TextIO | None = None,
    ) -> None:
        self.agent_name = agent_name
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.interval_seconds = float(interval_seconds)
        self.activity_fn = activity_fn
        self.extra_hint = extra_hint
        self.stream = stream if stream is not None else sys.stderr
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = 0.0

    def __enter__(self) -> HeartbeatMonitor:
        self._started = time.monotonic()
        if self.interval_seconds > 0:
            self._thread = threading.Thread(
                target=self._run, name=f"heartbeat-{self.agent_name}", daemon=True
            )
            self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        # 兜底上限：就算外部未调用 stop，超过总超时 + 5 秒后线程也自行退出
        hard_deadline = self._started + self.timeout_seconds + 5.0
        while not self._stop.wait(self.interval_seconds):
            now = time.monotonic()
            if now >= hard_deadline:
                return
            elapsed_sec = int(now - self._started)
            limit_min = self.timeout_seconds / 60.0
            elapsed_desc = (
                f"{elapsed_sec // 60} 分 {elapsed_sec % 60} 秒"
                if elapsed_sec >= 60
                else f"{elapsed_sec} 秒"
            )
            activity_note = ""
            if self.activity_fn is not None:
                try:
                    last_ts = self.activity_fn()
                except Exception:
                    last_ts = None
                if last_ts is not None:
                    idle_sec = max(0, int(time.time() - last_ts))
                    if idle_sec >= int(self.interval_seconds * 2):
                        activity_note = f"，距上次收到事件已 {idle_sec} 秒（暂无新输出）"
                    else:
                        activity_note = f"，距上次收到事件 {idle_sec} 秒"
            hint_suffix = f"；{self.extra_hint}" if self.extra_hint else ""
            try:
                self.stream.write(
                    f"[dispatch] 仍在等待 {self.agent_name} 执行"
                    f"（已运行 {elapsed_desc} / 上限 {limit_min:g} 分钟{activity_note}），"
                    f"请勿中断或重复派工{hint_suffix}\n"
                )
                self.stream.flush()
            except OSError:
                return
