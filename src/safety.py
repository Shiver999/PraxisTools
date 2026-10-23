"""Shared filename, matching, and output safeguards (no GUI dependencies)."""

import os
import re
import tempfile
from pathlib import Path


def safe_component(value):
    """Reject unsafe names rather than silently renaming student identifiers."""
    text = str(value).strip()
    reserved = {"CON", "PRN", "AUX", "NUL"} | {
        f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(1, 10)
    }
    if (not text or text in {".", ".."} or text.endswith((".", " "))
            or re.search(r'[<>:"/\\|?*\x00-\x1f]', text)
            or text.split(".")[0].upper() in reserved):
        raise ValueError(f"Unsafe or blank filename component: {text!r}")
    return text


def matches_identifier(path, identifier, prefix=False):
    """Match a literal ID, bounded by non-alphanumeric filename delimiters."""
    identifier = safe_component(identifier)
    start = "^" if prefix else r"(?<![^\W_])"
    return re.search(start + re.escape(identifier) + r"(?![^\W_])",
                     Path(path).stem, flags=re.IGNORECASE) is not None


def check_outputs(paths, overwrite=False, confirm_overwrite=None, inputs=()):
    """Validate a whole batch before any writes; confirmation is opt-in."""
    paths = [Path(p) for p in paths]
    keys = [str(p.resolve()).casefold() for p in paths]
    output_keys = set(keys)
    if len(output_keys) != len(keys):
        raise ValueError("Multiple records produce the same output filename.")
    input_keys = {str(Path(p).resolve()).casefold() for p in inputs}
    if input_keys.intersection(keys):
        raise ValueError("An output would overwrite an input file.")
    existing = []
    for path in paths:
        for parent in path.parents:
            if str(parent.resolve()).casefold() in output_keys:
                raise ValueError(f"Output path is also needed as a directory: {parent}")
            if parent.exists() and not parent.is_dir():
                raise ValueError(f"Output parent is not a directory: {parent}")
        if path.exists():
            if not path.is_file():
                raise ValueError(f"Output is not a file: {path}")
            existing.append(path)
    if existing and not overwrite:
        if confirm_overwrite is None or not confirm_overwrite(existing):
            raise FileExistsError(f"Overwrite not approved for {len(existing)} file(s): {existing[0]}")
    return paths


def atomic_write(path, write):
    """Write completely to a sibling temporary file before replacing the output."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".praxis-", suffix=path.suffix, dir=path.parent)
    os.close(fd)
    try:
        write(Path(temp))
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
