"""Verify the extracted distribution's icon and launch outside the checkout."""

import plistlib
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ASSETS = Path(__file__).resolve().parent.parent / "assets"


def verify_icon(binary):
    if sys.platform == "darwin":
        contents = binary.parent.parent
        info = plistlib.loads((contents / "Info.plist").read_bytes())
        icon = Path(info["CFBundleIconFile"])
        if not icon.suffix:
            icon = icon.with_suffix(".icns")
        resources = contents / "Resources"
        if (resources / icon).read_bytes() != (ASSETS / "praxis-clipboard.icns").read_bytes():
            raise RuntimeError("The macOS bundle has the wrong application icon.")
    else:
        resources = binary.parent / "_internal"

    png = "praxis-clipboard.png"
    if (resources / "assets" / png).read_bytes() != (ASSETS / png).read_bytes():
        raise RuntimeError("The packaged window icon does not match the source artwork.")

    if sys.platform == "win32":
        import pefile  # Installed with PyInstaller on Windows.

        ico = (ASSETS / "praxis-clipboard.ico").read_bytes()
        count = struct.unpack_from("<H", ico, 4)[0]
        images = set()
        for index in range(count):
            size, offset = struct.unpack_from("<II", ico, 6 + 16 * index + 8)
            images.add(ico[offset:offset + size])
        with pefile.PE(str(binary)) as exe:
            icons = next(entry.directory.entries for entry in exe.DIRECTORY_ENTRY_RESOURCE.entries
                         if entry.id == pefile.RESOURCE_TYPE["RT_ICON"])
            embedded = {exe.get_data(lang.data.struct.OffsetToData, lang.data.struct.Size)
                        for entry in icons for lang in entry.directory.entries}
        if not images.issubset(embedded):
            raise RuntimeError("The Windows executable is missing the custom icon resources.")
    print("Praxis Clipboard icon verified")


def main(executable):
    binary = Path(executable).resolve(strict=True)
    verify_icon(binary)
    with tempfile.TemporaryDirectory() as directory:
        result = Path(directory) / "ready.txt"
        run = subprocess.run([str(binary), "--smoke-test", str(result)], cwd=directory, timeout=60)
        outcome = result.read_text(encoding="utf-8").strip() if result.is_file() else "No launch result."
        if run.returncode or outcome != "Praxis Toolbox launched successfully":
            raise RuntimeError(f"{binary.name} launch failed (exit {run.returncode}):\n{outcome}")
        print(outcome)


if __name__ == "__main__":
    main(sys.argv[1])
