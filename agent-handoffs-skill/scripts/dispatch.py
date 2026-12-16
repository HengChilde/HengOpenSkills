#!/usr/bin/env python3
"""多 Agent 统一派工入口：收敛公共护栏与运行记录，按驱动分派给各 Agent。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

# 确保无论从哪个工作目录执行脚本，都能稳定导入同目录模块
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import adapters  # noqa: E402
from common import (  # noqa: E402
    HANDOFF_RUNS_RE,
    HeartbeatMonitor,
    RecursionBlockedError,
    check_recursion,
    diff_snapshots,
    dirty_file_count,
    snapshot_directory,
    write_json_atomic,
)


def _relative_prefix(base: Path, target: Path) -> tuple[str, ...]:
    """若 target 位于 base 目录内，返回其相对路径前缀供快照比对排除。"""
    try:
        rel = target.resolve().relative_to(base.resolve()).as_posix()
        return (rel,) if rel and rel != "." else ()
    except ValueError:
        return ()


def _build_read_ignore_prefixes(session_cwd: Path, run_dir: Path) -> tuple[str, ...]:
    """计算只读审计需排除的运行日志目录前缀，避免同任务并发轮次互相误报。"""
    resolved_cwd = session_cwd.resolve()
    resolved_run = run_dir.resolve()
    # 标准轮次置于 runs/NNN/ 下时，排除同任务的整个 runs/ 目录以兼容并发派工
    if resolved_run.parent.name == "runs" and resolved_run.parent != resolved_cwd:
        parent_prefix = _relative_prefix(resolved_cwd, resolved_run.parent)
        if parent_prefix:
            return parent_prefix
    return _relative_prefix(resolved_cwd, resolved_run)


def _build_next_hint(state: dict[str, Any]) -> str:
    """根据本轮执行结果，生成面向发起 Agent 的简短后续指引。"""
    agent = state.get("agent")
    channel = state.get("channel")
    if state.get("processState") == "pending_send":
        return (
            "已在桌面端预填任务，请在 HANDOFF.md 记为待发送；"
            "待用户确认发送并返回结果后，核对实际产物并记录验收。"
        )
    error_kind = state.get("errorKind")
    violation = state.get("readOnlyViolation")
    violation_note = (
        " 注意：本轮为只读模式，但检测到目录发生变动，请先检查 readOnlyViolation 清单。"
        if violation
        else ""
    )
    if error_kind == "usage_limit":
        return (
            "目标账号已达用量上限，请勿自动重试，直接告知用户并更新 HANDOFF.md。"
            + violation_note
        )
    if error_kind == "auth_required":
        return (
            "目标工具尚未登录或登录已失效，请勿自动重试，请用户登录后再派工。"
            + violation_note
        )
    if error_kind == "model_unsupported":
        return (
            "当前默认配置或指定的模型不被目标账号支持，请勿原样自动重试或续接失败空会话；"
            "请显式传入 --model <可用模型> 发起新轮次，或核对默认模型配置（如 ~/.codex/config.toml）与当前账号可用模型。"
            + violation_note
        )
    hints = [
        "对方答复视为线索与交付说明：请核对实际文件/测试证据后再在 HANDOFF.md 记录验收结果。"
    ]
    if violation:
        hints.append(
            "注意：本轮为只读模式，但检测到目录发生变动，请先检查 readOnlyViolation 清单。"
        )
    session_id = state.get("sessionId")
    if session_id and channel != "deeplink":
        hints.append(f"如需同会话续接，加 --agent {agent} --session-id {session_id}。")
    return " ".join(hints)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--agent",
        required=True,
        choices=adapters.list_agents(),
        help="目标执行 Agent",
    )
    parser.add_argument(
        "--cwd",
        required=True,
        type=Path,
        help="实际任务目录（自动匹配已注册项目工作区）",
    )
    parser.add_argument(
        "--run-dir",
        type=Path,
        help="本轮尚未创建的运行记录目录（自动通道必填；深链通道可选）",
    )
    parser.add_argument(
        "--mode",
        choices=("read", "write"),
        default="read",
        help="权限与审计模式：read 启用只读边界与事后变动告警，write 允许修改工作区（默认 read）",
    )
    parser.add_argument(
        "--channel",
        choices=("auto", "deeplink"),
        default="auto",
        help="派工通道：auto 为默认自动执行，deeplink 仅用于支持桌面深链的 Agent（如 codex）",
    )
    parser.add_argument("--session-id", help="续接已有会话 ID")
    parser.add_argument("--model", help="可选：显式指定模型（不传则使用目标工具默认配置）")
    parser.add_argument("--effort", help="可选：显式指定推理深度（支持时生效）")
    parser.add_argument(
        "--timeout",
        type=float,
        default=1800.0,
        help="单轮最长等待秒数（默认 1800 秒，即 30 分钟）",
    )
    parser.add_argument(
        "--heartbeat",
        type=float,
        default=60.0,
        help="等待期间心跳提示间隔秒数，0 表示关闭（默认 60 秒）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="深链模式不调用 open，仅输出生成的深链 URL（便于调试与测试）",
    )
    args = parser.parse_args(argv)

    # 护栏 1：防递归拦截
    try:
        check_recursion()
    except RecursionBlockedError as error:
        print(f"[dispatch] {error}", file=sys.stderr)
        return 5

    if args.timeout <= 0:
        parser.error("--timeout 必须为正数")

    task_directory = args.cwd.resolve()
    if not task_directory.is_dir():
        parser.error(f"工作目录不存在：{task_directory}")

    prompt = sys.stdin.read()
    if not prompt.strip():
        parser.error("请从 stdin 提供任务提示词")

    adapter = adapters.get_adapter(args.agent)

    # 深链通道：不启动 CLI、不建重型事件流，可选记录轻量 run.json
    if args.channel == "deeplink":
        if not hasattr(adapter, "open_deeplink"):
            parser.error(f"{args.agent} 不支持 --channel deeplink")
        try:
            result = adapter.open_deeplink(
                task_directory=task_directory,
                prompt=prompt,
                dry_run=args.dry_run,
            )
        except Exception as error:
            print(f"[dispatch] 生成或打开桌面深链失败：{error}", file=sys.stderr)
            return 1
        state: dict[str, Any] = {
            "agent": args.agent,
            "channel": "deeplink",
            "mode": args.mode,
            "taskDirectory": str(task_directory),
            "startedAt": datetime.now().astimezone().isoformat(),
            "endedAt": datetime.now().astimezone().isoformat(),
            "processState": "pending_send",
            "exitCode": 0,
            **result,
        }
        state["nextHint"] = _build_next_hint(state)
        if args.run_dir is not None:
            run_dir = args.run_dir.resolve()
            try:
                run_dir.mkdir(parents=True, exist_ok=False)
            except OSError as error:
                parser.error(f"无法建立本轮目录：{error}")
            write_json_atomic(run_dir / "run.json", state)
        print(json.dumps(state, ensure_ascii=False))
        return 0

    # 自动执行通道：必须提供尚未创建的 --run-dir
    if args.run_dir is None:
        parser.error("自动执行通道必须指定 --run-dir")
    run_dir = args.run_dir.resolve()

    try:
        resolved = adapter.prepare(
            task_directory=task_directory,
            run_dir=run_dir,
            session_id=args.session_id,
            mode=args.mode,
        )
    except Exception as error:
        parser.error(f"无法准备 {args.agent} 派工上下文：{error}")

    session_cwd = Path(resolved["cwd"]).resolve()
    if not session_cwd.is_dir():
        parser.error(f"会话工作目录不存在：{session_cwd}")

    try:
        run_dir.mkdir(parents=True, exist_ok=False)
    except OSError as error:
        parser.error(f"无法建立本轮目录：{error}")

    # 护栏 2：启动前目录快照与轻量脏目录提醒（仅提示，不硬拦）
    snapshot_before = snapshot_directory(session_cwd)
    dirty_before = dirty_file_count(snapshot_before)
    if dirty_before > 0 and args.mode == "write":
        print(
            f"[dispatch] 提示：工作区 {session_cwd} 当前已有 {dirty_before} 个未提交变动，"
            "写入派工请注意核对改动边界。",
            file=sys.stderr,
        )

    state_path = run_dir / "run.json"
    state = {
        "agent": args.agent,
        "channel": "auto",
        "mode": args.mode,
        "cwd": str(session_cwd),
        "taskDirectory": str(task_directory),
        "workspace": resolved.get("workspace"),
        "workspaceAssignment": resolved.get("workspaceAssignment", "unmatched"),
        "dirtyBeforeCount": dirty_before,
        "startedAt": datetime.now().astimezone().isoformat(),
        "endedAt": None,
        "processState": "running",
        "exitCode": None,
        "sessionId": args.session_id,
        "turnEndReason": None,
        "errorKind": None,
        "errorMessage": None,
        "readOnlyViolation": None,
    }
    if run_dir.parent.name == "runs":
        state.update(taskId=run_dir.parent.parent.name, round=run_dir.name)
    write_json_atomic(state_path, state)

    # 共享活跃时间戳，供心跳线程感知事件流是否在推进
    activity_state = {"last": time.time()}

    def mark_activity() -> None:
        activity_state["last"] = time.time()

    def get_activity() -> float:
        events_file = run_dir / "events.jsonl"
        try:
            mtime = events_file.stat().st_mtime
            if mtime > activity_state["last"]:
                activity_state["last"] = mtime
        except OSError:
            pass
        return activity_state["last"]

    heartbeat_hint = (
        "若 DSH 桌面端此时红字提示“任务已停止”，属跨进程未同步误报，"
        "请以本脚本运行状态为准，待结束后再刷新或重启桌面端查看"
        if args.agent == "deepseek"
        else ""
    )
    final_text: str | None = None
    succeeded = False
    with HeartbeatMonitor(
        args.agent,
        args.timeout,
        interval_seconds=args.heartbeat,
        activity_fn=get_activity,
        extra_hint=heartbeat_hint,
    ):
        outcome = adapter.execute(
            prepared=resolved,
            run_dir=run_dir,
            prompt=prompt,
            mode=args.mode,
            session_id=args.session_id,
            model=args.model,
            effort=args.effort,
            timeout_seconds=args.timeout,
            on_activity=mark_activity,
            state=state,
        )
        final_text = outcome.get("finalText")
        succeeded = bool(outcome.get("succeeded"))

    # 护栏 3：只读模式事后目录快照比对（只告警、不吞结果；排除并发 runs/ 日志目录）
    if args.mode == "read":
        snapshot_after = snapshot_directory(session_cwd)
        ignore = _build_read_ignore_prefixes(session_cwd, run_dir)
        delta = diff_snapshots(
            snapshot_before,
            snapshot_after,
            ignore_prefixes=ignore,
            ignore_patterns=(HANDOFF_RUNS_RE,),
        )
        if delta["headChanged"] or delta["changedFiles"]:
            state["readOnlyViolation"] = {
                "headChanged": delta["headChanged"],
                "changedFiles": delta["changedFiles"][:50],
            }
            print(
                f"[dispatch] 告警：本轮为只读模式，但检测到目录发生变动：{state['readOnlyViolation']}",
                file=sys.stderr,
            )

    state["endedAt"] = datetime.now().astimezone().isoformat()
    state["nextHint"] = _build_next_hint(state)
    write_json_atomic(state_path, state)
    print(json.dumps({**state, "finalText": final_text}, ensure_ascii=False))

    if state.get("processState") == "interrupted":
        return 130
    return 0 if succeeded else 1


if __name__ == "__main__":
    sys.exit(main())
