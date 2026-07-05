@echo off
echo Starting Voice Agent Servers...

start "Voice Agent API" cmd /k ".venv\Scripts\uvicorn main:app --reload"
start "Ngrok Tunnel" cmd /k "ngrok http 8000"

echo Both servers started in new windows!
