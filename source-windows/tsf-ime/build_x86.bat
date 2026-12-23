@echo off
setlocal
set "ROOT=%~dp0"

rem 产品目录只从注册表取，避免 .bat 里写中文（cmd 按 GBK 读，UTF-8 的中文会乱码）
set "PROD="
for /f "tokens=2,*" %%A in ('reg query "HKLM\SOFTWARE\LingDong" /v InstallDir 2^>nul ^| findstr /i InstallDir') do set "PROD=%%B"
if not defined PROD if exist "D:\Program Files\lingdong\Python\python.exe" set "PROD=D:\Program Files\lingdong"

set "PY=%PROD%\Python\python.exe"
set "DICT_SRC=%PROD%"
set "VCVARS=C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars32.bat"

echo [1/2] Loading MSVC x86 environment...
call "%VCVARS%"
if errorlevel 1 goto :fail

echo [2/2] Compiling lingdong_tsf_x86.dll (32-bit apps need this one)...
cd /d "%ROOT%"
rc /nologo /fo resource_x86.res src\resource.rc
if errorlevel 1 goto :fail
cl /nologo /LD /EHsc /std:c++17 /W3 /utf-8 /DUNICODE /D_UNICODE /O2 ^
   /I"src" ^
   src\dict_engine.cpp src\text_service.cpp src\voice.cpp src\viz_render.cpp src\secure.cpp src\display_attr.cpp src\dllmain.cpp resource_x86.res src\lingdong_tsf.def ^
   /Fe:lingdong_tsf_x86.dll ^
   /link uuid.lib ole32.lib user32.lib gdi32.lib gdiplus.lib advapi32.lib shlwapi.lib ws2_32.lib oleaut32.lib
if errorlevel 1 goto :fail

echo BUILD OK: %ROOT%lingdong_tsf_x86.dll
exit /b 0

:fail
echo BUILD FAILED
exit /b 1


