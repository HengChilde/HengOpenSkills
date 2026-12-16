# Codex 派工与桌面端可视化

Codex 保留双通道：**主用自动通道**（官方 `codex app-server --stdio`，完成后会话直接在 Codex 桌面端侧栏对应项目分组中可见，可点开复盘或继续对话），**可选桌面深链**（在桌面端预填提示词，由用户确认发送）。

## 主通道：自动执行且桌面端可见

驱动优先查找 `PATH` 上的 `codex`，未找到时自动回退到本机 ChatGPT 桌面版自带 CLI（`/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`）。默认 `--mode read`（`sandbox=read-only` + 只读目录快照告警），授权改代码时显式传 `--mode write`（`sandbox=workspace-write`）。

```bash
python3 "<Skill 目录>/scripts/dispatch.py" \
  --agent codex \
  --mode read \
  --cwd "<实际任务目录>" \
  --run-dir "<任务目录>/runs/001" <<'PROMPT'
<本轮任务说明、授权范围、相关文件和交付要求>
PROMPT
```

- **续接同一会话**：加 `--session-id <上轮会话 ID>` 并指定新的 `--run-dir`，驱动从同任务历史 `run.json` 恢复原会话根目录并通过 `thread/resume` 续接。
- **可选参数**：`--model <模型>`、`--effort <深度>`（不传则使用本机 Codex 默认配置）、`--timeout <秒>`、`--heartbeat <秒>`。
- **项目归属对齐**：驱动只读读取 `$CODEX_HOME/.codex-global-state.json`（默认 `~/.codex/`）中的已注册项目列表，优先精确匹配，其次选最近的已注册上级项目作为会话 `cwd`（例如任务在 `H-Studio/2-Projects/example` 时归入 `H-Studio`），并在发给 Codex 的提示词开头自动附加 `[工作目录定位]` 说明实际任务子目录。未匹配到已注册项目时直接使用任务目录。
- **安全与合规边界**：严格使用官方 `codex app-server --stdio` 协议与诚实客户端标识（`clientInfo: agent-handoffs`），不改写数据库、不读取认证文件；遇到用量上限（`usage_limit`）、未登录（`auth_required`）或模型不被当前账号支持（`model_unsupported`）时立即停止并报告，**严禁原样自动重试**。其中 `model_unsupported` 会提示显式传 `--model <可用模型>` 发起新轮次或核对 `~/.codex/config.toml` / 可用模型，不建议续接空失败会话；若为本次新建且首轮零输出失败，驱动还会通过官方 `thread/delete`（不可用时回退 `thread/archive`）自动清理桌面侧栏的空废会话。

## 可选保底通道：官方桌面深链

需要在桌面端人工确认后再发送，或希望完全由桌面应用原生发起时，用 `--channel deeplink`：

```bash
python3 "<Skill 目录>/scripts/dispatch.py" \
  --agent codex \
  --channel deeplink \
  --cwd "<实际任务目录>" <<'PROMPT'
<本轮任务说明、授权范围、相关文件和交付要求>
PROMPT
```

深链同样自动对齐已注册项目根目录并在 macOS 上通过 `open codex://new?...` 预填提示词。用户点发送前在 `HANDOFF.md` 记为待发送。若加 `--dry-run`，仅输出深链 URL 不唤起应用。

## 运行结果与终端历史查看

自动通道在 `runs/NNN/` 保存 `run.json`、`events.jsonl`（原始 JSON-RPC 事件流）和 `stderr.log`。`run.json` 记录 `cwd`、`taskDirectory`、`workspace`、`workspaceAssignment`（`aligned`/`unmatched`）、`sessionId`、`threadSource`（`vscode`）、`turnEndReason`、`errorKind`、`readOnlyViolation` 和 `nextHint`。

如需在终端恢复或查看本地会话：

```bash
codex_bin="$(command -v codex || echo '/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex')"
"$codex_bin" resume "<sessionId>"
```

原始会话文件位于 `~/.codex/sessions/`（或 `$CODEX_HOME/sessions/`）下的 `rollout-*.jsonl`，本轮事件流也可直接查看 `runs/NNN/events.jsonl`。
