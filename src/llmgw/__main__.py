"""``python -m llmgw`` 入口，与 ``llmgw`` 脚本等价。"""

from __future__ import annotations

import sys

from llmgw.cli import main

if __name__ == "__main__":
    sys.exit(main())
