"""Custom team-rule editor with workbook column suggestions and safe presets."""

import csv
import tkinter as tk
from tkinter import ttk

import pandas as pd

from app.priority import PriorityControl
from core.custom_rules import BEHAVIORS, prepare_rules
from core.objectives import weight_value

MODE_LABELS = {"Hard constraint": "hard", "Soft objective": "soft"}
BEHAVIOR_CODES = {value[0]: key for key, value in BEHAVIORS.items()}
BEHAVIOR_HELP = {
    "count_min": "Minimum number of members matching any listed value in each team.",
    "count_max": "Maximum number of members matching any listed value in each team.",
    "count_exact": "Target number of members matching any listed value in each team.",
    "count_not_exact": "A matching-member count to avoid: for example, 1 avoids a single matching member being alone on a team.",
    "distinct_min": "Minimum number of different values within each team; encourages a mix of categories.",
    "distinct_max": "Maximum number of different values within each team; a limit of 1 gives single-category teams.",
    "average_min": "Minimum numeric average for each team, not a minimum for individual students.",
    "average_max": "Maximum numeric average for each team, not a maximum for individual students.",
    "average_exact": "Target numeric average for each team. Hard equality is exact; use a soft objective for an approximate target.",
}


class CustomRulesEditor(ttk.Frame):
    def __init__(self, parent, advanced):
        super().__init__(parent)
        self.advanced = advanced
        self.rows = []
        self.columns = []
        self.columnconfigure(0, weight=1)
        self.items = ttk.Frame(self)
        self.items.grid(row=0, column=0, sticky="ew")
        self.items.columnconfigure(0, weight=1)
        ttk.Button(self, text="+ Add custom rule", command=self.add_row).grid(row=1, column=0, sticky="w", pady=6)

    def set_columns(self, columns):
        self.columns = list(columns)
        for row in self.rows:
            row["column_widget"].configure(values=self.columns)

    def add_row(self):
        frame = ttk.LabelFrame(self.items, text="Per-team rule", padding=6)
        frame.grid(row=len(self.rows), column=0, sticky="ew", pady=4)
        frame.columnconfigure(1, weight=1)
        variables = {"enabled": tk.BooleanVar(frame, value=True),
                     "name": tk.StringVar(frame), "col": tk.StringVar(frame),
                     "mode": tk.StringVar(frame, value="Hard constraint"),
                     "behavior": tk.StringVar(frame, value=BEHAVIORS["count_min"][0]),
                     "values": tk.StringVar(frame), "limit": tk.StringVar(frame, value="1"),
                     "weight": tk.StringVar(frame, value="4")}
        ttk.Checkbutton(frame, text="Enabled", variable=variables["enabled"]).grid(row=0, column=0, sticky="w")
        name_frame = ttk.Frame(frame)
        name_frame.grid(row=0, column=1, sticky="ew")
        name_frame.columnconfigure(1, weight=1)
        ttk.Label(name_frame, text="Name (optional)").grid(row=0, column=0, padx=(0, 4))
        ttk.Entry(name_frame, textvariable=variables["name"]).grid(row=0, column=1, sticky="ew")
        ttk.Button(frame, text="Remove", command=lambda: self.remove_row(frame)).grid(row=0, column=2, padx=4)
        ttk.Label(frame, text="Excel column").grid(row=1, column=0, sticky="w")
        column = ttk.Combobox(frame, textvariable=variables["col"], values=self.columns)
        column.grid(row=1, column=1, columnspan=2, sticky="ew", pady=3)
        for index, (label, key, choices) in enumerate([
            ("Rule type", "mode", list(MODE_LABELS)),
            ("Desired behavior", "behavior", list(BEHAVIOR_CODES)),
        ], start=2):
            ttk.Label(frame, text=label).grid(row=index, column=0, sticky="w")
            ttk.Combobox(frame, textvariable=variables[key], values=choices, state="readonly").grid(
                row=index, column=1, columnspan=2, sticky="ew", pady=3)
        ttk.Label(frame, text="Matching values").grid(row=4, column=0, sticky="w")
        value_entry = ttk.Entry(frame, textvariable=variables["values"])
        value_entry.grid(row=4, column=1, columnspan=2, sticky="ew", pady=3)
        ttk.Label(frame, text="Limit / target").grid(row=5, column=0, sticky="w")
        ttk.Entry(frame, textvariable=variables["limit"]).grid(row=5, column=1, columnspan=2, sticky="ew", pady=3)
        help_text = tk.StringVar(frame)
        ttk.Label(frame, textvariable=help_text, wraplength=580).grid(row=6, column=0, columnspan=3, sticky="w", pady=4)
        soft_enabled = tk.BooleanVar(frame, value=False)
        priority = PriorityControl(frame, variables["weight"], self.advanced, soft_enabled,
                                   "Higher priority penalizes departures from this target more strongly.")
        priority.grid(row=7, column=0, columnspan=3, sticky="ew", pady=4)

        def refresh(*_):
            code = BEHAVIOR_CODES.get(variables["behavior"].get(), "count_min")
            kind = BEHAVIORS[code][1]
            soft = variables["mode"].get() == "Soft objective"
            soft_enabled.set(soft and variables["enabled"].get())
            value_entry.configure(state="normal" if kind == "count" else "disabled")
            if soft:
                priority.grid()
            else:
                priority.grid_remove()
            input_hint = {"count": " Use a whole-number limit and comma-separated matching values (quote values containing commas).",
                          "distinct": " Use a whole-number limit; matching values are not needed.",
                          "average": " Numbers support up to 3 decimal places; matching values are not needed."}[kind]
            help_text.set(BEHAVIOR_HELP[code] + input_hint +
                          (" Soft: penalize violations; not guaranteed." if soft else " Hard: every team must satisfy this rule."))

        traces = [(variables[key], variables[key].trace_add("write", refresh)) for key in ("mode", "behavior", "enabled")]
        def cleanup(event):
            if event.widget is frame:
                for var, trace in traces:
                    var.trace_remove("write", trace)
        frame.bind("<Destroy>", cleanup, add=True)
        refresh()
        row = {**variables, "frame": frame, "column_widget": column, "priority": priority,
               "value_entry": value_entry, "help": help_text}
        self.rows.append(row)
        return row

    def remove_row(self, frame):
        self.rows = [row for row in self.rows if row["frame"] is not frame]
        frame.destroy()
        for index, row in enumerate(self.rows):
            row["frame"].grid_configure(row=index)

    def values(self):
        result = []
        for index, row in enumerate(self.rows):
            if not row["enabled"].get():
                continue
            behavior = BEHAVIOR_CODES.get(row["behavior"].get())
            mode = MODE_LABELS.get(row["mode"].get())
            matches = []
            if behavior in BEHAVIORS and BEHAVIORS[behavior][1] == "count":
                try:
                    matches = next(csv.reader([row["values"].get()], skipinitialspace=True, strict=True))
                except csv.Error:
                    raise ValueError("Custom rule matching values must be a valid comma-separated list.") from None
            result.append({"name": row["name"].get().strip() or f"Custom rule {index + 1}",
                           "col": row["col"].get().strip(), "mode": mode, "behavior": behavior,
                           "values": [v.strip() for v in matches], "limit": row["limit"].get().strip(),
                           "weight": weight_value(row["weight"].get()) if mode == "soft" else 0})
        # Schema validation on the UI thread; actual cell contents are validated by the worker.
        columns = self.columns or list({rule["col"] for rule in result if rule["col"]})
        prepare_rules(pd.DataFrame(columns=columns), result)
        return result
