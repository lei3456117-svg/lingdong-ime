@echo off
setlocal
set "SRC=%~dp0"
set "DEST=%LOCALAPPDATA%\LingDongTSF"
set "CLSID={1BD7A6C0-4E3F-4A21-9C88-5F2B7D31E9A0}"

net session >nul 2>&1
if errorlevel 1 (
  echo [!] TSF registration writes to HKLM and requires administrator rights.
  echo     Relaunching elevated via UAC...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b 0
)

echo [*] Installing to %DEST%
if not exist "%DEST%" mkdir "%DEST%"
copy /Y "%SRC%lingdong_tsf.dll" "%DEST%\lingdong_tsf.dll" >nul
copy /Y "%SRC%ld_dict.bin" "%DEST%\ld_dict.bin" >nul
REM voice service script must live in the product dir (has python + models)
if exist "%SRC%voice_server.py" (
  copy /Y "%SRC%voice_server.py" "D:\Program Files\lingdong\voice_server.py" >nul
  reg add "HKLM\SOFTWARE\LingDong" /v InstallDir /t REG_SZ /d "D:\Program Files\lingdong" /f >nul
)

echo [*] Registering COM in-proc server + TSF language profile...
regsvr32 /s "%DEST%\lingdong_tsf.dll"
if errorlevel 1 (
  echo [X] regsvr32 FAILED (DllRegisterServer could not write HKLM)
  exit /b 1
)

reg query "HKLM\SOFTWARE\Microsoft\CTF\TIP\%CLSID%" >nul 2>&1
if errorlevel 1 (
  echo [X] TSF TIP key not found after registration
  exit /b 1
)
echo [OK] Registered. Open Settings ^> Time ^& language ^> Input to see 灵动拼音 (TSF).
echo [OK] If it does not appear immediately, sign out/in once (CTF reloads profiles at logon).
exit /b 0
