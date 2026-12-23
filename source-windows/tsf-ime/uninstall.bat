@echo off
setlocal
set "DEST=%LOCALAPPDATA%\LingDongTSF"
set "CLSID={1BD7A6C0-4E3F-4A21-9C88-5F2B7D31E9A0}"

net session >nul 2>&1
if errorlevel 1 (
  echo [!] Unregistration writes to HKLM; relaunching elevated via UAC...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b 0
)

echo [*] Unregistering TSF text service...
regsvr32 /u /s "%DEST%\lingdong_tsf.dll"
if errorlevel 1 echo [!] regsvr32 /u returned an error

reg delete "HKLM\SOFTWARE\Microsoft\CTF\TIP\%CLSID%" /f >nul 2>&1
reg delete "HKCU\SOFTWARE\Microsoft\CTF\TIP\%CLSID%" /f >nul 2>&1
reg delete "HKCR\CLSID\%CLSID%" /f >nul 2>&1

echo [*] Removing files...
del /q "%DEST%\lingdong_tsf.dll" 2>nul
del /q "%DEST%\ld_dict.bin" 2>nul
rmdir "%DEST%" 2>nul
echo [OK] Uninstalled. Sign out/in once to refresh the input-method list.
exit /b 0
