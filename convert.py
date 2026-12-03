"""
Usage:  python convert.py input.ext output.ext

Supported:
  md   -> docx, pdf
  docx -> md, pdf
  pdf  -> docx, md

Install once (online):
  pip install pypandoc_binary pdf2docx pymupdf4llm markdown-pdf docx2pdf

Or install from local wheels (offline / no PyPI):
  pip install --no-index --find-links=wheels pypandoc_binary pdf2docx pymupdf4llm markdown-pdf docx2pdf

(pypandoc_binary bundles Pandoc, so no separate Pandoc install is needed.
 docx2pdf needs Microsoft Word installed on Windows/macOS.)
"""
import sys
from pathlib import Path


def md_to_docx(src, dst):
    import pypandoc
    pypandoc.convert_file(src, "docx", outputfile=dst)


def docx_to_md(src, dst):
    import pypandoc
    pypandoc.convert_file(src, "md", outputfile=dst)


def md_to_pdf(src, dst):
    from markdown_pdf import MarkdownPdf, Section
    pdf = MarkdownPdf(toc_level=2)
    pdf.add_section(Section(Path(src).read_text(encoding="utf-8")))
    pdf.save(dst)


def docx_to_pdf(src, dst):
    try:
        from docx2pdf import convert
        convert(src, dst)
    except Exception:
        # Fallback: LibreOffice, if installed
        import subprocess
        out_dir = str(Path(dst).parent or ".")
        subprocess.run(
            ["soffice", "--headless", "--convert-to", "pdf",
             "--outdir", out_dir, src],
            check=True,
        )


def pdf_to_docx(src, dst):
    from pdf2docx import Converter
    cv = Converter(src)
    cv.convert(dst)
    cv.close()


def pdf_to_md(src, dst):
    import pymupdf4llm
    Path(dst).write_text(pymupdf4llm.to_markdown(src), encoding="utf-8")


ROUTES = {
    ("md", "docx"): md_to_docx,
    ("md", "pdf"): md_to_pdf,
    ("docx", "md"): docx_to_md,
    ("docx", "pdf"): docx_to_pdf,
    ("pdf", "docx"): pdf_to_docx,
    ("pdf", "md"): pdf_to_md,
}


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    src, dst = sys.argv[1], sys.argv[2]
    key = (Path(src).suffix.lstrip(".").lower(),
           Path(dst).suffix.lstrip(".").lower())
    func = ROUTES.get(key)
    if not func:
        sys.exit(f"Unsupported conversion: {key[0]} -> {key[1]}")
    func(src, dst)
    print(f"Done: {dst}")


if __name__ == "__main__":
    main()
