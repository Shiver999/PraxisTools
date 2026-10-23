"""Prefill a fillable PDF template with values from an Excel sheet.

Supports text/choice fields across all pages; button fields are left unchanged.
"""

from pathlib import Path

import pandas as pd
from pypdf import PdfReader, PdfWriter

from src.safety import atomic_write, check_outputs, safe_component


def run(template_path: str, excel_path: str, out_dir: str, log=print,
        *, overwrite=False, confirm_overwrite=None):
    """Create one filled PDF per Excel row.

    Args:
        template_path: Path to the fillable (AcroForm) PDF template.
        excel_path: Path to the Excel file whose columns match the PDF field names.
        out_dir: Directory to write the filled PDFs into (created if missing).
        log: Callable used to report progress (defaults to print).
    """
    if not str(out_dir).strip():
        raise ValueError("Choose an output folder.")
    reader = PdfReader(template_path)
    fields = reader.get_fields()
    if not fields:
        raise ValueError("The template PDF has no form fields. Choose a fillable PDF.")
    df = pd.read_excel(excel_path, dtype=str, keep_default_na=False)
    if df.empty:
        raise ValueError("Excel input contains no students.")
    fillable = {name for name, field in fields.items() if field.get("/FT") in {"/Tx", "/Ch"}}
    if not fillable.intersection(df.columns):
        raise ValueError("No Excel columns match fillable text/choice fields in the PDF.")
    targets = [Path(out_dir) / f"{safe_component(value)}.pdf" for value in df.iloc[:, 0]]
    check_outputs(targets, overwrite, confirm_overwrite, inputs=[template_path, excel_path])
    for (_, row), target in zip(df.iterrows(), targets):
        writer = PdfWriter()
        writer.append(reader)
        values = {name: str(row[name]) for name in fillable.intersection(df.columns)
                  if not pd.isna(row[name]) and str(row[name]).strip()}
        for page in writer.pages:
            if page.get("/Annots"):
                writer.update_page_form_field_values(page, values, auto_regenerate=False)
        atomic_write(target, lambda temp: writer.write(str(temp)))
        log(f"Created: {target}")
    log(f"PDF prefill: {len(targets)} PDFs written.")
    return targets
