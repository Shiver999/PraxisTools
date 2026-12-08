"""Praxis Toolbox - a single GUI for the Praxis teaching tools.

Workflows implemented in `src/` and `core/`:
  1. Quercus Upload grades/files
  2. Quercus Download student list
  3. Copy & rename an input file per student
  4. Sort files into per-student folders
  5. PDF form data -> Excel
  6. Excel -> prefilled rubric PDFs
  7. CP-SAT team builder

Run from the project root with:  python app/main.py
"""

import os
import json
import sys
import queue
import threading
import traceback
from concurrent.futures import Future
from pathlib import Path

# Make the project root importable regardless of how we are launched.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import pandas as pd

from src import QuercusCourse, copy_rename, filesorter          # noqa: E402
from core import pdf_extractor                                   # noqa: E402
from core import pdf_filler                                     # noqa: E402
from core import team_builder                                   # noqa: E402
from src.safety import atomic_write, check_outputs               # noqa: E402
from app.priority import ObjectiveList, PriorityControl           # noqa: E402
from core.objectives import weight_value                          # noqa: E402
from app.credentials import load_api_key, save_api_key             # noqa: E402
from app.seating import SeatingTab                                 # noqa: E402
from app.custom_rules import CustomRulesEditor                     # noqa: E402


TEAM_HELP = {
    "blocks": "Teams are formed only within the same block. Assign every tutorial to one block so incompatible schedules are not mixed.",
    "sizes": "Each student is assigned once. Every team uses one of these sizes; the size combination is fixed before optimizing preferences.",
    "no_repeat": "Students with the same previous-team value cannot be placed together again. Blank previous-team values are ignored.",
    "commute_support": "A team with a long commuter must have at least two members in the support categories. The long commuter counts if they also match a support category.",
    "gender": "Each team must have zero or at least two students matching the listed gender values. Review those values for your course's policy.",
    "off_campus": "A team may have zero or at least two off-campus members, but never exactly one. Blank or unrecognized on-campus values count as off-campus.",
    "band": "If a team includes a listed low-BAND value, it must have exactly one such student; every other member must have the required BAND value.",
    "residence": "Favors pairs of on-campus teammates from the same residence. Off-campus members do not contribute to this preference.",
    "commute_match": "Favors pairs of off-campus teammates in the same configured commute category. This does not impose a maximum commute length.",
    "mandarin": "On teams with the selected BAND value, favors at least two members matching the comfortable-language value. This is a preference, not a requirement.",
    "grade_spread": "Favors more distinct grade buckets within each team. This mixes grade ranges; it does not equalize team-average grades.",
    "categorical": "Favors more distinct values of this column within each team, such as a mix of disciplines. It does not require a quota for each category.",
    "binary": "Favors each team's share of yes/no values being close to the block-wide share, adjusted for team size. Use consistent yes/no data.",
    "exceptions": "cannot_pair keeps students apart; force_team fixes a student's placement; prefer_pair encourages a pair without guaranteeing it.",
}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def parse_cols(text):
    """Parse a comma/newline separated list of column indices or names."""
    out = []
    for tok in str(text).replace("\n", ",").split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            out.append(int(tok))
        except ValueError:
            out.append(tok)
    return out


def parse_csv_list(text):
    """Parse a comma/newline separated list of values into strings."""
    return [t.strip() for t in str(text).replace("\n", ",").split(",") if t.strip()]


def parse_int_list(text, what):
    """Parse a comma separated list of integers."""
    try:
        return [int(t) for t in parse_csv_list(text)]
    except ValueError:
        raise ValueError(f"{what} must be comma-separated integers")


def parse_pairs(text, what):
    """Parse lines of 'column, weight' into [{'col': ..., 'weight': ...}]."""
    out = []
    for line in str(text).splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if not parts[0]:
            raise ValueError(f"{what}: empty line entry")
        weight = int(float(parts[1])) if len(parts) > 1 and parts[1] else 1
        out.append({"col": parts[0], "weight": weight})
    return out


def parse_blocks(text):
    """Parse lines of 'BLOCK_NAME: tut1, tut2, ...' into a dict."""
    blocks = {}
    for line in str(text).splitlines():
        line = line.strip()
        if not line:
            continue
        if ":" not in line:
            raise ValueError(
                f"Bad block line (expected 'NAME: tut1, tut2'): {line!r}"
            )
        name, rest = line.split(":", 1)
        blocks[name.strip()] = parse_csv_list(rest)
    return blocks


SETTINGS_FILE = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".config")) / "PraxisToolbox" / "settings.json"
LEGACY_SETTINGS_FILE = Path(ROOT) / "settings.json"


