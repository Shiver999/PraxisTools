import os
import json
from pathlib import Path

import pandas as pd
from pypdf import PdfReader

from src.safety import atomic_write, check_outputs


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

    reader = PdfReader(pdf_path)
    fields = reader.get_fields()
    if not fields:
        raise ValueError(f"No form fields found in {pdf_path}")
    for field_name, field_info in fields.items():
        value = field_info.get("/V", "")
        data[field_name] = normalize_pdf_value(value)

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
        return sorted(str(f) for f in p.iterdir() if f.is_file() and f.suffix.lower() == ".pdf")

    raise FileNotFoundError(f"Input path not found or not valid: {input_path}")


def build_output_rows(pdf_files: list[str], fields_to_extract: list, include_all_fields: bool = False,
                      log=print) -> list[dict]:
    """
    Extract data from each PDF and return a list of rows for Excel.
    fields_to_extract can be either:
      - ["Field1", "Field2"]
      - [{"pdf_name": "Field1", "column_name": "Student Name"}, ...]
    """
    rows = []

    for pdf_file in pdf_files:
        log(f"Processing: {pdf_file}")
        pdf_data = get_pdf_form_data(pdf_file)

        row = {
            "source_file": os.path.basename(pdf_file)
        }

        if include_all_fields or not fields_to_extract:
            for k, v in pdf_data.items():
                if k == "source_file":
                    raise ValueError("PDF field name 'source_file' conflicts with the provenance column.")
                row[k] = v
        for field in fields_to_extract:
            if isinstance(field, str):
                pdf_name = column_name = field
            elif isinstance(field, dict):
                pdf_name = field.get("pdf_name")
                column_name = field.get("column_name", pdf_name)
            else:
                raise ValueError("Fields must be names or objects with 'pdf_name' and optional 'column_name'.")
            if not pdf_name or not column_name or column_name == "source_file":
                raise ValueError("Invalid or reserved output field name.")
            row[column_name] = pdf_data.get(pdf_name, "")

        rows.append(row)

    return rows


def write_workbook(path, rows):
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        pd.DataFrame(rows).to_excel(writer, index=False)
        # Excel must preserve form text, including formula-like values and error codes.
        for row in writer.sheets["Sheet1"].iter_rows():
            for cell in row:
                if cell.data_type in {"f", "e"}:
                    cell.data_type = "s"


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

    check_outputs([output_excel], inputs=pdf_files)
    atomic_write(output_excel, lambda temp: write_workbook(temp, rows))

    print(f"\nDone. Data saved to: {output_excel}")


if __name__ == "__main__":
    main()
