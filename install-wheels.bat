@echo off
REM Install convert.py dependencies from local wheels (no PyPI needed).
REM Prefer Windows (win_amd64) wheels for your Python version.
python -m pip install --no-index --find-links=wheels -r requirements.txt
pause
