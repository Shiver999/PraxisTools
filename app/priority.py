"""Plain-language priority controls for soft team-building objectives."""

import tkinter as tk
from tkinter import ttk

from core.objectives import PRIORITY_LABELS, PRIORITY_WEIGHTS, weight_value


class PriorityControl(ttk.Frame):
    def __init__(self, parent, weight, advanced, enabled, description=""):
        super().__init__(parent)
        self.weight = weight
        self.advanced = advanced
        self.enabled = enabled
        self.level = tk.DoubleVar(self, value=3)
        self.caption = tk.StringVar(self)
        self.columnconfigure(1, weight=1)
        ttk.Label(self, text="Very low").grid(row=0, column=0, padx=(0, 6))
        self.scale = ttk.Scale(self, from_=1, to=5, variable=self.level, command=self._slide)
        self.scale.grid(row=0, column=1, sticky="ew")
        ttk.Label(self, text="Very high").grid(row=0, column=2, padx=(6, 0))
        ttk.Label(self, textvariable=self.caption).grid(row=1, column=0, columnspan=3, sticky="w")
        ttk.Label(self, text=description, wraplength=490).grid(row=2, column=0, columnspan=3, sticky="w")
        self.numeric = ttk.Frame(self)
        ttk.Label(self.numeric, text="Weight:").pack(side="left", padx=(12, 4))
        self.entry = ttk.Entry(self.numeric, textvariable=weight, width=7)
        self.entry.pack(side="left")
        self.numeric.grid(row=0, column=3, rowspan=2)
        self._traces = [(var, var.trace_add("write", self._refresh))
                        for var in (weight, advanced, enabled)]
        self.bind("<Destroy>", self._cleanup, add=True)
        self._refresh()

    def _slide(self, value):
        level = min(5, max(1, int(float(value) + 0.5)))
        self.weight.set(str(PRIORITY_WEIGHTS[level - 1]))

    def _refresh(self, *_):
        try:
            weight = weight_value(self.weight.get())
            nearest = min(range(5), key=lambda i: abs(PRIORITY_WEIGHTS[i] - weight))
            self.level.set(nearest + 1)
            caption = PRIORITY_LABELS[nearest] if weight in PRIORITY_WEIGHTS else "Custom priority"
        except ValueError:
            caption = "Enter a valid weight"
        self.caption.set(caption if self.enabled.get() else "Off — objective not considered")
        self.scale.configure(state="normal" if self.enabled.get() else "disabled")
        self.entry.configure(state="normal" if self.enabled.get() else "disabled")
        if self.advanced.get():
            self.numeric.grid()
        else:
            self.numeric.grid_remove()

    def _cleanup(self, event):
        if event.widget is self:
            for var, trace in self._traces:
                var.trace_remove("write", trace)


class ObjectiveList(ttk.Frame):
    """Editable per-column objectives, each with its own toggle and priority."""
    def __init__(self, parent, advanced, defaults, description):
        super().__init__(parent)
        self.advanced = advanced
        self.description = description
        self.rows = []
        self.columnconfigure(0, weight=1)
        self.items = ttk.Frame(self)
        self.items.grid(row=0, column=0, sticky="ew")
        self.items.columnconfigure(0, weight=1)
        ttk.Button(self, text="+ Add column", command=self.add_row).grid(row=1, column=0, sticky="w", pady=4)
        for column, weight in defaults:
            self.add_row(column, weight)

    def add_row(self, column="", weight=4):
        frame = ttk.Frame(self.items, padding=(0, 4))
        frame.grid(row=len(self.rows), column=0, sticky="ew")
        frame.columnconfigure(1, weight=1)
        enabled = tk.BooleanVar(frame, value=True)
        name = tk.StringVar(frame, value=column)
        weight_var = tk.StringVar(frame, value=str(weight))
        ttk.Checkbutton(frame, variable=enabled).grid(row=0, column=0)
        ttk.Entry(frame, textvariable=name, width=25).grid(row=0, column=1, sticky="ew")
        ttk.Button(frame, text="Remove", command=lambda: self.remove_row(frame)).grid(row=0, column=2, padx=4)
        control = PriorityControl(frame, weight_var, self.advanced, enabled, self.description)
        control.grid(row=1, column=0, columnspan=3, sticky="ew", padx=(24, 0))
        row = {"frame": frame, "enabled": enabled, "col": name, "weight": weight_var, "control": control}
        self.rows.append(row)
        return row

    def remove_row(self, frame):
        self.rows = [row for row in self.rows if row["frame"] is not frame]
        frame.destroy()
        for index, row in enumerate(self.rows):
            row["frame"].grid_configure(row=index)

    def values(self):
        result = []
        seen = set()
        for row in self.rows:
            if not row["enabled"].get():
                continue
            column = row["col"].get().strip()
            if not column or column in seen:
                raise ValueError("Enabled objective columns must be non-blank and unique within each list.")
            seen.add(column)
            result.append({"col": column, "weight": weight_value(row["weight"].get())})
        return result
