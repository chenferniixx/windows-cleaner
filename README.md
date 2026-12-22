# Windows Cleaner

Windows junk-file cleaner written in Python with CustomTkinter (dark mode).

## Features
- Live used/free space bar for drive C:
- Scan and clean: User Temp, Windows Temp, Prefetch, Recycle Bin, Chrome/Edge cache, old installers in Downloads (.exe/.msi/.zip older than 30 days)
- Files in use are skipped safely
- Auto-clean when free space on C: drops below a threshold (default 10 GB)
- Calm "dive and surface" scan animation with cancel (Esc) and a Reduce Motion option
- System tray (pystray) and optional start-with-Windows (Task Scheduler, no UAC prompt at boot)
- Requests Administrator rights (UAC) on launch

## Disclaimer
This tool **permanently deletes files**. Review the categories you tick before cleaning. The Downloads category is off by default. Use at your own risk.

## Run from source
```powershell
pip install -r requirements.txt
python cleaner.py
```

## Build installer
Requires [Inno Setup 6](https://jrsoftware.org/isinfo.php).
```powershell
.\build.ps1 -Version 1.1.0
```
Output: `installer_output\WindowsCleaner_Setup_<version>.exe`.

To update, build a higher version and run the new Setup over the installed one. Settings in `%APPDATA%\WinCleaner` are kept.