def load_settings():
    """Return saved field values; a missing or corrupt file yields {}."""
    source = SETTINGS_FILE if SETTINGS_FILE.exists() else LEGACY_SETTINGS_FILE
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    data = data if isinstance(data, dict) else {}
    # Never restore old plaintext credentials. Remove them from legacy settings too.
    for path in {source, LEGACY_SETTINGS_FILE}:
        try:
            legacy = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(legacy, dict) and "up_auth" in legacy:
                del legacy["up_auth"]
                atomic_write(path, lambda temp: temp.write_text(json.dumps(legacy, indent=2), encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {key: data[key] for key in ("up_course", "up_assign", "remember_api_key") if key in data}


def save_settings(values):
    """Persist non-secret fields; report failure without exposing credentials."""
    try:
        safe = {key: values[key] for key in ("up_course", "up_assign", "remember_api_key") if key in values}
        atomic_write(SETTINGS_FILE, lambda temp: temp.write_text(json.dumps(safe, indent=2), encoding="utf-8"))
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# Application
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Praxis Toolbox")
        root.geometry("920x660")
        root.minsize(760, 520)

        self.q = queue.Queue()
        self._busy = False
        self._run_buttons = []
        self._build_ui()
        self._restore_upload_fields()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_job = root.after(100, self._poll)
        root.bind("<Destroy>", self._stop_polling, add=True)

    # ------------------------------ UI ------------------------------------ #
    def _build_ui(self):
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=(8, 0))

        # Log console
        log_frame = ttk.Frame(self.root)
        log_frame.pack(fill="both", expand=False, padx=8, pady=8)
        self.log = tk.Text(log_frame, height=10, state="disabled", wrap="none")
        self.log.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(log_frame, command=self.log.yview)
        sb.pack(side="right", fill="y")
        self.log.configure(yscrollcommand=sb)

        self.tab_upload = self._tab_upload()
        self.tab_students = self._tab_students()
        self.tab_copy = self._tab_copy()
        self.tab_sort = self._tab_sort()
        self.tab_pdf2excel = self._tab_pdf2excel()
        self.tab_excel2pdf = self._tab_excel2pdf()
        self.tab_teams = self._tab_teams()
        self.seating = SeatingTab(self)

    def _new_tab(self, title):
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text=title)
        tab.columnconfigure(1, weight=1)
        return tab

    def _field(self, parent, row, label, var, browse=None, show=None):
        paired_check = getattr(parent, "_checks", {}).get(row)
        if paired_check is not None:
            paired_check.grid_configure(column=0)
        else:
            ttk.Label(parent, text=label).grid(
                row=row, column=0, sticky="w", padx=(0, 8), pady=4
            )
        e = ttk.Entry(parent, textvariable=var, width=62)
        if show:
            e.config(show=show)
        e.grid(row=row, column=1, sticky="we", padx=(0, 6), pady=4)
        if browse:
            ttk.Button(parent, text="Browse...", command=browse).grid(
                row=row, column=2, padx=(0, 0), pady=4
            )
        return e

    def _check(self, parent, row, label, var):
        check = ttk.Checkbutton(parent, text=label, variable=var)
        check.grid(row=row, column=1, sticky="w", pady=4)
        if not hasattr(parent, "_checks"):
            parent._checks = {}
        parent._checks[row] = check

    def _run_button(self, parent, fn):
        btn = ttk.Button(parent, text="Run", command=lambda: self._start_action(fn))
        btn.grid(row=99, column=1, sticky="we", pady=(14, 0))
        self._run_buttons.append(btn)
        return btn

    def _pick_file(self, var, title):
        p = filedialog.askopenfilename(title=title, parent=self.root)
        if p:
            var.set(p)

    def _pick_dir(self, var, title):
        p = filedialog.askdirectory(title=title, parent=self.root)
        if p:
            var.set(p)

    # ------------------- Settings persistence ----------------------- #
    def _upload_field_values(self):
        return {
            "up_course": self.up_course.get(),
            "up_assign": self.up_assign.get(),
            "remember_api_key": self.remember_api_key.get(),
        }

    def _restore_upload_fields(self):
        saved = load_settings()
        for key in ("up_course", "up_assign"):
            saved_value = saved.get(key)
            if isinstance(saved_value, str) and saved_value:
                getattr(self, key).set(saved_value)
        remember = saved.get("remember_api_key")
        if isinstance(remember, bool):
            self.remember_api_key.set(remember)
        if self.remember_api_key.get():
            try:
                self.up_auth.set(load_api_key(SETTINGS_FILE.with_name("api_key.dpapi")))
            except OSError as exc:
                self._queue_log(f"The saved API key could not be unlocked; please enter it again. {exc}")

    def _save_upload_fields(self, *, forget_key=False):
        errors = []
        if not save_settings(self._upload_field_values()):
            errors.append("Course/assignment IDs and preferences could not be saved.")
        try:
            legacy_key = SETTINGS_FILE.with_name("api_key.dpapi")
            if self.remember_api_key.get() or forget_key or legacy_key.exists():
                token = self.up_auth.get() if self.remember_api_key.get() else ""
                save_api_key(legacy_key, token)
        except OSError as exc:
            errors.append(f"The API key could not be saved or removed securely. An older saved key may still exist. {exc}")
        if errors:
            messagebox.showwarning("Settings not saved", "\n\n".join(errors), parent=self.root)

    def _remember_changed(self):
        # Unchecking immediately forgets the saved key, but keeps the current session usable.
        self._save_upload_fields(forget_key=True)

    def _on_close(self):
        if self._busy:
            messagebox.showinfo("Operation running", "Wait for the current operation to finish before closing.", parent=self.root)
            return
        self._save_upload_fields()
        self.root.destroy()

    # --------------------------- Tab builders --------------------------- #
    def _tab_upload(self):
        tab = self._new_tab("Quercus Upload")
        self.up_auth = tk.StringVar()
        self.up_course = tk.StringVar()
        self.remember_api_key = tk.BooleanVar(value=True)
        self.up_assign = tk.StringVar()
        self.up_grade = tk.StringVar()
        self.up_files_only = tk.BooleanVar(value=True)

        self._field(tab, 0, "Auth key", self.up_auth, show="*")
        self._field(tab, 1, "Course ID", self.up_course)
        self._field(tab, 2, "Assignment ID", self.up_assign)
        self._field(
            tab, 3, "Grade CSV", self.up_grade,
            browse=lambda: self._pick_file(self.up_grade, "Grade CSV"),
        )
        self._check(tab, 4, "Files only (no grades)", self.up_files_only)
        ttk.Label(tab, text="Additional upload paths (one per line):").grid(
            row=5, column=0, sticky="w", pady=(10, 0)
        )
        self.up_paths = tk.Text(tab, width=62, height=4)
        self.up_paths.grid(row=6, column=0, columnspan=3, sticky="we", pady=(0, 4))
        ttk.Checkbutton(tab, text="Remember API key securely in the system keyring",
                        variable=self.remember_api_key, command=self._remember_changed).grid(
                            row=7, column=0, columnspan=3, sticky="w", pady=4)
        self._run_button(tab, self._do_upload)
        return tab

    def _tab_students(self):
        tab = self._new_tab("Student List")
        self.st_auth = self.up_auth
        self.st_course = self.up_course
        self.st_outdir = tk.StringVar()
        self._field(tab, 0, "Auth key", self.st_auth, show="*")
        self._field(tab, 1, "Course ID", self.st_course)
        self._field(
            tab, 2, "Output folder", self.st_outdir,
            browse=lambda: self._pick_dir(self.st_outdir, "Output folder"),
        )
        ttk.Checkbutton(tab, text="Remember API key securely in the system keyring",
                        variable=self.remember_api_key, command=self._remember_changed).grid(
                            row=3, column=0, columnspan=3, sticky="w", pady=4)
        self._run_button(tab, self._do_students)
        return tab

    def _tab_copy(self):
        tab = self._new_tab("Copy & Rename")
        self.cp_students = tk.StringVar()
        self.cp_input = tk.StringVar()
        self.cp_outdir = tk.StringVar()
        self.cp_cols = tk.StringVar()
        self._field(
            tab, 0, "Student CSV", self.cp_students,
            browse=lambda: self._pick_file(self.cp_students, "Student CSV"),
        )
        self._field(
            tab, 1, "Input file to copy", self.cp_input,
            browse=lambda: self._pick_file(self.cp_input, "Input file"),
        )
        self._field(
            tab, 2, "Output folder", self.cp_outdir,
            browse=lambda: self._pick_dir(self.cp_outdir, "Output folder"),
        )
        self._field(tab, 3, "Name columns (idx or names)", self.cp_cols)
        self._run_button(tab, self._do_copy)
        return tab

    def _tab_sort(self):
        tab = self._new_tab("Sort Files")
        self.so_students = tk.StringVar()
        self.so_infolder = tk.StringVar()
        self.so_outdir = tk.StringVar()
        self.so_cols = tk.StringVar()
        self.so_move = tk.BooleanVar(value=False)
        self.so_idcol = tk.StringVar(value="0")
        self._field(
            tab, 0, "Student CSV", self.so_students,
            browse=lambda: self._pick_file(self.so_students, "Student CSV"),
        )
        self._field(
            tab, 1, "Input folder", self.so_infolder,
            browse=lambda: self._pick_dir(self.so_infolder, "Input folder"),
        )
        self._field(
            tab, 2, "Output folder", self.so_outdir,
            browse=lambda: self._pick_dir(self.so_outdir, "Output folder"),
        )
        self._field(tab, 3, "Sort columns (idx or names)", self.so_cols)
        self._field(tab, 4, "ID column index", self.so_idcol)
        self._check(tab, 5, "Move (not copy) files", self.so_move)
        self._run_button(tab, self._do_sort)
        return tab

    def _tab_pdf2excel(self):
        tab = self._new_tab("PDF -> Excel")
        self.pe_in = tk.StringVar()
        self.pe_out = tk.StringVar()
        self.pe_fields = tk.StringVar()
        self.pe_all = tk.BooleanVar(value=False)
        self._field(
            tab, 0, "Input folder (PDFs)", self.pe_in,
            browse=lambda: self._pick_dir(self.pe_in, "Input folder"),
        )
        self._field(
            tab, 1, "Output Excel", self.pe_out,
            browse=lambda: self._pick_save_excel(self.pe_out),
        )
        self._field(tab, 2, "Fields to extract (comma-sep)", self.pe_fields)
        self._check(tab, 3, "Include all fields (union)", self.pe_all)
        self._run_button(tab, self._do_pdf2excel)
        return tab

    def _tab_excel2pdf(self):
        tab = self._new_tab("Excel -> PDF")
        self.ef_template = tk.StringVar()
        self.ef_excel = tk.StringVar()
        self.ef_outdir = tk.StringVar()
        self._field(
            tab, 0, "Template PDF (fillable)", self.ef_template,
            browse=lambda: self._pick_file(self.ef_template, "Template PDF"),
        )
        self._field(
            tab, 1, "Excel file", self.ef_excel,
            browse=lambda: self._pick_file(self.ef_excel, "Excel file"),
        )
        self._field(
            tab, 2, "Output folder", self.ef_outdir,
            browse=lambda: self._pick_dir(self.ef_outdir, "Output folder"),
        )
        self._run_button(tab, self._do_excel2pdf)
        return tab

    def _section(self, parent, title):
        lf = ttk.LabelFrame(parent, text=title, padding=6)
        lf.pack(fill="x", pady=(0, 8))
        lf.columnconfigure(1, weight=1)
        return lf

    def _priority(self, parent, row, weight, enabled, description):
        ttk.Label(parent, text="Priority").grid(row=row, column=0, sticky="nw", pady=6)
        control = PriorityControl(parent, weight, self.tm_advanced, enabled, description)
        control.grid(row=row, column=1, columnspan=2, sticky="ew", pady=6)
        return control

    def _description(self, parent, row, text):
        label = ttk.Label(parent, text=text, wraplength=620, justify="left")
        label.grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 10))
        return label

    def _tab_teams(self):
        tab = self._new_tab("Team Builder")

        # Scrollable options area
        canvas = tk.Canvas(tab)
        vsb = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(canvas)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
        inner.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        inner.columnconfigure(0, weight=1)

        # ---------------- variables ---------------- #
        self.tm_input = tk.StringVar()
        self.tm_sheet = tk.StringVar()
        self.tm_output = tk.StringVar()
        self.tm_idcol = tk.StringVar(value="UTORid")
        self.tm_fallback_id = tk.StringVar(value="Email Address")
        self.tm_namecols = tk.StringVar(value="Preferred Name, Given Name")
        self.tm_tutorial_col = tk.StringVar(value="Tutorial")
        self.tm_maxtime = tk.StringVar(value="120")
        self.tm_workers = tk.StringVar(value="8")
        self.tm_sizes = tk.StringVar(value="4, 5")
        self.tm_norepeat = tk.BooleanVar(value=True)
        self.tm_prev_team = tk.StringVar(value="Team")
        self.tm_commute = tk.BooleanVar(value=True)
        self.tm_commute_col = tk.StringVar(value="Commute")
        self.tm_long_vals = tk.StringVar(value="60-90min, >90min")
        self.tm_support_vals = tk.StringVar(value="30-60min, 60-90min, >90min")
        self.tm_gender = tk.BooleanVar(value=True)
        self.tm_gender_col = tk.StringVar(value="Gender")
        self.tm_female_vals = tk.StringVar(value="F, Female, Woman, Non-binary")
        self.tm_offcampus = tk.BooleanVar(value=True)
        self.tm_oncampus_col = tk.StringVar(value="On Campus")
        self.tm_band = tk.BooleanVar(value=True)
        self.tm_band_col = tk.StringVar(value="BAND")
        self.tm_band_low = tk.StringVar(value="0, 1")
        self.tm_band_req = tk.StringVar(value="3")
        self.tm_res = tk.BooleanVar(value=True)
        self.tm_res_oncamp = tk.StringVar(value="On Campus")
        self.tm_res_col = tk.StringVar(value="Residence")
        self.tm_res_w = tk.StringVar(value="4")
        self.tm_comm = tk.BooleanVar(value=True)
        self.tm_comm_oncamp = tk.StringVar(value="On Campus")
        self.tm_comm_col = tk.StringVar(value="Commute")
        self.tm_comm_cats = tk.StringVar(value="0-30min, 30-60min, 60-90min, >90min")
        self.tm_comm_w = tk.StringVar(value="8")
        self.tm_mand = tk.BooleanVar(value=True)
        self.tm_mand_band = tk.StringVar(value="BAND")
        self.tm_mand_band1 = tk.StringVar(value="1")
        self.tm_mand_col = tk.StringVar(value="Mandarin")
        self.tm_mand_val = tk.StringVar(value="comfortable")
        self.tm_mand_w = tk.StringVar(value="8")
        self.tm_p1 = tk.BooleanVar(value=True)
        self.tm_p1_col = tk.StringVar(value="P1 Grade")
        self.tm_p1_edges = tk.StringVar(value="0, 60, 70, 80, 90, 101")
        self.tm_p1_labels = tk.StringVar(value="<60, 60-69, 70-79, 80-89, 90-100")
        self.tm_p1_w = tk.StringVar(value="4")
        self.tm_p1_out = tk.StringVar(value="P1_Grade_Bucket")
        self.tm_ex = tk.BooleanVar(value=False)
        self.tm_ex_path = tk.StringVar()
        self.tm_ex_w = tk.StringVar(value="4")
        self.tm_advanced = tk.BooleanVar(value=False)

        # ---------------- sections ---------------- #
        sec = self._section(inner, "Input & Output")
        self._field(
            sec, 0, "Student Excel", self.tm_input,
            browse=lambda: self._pick_file(self.tm_input, "Student Excel"),
        )
        self._field(sec, 1, "Sheet name (blank = first)", self.tm_sheet)
        self._field(
            sec, 2, "Output Excel", self.tm_output,
            browse=lambda: self._pick_save_excel(self.tm_output),
        )

        sec = self._section(inner, "Columns")
        self._field(sec, 0, "ID column", self.tm_idcol)
        self._field(sec, 1, "Fallback ID column", self.tm_fallback_id)
        self._field(sec, 2, "Name columns priority (comma-sep)", self.tm_namecols)

        sec = self._section(inner, "Blocks (one per line: NAME: tut1, tut2)")
        self._field(sec, 0, "Tutorial column", self.tm_tutorial_col)
        self.tm_blocks = tk.Text(sec, width=62, height=4)
        self.tm_blocks.insert(
            "1.0",
            "BLOCK_A: TUT0101, TUT0102, TUT0103\n"
            "BLOCK_B: TUT0104, TUT0105, TUT0106\n"
            "BLOCK_C: TUT0107, TUT0108, TUT0109\n"
            "BLOCK_D: TUT0110, TUT0111, TUT0112",
        )
        self.tm_blocks.grid(row=1, column=0, columnspan=3, sticky="we", pady=4)
        self._description(sec, 2, TEAM_HELP["blocks"])

        sec = self._section(inner, "Solver")
        self._field(sec, 0, "Max time (seconds)", self.tm_maxtime)
        self._field(sec, 1, "Worker threads", self.tm_workers)
        self._field(sec, 2, "Team sizes allowed", self.tm_sizes)
        self._description(sec, 3, TEAM_HELP["sizes"])

        sec = self._section(inner, "Constraints — mandatory when enabled")
        self._check(sec, 0, "No repeat teammates", self.tm_norepeat)
        self._field(sec, 0, "  Previous-team column", self.tm_prev_team)
        self._description(sec, 1, TEAM_HELP["no_repeat"])
        self._check(sec, 2, "Commute support for long commuters", self.tm_commute)
        self._field(sec, 2, "  Commute column", self.tm_commute_col)
        self._field(sec, 3, "  Long-commute values (comma-sep)", self.tm_long_vals)
        self._field(sec, 4, "  Support values (comma-sep)", self.tm_support_vals)
        self._description(sec, 5, TEAM_HELP["commute_support"])
        self._check(sec, 6, "Gender rule (not exactly one female)", self.tm_gender)
        self._field(sec, 6, "  Gender column", self.tm_gender_col)
        self._field(sec, 7, "  Female values (comma-sep)", self.tm_female_vals)
        self._description(sec, 8, TEAM_HELP["gender"])
        self._check(sec, 9, "No single off-campus member", self.tm_offcampus)
        self._field(sec, 9, "  On-campus column", self.tm_oncampus_col)
        self._description(sec, 10, TEAM_HELP["off_campus"])
        self._check(sec, 11, "Band pairing rule", self.tm_band)
        self._field(sec, 11, "  Band column", self.tm_band_col)
        self._field(sec, 12, "  Low band values (comma-sep)", self.tm_band_low)
        self._field(sec, 13, "  Required value for others", self.tm_band_req)
        self._description(sec, 14, TEAM_HELP["band"])

        help_section = self._section(inner, "Priorities: guide tradeoffs, not guarantees")
        ttk.Label(help_section, wraplength=640, text=(
            "Higher priority gives an objective more influence when preferences conflict. "
            "Scores are normalized per block to reduce differences in their raw scales. "
            "Hard constraints always apply. Priority is not a percentage or a promise."
        )).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Checkbutton(help_section, text="Advanced: show/edit numeric weights", variable=self.tm_advanced).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=4)

        sec = self._section(inner, "Objectives (soft)")
        self._check(sec, 0, "On-campus residence match", self.tm_res)
        self._field(sec, 0, "  On-campus column", self.tm_res_oncamp)
        self._field(sec, 1, "  Residence column", self.tm_res_col)
        self._priority(sec, 2, self.tm_res_w, self.tm_res,
                       TEAM_HELP["residence"])
        self._check(sec, 3, "Off-campus commute match", self.tm_comm)
        self._field(sec, 3, "  On-campus column", self.tm_comm_oncamp)
        self._field(sec, 4, "  Commute column", self.tm_comm_col)
        self._field(sec, 5, "  Categories (comma-sep)", self.tm_comm_cats)
        self._priority(sec, 6, self.tm_comm_w, self.tm_comm,
                       TEAM_HELP["commute_match"])
        self._check(sec, 7, "Band-1 Mandarin comfortable pair", self.tm_mand)
        self._field(sec, 7, "  Band column", self.tm_mand_band)
        self._field(sec, 8, "  Band-1 value", self.tm_mand_band1)
        self._field(sec, 9, "  Mandarin column", self.tm_mand_col)
        self._field(sec, 10, "  Comfortable value", self.tm_mand_val)
        self._priority(sec, 11, self.tm_mand_w, self.tm_mand,
                       TEAM_HELP["mandarin"])
        self._check(sec, 12, "P1 grade spread", self.tm_p1)
        self._field(sec, 12, "  Grade column", self.tm_p1_col)
        self._field(sec, 13, "  Bucket edges (comma-sep)", self.tm_p1_edges)
        self._field(sec, 14, "  Bucket labels (comma-sep)", self.tm_p1_labels)
        self._priority(sec, 15, self.tm_p1_w, self.tm_p1,
                       TEAM_HELP["grade_spread"])
        self._field(sec, 16, "  Output bucket column", self.tm_p1_out)
        sec = self._section(inner, "Categorical spread — column and priority")
        self.tm_cat = ObjectiveList(sec, self.tm_advanced, [("HPILSA", 4), ("BB", 4), ("Pronouns", 1)],
                                    TEAM_HELP["categorical"])
        self.tm_cat.grid(row=0, column=0, columnspan=3, sticky="ew")
        sec = self._section(inner, "Binary balance — column and priority")
        self.tm_bin = ObjectiveList(sec, self.tm_advanced, [("On Campus", 1)],
                                    TEAM_HELP["binary"])
        self.tm_bin.grid(row=0, column=0, columnspan=3, sticky="ew")

        sec = self._section(inner, "Custom constraints and objectives")
        ttk.Label(sec, text="Add per-team rules using a column from the selected workbook/sheet. Blank cells must be filled first.",
                  wraplength=640).grid(row=0, column=0, columnspan=3, sticky="w")
        self.tm_columns_status = tk.StringVar(value="Load columns to populate the dropdowns, or type a column name.")
        load = ttk.Button(sec, text="Load Excel columns", command=lambda: self._start_action(self._load_team_columns))
        load.grid(row=1, column=0, sticky="w", pady=4)
        self._run_buttons.append(load)
        ttk.Label(sec, textvariable=self.tm_columns_status, wraplength=450).grid(row=1, column=1, columnspan=2, sticky="w")
        self.tm_custom = CustomRulesEditor(sec, self.tm_advanced)
        self.tm_custom.grid(row=2, column=0, columnspan=3, sticky="ew")
        def clear_columns(*_):
            self.tm_custom.set_columns([])
            self.tm_columns_status.set("Workbook/sheet changed. Load columns again, or type names.")
        self.tm_input.trace_add("write", clear_columns)
        self.tm_sheet.trace_add("write", clear_columns)

        sec = self._section(inner, "Exceptions")
        self._check(sec, 0, "Use exceptions CSV", self.tm_ex)
        self._field(
            sec, 0, "  Exceptions CSV", self.tm_ex_path,
            browse=lambda: self._pick_file(self.tm_ex_path, "Exceptions CSV"),
        )
        self._description(sec, 1, TEAM_HELP["exceptions"])
        self._priority(sec, 2, self.tm_ex_w, self.tm_ex,
                       "Favors prefer_pair requests; CSV weights rank pairs (blank = 1). cannot_pair and force_team remain mandatory at every priority.")

        btn = ttk.Button(tab, text="Run", command=lambda: self._start_action(self._do_teams))
        btn.pack(fill="x", pady=(8, 0))
        self._run_buttons.append(btn)
        return tab

    def _pick_save_excel(self, var, title="Output Excel"):
        p = filedialog.asksaveasfilename(
            title=title,
            parent=self.root,
            defaultextension=".xlsx",
            filetypes=[("Excel files", "*.xlsx"), ("All files", "*.*")],
        )
        if p:
            var.set(p)

    # --------------------------- Actions -------------------------------- #
    def _load_team_columns(self):
        path = self._required(self.tm_input.get(), "Student Excel")
        sheet = self.tm_sheet.get().strip()
        try:
            sheet_name = int(sheet) if sheet else 0
        except ValueError:
            sheet_name = sheet
        def job():
            columns = list(pd.read_excel(path, sheet_name=sheet_name, nrows=0).columns)
            if any(not isinstance(col, str) for col in columns):
                raise ValueError("Workbook column headers must be text.")
            self.q.put(("team_columns", (path, sheet, columns)))
        self._run(job)

    def _teams_config(self):
        """Build the team-builder config dict from the GUI options."""
        sheet = self.tm_sheet.get().strip()
        try:
            sheet_name = int(sheet) if sheet else 0
        except ValueError:
            sheet_name = sheet
        p1_edges = parse_int_list(self.tm_p1_edges.get(), "Bucket edges") if self.tm_p1.get() else []
        p1_labels = parse_csv_list(self.tm_p1_labels.get()) if self.tm_p1.get() else []
        if self.tm_p1.get() and len(p1_edges) != len(p1_labels) + 1:
            raise ValueError(
                f"Bucket edges ({len(p1_edges)}) must be labels ({len(p1_labels)}) + 1"
            )
        cfg = {
            "input_excel": self.tm_input.get().strip(),
            "sheet_name": sheet_name,
            "output_excel": self.tm_output.get().strip() or "team_assignments.xlsx",
            "id_col": self.tm_idcol.get().strip() or "UTORid",
            "fallback_id_col": self.tm_fallback_id.get().strip() or None,
            "name_cols_priority": parse_csv_list(self.tm_namecols.get())
            or ["Preferred Name", "Given Name"],
            "block_cols": ["SOLVER_BLOCK"],
            "solver_max_time_seconds": int(self.tm_maxtime.get() or 120),
            "solver_num_workers": int(self.tm_workers.get() or 8),
            "normalize_objectives": True,
            "custom_rules": self.tm_custom.values(),
            "constraints": {
                "team_sizes_allowed": parse_int_list(self.tm_sizes.get(), "Team sizes"),
                "no_repeat_teammates": {
                    "enabled": self.tm_norepeat.get(),
                    "prev_team_col": self.tm_prev_team.get().strip() or "Team",
                },
                "commute_support_for_long_commuters": {
                    "enabled": self.tm_commute.get(),
                    "commute_col": self.tm_commute_col.get().strip() or "Commute",
                    "long_values": parse_csv_list(self.tm_long_vals.get()),
                    "support_values": parse_csv_list(self.tm_support_vals.get()),
                },
                "gender_constraint": {
                    "enabled": self.tm_gender.get(),
                    "gender_col": self.tm_gender_col.get().strip() or "Gender",
                    "female_values": parse_csv_list(self.tm_female_vals.get()),
                    "rule": "not_exactly_one_female",
                },
                "no_single_off_campus_member": {
                    "enabled": self.tm_offcampus.get(),
                    "on_campus_col": self.tm_oncampus_col.get().strip() or "On Campus",
                },
                "band_pairing_rule": {
                    "enabled": self.tm_band.get(),
                    "band_col": self.tm_band_col.get().strip() or "BAND",
                    "low_values": parse_int_list(self.tm_band_low.get(), "Low band values"),
                    "required_value_for_others": int(self.tm_band_req.get() or 3),
                },
            },
            "objectives": {
                "on_campus_residence_match": {
                    "enabled": self.tm_res.get(),
                    "on_campus_col": self.tm_res_oncamp.get().strip() or "On Campus",
                    "residence_col": self.tm_res_col.get().strip() or "Residence",
                    "weight": weight_value(self.tm_res_w.get()) if self.tm_res.get() else 0,
                },
                "off_campus_commute_match": {
                    "enabled": self.tm_comm.get(),
                    "on_campus_col": self.tm_comm_oncamp.get().strip() or "On Campus",
                    "commute_col": self.tm_comm_col.get().strip() or "Commute",
                    "categories": parse_csv_list(self.tm_comm_cats.get()),
                    "weight": weight_value(self.tm_comm_w.get()) if self.tm_comm.get() else 0,
                },
                "band1_mandarin_comfortable_pair": {
                    "enabled": self.tm_mand.get(),
                    "band_col": self.tm_mand_band.get().strip() or "BAND",
                    "band1_value": int(self.tm_mand_band1.get() or 1),
                    "mandarin_col": self.tm_mand_col.get().strip() or "Mandarin",
                    "comfortable_value": self.tm_mand_val.get().strip() or "comfortable",
                    "weight": weight_value(self.tm_mand_w.get()) if self.tm_mand.get() else 0,
                },
                "p1_grade_spread": {
                    "enabled": self.tm_p1.get(),
                    "grade_col": self.tm_p1_col.get().strip() or "P1 Grade",
                    "bucket_edges": p1_edges,
                    "bucket_labels": p1_labels,
                    "weight": weight_value(self.tm_p1_w.get()) if self.tm_p1.get() else 0,
                    "output_bucket_col": self.tm_p1_out.get().strip() or "P1_Grade_Bucket",
                },
                "categorical_spread": self.tm_cat.values(),
                "binary_balance": self.tm_bin.values(),
            },
            "exceptions": {
                "enabled": self.tm_ex.get(),
                "csv_path": self.tm_ex_path.get().strip(),
                "prefer_pair_default_weight": 1,
                "prefer_pair_weight": weight_value(self.tm_ex_w.get()) if self.tm_ex.get() else 0,
            },
        }
        blocks = parse_blocks(self.tm_blocks.get("1.0", "end"))
        if blocks:
            cfg["block_definition"] = {
                "type": "explicit_tutorial_sets",
                "tutorial_col": self.tm_tutorial_col.get().strip() or "Tutorial",
                "blocks": blocks,
            }
        return cfg

    def _do_teams(self):
        try:
            cfg = self._teams_config()
        except ValueError as e:
            messagebox.showerror("Team Builder", str(e))
            return
        if not cfg["input_excel"]:
            messagebox.showerror("Team Builder", "Pick a student Excel file first.")
            return

        def job():
            team_builder.run(cfg, log=self._queue_log, confirm_overwrite=self._confirm_overwrite)

        self._run(job)

    # --------------------------- Actions -------------------------------- #
    def _do_upload(self):
        paths = [
            Path(p.strip())
            for p in self.up_paths.get("1.0", "end").splitlines()
            if p.strip()
        ]
        self._save_upload_fields()
        course_id = self._required(self.up_course.get(), "Course ID")
        token = self._required(self.up_auth.get(), "Auth key")
        assignment_id = self._required(self.up_assign.get(), "Assignment ID")
        grade_csv = self._required(self.up_grade.get(), "Grade CSV")
        files_only = self.up_files_only.get()

        def job():
            course = QuercusCourse(course_id, token)
            plan = course.prepare_upload(assignment_id, grade_csv, files_only, paths)
            if self._ask("Confirm Quercus upload", plan.summary()):
                course.execute_upload(plan, confirmed=True, log=self._queue_log)
            else:
                self._queue_log("Upload cancelled; no changes made.")

        self._run(job)

    def _do_students(self):
        self._save_upload_fields()
        course_id = self._required(self.st_course.get(), "Course ID")
        token = self._required(self.st_auth.get(), "Auth key")
        outdir = Path(self._required(self.st_outdir.get(), "Output folder"))
        def job():
            course = QuercusCourse(course_id, token)
            df = course.generate_student_dataframe(log=self._queue_log)
            out = outdir / f"{course_id}_student_list.csv"
            check_outputs([out], confirm_overwrite=self._confirm_overwrite)
            atomic_write(out, lambda temp: df.to_csv(temp, index=False))
            self._queue_log(f"Saved {len(df)} students to {out}")

        self._run(job)

    def _do_copy(self):
        students = Path(self._required(self.cp_students.get(), "Student CSV"))
        source = Path(self._required(self.cp_input.get(), "Input file"))
        outdir = Path(self._required(self.cp_outdir.get(), "Output folder"))
        columns = parse_cols(self.cp_cols.get())
        def job():
            copy_rename(
                students, source, outdir, columns,
                confirm_overwrite=self._confirm_overwrite, log=self._queue_log,
            )

        self._run(job)

    def _do_sort(self):
        students = Path(self._required(self.so_students.get(), "Student CSV"))
        infolder = Path(self._required(self.so_infolder.get(), "Input folder"))
        outdir = Path(self._required(self.so_outdir.get(), "Output folder"))
        columns = parse_cols(self.so_cols.get())
        move = self.so_move.get()
        id_col = int(self.so_idcol.get() or 0)
        if move and not messagebox.askyesno("Move student files", "Source files will be removed after copying successfully. Continue?", parent=self.root):
            return
        def job():
            filesorter(
                students, infolder, columns, outdir, move, id_col,
                confirm_overwrite=self._confirm_overwrite, log=self._queue_log,
            )

        self._run(job)

    def _do_pdf2excel(self):
        source = self._required(self.pe_in.get(), "Input folder")
        out = self.pe_out.get().strip() or "pdf_form_data.xlsx"
        fields = parse_csv_list(self.pe_fields.get())
        include_all = self.pe_all.get()
        def job():
            pdf_files = pdf_extractor.collect_pdf_files(source)
            if not pdf_files:
                self._queue_log("No PDF files found.")
                return
            rows = pdf_extractor.build_output_rows(
                pdf_files=pdf_files,
                fields_to_extract=fields,
                include_all_fields=include_all, log=self._queue_log,
            )
            check_outputs([out], confirm_overwrite=self._confirm_overwrite, inputs=pdf_files)
            atomic_write(out, lambda temp: pdf_extractor.write_workbook(temp, rows))
            self._queue_log(f"Saved {len(rows)} PDF records to {out}")

        self._run(job)

    def _do_excel2pdf(self):
        template = self._required(self.ef_template.get(), "Template PDF")
        excel = self._required(self.ef_excel.get(), "Excel file")
        outdir = self._required(self.ef_outdir.get(), "Output folder")
        def job():
            pdf_filler.run(
                template, excel, outdir, log=self._queue_log,
                confirm_overwrite=self._confirm_overwrite,
            )

        self._run(job)

    # --------------------------- Runner --------------------------------- #
    @staticmethod
    def _required(value, label):
        value = value.strip()
        if not value:
            raise ValueError(f"{label} is required.")
        return value

    def _start_action(self, fn):
        if self._busy:
            return
        try:
            fn()  # Capture all Tk variables on the UI thread, before launching work.
        except (ValueError, OSError) as exc:
            messagebox.showerror("Invalid input", str(exc), parent=self.root)

    def _queue_log(self, message):
        self.q.put(("log", str(message) + "\n"))

    def _ask(self, title, message):
        # Only the main thread may display dialogs. The worker waits for its answer.
        future = Future()
        self.q.put(("ask", (title, message, future)))
        return future.result()

    def _confirm_overwrite(self, paths):
        preview = "\n".join(str(p) for p in paths[:5])
        return self._ask("Confirm overwrite", f"Replace {len(paths)} existing file(s)?\n\n{preview}")

    def _run(self, fn):
        if self._busy:
            return
        self._busy = True
        for btn in self._run_buttons:
            btn.configure(state="disabled")
        def worker():
            self._queue_log("\n" + "=" * 70)
            try:
                fn()
            except Exception:
                self._queue_log("ERROR:\n" + traceback.format_exc())
            finally:
                self.q.put(("done", None))

        threading.Thread(target=worker, daemon=False).start()

    def _log(self, msg):
        self.log.configure(state="normal")
        self.log.insert("end", msg)
        self.log.see("end")
        self.log.configure(state="disabled")

    def _drain(self):
        try:
            for _ in range(200):
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "ask":
                    title, message, future = payload
                    try:
                        future.set_result(messagebox.askyesno(title, message, parent=self.root))
                    except Exception as exc:
                        future.set_exception(exc)
                elif kind == "done":
                    self._busy = False
                    for btn in self._run_buttons:
                        btn.configure(state="normal")
                elif kind == "seating_loaded":
                    self.seating.loaded(*payload)
                elif kind == "seating_plan":
                    self.seating.planned(payload)
                elif kind == "team_columns":
                    path, sheet, columns = payload
                    if path == self.tm_input.get().strip() and sheet == self.tm_sheet.get().strip():
                        self.tm_custom.set_columns(columns)
                        self.tm_columns_status.set(f"{len(columns)} columns loaded from the selected sheet.")
        except queue.Empty:
            pass

    def _poll(self):
        self._drain()
        self._poll_job = self.root.after(100, self._poll)

    def _stop_polling(self, event):
        if event.widget is self.root and self._poll_job is not None:
            try:
                self.root.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("clam")
    except tk.TclError:
        pass
    app = App(root)
    if len(sys.argv) == 3 and sys.argv[1] == "--smoke-test":
        from core import seating_planner

        room = seating_planner.load_room(seating_planner.DEFAULT_ROOM)
        team = seating_planner.Team("Smoke test", 4)
        (placement,) = seating_planner.assign(room, (team,), {})
        if placement.main is None:
            raise RuntimeError("The packaged seating planner could not assign a table.")
        app.notebook.select(app.seating.frame)
        root.after(250, root.quit)
        root.mainloop()
        if not app.seating.frame.winfo_viewable():
            raise RuntimeError("The packaged Seating Planner window did not open.")
        root.destroy()
        Path(sys.argv[2]).write_text("Praxis Toolbox launched successfully\n", encoding="utf-8")
        return
    root.mainloop()


if __name__ == "__main__":
    main()
