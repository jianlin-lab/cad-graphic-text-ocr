@echo off
chcp 65001 >nul
pushd "%~dp0"
set "PYTHONPATH=%CD%\src"
set "PYTHONUTF8=1"
python -m cad_text_agent.api --port 8765 --output-dir "%CD%\output"
if errorlevel 1 pause
popd

