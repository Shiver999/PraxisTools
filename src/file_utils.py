"""Validated batch copy/rename and delimiter-aware student file sorting."""

import shutil
from pathlib import Path

import pandas as pd

from .safety import atomic_write, check_outputs, matches_identifier, safe_component


def _column(df, column):
    if isinstance(column, int):
        if not 0 <= column < len(df.columns):
            raise ValueError(f"Column index out of range: {column}")
        return df.columns[column]
    if column not in df.columns:
        raise ValueError(f"Column not found: {column}")
    return column


def _students(path):
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    if df.empty:
        raise ValueError("Student CSV contains no students.")
    return df


def copy_rename(student_list, input_filepath, output_dir=None, name_cols=None,
                *, overwrite=False, confirm_overwrite=None, log=print):
    df = _students(student_list)
    source = Path(input_filepath)
    if not source.is_file():
        raise FileNotFoundError(f"Input file not found: {source}")
    out = Path(output_dir) if output_dir else source.parent
    columns = [_column(df, c) for c in (name_cols or [0])]
    targets = []
    for _, row in df.iterrows():
        name = "_".join(safe_component(row[c]) for c in columns)
        name = safe_component(f"{name}_{source.stem}{source.suffix}".replace(" ", "_").lower())
        targets.append(out / name)
    check_outputs(targets, overwrite, confirm_overwrite, inputs=[source, student_list])
    for target in targets:
        atomic_write(target, lambda temp: shutil.copyfile(source, temp))
    log(f"Copy & rename: {len(targets)} files written.")
    return targets


def filesorter(student_list, input_folder, sort_cols, output_dir=None, move=False,
               id_col=0, *, overwrite=False, confirm_overwrite=None, log=print):
    df = _students(student_list)
    folder = Path(input_folder)
    if not folder.is_dir():
        raise FileNotFoundError(f"Input folder not found: {folder}")
    out = Path(output_dir) if output_dir else folder
    columns = [_column(df, c) for c in (sort_cols or [id_col])]
    id_column = _column(df, id_col)
    identifiers = [safe_component(v) for v in df[id_column]]
    if len({v.casefold() for v in identifiers}) != len(identifiers):
        raise ValueError("Student CSV contains duplicate IDs.")
    # Snapshot source files before creating any directories or moving files.
    files = sorted(p for p in folder.iterdir() if p.is_file())
    plan = []
    matched = set()
    destinations = [out.joinpath(*(safe_component(row[c]) for c in columns))
                    for _, row in df.iterrows()]
    for source in files:
        owners = [i for i, identifier in enumerate(identifiers) if matches_identifier(source, identifier)]
        if len(owners) > 1:
            raise ValueError(f"File matches multiple student IDs: {source.name}")
        if owners:
            i = owners[0]
            matched.add(i)
            plan.append((source, destinations[i] / source.name))
    check_outputs([target for _, target in plan], overwrite, confirm_overwrite,
                  inputs=[student_list] + [source for source, _ in plan])
    for source, target in plan:
        atomic_write(target, lambda temp: shutil.copyfile(source, temp))
        if move:
            source.unlink()  # Delete only after the destination was written successfully.
    missing = [identifier for i, identifier in enumerate(identifiers) if i not in matched]
    log(f"Sort: {len(plan)} files {'moved' if move else 'copied'}; {len(missing)} students without files.")
    if missing:
        log("Missing IDs: " + ", ".join(missing))
    return missing
