"""Prefill a fillable PDF template with values from an Excel sheet.

Refactored from the original "namingscript.py" so it can be called from the GUI.
Original logic preserved exactly; file-dialog side effects removed and a `log`
callable added so the GUI can stream progress.
"""

import os

import pandas as pd
from pypdf import PdfWriter


def run(template_path: str, excel_path: str, out_dir: str, log=print) -> None:
    """Create one filled PDF per Excel row.

    Args:
        template_path: Path to the fillable (AcroForm) PDF template.
        excel_path: Path to the Excel file whose columns match the PDF field names.
        out_dir: Directory to write the filled PDFs into (created if missing).
        log: Callable used to report progress (defaults to print).
    """
    os.makedirs(out_dir, exist_ok=True)

    df = pd.read_excel(excel_path)

    for _, row in df.iterrows():
        writer = PdfWriter()
        writer.append(template_path)
        page = writer.pages[0]

        if "fields" not in page:
            raise ValueError(
                "The template PDF has no form fields. "
                "Choose a fillable PDF (one with form fields)."
            )

        fields = page["/Fields"]
        for field in fields:
            obj = field.get_object()
            ft = obj.get("/FT")
            if ft == "/Btn":
                continue
            name = obj.get("/T")
            if name in df.columns:
                value = row[name]
                if pd.isna(value) or str(value).strip() == "":
                    continue
                writer.update_page_form_field_values(page, {name: str(value)})

        student = str(row.iloc[0]).strip()
        out_path = os.path.join(out_dir, f"{student}.pdf")
        with open(out_path, "wb") as f:
            writer.write(f)
        log(f"Created: {out_path}")
