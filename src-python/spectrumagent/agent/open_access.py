"""进程启动时读取一次。仅源码运行且显式设置 SPECTRUMAGENT_OPEN_ACCESS=1 时启用开发选项。

预算、参数模型及 AI 算子目录共享此值。切换模式需重启进程。
"""
import os
import sys

# PyInstaller also sets sys.frozen before dispatching multiprocessing workers.
OPEN_ACCESS = not getattr(sys, "frozen", False) and os.environ.get("SPECTRUMAGENT_OPEN_ACCESS") == "1"

MAX_MEMBERS = 256 if OPEN_ACCESS else 5
MAX_TOOL_CALLS = 256 if OPEN_ACCESS else 32
MAX_WORKFLOW_BATCHES = 128 if OPEN_ACCESS else 64
MAX_WORKFLOW_STEPS = 512 if OPEN_ACCESS else 64
