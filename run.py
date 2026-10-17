"""Convenience launcher for running Praxis Toolbox from source.

Usage:
    pip install -r requirements.txt
    python run.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from app.main import main  # noqa: E402

if __name__ == "__main__":
    main()
