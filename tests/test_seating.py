"""Seating planner regression tests with synthetic assignments and layouts."""

import json
import random
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from openpyxl import load_workbook

from app.main import App
from core import seating_planner as seating


def table(name, seats, *, overflow=False, excluded=False):
    return {"name": name, "seats": seats, "overflow": overflow, "excluded": excluded, "x": 50, "y": 100}


class SeatingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def room(self, **rows):
        path = self.root / "room.json"
        path.write_text(json.dumps({"room": "Test Room", "rows": [
            {"row": name, "sections": sections} for name, sections in rows.items()
        ]}), encoding="utf-8")
        return seating.load_room(path)

    def test_bundled_floor_plan_numbering_and_accessible_capacity(self):
        room = seating.load_room(seating.DEFAULT_ROOM)
        for row, count in zip(seating.ROWS, (10, 12, 12, 15, 15, 15, 16, 13)):
            tables = [t for t in room.tables if t.row == row]
            self.assertEqual([t.name for t in tables], [f"{row}{i}" for i in range(1, count + 1)])
            self.assertEqual([t.x for t in tables], sorted(t.x for t in tables))
        accessible = {**table("A1", 5), "wheelchair_spaces": 1, "wheelchair_seats": 1}
        self.assertEqual(self.room(A=[[accessible]]).tables[0].seats, 6)
        accessible["wheelchair_seats"] = 2
        with self.assertRaisesRegex(ValueError, "exceeds wheelchair_spaces"):
            self.room(A=[[accessible]])

    def test_five_person_team_gets_priority_and_four_can_use_five(self):
        room = self.room(A=[[table("A1", 5)]])
        four, five = seating.Team("Four", 4), seating.Team("Five", 5)
        plan = seating.assign(room, (four, five), {}, rng=random.Random(0))
        self.assertIsNone(plan[0].main)
        self.assertEqual(plan[1].main.name, "A1")
        self.assertEqual(seating.assign(room, (four,), {})[0].main.name, "A1")

        room = self.room(A=[[table("A1", 5), table("A2", 4), table("A3", 1, overflow=True)]])
        plan = seating.assign(room, (four, five), {}, rng=random.Random(0))
        self.assertEqual([item.main.name for item in plan], ["A2", "A1"])
        self.assertTrue(all(item.overflow is None for item in plan))

    def test_shared_overflow_respects_capacity_exclusions_aisles_and_rows(self):
        room = self.room(
            A=[[table("A1", 4), table("A2", 2, overflow=True), table("A3", 4)],
               [table("A4", 4), table("A5", 5, excluded=True), table("A6", 5, overflow=True)]],
            B=[[table("B1", 5)]],
        )
        teams = tuple(seating.Team(str(i), 5) for i in range(3))
        ranges = {team.name: ("A", "A") for team in teams}
        plan = seating.assign(room, teams, ranges, rng=random.Random(5))
        self.assertEqual({item.main.name for item in plan if item.main}, {"A1", "A3"})
        self.assertEqual([item.overflow.name for item in plan if item.overflow], ["A2", "A2"])

        room = self.room(A=[[table("A1", 4), table("A2", 1, overflow=True), table("A3", 4)]])
        plan = seating.assign(room, teams, ranges)
        self.assertEqual(sum(item.main is not None for item in plan), 1)

        room = self.room(A=[[table("A1", 4)], [table("A2", 3, overflow=True)]],
                         B=[[table("B1", 5)]])
        self.assertTrue(all(item.main is None for item in seating.assign(room, teams, ranges)))

    def test_import_randomize_export_and_protect_source(self):
        source = self.root / "assignments.xlsx"
        pd.DataFrame({"team_label": ["001"] * 4 + ["002"] * 4}).to_excel(
            source, sheet_name="Assignments", index=False
        )
        teams = seating.load_teams(source)
        self.assertEqual(teams, (seating.Team("001", 4), seating.Team("002", 4)))
        room = self.room(A=[[table("A1", 4), table("A2", 4)]])
        variations = {
            tuple(item.main.name for item in seating.assign(room, teams, {}, rng=random.Random(seed)))
            for seed in range(8)
        }
        self.assertEqual(len(variations), 2)
        room = self.room(A=[[table("A1", 4), table("A2", 1, overflow=True)]])
        teams = (seating.Team("=Five", 5), *teams)
        plan = seating.assign(room, teams, {"001": ("B", "B"), "002": ("B", "B")})
        output = self.root / "seating.xlsx"
        seating.export(output, plan, inputs=(source,))
        with output.open("rb") as stream:
            book = load_workbook(stream)
            sheet = book["Seating"]
            self.assertEqual(sheet["A2"].data_type, "s")
            self.assertEqual(tuple(sheet.values)[1:], (
                ("=Five", 5, "A1", "A2", "Seated"),
                ("001", 4, None, None, "Unseated"),
                ("002", 4, None, None, "Unseated"),
            ))
            book.close()
        with self.assertRaisesRegex(ValueError, "overwrite an input"):
            seating.export(source, plan, inputs=(source,))
        with self.assertRaises(FileExistsError):
            seating.export(output, plan)


