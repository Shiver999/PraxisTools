"""Seating Planner tab for Praxis Toolbox."""

import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from core import seating_planner as planner


class SeatingTab:
    def __init__(self, app):
        self.app = app
        self.frame = tab = app._new_tab("Seating Planner")
        tab.rowconfigure(4, weight=1)
        self.workbook = tk.StringVar(tab)
        self.config = tk.StringVar(tab, value=str(planner.DEFAULT_ROOM))
        self.team = tk.StringVar(tab)
        self.first = tk.StringVar(tab, value="A")
        self.last = tk.StringVar(tab, value="H")
        self.status = tk.StringVar(tab, value="Load a Team Builder workbook and room configuration.")
        self.detail = tk.StringVar(tab)
        self.room = None
        self.teams = ()
        self.placements = None
        self.ranges = {}

        for row, label, var, extensions in (
            (0, "Team workbook", self.workbook, [("Excel workbooks", "*.xlsx")]),
            (1, "Room config", self.config, [("Room configuration", "*.json")]),
        ):
            entry = app._field(tab, row, label, var,
                               browse=lambda v=var, f=extensions: self._browse(v, f))
            entry.configure(state="readonly")

        controls = ttk.Frame(tab)
        controls.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(4, 4))
        for label, command in (("Load workbook and room", self._load),
                               ("Randomize seating", self._randomize), ("Export Excel", self._export)):
            self._button(controls, label, command)

        restrictions = ttk.Frame(tab)
        restrictions.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(0, 6))
        ttk.Label(restrictions, text="Team row range").pack(side="left", padx=(0, 6))
        self.team_choices = ttk.Combobox(restrictions, textvariable=self.team, state="readonly", width=22)
        self.team_choices.pack(side="left", padx=(0, 6))
        self.team_choices.bind("<<ComboboxSelected>>", self._show_range)
        for label, value in (("From", self.first), ("to", self.last)):
            ttk.Label(restrictions, text=label).pack(side="left")
            ttk.Combobox(restrictions, textvariable=value, values=tuple(planner.ROWS),
                         width=3, state="readonly").pack(side="left", padx=(4, 6))
        self._button(restrictions, "Set range", self._set_range)

        body = ttk.Frame(tab)
        body.grid(row=4, column=0, columnspan=3, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        diagram = ttk.Frame(body)
        diagram.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.canvas = tk.Canvas(diagram, width=450, height=180, bg="white", highlightthickness=1)
        scrollbar = ttk.Scrollbar(diagram, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Configure>", self._draw)

        roster = ttk.Frame(body)
        roster.grid(row=0, column=1, sticky="nsew")
        self.results = ttk.Treeview(roster, columns=("team", "main", "overflow"), show="headings", height=5)
        for key, label, width in (("team", "Team", 120), ("main", "Main", 64), ("overflow", "Overflow", 70)):
            self.results.heading(key, text=label)
            self.results.column(key, width=width, minwidth=50, stretch=False)
        scrollbar = ttk.Scrollbar(roster, command=self.results.yview)
        self.results.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.results.pack(side="left", fill="both", expand=True)
        self.results.bind("<<TreeviewSelect>>", self._show_team)

        ttk.Label(tab, textvariable=self.status).grid(row=5, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Label(tab, textvariable=self.detail, wraplength=710).grid(row=6, column=0, columnspan=3, sticky="w")

    def _button(self, parent, label, command):
        button = ttk.Button(parent, text=label, command=lambda: self.app._start_action(command))
        button.pack(side="left", padx=(0, 6))
        self.app._run_buttons.append(button)

    def _browse(self, variable, filetypes):
        if self.app._busy:
            return
        path = filedialog.askopenfilename(parent=self.app.root, filetypes=filetypes)
        if path and path != variable.get():
            variable.set(path)
            if variable is self.workbook:
                self.ranges.clear()
            self._clear_loaded()
            self.status.set("Load the selected workbook and room.")

    def _clear_loaded(self):
        self.room = None
        self.teams = ()
        self.placements = None
        self.team_choices.configure(values=())
        self.team.set("")
        self._refresh()

    def _load(self):
        workbook = Path(self.app._required(self.workbook.get(), "Team workbook"))
        config = Path(self.app._required(self.config.get(), "Room config"))
        self._clear_loaded()
        self.status.set("Loading workbook and room. Check the log if loading fails.")

        def job():
            self.app.q.put(("seating_loaded", (planner.load_room(config), planner.load_teams(workbook))))

        self.app._run(job)

    def loaded(self, room, teams):
        self.room, self.teams = room, teams
        self.ranges = {team.name: self.ranges[team.name] for team in teams if team.name in self.ranges}
        self.placements = None
        self.team_choices.configure(values=[team.name for team in teams])
        self.team.set(teams[0].name)
        self._show_range()
        self.status.set(f"{room.name} · {len(teams)} teams loaded")
        self._refresh()

    def _show_range(self, _event=None):
        first, last = self.ranges.get(self.team.get(), ("A", "H"))
        self.first.set(first)
        self.last.set(last)

    def _set_range(self):
        name = self.app._required(self.team.get(), "Team")
        first, last = self.first.get(), self.last.get()
        if first > last:
            raise ValueError("The first row must come before or match the last row.")
        if (first, last) == ("A", "H"):
            self.ranges.pop(name, None)
        else:
            self.ranges[name] = first, last
        self.placements = None
        self.status.set(f"{name} · Rows {first}–{last} · Randomize to apply")
        self._refresh()

    def _randomize(self):
        if self.room is None:
            raise ValueError("Load the workbook and room first.")
        room, teams, ranges = self.room, self.teams, self.ranges.copy()

        def job():
            self.app.q.put(("seating_plan", planner.assign(room, teams, ranges)))

        self.app._run(job)

    def planned(self, placements):
        self.placements = placements
        seated = sum(item.main is not None for item in placements)
        self.status.set(f"{self.room.name} · {seated} seated · {len(placements) - seated} unseated")
        self._refresh()

    def _export(self):
        if self.placements is None:
            raise ValueError("Randomize seating before exporting.")
        path = filedialog.asksaveasfilename(parent=self.app.root, title="Export seating plan",
                                            defaultextension=".xlsx", filetypes=[("Excel workbook", "*.xlsx")])
        if not path:
            return
        placements = self.placements
        inputs = (self.workbook.get(), self.config.get())

        def job():
            planner.export(path, placements, inputs=inputs, confirm_overwrite=self.app._confirm_overwrite)
            self.app._queue_log(f"Seating Planner: saved {len(placements)} teams to {path}")

        self.app._run(job)

    def _refresh(self):
        self.results.delete(*self.results.get_children())
        self.detail.set("")
        for item in self.placements or ():
            self.results.insert("", "end", values=(item.team.name, item.main.name if item.main else "Unseated",
                                                   item.overflow.name if item.overflow else ""))
        self._draw()

    def _show_team(self, _event=None):
        selected = self.results.selection()
        if selected:
            name, main, overflow = self.results.item(selected[0], "values")
            self.detail.set(f"{name} · {main}" + (f" + {overflow}" if overflow else ""))

    def _draw(self, _event=None):
        canvas = self.canvas
        canvas.delete("all")
        if self.room is None:
            return
        tables = self.room.tables
        width = max(table.x for table in tables) + 40
        height = max(table.y for table in tables) + 32
        scale = max(1, canvas.winfo_width() - 6) / width
        canvas.configure(scrollregion=(0, 0, width * scale, max(height * scale, canvas.winfo_height())))
        canvas.create_text(width * scale / 2, 12, text="Front · Video wall")
        occupants = {}
        for item in self.placements or ():
            for table in (item.main, item.overflow):
                if table is not None:
                    occupants.setdefault(table, []).append(item.team.name)
        for table in tables:
            names = occupants.get(table, [])
            color = ("#e2e8f0" if table.excluded or not table.seats else "#fde68a" if table.overflow
                     else "#bfdbfe" if names else "#f8fafc")
            x, y = table.x * scale, table.y * scale
            tag = f"table_{table.row}_{table.section}_{table.position}"
            canvas.create_rectangle(x - 23 * scale, y - 20 * scale, x + 23 * scale, y + 20 * scale,
                                    fill=color, outline="#475569", tags=(tag,))
            caption = names[0] if len(names) == 1 else f"{len(names)} teams" if names else ""
            if len(caption) > 6:
                caption = caption[:5] + "…"
            label = table.name if len(table.name) <= 6 else table.name[:5] + "…"
            text = f"{label}\n{caption}" if caption else label
            canvas.create_text(x, y, text=text, justify="center", font=("TkDefaultFont", 7), tags=(tag,))
            kind = "Excluded" if table.excluded else "Overflow" if table.overflow else "Main table"
            detail = f"{table.name} · Row {table.row} · {table.seats} seats · {kind}"
            if names:
                detail += " · " + ", ".join(names)
            canvas.tag_bind(tag, "<Button-1>", lambda _event, value=detail: self.detail.set(value))
