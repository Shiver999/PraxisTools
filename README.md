# Praxis Toolbox

A single, portable desktop app (Tkinter GUI) that consolidates four teaching
workflows that previously lived in separate scripts:

| Tab | What it does | Original tool |
|-----|--------------|---------------|
| **1. Quercus Upload** | Upload grades (and optional files) to a Quercus assignment | `Upload Script/cheesegrader.py` |
| **2. Student List** | Download a course's student list to CSV | `Upload Script/cheesegrader.py` |
| **3. Copy & Rename** | Copy one file per student, named from the student list | `Upload Script/src/file_utils.py` |
| **4. Sort Files** | Sort submission files into per-student folders | `Upload Script/src/file_utils.py` |
| **5. PDF → Excel** | Extract fillable-PDF form fields into an Excel workbook | `Pdf Data Extractor/PDFextractor.py` |
| **6. Excel → PDF** | Prefill a rubric PDF template from an Excel sheet | `Prefill Rubric Tool/namingscript.py` |
| **7. Team Builder** | Build tutorial teams with OR-Tools CP-SAT (constraints + soft objectives) | `Praxis Team Builder/make_teams.py` |

The original logic is preserved verbatim under `src/` and `core/`; the GUI is a
thin, faithful wrapper around it. Every operation runs in a background thread
and streams its output to the log panel, so the window never freezes.

---

## Project layout

```
PraxisToolbox/
├─ app/main.py            # The GUI (Tkinter) - this is the entry point
├─ src/                   # Original Quercus + file utilities (verbatim)
│  ├─ quercus_course.py
│  ├─ quercus_assignment.py
│  └─ file_utils.py
├─ core/                  # Original workflow modules (verbatim, minor entry tweaks)
│  ├─ pdf_extractor.py    # PDF -> Excel
│  ├─ pdf_filler.py       # Excel -> PDF
│  └─ team_builder.py     # Team assignment (OR-Tools CP-SAT)
├─ run.py                 # Launcher for running from source
├─ build.py               # PyInstaller build for the portable executable
├─ requirements.txt
├─ team_config.json       # Sample config for the Team Builder
└─ students.xlsx          # Sample student data for the Team Builder
```

---

## Run from source

```bash
pip install -r requirements.txt
python run.py
```

(or `python app/main.py`)

## Build a portable executable

```bash
pip install pyinstaller
python build.py
```

The finished program is in `dist/PraxisToolbox/` (a single folder you can copy
to any machine on the same OS / Python version - no install required).

> **Note:** build the executable on the same OS you intend to run it on
> (Windows -> `.exe`, macOS -> `.app`, Linux -> binary). PyInstaller does not
cross-compile.

---

## Tool notes

### 1. Quercus Upload
- **Auth key**: your Quercus API token.
- **Course ID** and **Assignment ID**: found in the Quercus course URL.
- **Grade file**: a CSV with a row per student (see the original script's
  expected columns).
- **Files only**: upload submitted files without touching grades.
- **Additional upload paths**: one extra folder per line (optional).

### 2. Student List
Downloads the course roster to `<output_dir>/<course_id>_student_list.csv`.

### 3. Copy & Rename
Copies **one input file** into a per-student copy named from the student list.
- **Name columns**: comma-separated column indices (e.g. `0,1`) or names used
to build each filename.

### 4. Sort Files
Moves/copies files in an input folder into per-student subfolders built from
the given columns. **Move** = move instead of copy.

### 5. PDF → Excel
Reads every fillable PDF in a folder and writes one Excel row per PDF.
- **Fields to extract**: comma-separated field names (blank = all fields).
- **Include all fields**: also capture fields not in the list.

### 6. Excel → PDF
Fills a **fillable PDF** rubric template once per Excel row, saving one PDF
per student (named from the first column). Field names in the PDF must match
Excel column names.

### 7. Team Builder
Runs the full constraint solver. Point it at a `team_config.json` (a sample is
included); relative paths inside the config are resolved relative to the
config file's folder. Output workbook sheets: Assignments, Summary, TeamStats,
BlockStats, Flags.

---

## Fidelity

- `src/` is copied unchanged from `Upload Script/src`.
- `core/pdf_extractor.py` is unchanged from `PDFextractor.py`.
- `core/pdf_filler.py` is `namingscript.py` with its file-dialog `__main__`
  block replaced by an importable `run(template, excel, out_dir, log)`.
- `core/team_builder.py` is `make_teams.py` with `main()` given an optional
  `config_path`/`log` argument (defaults keep the original behaviour).

No algorithmic logic was rewritten; the GUI only orchestrates the same
calls the original scripts made.
