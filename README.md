# File converter (`convert.py`)

Convert between Markdown, DOCX, and PDF:

```bash
python convert.py input.ext output.ext
```

## Supported routes

| From | To |
|------|----|
| md   | docx, pdf |
| docx | md, pdf |
| pdf  | docx, md |

## Install from local wheels (no PyPI needed)

All packages and dependencies are in `wheels/` (Linux + Windows `win_amd64`, Python 3.12).

**Windows:** double-click `install-wheels.bat`, or run:

```bat
pip install --no-index --find-links=wheels -r requirements.txt
```

**Linux / any OS:**

```bash
pip install --no-index --find-links=wheels -r requirements.txt
```

Install one wheel manually (pick the matching platform tag, e.g. `win_amd64` or `manylinux`):

```bash
pip install wheels\pypandoc_binary-1.17-py3-none-win_amd64.whl
```

## Notes

- `pypandoc_binary` bundles Pandoc (no separate Pandoc install).
- `docx2pdf` needs Microsoft Word on Windows/macOS; otherwise LibreOffice (`soffice`) is used as a fallback.
- Platform-specific wheels are tagged `win_amd64` or `manylinux`; pure-Python wheels use `py3-none-any`.
