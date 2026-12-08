"""Load a room and Team Builder assignments, then seat teams with CP-SAT."""

import json
import random
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from ortools.sat.python import cp_model

from src.safety import atomic_write, check_outputs

DEFAULT_ROOM = Path(__file__).resolve().parent.parent / "seating_config.json"
ROOM_IMAGE = DEFAULT_ROOM.parent / "assets" / "my150-floor-plan.png"
ROWS = "ABCDEFGH"


@dataclass(frozen=True)
class Table:
    name: str
    row: str
    section: int
    position: int
    seats: int
    excluded: bool
    overflow: bool
    x: int
    y: int
    wheelchair_spaces: int = 0
    wheelchair_seats: int = 0


@dataclass(frozen=True)
class Room:
    name: str
    tables: tuple[Table, ...]


@dataclass(frozen=True)
class Team:
    name: str
    size: int


@dataclass(frozen=True)
class Placement:
    team: Team
    main: Table | None = None
    overflow: Table | None = None


def _integer(data, key, minimum=0):
    value = data.get(key, minimum)
    if type(value) is not int or value < minimum:
        raise ValueError(f"{key} must be an integer of at least {minimum}.")
    return value


def load_room(path):
    return _parse_room(json.loads(Path(path).read_text(encoding="utf-8")))


def _parse_room(data):
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise ValueError("The room config requires a list of rows.")
    tables = []
    names = set()
    rows = set()
    for row in data["rows"]:
        if not isinstance(row, dict) or row.get("row") not in tuple(ROWS):
            raise ValueError("Room row labels must be single letters from A through H.")
        letter = row["row"]
        if letter in rows or not isinstance(row.get("sections"), list):
            raise ValueError(f"Row {letter} must appear once and have a list of aisle sections.")
        rows.add(letter)
        for section_index, section in enumerate(row["sections"]):
            if not isinstance(section, list):
                raise ValueError(f"Each aisle section in row {letter} must be a list of tables.")
            for position, item in enumerate(section):
                if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                    raise ValueError(f"Every table in row {letter} requires a text name.")
                name = item["name"].strip()
                if not name or name.casefold() in names:
                    raise ValueError(f"Table names must be nonblank and unique: {name!r}.")
                names.add(name.casefold())
                seats = _integer(item, "seats")
                spaces = _integer(item, "wheelchair_spaces")
                wheelchair = _integer(item, "wheelchair_seats")
                if wheelchair > spaces:
                    raise ValueError(f"{name}: wheelchair_seats exceeds wheelchair_spaces.")
                excluded, overflow = item.get("excluded", False), item.get("overflow", False)
                if type(excluded) is not bool or type(overflow) is not bool:
                    raise ValueError(f"{name}: excluded and overflow must be true or false.")
                tables.append(Table(name, letter, section_index, position, seats + wheelchair,
                                    excluded, overflow, _integer(item, "x"), _integer(item, "y"),
                                    spaces, wheelchair))
    if not tables:
        raise ValueError("The room config contains no tables.")
    return Room(str(data.get("room", "Seating plan")), tuple(tables))


