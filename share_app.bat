@echo off
cd /d "%~dp0"
echo Starting Cloudflare Tunnel for http://127.0.0.1:8000 ...
"C:\Program Files (x86)\cloudflared\cloudflared.exe" tunnel --url http://127.0.0.1:8000
pause
