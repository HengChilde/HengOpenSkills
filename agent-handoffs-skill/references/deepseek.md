# DeepSeek Harness 派工

## 调用与续接

需要 Python 3 和 DeepSeek Harness。驱动优先查找 `PATH` 上的 `dsh`，并支持本机 macOS 桌面版自带的 CLI。账号配置（`scripts/account-route.patch.yml`）随脚本提供并复用桌面账号，凭证由 Harness 管理。明确遇到未登录时，不要重试，请用户完成登录。

`--cwd` 使用本次实际处理的项目、worktree 或素材目录。为每次执行使用新的 `--run-dir`，由脚本创建目录。只读审查用 `--mode read`（开启事后目录变动告警），需要修改文件时用 `--mode write`。

```bash
python3 "<Skill 目录>/scripts/dispatch.py" \
  --agent deepseek \
  --mode write \
  --cwd "<实际任务目录>" \
  --run-dir "<任务目录>/runs/001" <<'PROMPT'
<本轮任务说明、授权范围、相关文件和交付要求>
PROMPT
```

续接时加 `--session-id <上轮会话 ID>`，并为本轮指定新的记录目录。脚本从同任务 `runs/` 的记录恢复原会话根目录。旧会话缺少本地记录时，传入其原始目录，保留原归属。（原 `scripts/run_deepseek.py` 保留为兼容包装，内部转发到 `dispatch.py --agent deepseek`。）

## 项目归属

- 驱动按规范化后的完整路径匹配新会话的工作区，优先选已注册的同目录工作区，其次选最近的已注册上级工作区。只有未匹配时才放入未分组。注册表格式错误或登记失败会返回错误。
- 例如任务在 `H-Studio/2-Projects/example`，而 Harness 只注册了 `H-Studio`，会话归入 H-Studio，执行目录设为 example，写入权限沿用 H-Studio 工作区范围。
- 已在 H-Studio 验证分组会话重启桌面端后可见。桌面端运行期间的实时刷新尚未验证。

## 跨进程状态边界（重要）

- 后台 `dispatch.py --agent deepseek`（内部调用 `dsh --profile headless`）仍在执行期间——尤其是模型单步长输出静默 1～2 分钟时——如果此时打开或切换 DeepSeek Harness 桌面端查看该会话，桌面端因无法感知外部进程存活状态，会把尚未落盘 `turn_end` 的进行中轮次红字误报为「任务已停止：DSH 进程在本轮完成前退出」。
- **处理原则**：任务是否仍在运行，**一律以派工脚本（`dispatch.py` 进程状态、60 秒心跳输出与 `run.json` 的 `processState`）为准**。切勿因桌面端在运行中提前显示该红字而中断派工或重复发起新任务；请等待派工脚本退出后，再刷新或重启 DSH 桌面端查看完整会话结果。
- 运行期间仍应避免从桌面端修改工作区分组，以免单文件 `workspace.json` 无跨进程写锁引发覆盖。

## 运行结果

`run.json` 的 `cwd` 记录会话根目录，`taskDirectory` 记录实际任务目录，`workspace` 记录匹配的工作区。`workspaceAssignment` 可为 `attached`、`unmatched` 或 `failed`。文件还记录起止时间、进程状态、退出码、会话 ID、结束原因、错误分类和只读告警（如有）。

驱动通过 `type=status`、`phase=turn_end` 读取结束原因。进程退出码为 `0`、结束原因为 `completed`，且已匹配的项目完成登记时返回成功。脚本标准输出包含状态、`finalText` 与后续指引 `nextHint`。`events.jsonl` 和 `stderr.log` 用于排错，验收结论写入 `HANDOFF.md`。
