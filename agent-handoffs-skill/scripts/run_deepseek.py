#!/usr/bin/env python3
"""DeepSeek Harness 兼容派工入口：内部委托给统一派工脚本 dispatch.py 与 DeepSeek 驱动。"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from adapters.deepseek import (  # noqa: E402, F401
    ACCOUNT_PATCH,
    DESKTOP_DSH,
    WORKSPACE_PLUGIN,
    find_workspace,
    harness_home,
    read_events,
    workspace_patch,
)
from common import find_previous_cwd as previous_cwd  # noqa: E402, F401
from common import write_json_atomic as record  # noqa: E402, F401
import dispatch  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    # 兼容旧入口调用：默认沿用 DeepSeek 的 write 审计语义（不强制额外只读告警）
    forwarded = ["--agent", "deepseek"]
    if "--mode" not in args:
        forwarded.extend(["--mode", "write"])
    forwarded.extend(args)
    return dispatch.main(forwarded)


if __name__ == "__main__":
    sys.exit(main())
