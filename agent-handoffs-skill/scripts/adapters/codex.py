"""Codex 原子驱动：官方 app-server --stdio（桌面端直接可见）+ 可选官方桌面深链。"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlencode

from common import build_child_env, find_previous_cwd, terminate_process_group

DESKTOP_CODEX = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
    "CodexCLI.app/Contents/MacOS/codex"
)
CLIENT_INFO = {"name": "agent-handoffs", "version": "0.2.0"}

AUTH_ERROR_RE = re.compile(
    r"not logged in|sign.?in|unauthori[sz]ed|login|api.?key|authentication",
    re.I,
)
USAGE_LIMIT_RE = re.compile(r"usage\s*limit|usageLimitExceeded|rate.?limit", re.I)
MODEL_UNSUPPORTED_RE = re.compile(
    r"modelNotFound|model_not_found"
    r"|the\s+['\"`]?[a-z0-9._:/-]+['\"`]?\s+model\s+is\s+not\s+supported"
    r"|model\s+['\"`]?[a-z0-9._:/-]*['\"`]?\s*(?:is\s+not\s+supported|not\s+supported|unsupported|not\s+found|does\s+not\s+exist|unavailable)"
    r"|(?:unsupported|invalid|unknown)\s+model",
    re.I,
)


def codex_home() -> Path:
    """解析 Codex 数据目录。"""
    return (
        Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        .expanduser()
        .resolve()
    )


def find_codex_bin() -> str:
    """优先使用 PATH 上的 codex，缺失时回退到本机 ChatGPT 桌面版内置 CLI。"""
    return shutil.which("codex") or DESKTOP_CODEX


def _collect_registered_projects(data: dict[str, Any]) -> list[dict[str, str]]:
    """从 .codex-global-state.json 中提取已注册的本地项目列表。"""
    projects: list[dict[str, str]] = []
    seen_paths: set[str] = set()

    local_projects = data.get("local-projects")
    if isinstance(local_projects, dict):
        for project_id, row in local_projects.items():
            if not isinstance(row, dict):
                continue
            title = str(row.get("name") or project_id)
            root_paths = row.get("rootPaths")
            if not isinstance(root_paths, list):
                continue
            for raw_path in root_paths:
                if not isinstance(raw_path, str) or not raw_path:
                    continue
                resolved = Path(raw_path).expanduser().resolve()
                key = str(resolved)
                if resolved.is_dir() and key not in seen_paths:
                    seen_paths.add(key)
                    projects.append({"id": str(project_id), "path": key, "title": title})

    # 若新版 local-projects 为空，回退读取 electron-saved-workspace-roots
    if not projects:
        for key_name, value in data.items():
            if not key_name.startswith("electron-owner-value:electron-saved-workspace-roots:"):
                continue
            if not isinstance(value, list):
                continue
            for raw_path in value:
                if not isinstance(raw_path, str) or not raw_path:
                    continue
                resolved = Path(raw_path).expanduser().resolve()
                key = str(resolved)
                if resolved.is_dir() and key not in seen_paths:
                    seen_paths.add(key)
                    projects.append({"id": key, "path": key, "title": resolved.name})

    return projects


def find_workspace(directory: Path, *, exact: bool = False) -> dict[str, str] | None:
    """按规范化路径匹配 Codex 桌面端已注册项目：精确匹配优先，其次最近上级目录。"""
    state_file = codex_home() / ".codex-global-state.json"
    if not state_file.exists():
        return None
    data = json.loads(state_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"无法识别 Codex 全局状态格式：{state_file}")

    matches: list[dict[str, str]] = []
    for project in _collect_registered_projects(data):
        path = Path(project["path"])
        if path == directory or (not exact and path in directory.parents):
            matches.append(project)
    return max(matches, key=lambda row: len(Path(row["path"]).parts), default=None)


def _with_directory_context(prompt: str, session_cwd: Path, task_directory: Path) -> str:
    """当会话根目录对齐到上级项目时，在提示词前清晰注明实际任务子目录。"""
    if session_cwd == task_directory:
        return prompt
    header = (
        f"[工作目录定位] 本次会话归属项目根目录为 {session_cwd}，"
        f"实际任务子目录为 {task_directory}。请以实际任务子目录为准开展工作。\n\n"
    )
    return header + prompt


def _classify_error(error_obj: Any, fallback_text: str = "") -> tuple[str | None, str]:
    """区分模型不支持、用量上限、未登录与其他错误，避免盲目重试或误续接。"""
    if isinstance(error_obj, dict):
        code = str(error_obj.get("codexErrorInfo") or "")
        message = str(error_obj.get("message") or json.dumps(error_obj, ensure_ascii=False))
        combined = f"{code} {message}"
    else:
        code = ""
        message = str(error_obj or fallback_text).strip()
        combined = message

    if code == "modelNotFound":
        return "model_unsupported", message[:500]
    if code in ("usageLimitExceeded", "rateLimitExceeded"):
        return "usage_limit", message[:500]
    if code == "unauthorized":
        return "auth_required", message[:500]
    if USAGE_LIMIT_RE.search(combined):
        return "usage_limit", message[:500]
    if AUTH_ERROR_RE.search(combined):
        return "auth_required", message[:500]
    if MODEL_UNSUPPORTED_RE.search(combined):
        return "model_unsupported", message[:500]
    if message:
        return "execution_error", message[:500]
    return None, ""


def prepare(
    *,
    task_directory: Path,
    run_dir: Path,
    session_id: str | None,
    mode: str,
) -> dict[str, Any]:
    """确定 Codex 会话根目录与桌面端项目归属。"""
    del mode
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
        "workspaceAssignment": "aligned" if workspace else "unmatched",
    }


def open_deeplink(
    *,
    task_directory: Path,
    prompt: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """构造并打开 Codex 官方桌面深链（codex://new?path=...&prompt=...）。"""
    workspace = find_workspace(task_directory, exact=False)
    session_cwd = Path(workspace["path"]) if workspace else task_directory
    effective_prompt = _with_directory_context(prompt, session_cwd, task_directory)
    query = urlencode(
        {"path": str(session_cwd), "prompt": effective_prompt}, quote_via=quote
    )
    url = f"codex://new?{query}"
    if not dry_run:
        subprocess.run(["open", url], check=True)
    return {
        "cwd": str(session_cwd),
        "workspace": workspace,
        "workspaceAssignment": "aligned" if workspace else "unmatched",
        "deeplinkUrl": url,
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
    """通过官方 codex app-server --stdio 执行单轮任务，使会话直接可见于 Codex 桌面端。"""
    session_cwd: Path = prepared["cwd"]
    task_directory: Path = prepared["taskDirectory"]
    effective_prompt = _with_directory_context(prompt, session_cwd, task_directory)
    sandbox = "workspace-write" if mode == "write" else "read-only"

    events_path = run_dir / "events.jsonl"
    stderr_path = run_dir / "stderr.log"

    command = [find_codex_bin(), "app-server", "--stdio"]
    env = build_child_env({"CODEX_HOME": str(codex_home())})
    deadline = time.monotonic() + timeout_seconds

    proc: subprocess.Popen[str] | None = None
    inbox: queue.Queue[str | None] = queue.Queue()
    deltas: list[str] = []
    final_messages: list[str] = []

    with (
        events_path.open("w", encoding="utf-8") as events_file,
        stderr_path.open("w", encoding="utf-8") as diag_file,
    ):
        try:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=diag_file,
                cwd=session_cwd,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=(os.name == "posix"),
            )
            assert proc.stdin is not None and proc.stdout is not None

            def pump_stdout() -> None:
                assert proc is not None and proc.stdout is not None
                for raw_line in proc.stdout:
                    inbox.put(raw_line)
                inbox.put(None)

            threading.Thread(target=pump_stdout, name="codex-stdout-pump", daemon=True).start()

            req_id = 0

            def send(message: dict[str, Any]) -> None:
                assert proc is not None and proc.stdin is not None
                proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                proc.stdin.flush()

            def read_message(wait_deadline: float | None = None) -> dict[str, Any] | None:
                effective_deadline = (
                    deadline if wait_deadline is None else min(deadline, wait_deadline)
                )
                while True:
                    remaining = effective_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"Codex app-server 执行超过 {timeout_seconds:g} 秒上限"
                        )
                    try:
                        line = inbox.get(timeout=min(2.0, remaining))
                    except queue.Empty:
                        continue
                    if line is None:
                        return None
                    stripped = line.strip()
                    if not stripped:
                        continue
                    events_file.write(stripped + "\n")
                    events_file.flush()
                    on_activity()
                    try:
                        parsed = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        return parsed

            def handle_notification_or_request(msg: dict[str, Any]) -> tuple[bool, str | None]:
                """处理服务端通知；返回 (是否收到 turn/completed, 结束状态)。"""
                method = msg.get("method")
                params = msg.get("params") or {}
                if method == "item/agentMessage/delta":
                    delta = params.get("delta")
                    if isinstance(delta, str):
                        deltas.append(delta)
                elif method == "item/completed":
                    item = params.get("item") or {}
                    if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                        final_messages.append(item["text"])
                elif method == "error" and not params.get("willRetry", False):
                    err = params.get("error")
                    if err and not state.get("errorKind"):
                        kind, detail = _classify_error(err)
                        state["errorKind"] = kind
                        state["errorMessage"] = detail
                elif method == "turn/completed":
                    turn = params.get("turn") or {}
                    status = turn.get("status")
                    state["turnEndReason"] = status
                    if turn.get("error"):
                        kind, detail = _classify_error(turn["error"])
                        state["errorKind"] = kind
                        state["errorMessage"] = detail
                    return True, status
                elif method and "id" in msg:
                    # 拒绝意料之外的交互请求，防止协议死锁挂死
                    send(
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "error": {
                                "code": -32601,
                                "message": "agent-handoffs non-interactive client does not handle server requests",
                            },
                        }
                    )
                return False, None

            def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
                nonlocal req_id
                req_id += 1
                rid = req_id
                send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
                while True:
                    msg = read_message()
                    if msg is None:
                        raise RuntimeError(f"等待 {method} 响应时 app-server 提前退出")
                    if msg.get("id") == rid and "method" not in msg:
                        if "error" in msg:
                            raise RuntimeError(
                                f"{method} 失败：{json.dumps(msg['error'], ensure_ascii=False)}"
                            )
                        return msg.get("result") or {}
                    handle_notification_or_request(msg)

            # 1. 官方握手：诚实声明客户端名称与版本
            rpc("initialize", {"clientInfo": CLIENT_INFO})
            send({"jsonrpc": "2.0", "method": "initialized"})

            # 2. 创建或续接线程（app-server 天然产出桌面端可见的 source=vscode）
            if session_id:
                resume_params: dict[str, Any] = {
                    "threadId": session_id,
                    "cwd": str(session_cwd),
                    "sandbox": sandbox,
                    "approvalPolicy": "never",
                }
                if model:
                    resume_params["model"] = model
                thread_res = rpc("thread/resume", resume_params)
            else:
                start_params: dict[str, Any] = {
                    "cwd": str(session_cwd),
                    "sandbox": sandbox,
                    "approvalPolicy": "never",
                    "threadSource": "user",
                }
                if model:
                    start_params["model"] = model
                thread_res = rpc("thread/start", start_params)

            thread = thread_res.get("thread") or {}
            thread_id = thread.get("id") or session_id
            if not thread_id:
                raise RuntimeError("Codex app-server 未返回有效 threadId")
            state["sessionId"] = thread_id
            state["threadSource"] = thread.get("source")

            # 3. 发起单轮执行并持续监听至 turn/completed
            turn_params: dict[str, Any] = {
                "threadId": thread_id,
                "input": [{"type": "text", "text": effective_prompt}],
            }
            if effort:
                turn_params["effort"] = effort
            rpc("turn/start", turn_params)

            def try_rpc_cleanup(
                method: str, params: dict[str, Any], wait_sec: float = 2.0
            ) -> bool:
                """在短超时内尝试调用官方会话清理接口，失败时放弃且不覆盖原错误。"""
                nonlocal req_id
                req_id += 1
                rid = req_id
                cleanup_deadline = min(deadline, time.monotonic() + wait_sec)
                try:
                    send(
                        {
                            "jsonrpc": "2.0",
                            "id": rid,
                            "method": method,
                            "params": params,
                        }
                    )
                    while True:
                        msg = read_message(wait_deadline=cleanup_deadline)
                        if msg is None:
                            return False
                        if msg.get("id") == rid and "method" not in msg:
                            return "error" not in msg
                        handle_notification_or_request(msg)
                except (OSError, TimeoutError, RuntimeError):
                    return False

            while True:
                msg = read_message()
                if msg is None:
                    break
                done, _ = handle_notification_or_request(msg)
                if done:
                    break

            # 仅当新建会话首轮即因模型不支持失败且零输出时，用官方协议清理空废会话
            if (
                not session_id
                and thread_id
                and state.get("turnEndReason") == "failed"
                and state.get("errorKind") == "model_unsupported"
                and not deltas
                and not final_messages
            ):
                cleaned_by: str | None = None
                if try_rpc_cleanup("thread/delete", {"threadId": thread_id}):
                    cleaned_by = "thread/delete"
                elif try_rpc_cleanup("thread/archive", {"threadId": thread_id}):
                    cleaned_by = "thread/archive"
                if cleaned_by:
                    state["sessionId"] = None
                    diag_file.write(
                        f"[codex] 已通过官方 {cleaned_by} 清理模型不支持导致的空失败会话 {thread_id}\n"
                    )

            try:
                proc.stdin.close()
            except OSError:
                pass
            terminate_process_group(proc)
            state.update(
                processState="exited",
                exitCode=proc.returncode if proc.returncode is not None else 0,
            )
        except TimeoutError as error:
            if proc is not None:
                terminate_process_group(proc)
            state.update(
                processState="timed_out",
                errorKind="timeout",
                errorMessage=str(error),
            )
            diag_file.write(f"{error}\n")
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
        except Exception as error:
            if proc is not None:
                terminate_process_group(proc)
            kind, detail = _classify_error(None, str(error))
            state.update(
                processState="exited",
                exitCode=proc.returncode if proc and proc.returncode is not None else 1,
                errorKind=kind or "execution_error",
                errorMessage=detail,
            )
            diag_file.write(f"{error}\n")
        finally:
            if proc is not None:
                if proc.poll() is None:
                    terminate_process_group(proc)
                for pipe in (proc.stdin, proc.stdout):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except OSError:
                            pass

    # 若未在协议错误中分类出原因，再扫一眼 stderr
    if not state.get("errorKind") and state.get("turnEndReason") != "completed":
        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
        if stderr_text:
            kind, detail = _classify_error(None, stderr_text[-500:])
            if kind:
                state["errorKind"] = kind
                state["errorMessage"] = detail

    final_text = final_messages[-1] if final_messages else ("".join(deltas) or None)
    succeeded = (
        state.get("processState") == "exited"
        and state.get("turnEndReason") == "completed"
        and not state.get("errorKind")
    )
    return {"finalText": final_text, "succeeded": succeeded}
