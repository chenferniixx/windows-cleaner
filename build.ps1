# ใช้: .\build.ps1 -Version 1.0.1
# สร้าง installer_output\WindowsCleaner_Setup_<Version>.exe
# การอัปเดต = รัน Setup เวอร์ชันใหม่ทับของเดิม (AppId เดิม) ค่าตั้งค่าใน %APPDATA% จะไม่หาย
param([Parameter(Mandatory = $true)][string]$Version)

$ErrorActionPreference = "Continue"  # PyInstaller เขียน log ลง stderr; เช็กผลด้วย $LASTEXITCODE แทน
Set-Location $PSScriptRoot

"VERSION = `"$Version`"" | Set-Content -Encoding utf8 _version.py

python -m PyInstaller --noconfirm --noconsole --onedir --uac-admin `
    --collect-all customtkinter --name WindowsCleaner cleaner.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

$iscc = "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
if (-not (Test-Path $iscc)) { $iscc = "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" }
& $iscc "/DMyAppVersion=$Version" installer.iss
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }

"Done: installer_output\WindowsCleaner_Setup_$Version.exe"
