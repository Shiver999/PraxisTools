"""Convenience launcher for running Praxis Toolbox from source.

Usage:
    pip install -r requirements.txt
    python run.py
"""
import os
import sys
import traceback
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

if __name__ == "__main__":
    try:
        from app.main import main

        main()
    except Exception:
        if len(sys.argv) != 3 or sys.argv[1] != "--smoke-test":
            raise
        # A windowed build may otherwise show an error dialog instead of a traceback.
        Path(sys.argv[2]).write_text(traceback.format_exc(), encoding="utf-8")
        raise SystemExit(1)
