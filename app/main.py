"""Praxis Toolbox - a single GUI for the Praxis teaching tools.

Tools wrapped (original logic is kept verbatim in `src/` and `core/`):
  1. Quercus Upload grades/files
  2. Quercus Download student list
  3. Copy & rename an input file per student
  4. Sort files into per-student folders
  5. PDF form data -> Excel
  6. Excel -> prefilled rubric PDFs
  7. MILP team builder

Run from the project root with:  python app/main.py
"""

import os
import json
import sys
import queue
import threading
import traceback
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


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
class _StdoutWriter:
    """File-like object that forwards every line to a queue for the GUI."""

    def __init__(self, q):
        self.q = q

    def write(self, s):
        if s:
            self.q.put(s)

    def flush(self):
        pass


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


SETTINGS_FILE = Path(ROOT) / "settings.json"


def load_settings():
    """Return saved field values; a missing or corrupt file yields {}."""
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(values):
    """Best-effort persistence of field values to settings.json."""
    try:
        SETTINGS_FILE.write_text(
            json.dumps(values, indent=2), encoding="utf-8"
        )
    except OSError:
        pass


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
        self._build_ui()
        self._restore_upload_fields()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(100, self._poll)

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

    def _new_tab(self, title):
        tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(tab, text=title)
        tab.columnconfigure(1, weight=1)
        return tab

    def _field(self, parent, row, label, var, browse=None, show=None):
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
        ttk.Checkbutton(parent, text=label, variable=var).grid(
            row=row, column=1, sticky="w", pady=4
        )

    def _run_button(self, parent, fn):
        btn = ttk.Button(parent, text="Run", command=lambda: self._run(fn))
        btn.grid(row=99, column=1, sticky="we", pady=(14, 0))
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
            "up_auth": self.up_auth.get(),
            "up_course": self.up_course.get(),
            "up_assign": self.up_assign.get(),
        }

    def _restore_upload_fields(self):
        saved = load_settings()
        for key in self._upload_field_values():
            saved_value = saved.get(key)
            if isinstance(saved_value, str) and saved_value:
                getattr(self, key).set(saved_value)

    def _save_upload_fields(self):
        save_settings(self._upload_field_values())

    def _on_close(self):
        self._save_upload_fields()
        self.root.destroy()

    # --------------------------- Tab builders --------------------------- #
    def _tab_upload(self):
        tab = self._new_tab("Quercus Upload")
        self.up_auth = tk.StringVar()
        self.up_course = tk.StringVar()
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
        self._run_button(tab, self._do_upload)
        return tab

    def _tab_students(self):
        tab = self._new_tab("Student List")
        self.st_auth = tk.StringVar()
        self.st_course = tk.StringVar()
        self.st_outdir = tk.StringVar()
        self._field(tab, 0, "Auth key", self.st_auth, show="*")
        self._field(tab, 1, "Course ID", self.st_course)
        self._field(
            tab, 2, "Output folder", self.st_outdir,
            browse=lambda: self._pick_dir(self.st_outdir, "Output folder"),
        )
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
            browse=lambda: self._pick_file(self.pe_out, "Output Excel"),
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
        self.tm_res_w = tk.StringVar(value="6")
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
        self.tm_p1_w = tk.StringVar(value="6")
        self.tm_p1_out = tk.StringVar(value="P1_Grade_Bucket")
        self.tm_ex = tk.BooleanVar(value=True)
        self.tm_ex_path = tk.StringVar()
        self.tm_ex_w = tk.StringVar(value="3")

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

        sec = self._section(inner, "Solver")
        self._field(sec, 0, "Max time (seconds)", self.tm_maxtime)
        self._field(sec, 1, "Worker threads", self.tm_workers)
        self._field(sec, 2, "Team sizes allowed", self.tm_sizes)

        sec = self._section(inner, "Constraints")
        self._check(sec, 0, "No repeat teammates", self.tm_norepeat)
        self._field(sec, 0, "  Previous-team column", self.tm_prev_team)
        self._check(sec, 1, "Commute support for long commuters", self.tm_commute)
        self._field(sec, 1, "  Commute column", self.tm_commute_col)
        self._field(sec, 2, "  Long-commute values (comma-sep)", self.tm_long_vals)
        self._field(sec, 3, "  Support values (comma-sep)", self.tm_support_vals)
        self._check(sec, 4, "Gender rule (not exactly one female)", self.tm_gender)
        self._field(sec, 4, "  Gender column", self.tm_gender_col)
        self._field(sec, 5, "  Female values (comma-sep)", self.tm_female_vals)
        self._check(sec, 6, "No single off-campus member", self.tm_offcampus)
        self._field(sec, 6, "  On-campus column", self.tm_oncampus_col)
        self._check(sec, 7, "Band pairing rule", self.tm_band)
        self._field(sec, 7, "  Band column", self.tm_band_col)
        self._field(sec, 8, "  Low band values (comma-sep)", self.tm_band_low)
        self._field(sec, 9, "  Required value for others", self.tm_band_req)

        sec = self._section(inner, "Objectives (soft)")
        self._check(sec, 0, "On-campus residence match", self.tm_res)
        self._field(sec, 0, "  On-campus column", self.tm_res_oncamp)
        self._field(sec, 1, "  Residence column", self.tm_res_col)
        self._field(sec, 2, "  Weight", self.tm_res_w)
        self._check(sec, 3, "Off-campus commute match", self.tm_comm)
        self._field(sec, 3, "  On-campus column", self.tm_comm_oncamp)
        self._field(sec, 4, "  Commute column", self.tm_comm_col)
        self._field(sec, 5, "  Categories (comma-sep)", self.tm_comm_cats)
        self._field(sec, 6, "  Weight", self.tm_comm_w)
        self._check(sec, 7, "Band-1 Mandarin comfortable pair", self.tm_mand)
        self._field(sec, 7, "  Band column", self.tm_mand_band)
        self._field(sec, 8, "  Band-1 value", self.tm_mand_band1)
        self._field(sec, 9, "  Mandarin column", self.tm_mand_col)
        self._field(sec, 10, "  Comfortable value", self.tm_mand_val)
        self._field(sec, 11, "  Weight", self.tm_mand_w)
        self._check(sec, 12, "P1 grade spread", self.tm_p1)
        self._field(sec, 12, "  Grade column", self.tm_p1_col)
        self._field(sec, 13, "  Bucket edges (comma-sep)", self.tm_p1_edges)
        self._field(sec, 14, "  Bucket labels (comma-sep)", self.tm_p1_labels)
        self._field(sec, 15, "  Weight", self.tm_p1_w)
        self._field(sec, 16, "  Output bucket column", self.tm_p1_out)
        ttk.Label(sec, text="Categorical spread (one 'column, weight' per line):").grid(
            row=17, column=0, columnspan=3, sticky="w", pady=(10, 0)
        )
        self.tm_cat = tk.Text(sec, width=62, height=3)
        self.tm_cat.insert("1.0", "HPILSA, 4\nBB, 4\nPronouns, 1")
        self.tm_cat.grid(row=18, column=0, columnspan=3, sticky="we", pady=(0, 4))
        ttk.Label(sec, text="Binary balance (one 'column, weight' per line):").grid(
            row=19, column=0, columnspan=3, sticky="w", pady=(4, 0)
        )
        self.tm_bin = tk.Text(sec, width=62, height=2)
        self.tm_bin.insert("1.0", "On Campus, 1")
        self.tm_bin.grid(row=20, column=0, columnspan=3, sticky="we", pady=(0, 4))

        sec = self._section(inner, "Exceptions")
        self._check(sec, 0, "Use exceptions CSV", self.tm_ex)
        self._field(
            sec, 0, "  Exceptions CSV", self.tm_ex_path,
            browse=lambda: self._pick_file(self.tm_ex_path, "Exceptions CSV"),
        )
        self._field(sec, 1, "  Default prefer-pair weight", self.tm_ex_w)

        ttk.Button(tab, text="Run", command=self._do_teams).pack(
            fill="x", pady=(8, 0)
        )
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
    def _teams_config(self):
        """Build the team-builder config dict from the GUI options."""
        sheet = self.tm_sheet.get().strip()
        try:
            sheet_name = int(sheet) if sheet else 0
        except ValueError:
            sheet_name = sheet
        p1_edges = parse_int_list(self.tm_p1_edges.get(), "Bucket edges")
        p1_labels = parse_csv_list(self.tm_p1_labels.get())
        if len(p1_edges) != len(p1_labels) + 1:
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
                    "weight": int(self.tm_res_w.get() or 6),
                },
                "off_campus_commute_match": {
                    "enabled": self.tm_comm.get(),
                    "on_campus_col": self.tm_comm_oncamp.get().strip() or "On Campus",
                    "commute_col": self.tm_comm_col.get().strip() or "Commute",
                    "categories": parse_csv_list(self.tm_comm_cats.get()),
                    "weight": int(self.tm_comm_w.get() or 8),
                },
                "band1_mandarin_comfortable_pair": {
                    "enabled": self.tm_mand.get(),
                    "band_col": self.tm_mand_band.get().strip() or "BAND",
                    "band1_value": int(self.tm_mand_band1.get() or 1),
                    "mandarin_col": self.tm_mand_col.get().strip() or "Mandarin",
                    "comfortable_value": self.tm_mand_val.get().strip() or "comfortable",
                    "weight": int(self.tm_mand_w.get() or 8),
                },
                "p1_grade_spread": {
                    "enabled": self.tm_p1.get(),
                    "grade_col": self.tm_p1_col.get().strip() or "P1 Grade",
                    "bucket_edges": p1_edges,
                    "bucket_labels": p1_labels,
                    "weight": int(self.tm_p1_w.get() or 6),
                    "output_bucket_col": self.tm_p1_out.get().strip() or "P1_Grade_Bucket",
                },
                "categorical_spread": parse_pairs(self.tm_cat.get("1.0", "end"), "Categorical spread"),
                "binary_balance": parse_pairs(self.tm_bin.get("1.0", "end"), "Binary balance"),
            },
            "exceptions": {
                "enabled": self.tm_ex.get(),
                "csv_path": self.tm_ex_path.get().strip(),
                "prefer_pair_default_weight": int(self.tm_ex_w.get() or 3),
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
            team_builder.run(cfg)

        self._run(job)

    # --------------------------- Actions -------------------------------- #
    def _do_upload(self):
        paths = [
            Path(p.strip())
            for p in self.up_paths.get("1.0", "end").splitlines()
            if p.strip()
        ]
        self._save_upload_fields()

        def job():
            course = QuercusCourse(self.up_course.get(), self.up_auth.get())
            course.upload_grades(
                self.up_assign.get(),
                Path(self.up_grade.get()),
                self.up_files_only.get(),
                paths,
            )
            print("Upload complete.")

        self._run(job)

    def _do_students(self):
        def job():
            course = QuercusCourse(self.st_course.get(), self.st_auth.get())
            df = course.generate_student_dataframe()
            outdir = Path(self.st_outdir.get())
            outdir.mkdir(parents=True, exist_ok=True)
            out = outdir / f"{self.st_course.get()}_student_list.csv"
            df.to_csv(out, index=False)
            print(f"Saved student list to {out}")

        self._run(job)

    def _do_copy(self):
        def job():
            copy_rename(
                Path(self.cp_students.get()),
                Path(self.cp_input.get()),
                Path(self.cp_outdir.get()),
                parse_cols(self.cp_cols.get()),
            )
            print("Copy & rename complete.")

        self._run(job)

    def _do_sort(self):
        def job():
            filesorter(
                Path(self.so_students.get()),
                Path(self.so_infolder.get()),
                parse_cols(self.so_cols.get()),
                Path(self.so_outdir.get()),
                self.so_move.get(),
                int(self.so_idcol.get() or 0),
            )
            print("Sort complete.")

        self._run(job)

    def _do_pdf2excel(self):
        def job():
            pdf_files = pdf_extractor.collect_pdf_files(self.pe_in.get())
            if not pdf_files:
                print("No PDF files found.")
                return
            rows = pdf_extractor.build_output_rows(
                pdf_files=pdf_files,
                fields_to_extract=parse_cols(self.pe_fields.get())
                if self.pe_fields.get().strip()
                else [],
                include_all_fields=self.pe_all.get(),
            )
            out = self.pe_out.get() or "pdf_form_data.xlsx"
            pd.DataFrame(rows).to_excel(out, index=False)
            print(f"Saved data to {out}")

        self._run(job)

    def _do_excel2pdf(self):
        def job():
            pdf_filler.run(
                self.ef_template.get(),
                self.ef_excel.get(),
                self.ef_outdir.get(),
            )
            print("PDF prefill complete.")

        self._run(job)

    # --------------------------- Runner --------------------------------- #
    def _run(self, fn):
        def worker():
            self.q.put("\n" + "=" * 70 + "\n")
            old = sys.stdout
            sys.stdout = _StdoutWriter(self.q)
            try:
                fn()
            except Exception:
                self.q.put("\nERROR:\n" + traceback.format_exc())
            finally:
                sys.stdout = old

        threading.Thread(target=worker, daemon=True).start()

    def _log(self, msg):
        self.log.configure(state="normal")
        self.log.insert("end", msg)
        self.log.see("end")
        self.log.configure(state="disabled")

    def _drain(self):
        try:
            while True:
                self._log(self.q.get_nowait())
        except queue.Empty:
            pass

    def _poll(self):
        self._drain()
        self.root.after(100, self._poll)


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("clam")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
