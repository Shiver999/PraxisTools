"""Course roster export and preview/confirm/execute grade uploads."""

import math
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from .quercus_api import get_pages, request
from .quercus_assignment import QuercusAssignment


@dataclass
class UploadPlan:
    assignment: QuercusAssignment
    course_title: str
    students: list
    files_only: bool

    def summary(self):
        return (f"Course: {self.course_title} ({self.assignment.course_id})\n"
                f"Assignment: {self.assignment.get_assignment_title()} ({self.assignment.assignment_id})\n"
                f"Students: {len(self.students)}\n"
                f"Grades to change: {0 if self.files_only else len(self.students)}\n"
                f"PDF attachments: {sum(len(s['files']) for s in self.students)}\n\n"
                "Existing grades may be replaced. Re-running adds duplicate comments.\n"
                "Proceed with these changes?")


class QuercusCourse:
    def __init__(self, course_id, auth_key):
        self.course_id = str(course_id).strip()
        if not self.course_id.isdecimal() or not str(auth_key).strip():
            raise ValueError("Provide a numeric course ID and an API token.")
        self.token = auth_key
        self.auth_key = {"Authorization": f"Bearer {auth_key}"}
        base = f"https://q.utoronto.ca/api/v1/courses/{self.course_id}"
        self.endpoints = {"course": base, "students": base + "/students"}
        self.course_info = request("GET", base, headers=self.auth_key).json()
        self.students = get_pages(self.endpoints["students"], self.auth_key)

    def generate_student_dataframe(self, log=print):
        columns = ["sis_user_id", "id", "integration_id", "name", "sortable_name"]
        raw = pd.DataFrame.from_records(self.students)
        cleaned = raw.reindex(columns=columns).drop_duplicates(subset=["id"]).copy()
        names = cleaned["sortable_name"].fillna("").astype(str).str.partition(",")
        cleaned["lname"] = names[0].str.strip()
        cleaned["fname"] = names[2].str.strip()
        log(f"Student roster: {len(cleaned)} students; {len(raw) - len(cleaned)} duplicates removed.")
        return cleaned

    def prepare_upload(self, assignment_id, grade_file_path, files_only, file_paths=None):
        """Read and validate the entire batch without changing Quercus."""
        if not str(assignment_id).strip().isdecimal():
            raise ValueError("Provide a numeric assignment ID.")
        grades = pd.read_csv(grade_file_path, dtype=str, keep_default_na=False)
        required = {"id"} if files_only else {"id", "grade"}
        if not required.issubset(grades.columns) or grades.empty:
            raise ValueError(f"Grade CSV must contain rows and columns: {sorted(required)}")
        grades["id"] = grades["id"].str.strip()
        if grades["id"].eq("").any() or grades["id"].str.casefold().duplicated().any():
            raise ValueError("Grade CSV contains blank or duplicate IDs.")
        paths = list(file_paths or [])
        if files_only and not paths:
            raise ValueError("Files-only upload requires at least one PDF folder.")
        if not files_only:
            values = pd.to_numeric(grades["grade"], errors="coerce")
            if any(not math.isfinite(v) or v < 0 for v in values):
                raise ValueError("Grades must be finite, non-negative numbers.")
            grades["grade"] = values
        assignment = QuercusAssignment(self.course_id, str(assignment_id).strip(), self.token)
        roster = {str(s["sis_user_id"]) for s in self.students if s.get("sis_user_id")}
        planned = []
        seen = set()
        for row in grades.to_dict("records"):
            members = assignment.group_data_parser(row) if assignment.is_group() else [row]
            for student in members:
                identifier = str(student["id"])
                if identifier not in roster:
                    raise ValueError(f"SIS user ID {identifier!r} is not in the course roster.")
                if identifier.casefold() in seen:
                    raise ValueError(f"Student occurs more than once in the upload: {identifier}")
                seen.add(identifier.casefold())
                files = assignment.find_files(identifier, paths, student.get("group_id"))
                planned.append({"id": identifier, "grade": student.get("grade"), "files": files})
        return UploadPlan(assignment, self.get_course_title(), planned, files_only)

    @staticmethod
    def execute_upload(plan, *, confirmed=False, log=print):
        if not confirmed:
            raise ValueError("Upload must be explicitly confirmed after preview.")
        results = []
        for student in plan.students:
            result = {"id": student["id"], "grade": "skipped", "files_uploaded": 0, "error": ""}
            try:
                if not plan.files_only:
                    result["grade"] = "unconfirmed"
                    plan.assignment.post_grade(student["id"], student["grade"])
                    result["grade"] = "posted"
                for path in student["files"]:
                    plan.assignment.upload_file(student["id"], path)
                    result["files_uploaded"] += 1
            except Exception as exc:
                # A timeout can occur after a server write: do not retry automatically.
                result["error"] = f"{type(exc).__name__}: {exc}"
            results.append(result)
            log(f"{result['id']}: grade={result['grade']}, PDFs={result['files_uploaded']}, "
                f"{'ERROR: ' + result['error'] if result['error'] else 'OK'}")
        failed = sum(bool(r["error"]) for r in results)
        log(f"Upload finished: {len(results) - failed} succeeded, {failed} failed. "
            "Check Quercus before retrying failures; a timed-out write may have succeeded.")
        return results

    def upload_grades(self, assignment_id, grade_file_path, files_only, file_paths=None,
                      *, confirm=None, log=print):
        plan = self.prepare_upload(assignment_id, Path(grade_file_path), files_only, file_paths)
        if confirm is None or not confirm(plan.summary()):
            log("Upload cancelled; no changes made.")
            return []
        return self.execute_upload(plan, confirmed=True, log=log)

    def get_course_title(self):
        return self.course_info["name"]
