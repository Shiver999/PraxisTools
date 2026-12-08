"""Seating Planner tab for Praxis Toolbox."""

import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, ttk

from core import seating_planner as planner


class SeatingTab:
    def __init__(self, app, room_settings):
        self.app = app
        self.frame = tab = app._new_tab("Seating Planner")
        tab.rowconfigure(4, weight=1)
        self.workbook = tk.StringVar(tab)
        self.room_settings = room_settings
        self.floor_plan = tk.PhotoImage(master=tab, file=str(planner.ROOM_IMAGE))
        self.selected_table = 0
        self.team = tk.StringVar(tab)
        self.first = tk.StringVar(tab, value="A")
        self.last = tk.StringVar(tab, value="H")
        self.status = tk.StringVar(tab, value="Load a Team Builder workbook or edit the MY 150 tables.")
        self.detail = tk.StringVar(tab)
        try:
            self.room = planner.load_room(room_settings)
        except FileNotFoundError:
            self.room = planner.load_room(planner.DEFAULT_ROOM)
        except (OSError, ValueError) as exc:
            self.room = planner.load_room(planner.DEFAULT_ROOM)
            self.status.set(f"Could not load saved tables. Using MY 150 defaults. {exc}")
        self.teams = ()
        self.placements = None
        self.ranges = {}

        entry = app._field(tab, 0, "Team workbook", self.workbook, browse=self._browse)
        entry.configure(state="readonly")

        controls = ttk.Frame(tab)
        controls.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(4, 4))
        for label, command in (("Load workbook", self._load), ("Edit tables…", self._edit_tables),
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
        self.canvas = tk.Canvas(diagram, width=420, height=180, bg="white", highlightthickness=1)
        diagram.columnconfigure(0, weight=1)
        diagram.rowconfigure(0, weight=1)
        vertical = ttk.Scrollbar(diagram, command=self.canvas.yview)
        horizontal = ttk.Scrollbar(diagram, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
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

    def _browse(self):
        if self.app._busy:
            return
        path = filedialog.askopenfilename(parent=self.app.root, filetypes=[("Excel workbooks", "*.xlsx")])
        if path and path != self.workbook.get():
            self.workbook.set(path)
            self.ranges.clear()
            self._clear_loaded()
            self.status.set("Load the selected workbook.")

    def _clear_loaded(self):
        self.teams = ()
        self.placements = None
        self.team_choices.configure(values=())
        self.team.set("")
        self._refresh()

    def _load(self):
        workbook = Path(self.app._required(self.workbook.get(), "Team workbook"))
        self._clear_loaded()
        self.status.set("Loading the workbook. Check the log if loading fails.")

        def job():
            self.app.q.put(("seating_loaded", planner.load_teams(workbook)))

        self.app._run(job)

    def loaded(self, teams):
        self.teams = teams
        self.ranges = {team.name: self.ranges[team.name] for team in teams if team.name in self.ranges}
        self.placements = None
        self.team_choices.configure(values=[team.name for team in teams])
        self.team.set(teams[0].name)
        self._show_range()
        self.status.set(f"{self.room.name} · {len(teams)} teams loaded")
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
        if not self.teams:
            raise ValueError("Load the workbook first.")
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
        inputs = (self.workbook.get(),)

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

    def _edit_tables(self):
        dialog = tk.Toplevel(self.frame)
        dialog.title("Edit MY 150 tables")
        dialog.transient(self.app.root)
        form = ttk.Frame(dialog, padding=12)
        form.pack(fill="both", expand=True)
        tables = ttk.Combobox(form, state="readonly", width=24)
        ttk.Label(form, text="Table").grid(row=0, column=0, sticky="w")
        tables.grid(row=0, column=1, sticky="ew")
        values = {key: tk.StringVar(dialog) for key in ("name", "seats", "spaces", "wheelchair")}
        for row, (key, label) in enumerate((
            ("name", "Table name"), ("seats", "Ordinary seats"), ("spaces", "Wheelchair spaces"),
            ("wheelchair", "Wheelchair spaces counted as seats"),
        ), 1):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=4)
            ttk.Entry(form, textvariable=values[key]).grid(row=row, column=1, sticky="ew", pady=4)
        excluded = tk.BooleanVar(dialog)
        overflow = tk.BooleanVar(dialog)
        ttk.Checkbutton(form, text="Exclude from seating", variable=excluded).grid(row=5, column=0, sticky="w")
        ttk.Checkbutton(form, text="Reserve for overflow", variable=overflow).grid(row=6, column=0, sticky="w")
        status = tk.StringVar(dialog)
        ttk.Label(form, textvariable=status, wraplength=390).grid(row=7, column=0, columnspan=2, sticky="w")

        def select(index):
            table = self.room.tables[index]
            tables.configure(values=[item.name for item in self.room.tables])
            tables.current(index)
            values["name"].set(table.name)
            values["seats"].set(str(table.seats - table.wheelchair_seats))
            values["spaces"].set(str(table.wheelchair_spaces))
            values["wheelchair"].set(str(table.wheelchair_seats))
            excluded.set(table.excluded)
            overflow.set(table.overflow)
            status.set("")

        def save():
            index = tables.current()
            try:
                seats, spaces, wheelchair = (int(values[key].get()) for key in ("seats", "spaces", "wheelchair"))
                self._save_table(index, name=values["name"].get(), seats=seats + wheelchair,
                                 wheelchair_spaces=spaces, wheelchair_seats=wheelchair,
                                 excluded=excluded.get(), overflow=overflow.get())
            except (OSError, ValueError) as exc:
                status.set(str(exc))
                return
            select(index)
            status.set(f"{self.room.tables[index].name} saved.")

        tables.bind("<<ComboboxSelected>>", lambda _: select(tables.current()))
        ttk.Button(form, text="Save table", command=save).grid(row=8, column=0, sticky="w", pady=(8, 0))
        ttk.Button(form, text="Close", command=dialog.destroy).grid(row=8, column=1, sticky="e", pady=(8, 0))
        select(self.selected_table)
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        dialog.grab_set()
        tables.focus_set()

    def _save_table(self, index, **changes):
        tables = list(self.room.tables)
        tables[index] = replace(tables[index], **changes)
        self.room = planner.save_room(self.room_settings, replace(self.room, tables=tuple(tables)))
        self.selected_table = index
        if self.placements is not None:
            self.status.set("Table settings changed. Randomize again before exporting.")
        else:
            self.status.set(f"{self.room.name} · {self.room.tables[index].name} saved")
        self.placements = None
        self._refresh()

    def _select_table(self, index, detail):
        self.selected_table = index
        self.detail.set(detail)

    def _draw(self, _event=None):
        canvas = self.canvas
        canvas.delete("all")
        width, height = self.floor_plan.width(), self.floor_plan.height()
        offset = max(0, (canvas.winfo_width() - width) // 2)
        canvas.configure(scrollregion=(0, 0, width + 2 * offset, height))
        canvas.create_image(offset, 0, image=self.floor_plan, anchor="nw", tags=("floor_plan",))
        occupants = {}
        for item in self.placements or ():
            for table in (item.main, item.overflow):
                if table is not None:
                    occupants.setdefault(table, []).append(item.team.name)
        for index, table in enumerate(self.room.tables):
            names = occupants.get(table, [])
            color = ("#e2e8f0" if table.excluded or not table.seats else "#fde68a" if table.overflow
                     else "#bfdbfe" if names else "#f8fafc")
            # The floor-plan crop starts 75 source pixels above the table coordinates.
            x, y = offset + table.x / 2, (table.y + 75) / 2
            tag = f"table_{table.row}_{table.section}_{table.position}"
            canvas.create_rectangle(x - 10, y - 8, x + 10, y + 8,
                                    fill=color, outline="#475569", tags=(tag,))
            caption = names[0] if len(names) == 1 else f"{len(names)} teams" if names else ""
            if len(caption) > 6:
                caption = caption[:5] + "…"
            label = table.name if len(table.name) <= 6 else table.name[:5] + "…"
            text = f"{label}\n{caption}" if caption else label
            canvas.create_text(x, y, text=text, justify="center", font=("TkDefaultFont", -9), tags=(tag,))
            kind = "Excluded" if table.excluded else "Overflow" if table.overflow else "Main table"
            detail = f"{table.name} · Row {table.row} · {table.seats} seats · {kind}"
            if names:
                detail += " · " + ", ".join(names)
            canvas.tag_bind(tag, "<Button-1>", lambda _event, i=index, value=detail: self._select_table(i, value))
