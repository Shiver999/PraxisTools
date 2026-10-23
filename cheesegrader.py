import os
import argparse
from pathlib import Path

import yaml
from click import confirm

from src import QuercusCourse, copy_rename, filesorter
from src.safety import atomic_write, check_outputs


def confirm_overwrite(paths):
    return confirm(f"Replace {len(paths)} existing file(s), including {paths[0]}?", default=False)

# TODO need to handle missing students better
# TODO need to add option to bulk rename files
# TODO extend api functionality to download assignments

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Run the various grading scripts available."
    )

    # Flags for different grading tools
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "-u",
        "--upload",
        action="store_true",
        help="Run the grade and file uploading script",
    )
    group.add_argument(
        "-s",
        "--students",
        action="store_true",
        help="Download as student list and save as csv",
    )
    group.add_argument(
        "-cr",
        "--copyrename",
        action="store_true",
        help="Copy a file and rename it according to a student list",
    )
    group.add_argument(
        "-o",
        "--sort",
        action="store_true",
        help="Sort named files by grader or section",
    )

    args = parser.parse_args()

    # Load config
    with open("./config.yml") as f:
        conf = yaml.safe_load(f)

    # Run whatever script was called
    if args.upload:
        # Get relevant data from config
        auth_key = os.environ.get("QUERCUS_API_TOKEN") or conf["api"]["auth_key"]

        course_id = conf["api"]["course_id"]
        assignment_id = conf["api"]["upload"]["assignment_id"]

        grade_filepath = Path(conf["api"]["upload"]["grade_filepath"])
        folder_paths = [
            Path(f) for f in conf["api"]["upload"]["additional_upload_paths"]
        ]

        files_only = conf["api"]["upload"]["files_only"]

        # Upload
        course = QuercusCourse(course_id, auth_key)
        course.upload_grades(
            assignment_id,
            grade_filepath,
            files_only,
            folder_paths,
            confirm=lambda summary: confirm(summary, default=False),
        )

    elif args.students:
        # Get relevant data from config
        course_id = conf["api"]["course_id"]
        auth_key = os.environ.get("QUERCUS_API_TOKEN") or conf["api"]["auth_key"]
        output_dir = Path(conf["api"]["students"]["output_dir"])

        # Download student list
        course = QuercusCourse(course_id, auth_key)
        output_filepath = output_dir / f"{course_id}_student_list.csv"
        check_outputs([output_filepath], confirm_overwrite=confirm_overwrite)
        df = course.generate_student_dataframe()
        atomic_write(output_filepath, lambda temp: df.to_csv(temp, index=False))

        print(f"Generated student list at {output_filepath}")

    elif args.copyrename:
        # Get relevant data from config
        student_list = Path(conf["file_utils"]["student_list"])
        input_filepath = Path(conf["file_utils"]["copying"]["input_filepath"])
        output_dir = Path(conf["file_utils"]["copying"]["output_dir"])

        name_cols = conf["file_utils"]["copying"]["name_cols"]

        # Run
        copy_rename(student_list, input_filepath, output_dir, name_cols, confirm_overwrite=confirm_overwrite)

    elif args.sort:
        student_list = Path(conf["file_utils"]["student_list"])
        input_folder = Path(conf["file_utils"]["sorting"]["input_dir"])
        output_dir = Path(conf["file_utils"]["sorting"]["output_dir"])

        sort_cols = conf["file_utils"]["sorting"]["sort_cols"]
        move = conf["file_utils"]["sorting"]["move"]
        id_col = conf["file_utils"]["sorting"]["id_col"]

        if not move or confirm("Move files (remove originals after successful copy)?", default=False):
            filesorter(student_list, input_folder, sort_cols, output_dir, move, id_col,
                       confirm_overwrite=confirm_overwrite)

    else:
        raise ValueError("Bad option")  # TODO takeout, probably don't need.
