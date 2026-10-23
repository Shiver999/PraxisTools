"""Quercus assignment reads and checked grade/file writes."""

from pathlib import Path
from urllib.parse import quote

from .quercus_api import get_pages, request
from .safety import matches_identifier


class QuercusAssignment:
    def __init__(self, course_id, assignment_id, auth_key):
        self.course_id = str(course_id)
        self.assignment_id = str(assignment_id)
        self.auth_key = {"Authorization": f"Bearer {auth_key}"}
        base = f"https://q.utoronto.ca/api/v1/courses/{course_id}/assignments/{assignment_id}"
        self.endpoints = {"assignment": base, "submission": base + "/submissions/sis_user_id:"}
        self.assignment = request("GET", base, headers=self.auth_key).json()
        self.group_ids = self._get_groups()

    def _get_groups(self):
        if not self.is_group():
            return {}
        category = self.assignment["group_category_id"]
        groups = get_pages(f"https://q.utoronto.ca/api/v1/group_categories/{category}/groups", self.auth_key)
        result = {}
        for group in groups:
            name = str(group["name"])
            if name in result:
                raise ValueError(f"Duplicate group name: {name}")
            result[name] = group["id"]
        return result

    def get_assignment_title(self):
        return self.assignment["name"]

    def is_group(self):
        return self.assignment.get("group_category_id") is not None

    def group_data_parser(self, group_info):
        group_name = str(group_info["id"])
        if group_name not in self.group_ids:
            raise ValueError(f"Unknown assignment group: {group_name}")
        users = get_pages(f"https://q.utoronto.ca/api/v1/groups/{self.group_ids[group_name]}/users", self.auth_key)
        if not users:
            raise ValueError(f"Group has no members: {group_name}")
        result = []
        for user in users:
            if not user.get("sis_user_id"):
                raise ValueError(f"A member of {group_name} has no SIS user ID.")
            result.append({"id": str(user["sis_user_id"]), "grade": group_info.get("grade"), "group_id": group_name})
        return result

    def submission_url(self, user_id):
        return self.endpoints["submission"] + quote(str(user_id), safe="")

    def post_grade(self, user_id, grade):
        request("PUT", self.submission_url(user_id),
                data={"submission[posted_grade]": str(grade)}, headers=self.auth_key)

    def find_files(self, user_id, file_paths, group_id=None):
        """Require one unambiguous PDF in each requested folder."""
        identifier = group_id if group_id is not None else user_id
        found = []
        for base in file_paths:
            base = Path(base)
            if not base.is_dir():
                raise ValueError(f"Upload folder not found: {base}")
            matches = sorted(p for p in base.rglob("*") if p.is_file()
                             and p.suffix.lower() == ".pdf"
                             and matches_identifier(p, identifier, prefix=True))
            if len(matches) != 1:
                raise ValueError(f"Expected one PDF for {identifier!r} in {base}; found {len(matches)}.")
            found.append(matches[0])
        if len({p.resolve() for p in found}) != len(found):
            raise ValueError("Upload folders select the same PDF more than once.")
        return found

    def upload_file(self, user_id, file_path):
        path = Path(file_path)
        url = self.submission_url(user_id)
        upload = request("POST", url + "/comments/files", headers=self.auth_key,
                         data={"name": path.name, "size": path.stat().st_size,
                               "content_type": "application/pdf"}).json()
        if not str(upload["upload_url"]).startswith("https://"):
            raise ValueError("API returned an insecure upload URL.")
        # Canvas storage receives only its upload parameters, never the API token.
        with path.open("rb") as stream:
            response = request("POST", upload["upload_url"], data=upload["upload_params"],
                               files={"file": (path.name, stream, "application/pdf")})
        file_id = response.json()["id"]
        request("PUT", url, headers=self.auth_key,
                data={"comment[file_ids][]": [file_id], "comment[group_comment]": "false"})

    def upload(self, user_id, file_paths, group_id=None):
        """Compatibility helper; validates all folders before the first write."""
        files = self.find_files(user_id, file_paths, group_id)
        for path in files:
            self.upload_file(user_id, path)
        return len(files), user_id, files
