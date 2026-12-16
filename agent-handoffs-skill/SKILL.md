---
name: agent-handoffs-skill
description: 仅在用户明确要求多 Agent 协作、向 DeepSeek、Codex、Gemini 等 Agent 派工，或低成本执行时使用。用于规划、派工、交接和验收。
---

# 多 Agent 协同派工

1. **规划与交接。** 发起方明确目标、授权范围、交付物和验收依据，按[交接规范](references/handoff.md)准备本轮任务。同一任务复用交接记录。

2. **按目标派工。** 遵循用户指定的执行者和渠道；自动通道统一通过[派工脚本](scripts/dispatch.py)执行并复用公共护栏与桌面端可视化归属。只要求低成本且未指定执行者时用 DeepSeek。按需读取所选渠道的说明：

   - **DeepSeek** 按 [Harness 调用说明](references/deepseek.md)通过 `dispatch.py --agent deepseek` 执行（自动归入匹配工作区）。
   - **Codex** 按 [Codex 派工说明](references/codex.md)主用 `dispatch.py --agent codex`（官方 `app-server`，完成后桌面端直接可见），可选 `--channel deeplink` 预填发送。
   - **Gemini** 准备提示词，由用户在 [Antigravity](references/handoff.md#gemini-antigravity) 中粘贴并发送。
   - **其他 Agent** 使用用户认可且可用的入口，按[交接规范](references/handoff.md#派工方式)记录状态。

3. **验收。** 发起方将对方答复视为线索，核对实际交付与运行状态、处理疑难问题，并在 `HANDOFF.md` 记录验收结果。开放式审查允许执行者沿证据充分调查。
