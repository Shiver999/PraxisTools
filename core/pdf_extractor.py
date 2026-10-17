import os
import json
from pathlib import Path

import pandas as pd
from pypdf import PdfReader


def load_config(config_path: str) -> dict:
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)


def normalize_pdf_value(value):
    """
    Convert PDF form values into something Excel-friendly.
    """
    if value is None:
        return ""

    # Some PDF fields come in as booleans, names, lists, etc.
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)

    return str(value)


def get_pdf_form_data(pdf_path: str) -> dict:
    """
    Extract all available form fields from a PDF.
    Returns a dictionary of {field_name: value}.
    """
    data = {}

    try:
        reader = PdfReader(pdf_path)
        fields = reader.get_fields()

        if not fields:
            return data

        for field_name, field_info in fields.items():
            value = field_info.get("/V", "")
            data[field_name] = normalize_pdf_value(value)

    except Exception as e:
        print(f"Error reading {pdf_path}: {e}")

    return data


def collect_pdf_files(input_path: str) -> list[str]:
    """
    If input_path is a single PDF, return [that PDF].
    If input_path is a folder, return all PDFs in that folder.
    """
    p = Path(input_path)

    if p.is_file() and p.suffix.lower() == ".pdf":
        return [str(p)]

    if p.is_dir():
        return sorted(str(f) for f in p.glob("*.pdf"))

    raise FileNotFoundError(f"Input path not found or not valid: {input_path}")


def build_output_rows(pdf_files: list[str], fields_to_extract: list, include_all_fields: bool = False) -> list[dict]:
    """
    Extract data from each PDF and return a list of rows for Excel.
    fields_to_extract can be either:
      - ["Field1", "Field2"]
      - [{"pdf_name": "Field1", "column_name": "Student Name"}, ...]
    """
    rows = []

    for pdf_file in pdf_files:
        print(f"Processing: {pdf_file}")
        pdf_data = get_pdf_form_data(pdf_file)

        row = {
            "source_file": os.path.basename(pdf_file)
        }

        if include_all_fields:
            for k, v in pdf_data.items():
                row[k] = v
        else:
            for field in fields_to_extract:
                if isinstance(field, str):
                    row[field] = pdf_data.get(field, "")
                elif isinstance(field, dict):
                    pdf_name = field.get("pdf_name")
                    column_name = field.get("column_name", pdf_name)
                    row[column_name] = pdf_data.get(pdf_name, "")
                else:
                    raise ValueError(
                        "Each item in 'fields_to_extract' must be either a string "
                        "or an object with 'pdf_name' and optional 'column_name'."
                    )

        rows.append(row)

    return rows


def main():
    config_path = "config.json"
    config = load_config(config_path)

    input_path = config["input_path"]
    output_excel = config.get("output_excel", "pdf_form_data.xlsx")
    fields_to_extract = config.get("fields_to_extract", [])
    include_all_fields = config.get("include_all_fields", False)

    pdf_files = collect_pdf_files(input_path)

    if not pdf_files:
        print("No PDF files found.")
        return

    rows = build_output_rows(
        pdf_files=pdf_files,
        fields_to_extract=fields_to_extract,
        include_all_fields=include_all_fields
    )

    df = pd.DataFrame(rows)
    df.to_excel(output_excel, index=False)

    print(f"\nDone. Data saved to: {output_excel}")


if __name__ == "__main__":
    main()