"""零黑框直接启动鲸鲸 2.0 一体化桌面应用（供开始菜单/任务栏/桌面快捷方式直接调用 pythonw.exe）。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VENV_SITE = REPO_ROOT / ".venv" / "Lib" / "site-packages"
SRC_DIR = REPO_ROOT / "src"

os.chdir(REPO_ROOT)
for entry in (str(SRC_DIR), str(VENV_SITE)):
    if entry not in sys.path:
        sys.path.insert(0, entry)
os.environ["PYTHONPATH"] = f"{VENV_SITE};{SRC_DIR}"
os.environ["PYTHONUNBUFFERED"] = "1"
os.environ["PYTHONUTF8"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

from whale2.desktop.app import main  # noqa: E402

if __name__ == "__main__":
    main()
