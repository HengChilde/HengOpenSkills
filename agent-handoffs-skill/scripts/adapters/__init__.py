"""原子化 Agent 驱动注册表。

后续新增 Agent（如 agy、acp、claude 等）时，只需在本目录新增独立驱动模块并注册到 ADAPTERS。
每个驱动模块提供统一接口：
- prepare(task_directory, run_dir, session_id, mode) -> dict
- execute(prepared, run_dir, prompt, mode, session_id, model, effort, timeout_seconds, on_activity, state) -> dict
- open_deeplink(...)（可选，仅支持桌面深链的驱动提供）
"""

from __future__ import annotations

from types import ModuleType

from . import codex, deepseek

ADAPTERS: dict[str, ModuleType] = {
    "deepseek": deepseek,
    "codex": codex,
}


def list_agents() -> list[str]:
    """返回当前已注册的所有执行 Agent 标识。"""
    return list(ADAPTERS.keys())


def get_adapter(name: str) -> ModuleType:
    """按名称获取对应 Agent 驱动模块。"""
    if name not in ADAPTERS:
        supported = "、".join(ADAPTERS)
        raise KeyError(f"不支持的 Agent：{name}（当前支持：{supported}）")
    return ADAPTERS[name]
