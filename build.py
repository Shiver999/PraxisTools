"""Build a standalone, portable executable of Praxis Toolbox with PyInstaller.

Usage:
    pip install pyinstaller
    python build.py

The build output is placed in ./dist/PraxisToolbox/
Run the produced executable:  dist/PraxisToolbox/PraxisToolbox.exe
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def main() -> None:
    entry = os.path.join(HERE, "run.py")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--windowed",  # GUI app: no console window
        "--name", "PraxisToolbox",
        "--distpath", os.path.join(HERE, "dist"),
        "--workpath", os.path.join(HERE, "build"),
        "--specpath", os.path.join(HERE, "build"),
        "--paths", HERE,
        "--add-data", os.path.join(HERE, "seating_config.json") + ":.",
        "--add-data", os.path.join(HERE, "assets", "my150-floor-plan.png") + ":assets",
        "--add-data", os.path.join(HERE, "assets", "praxis-clipboard.png") + ":assets",
        # keyring discovers native backends through package metadata/entry points.
        "--collect-all", "keyring",
        # Bundle our local packages explicitly
        "--hidden-import", "src",
        "--hidden-import", "src.quercus_course",
        "--hidden-import", "src.quercus_assignment",
        "--hidden-import", "src.file_utils",
        "--hidden-import", "core",
        "--hidden-import", "core.pdf_extractor",
        "--hidden-import", "core.pdf_filler",
        "--hidden-import", "core.team_builder",
    ]
    icon_extension = {"win32": "ico", "darwin": "icns"}.get(sys.platform)
    if icon_extension:
        cmd.extend(["--icon", os.path.join(HERE, "assets", f"praxis-clipboard.{icon_extension}")])
    if sys.platform == "win32":
        # OR-Tools preloads its Windows DLLs from ortools/.libs at runtime.
        cmd.extend(["--collect-binaries", "ortools"])
    cmd.append(entry)
    print("Running:", " ".join(cmd))
    subprocess.check_call(cmd)
    print("\nDone. Look for the executable in:", os.path.join(HERE, "dist"))


if __name__ == "__main__":
    main()
