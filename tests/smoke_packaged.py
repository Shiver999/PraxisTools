"""Verify that the extracted distribution launches outside the checkout."""

import subprocess
import sys
import tempfile
from pathlib import Path


def main(executable):
    binary = Path(executable).resolve(strict=True)
    with tempfile.TemporaryDirectory() as directory:
        result = Path(directory) / "ready.txt"
        run = subprocess.run([str(binary), "--smoke-test", str(result)], cwd=directory, timeout=60)
        outcome = result.read_text(encoding="utf-8").strip() if result.is_file() else "No launch result."
        if run.returncode or outcome != "Praxis Toolbox launched successfully":
            raise RuntimeError(f"{binary.name} launch failed (exit {run.returncode}):\n{outcome}")
        print(outcome)


if __name__ == "__main__":
    main(sys.argv[1])
