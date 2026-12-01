@echo off
cd /d "C:\Users\CL\kantor-virtual"
python -m uvicorn app:app --host 0.0.0.0 --port 8100
pause
