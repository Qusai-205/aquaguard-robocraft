"""Build the submission PDFs (technical description, data statement) from the Markdown in docs/.

Uses the installed Edge or Chrome in headless mode, which renders Arabic right-to-left correctly.
Run:  python scripts/build_docs.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import markdown

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
OUT = DOCS / "pdf"
TARGETS = {"TECHNICAL.md": "AquaGuard_Technical_Description.pdf", "DATA_STATEMENT.md": "AquaGuard_Data_Statement.pdf",
           "HARDWARE.md": "AquaGuard_Hardware.pdf"}

CSS = """
@page { size: A4; margin: 12mm 13mm; }
body { font-family: 'Segoe UI', Tahoma, Arial, sans-serif; direction: rtl; font-size: 9.6pt; line-height: 1.38; color: #1b2733; }
h1 { font-size: 15pt; color: #0b4f6c; border-bottom: 2px solid #0b4f6c; padding-bottom: 3px; margin: 0 0 6px; }
h2 { font-size: 11.5pt; color: #fff; background: #0b4f6c; padding: 3px 8px; border-radius: 4px; margin: 9px 0 5px; break-after: avoid; page-break-after: avoid; }
p { margin: 3px 0; }
table { border-collapse: collapse; width: 100%; margin: 4px 0; font-size: 8.8pt; }
th, td { border: 1px solid #b9c7d3; padding: 2.5px 5px; vertical-align: top; text-align: right; }
th { background: #e3edf4; }
pre { direction: ltr; text-align: left; background: #f3f6f8; border: 1px solid #d5dee6; padding: 5px 8px; font-size: 7.6pt;
      line-height: 1.25; border-radius: 4px; white-space: pre; overflow: hidden; margin: 4px 0; }
code { font-family: Consolas, monospace; font-size: 8.4pt; direction: ltr; unicode-bidi: embed; }
ul { margin: 2px 0; padding-right: 18px; }
li { margin: 1px 0; }
.foot { margin-top: 6px; font-size: 8pt; color: #5b6b78; border-top: 1px solid #ccd6de; padding-top: 3px; }
"""


def browser() -> str:
    for p in [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Google\Chrome\Application\chrome.exe"]:
        if Path(p).exists():
            return p
    for name in ("msedge", "google-chrome", "chromium", "chrome"):
        if shutil.which(name):
            return shutil.which(name)
    sys.exit("Edge/Chrome not found")


def main() -> None:
    OUT.mkdir(exist_ok=True)
    exe = browser()
    for src, pdf in TARGETS.items():
        body = markdown.markdown((DOCS / src).read_text(encoding="utf-8"), extensions=["tables", "fenced_code"])
        html = (f'<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><style>{CSS}</style></head>'
                f'<body>{body}<div class="foot">AI AquaGuard · Team Change The Future · RoboCraft 2.0.0 — Phase Two</div></body></html>')
        tmp = OUT / (Path(src).stem + ".html")
        tmp.write_text(html, encoding="utf-8")
        target = OUT / pdf
        subprocess.run([exe, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                        f"--print-to-pdf={target}", tmp.as_uri()], check=True, capture_output=True, timeout=120)
        tmp.unlink()
        try:
            from pypdf import PdfReader
            pages = len(PdfReader(target).pages)
        except Exception:
            pages = "?"
        print(f"{target.relative_to(ROOT)}  ({pages} pages)")


if __name__ == "__main__":
    main()