class SeatingTabTests(unittest.TestCase):
    def test_load_set_range_randomize_and_export_in_tab(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        root.withdraw()

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "assignments.xlsx"
            output = Path(folder) / "seating.xlsx"
            pd.DataFrame({"team_label": ["Team 1"] * 4}).to_excel(source, sheet_name="Assignments", index=False)
            settings = Path(folder) / "settings.json"
            with patch.object(App, "_restore_upload_fields"), patch("app.main.SETTINGS_FILE", settings):
                app = App(root)
            labels = {app.notebook.tab(item, "text") for item in app.notebook.tabs()}
            self.assertNotIn("Copy & Rename", labels)
            self.assertNotIn("Sort Files", labels)
            with patch("app.main.filedialog.askdirectory", side_effect=["/rubrics", "/feedback", "/rubrics"]):
                for _ in range(3):
                    app._add_upload_folder()
            self.assertEqual(app.up_paths.get(0, "end"), ("/rubrics", "/feedback"))
            app.up_paths.selection_set(0)
            app._remove_upload_folders()
            self.assertEqual(app.up_paths.get(0, "end"), ("/feedback",))
            tab = app.seating
            self.assertIsNotNone(tab.room)
            self.assertTrue(tab.floor_plan.width())
            tab.workbook.set(str(source))

            def wait():
                deadline = time.monotonic() + 5
                while app._busy and time.monotonic() < deadline:
                    app._drain()
                    time.sleep(0.01)
                self.assertFalse(app._busy)

            tab._load()
            wait()
            self.assertEqual(tab.team.get(), "Team 1")
            tab.first.set("B")
            tab.last.set("B")
            tab._set_range()
            tab._randomize()
            wait()
            self.assertEqual(tab.placements[0].main.row, "B")
            self.assertTrue(tab.canvas.find_all())
            with patch("app.seating.filedialog.asksaveasfilename", return_value=str(output)):
                tab._export()
                wait()
            self.assertTrue(output.is_file())

            changed = {"name": "Front accessible", "seats": 6, "wheelchair_seats": 1,
                       "overflow": True, "excluded": False}
            tab._save_table(0, **changed)
            self.assertIsNone(tab.placements)
            self.assertTrue(tab.canvas.find_withtag("floor_plan"))
            self.assertEqual(tab.canvas.type(tab.canvas.find_withtag("floor_plan")[0]), "image")
            restored = seating.load_room(settings.with_name("seating-room.json"))
            self.assertEqual(restored.tables[0].name, changed["name"])
            self.assertEqual(restored.tables[0].seats, 6)
            self.assertTrue(restored.tables[0].overflow)
            with self.assertRaisesRegex(ValueError, "unique"):
                tab._save_table(0, name=restored.tables[1].name)
            self.assertEqual(seating.load_room(settings.with_name("seating-room.json")), restored)
