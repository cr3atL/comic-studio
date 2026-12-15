"""Run Windows source tests without release assets, credentials or a real display."""
import os
from pathlib import Path
import sys
import unittest

NATIVE = {"test_capture_position", "test_bili_browser", "test_chrome_scrollbar"}


def main():
    root = Path(__file__).resolve().parent
    os.chdir(root)
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["QT_SCALE_FACTOR"] = "1"
    for key in ("COMICSTUDIO_ASSET_PACK_DIR", "COMICSTUDIO_UPDATE_TRIAL", "COMICSTUDIO_READ_TOKEN"):
        os.environ.pop(key, None)
    files = sorted(p.stem for p in (root / "tests").glob("test_*.py") if p.stem not in NATIVE)
    if not files:
        raise RuntimeError("未找到源码测试。")
    suite = unittest.defaultTestLoader.loadTestsFromNames(["tests." + name for name in files])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
