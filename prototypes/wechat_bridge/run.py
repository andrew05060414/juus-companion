"""Start the WeChat companion bridge: ``python -m prototypes.wechat_bridge.run --config <file>``.

A separate entry module, so ``bridge`` is imported once under its package name
(running ``bridge.py`` as ``__main__`` would give companion.py a second copy
of its exception classes).
"""

from __future__ import annotations

from .bridge import main

if __name__ == "__main__":
    raise SystemExit(main())
