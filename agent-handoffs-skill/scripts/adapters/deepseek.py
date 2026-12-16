"""DeepSeek Harness 原子驱动：工作区匹配、账号复用、项目归属登记与进程管理。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from common import build_child_env, find_previous_cwd, terminate_process_group

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
DESKTOP_DSH = (
    "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
)
ACCOUNT_PATCH = SCRIPTS_DIR / "account-route.patch.yml"
WORKSPACE_PLUGIN = SCRIPTS_DIR / "workspace_session.mjs"

AUTH_ERROR_RE = re.compile(
    r"MISSING_CREDENTIAL|ACCOUNT_SIGN_IN_REQUIRED|not logged in|sign.?in|unauthori[sz]ed",
    re.I,
)


def harness_home() -> Path:
    """解析 DeepSeek Harness 数据目录。"""
    return (
        Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh").expanduser().resolve()
    )


def find_workspace(directory: Path, *, exact: bool = False) -> dict[str, str] | None:
    """优先选择已注册的当前目录，其次选择最近的上级工作区。"""
    registry = harness_home() / "storages/workspace.json"
    if not registry.exists():
        return None
    data = json.loads(registry.read_text(encoding="utf-8"))
    if data.get("unit") != {"name": "workspace", "version": 2}:
        raise ValueError(f"无法识别 DeepSeek 工作区格式：{registry}")
    records = data["tables"]["workspaces"]
    matches = []
    for workspace_id in data["global"]["workspaceIds"]:
        row = records[workspace_id]
        path = Path(row["path"]).resolve()
        if path.is_dir() and (
            path == directory or (not exact and path in directory.parents)
        ):
            matches.append(
                {"id": workspace_id, "path": str(path), "title": row["title"]}
            )
    return max(matches, key=lambda row: len(Path(row["path"]).parts), default=None)


def workspace_patch(workspace: dict[str, str], task_directory: Path) -> str:
    """构造调用级插件 patch：用 Harness 工作区服务登记会话，并恢复实际任务目录。"""
    rows = [
        {
            "insert": [
                {"id": "workspace", "name": "@deepseek-ai/dsh-workspace"},
                {
                    "id": "delegate-workspace-session",
                    "name": WORKSPACE_PLUGIN.as_uri(),
                    "config": {
                        "workspaceId": workspace["id"],
                        "taskDirectory": str(task_directory),
                    },
                },
            ]
        },
    ]
    return json.dumps(rows, ensure_ascii=False, indent=2) + "\n"


def read_events(path: Path, state: dict[str, Any]) -> str | None:
    """解析 DeepSeek headless 输出的 JSONL 事件流，容忍异常退出产生的半行。"""
    final_text: str | None = None
    with path.open(encoding="utf-8", errors="replace") as events:
        for line in events:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "session":
                state["sessionId"] = event.get("sessionId")
            elif event.get("type") == "workspace" and event.get("status") == "attached":
                state["workspaceAssignment"] = "attached"
            elif event.get("type") == "status" and event.get("phase") == "turn_end":
                reason = event.get("reason")
                state["turnEndReason"] = (
                    reason.get("kind") if isinstance(reason, dict) else None
                )
            elif event.get("type") == "final" and isinstance(event.get("text"), str):
                final_text = event["text"]
            elif event.get("type") == "error":
                msg = str(event.get("message") or event.get("code") or "")
                if msg:
                    state["errorMessage"] = msg[:500]
                    if AUTH_ERROR_RE.search(msg):
                        state["errorKind"] = "auth_required"
    return final_text


def prepare(
    *,
    task_directory: Path,
    run_dir: Path,
    session_id: str | None,
    mode: str,
) -> dict[str, Any]:
    """确定 DeepSeek 会话根目录与匹配到的工作区。"""
    del mode  # DeepSeek 沿用工作区默认执行权限，由上层做只读快照审计
    cwd = (
        find_previous_cwd(run_dir, session_id, task_directory)
        if session_id
        else task_directory
    )
    workspace = find_workspace(cwd, exact=bool(session_id))
    if workspace:
        cwd = Path(workspace["path"])
    return {
        "cwd": cwd,
        "taskDirectory": task_directory,
        "workspace": workspace,
        "workspaceAssignment": "pending" if workspace else "unmatched",
    }


def execute(
    *,
    prepared: dict[str, Any],
    run_dir: Path,
    prompt: str,
    mode: str,
    session_id: str | None,
    model: str | None,
    effort: str | None,
    timeout_seconds: float,
    on_activity: Callable[[], None],
    state: dict[str, Any],
) -> dict[str, Any]:
    """以 headless 模式启动 DeepSeek Harness，保留事件与诊断日志并支持超时整组清理。"""
    del mode, model, effort  # DeepSeek 默认路由走 account-route.patch.yml
    cwd: Path = prepared["cwd"]
    task_directory: Path = prepared["taskDirectory"]
    workspace: dict[str, str] | None = prepared["workspace"]

    events_path = run_dir / "events.jsonl"
    stderr_path = run_dir / "stderr.log"

    command = [
        shutil.which("dsh") or DESKTOP_DSH,
        "--profile",
        "headless",
        "--patch",
        str(ACCOUNT_PATCH),
    ]
    if workspace:
        patch_path = run_dir / "workspace.patch.yml"
        patch_path.write_text(
            workspace_patch(workspace, task_directory), encoding="utf-8"
        )
        command.extend(["--patch", str(patch_path)])
    if session_id:
        command.extend(["--session-id", session_id])
    command.extend(["--json", "-"])

    env = build_child_env({"DSH_HOME": str(harness_home())})
    proc: subprocess.Popen[str] | None = None

    with (
        events_path.open("w", encoding="utf-8") as events_file,
        stderr_path.open("w", encoding="utf-8") as diag_file,
    ):
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=events_file,
                stderr=diag_file,
                cwd=cwd,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=(os.name == "posix"),
            )
            on_activity()
            proc.communicate(input=prompt, timeout=timeout_seconds)
            state.update(processState="exited", exitCode=proc.returncode)
        except subprocess.TimeoutExpired:
            if proc is not None:
                terminate_process_group(proc)
            state.update(
                processState="timed_out",
                errorKind="timeout",
                errorMessage=f"DeepSeek 执行超过 {timeout_seconds:g} 秒上限，已终止进程组",
            )
            diag_file.write(f"执行超时（>{timeout_seconds:g}s），已终止进程组\n")
        except OSError as error:
            state.update(
                processState="launch_failed",
                errorKind="launch_failed",
                errorMessage=str(error)[:500],
            )
            diag_file.write(f"{error}\n")
        except KeyboardInterrupt:
            if proc is not None:
                terminate_process_group(proc)
            state["processState"] = "interrupted"
            diag_file.write("调用收到键盘中断\n")

    final_text = read_events(events_path, state) if events_path.exists() else None
    if state["workspaceAssignment"] == "pending":
        state["workspaceAssignment"] = "failed"

    # 若事件中未解析到登录错误，再检查 stderr 辅助分类
    if not state.get("errorKind") and stderr_path.exists():
        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
        if stderr_text and AUTH_ERROR_RE.search(stderr_text):
            state["errorKind"] = "auth_required"
            state["errorMessage"] = stderr_text[-400:]

    completed = state.get("exitCode") == 0 and state.get("turnEndReason") == "completed"
    grouped = not workspace or state.get("workspaceAssignment") == "attached"
    return {"finalText": final_text, "succeeded": completed and grouped}
