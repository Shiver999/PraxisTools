"""Verify that the extracted distribution launches outside the checkout."""

import subprocess
import sys
import tempfile
from pathlib import Path


def main(executable):
    binary = Path(executable).resolve(strict=True)
    with tempfile.TemporaryDirectory() as directory:
        result = Path(directory) / "ready.txt"
        subprocess.run([str(binary), "--smoke-test", str(result)], cwd=directory, check=True, timeout=60)
        if not result.is_file():
            raise RuntimeError(f"{binary.name} exited before opening its window.")
        print(result.read_text(encoding="utf-8").strip())


if __name__ == "__main__":
    main(sys.argv[1])