def save_room(path, room):
    rows = {}
    for table in room.tables:
        sections = rows.setdefault(table.row, [])
        while len(sections) <= table.section:
            sections.append([])
        sections[table.section].append({
            "name": table.name, "seats": table.seats - table.wheelchair_seats,
            "wheelchair_spaces": table.wheelchair_spaces, "wheelchair_seats": table.wheelchair_seats,
            "excluded": table.excluded, "overflow": table.overflow, "x": table.x, "y": table.y,
        })
    data = {"room": room.name, "rows": [{"row": label, "sections": sections} for label, sections in rows.items()]}
    validated = _parse_room(data)
    atomic_write(path, lambda temp: temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8"))
    return validated


def load_teams(workbook):
    assignments = pd.read_excel(workbook, sheet_name="Assignments", dtype=str, keep_default_na=False)
    if assignments.empty or "team_label" not in assignments:
        raise ValueError("Assignments must contain student rows and a team_label column.")
    labels = assignments["team_label"].str.strip()
    if labels.eq("").any():
        raise ValueError("Assignments contains a student with a blank team label.")
    return tuple(Team(name, size) for name, size in labels.value_counts(sort=False).items())


def assign(room, teams, row_ranges, *, rng=None):
    """Maximize teams seated, then five-person teams seated together, then randomize."""
    rng = rng if rng is not None else random.Random()
    groups = defaultdict(list)
    for team in teams:
        first, last = row_ranges.get(team.name, ("A", "H"))
        if first not in tuple(ROWS) or last not in tuple(ROWS) or first > last:
            raise ValueError(f"{team.name}: choose a valid row range from A through H.")
        groups[team.size, first, last].append(team)

    model = cp_model.CpModel()
    primary_choices = defaultdict(list)
    overflow_choices = defaultdict(list)
    group_choices = defaultdict(list)
    weighted_choices = []
    # Bound all random terms so they can never change either seating priority.
    together_weight = 1000 * len(teams) + 1
    seated_weight = (len(teams) + 1) * together_weight
    active = {(t.row, t.section, t.position): t for t in room.tables if not t.excluded and t.seats}
    for group, members in groups.items():
        size, first, last = group
        for main in active.values():
            if main.overflow or not first <= main.row <= last:
                continue
            if (main.seats == size or (size == 4 and main.seats == 5)
                    or (size == 5 and main.seats > 5)):
                options = [None]
            elif size == 5 and main.seats == 4:
                options = [neighbor for position in (main.position - 1, main.position + 1)
                           if (neighbor := active.get((main.row, main.section, position))) is not None
                           and neighbor.overflow]
            else:
                continue
            for overflow in options:
                selected = model.NewBoolVar(f"placement_{len(weighted_choices)}")
                group_choices[group].append((selected, main, overflow))
                primary_choices[main].append(selected)
                if overflow is not None:
                    overflow_choices[overflow].append(selected)
                bonus = together_weight if size == 5 and overflow is None else 0
                weighted_choices.append((seated_weight + bonus + rng.randrange(1000)) * selected)

    if not weighted_choices:
        return tuple(Placement(team) for team in teams)

    for group, choices in group_choices.items():
        model.Add(sum(selected for selected, _, _ in choices) <= len(groups[group]))
    for choices in primary_choices.values():
        model.AddAtMostOne(choices)
    for table, choices in overflow_choices.items():
        model.Add(sum(choices) <= table.seats)  # Each split team needs one overflow seat.
    model.Maximize(sum(weighted_choices))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 20
    if solver.Solve(model) != cp_model.OPTIMAL:
        raise ValueError("The seating solver could not verify the best arrangement within 20 seconds.")

    placements = {team.name: Placement(team) for team in teams}
    for group, choices in group_choices.items():
        members = groups[group]
        rng.shuffle(members)
        selected_tables = [(main, overflow) for selected, main, overflow in choices
                           if solver.BooleanValue(selected)]
        for team, (main, overflow) in zip(members, selected_tables):
            placements[team.name] = Placement(team, main, overflow)
    return tuple(placements[team.name] for team in teams)


def export(path, placements, *, inputs=(), confirm_overwrite=None):
    if Path(path).suffix.lower() != ".xlsx":
        raise ValueError("Choose an .xlsx file for the seating export.")
    check_outputs([path], inputs=inputs, confirm_overwrite=confirm_overwrite)

    def write(temp):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Seating"
        sheet.append(("Team", "Team Size", "Main Table", "Overflow Table", "Status"))
        for item in placements:
            sheet.append((item.team.name, item.team.size, item.main.name if item.main else "",
                          item.overflow.name if item.overflow else "", "Seated" if item.main else "Unseated"))
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
        sheet.freeze_panes = "B2"
        sheet.auto_filter.ref = sheet.dimensions
        for column, width in zip("ABCDE", (34, 12, 18, 18, 14)):
            sheet.column_dimensions[column].width = width
        workbook.save(temp)

    atomic_write(path, write)
