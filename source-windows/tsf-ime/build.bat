@echo off
setlocal
set "ROOT=%~dp0"

rem 产品目录只从注册表取，避免 .bat 里写中文（cmd 按 GBK 读，UTF-8 的中文会乱码）
set "PROD="
for /f "tokens=2,*" %%A in ('reg query "HKLM\SOFTWARE\LingDong" /v InstallDir 2^>nul ^| findstr /i InstallDir') do set "PROD=%%B"
if not defined PROD if exist "D:\Program Files\lingdong\Python\python.exe" set "PROD=D:\Program Files\lingdong"

set "PY=%PROD%\Python\python.exe"
set "DICT_SRC=%PROD%"
set "VCVARS=C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"

set "DICT_SRC="
for %%D in ("D:\Program Files\灵动" "D:\Program Files\lingdong") do (
  if exist "%%~D\rime-data\essay.txt" set "DICT_SRC=%%~D"
)
if exist "%ROOT%..\_dict\base.dict.yaml" (
  echo [1/3] Building dictionary from rime-ice ...
  "%PY%" "%ROOT%tools\build_dict_ice.py" "%ROOT%ld_dict.bin" "%ROOT%..\_dict"
  if errorlevel 1 goto :fail
) else if defined DICT_SRC (
  echo [1/3] rime-ice not found, using luna_pinyin ...
  "%PY%" "%ROOT%tools\build_dict.py" "%DICT_SRC%\rime-data\luna_pinyin.dict.yaml" "%DICT_SRC%\rime-data\essay.txt" "%ROOT%ld_dict.bin" "%DICT_SRC%\pkgs"
  if errorlevel 1 goto :fail
) else (
  echo [1/3] no dictionary source, keeping existing ld_dict.bin
)

echo [2/3] Loading MSVC x64 environment...
call "%VCVARS%"
if errorlevel 1 goto :fail

echo [3/3] Compiling lingdong_tsf.dll...
cd /d "%ROOT%"
rc /nologo /fo resource.res src\resource.rc
if errorlevel 1 goto :fail
cl /nologo /LD /EHsc /std:c++17 /W3 /utf-8 /DUNICODE /D_UNICODE /O2 ^
   /I"src" ^
   src\dict_engine.cpp src\text_service.cpp src\voice.cpp src\viz_render.cpp src\secure.cpp src\display_attr.cpp src\dllmain.cpp resource.res src\lingdong_tsf.def ^
   /Fe:lingdong_tsf.dll ^
   /link uuid.lib ole32.lib user32.lib gdi32.lib gdiplus.lib advapi32.lib shlwapi.lib ws2_32.lib oleaut32.lib
if errorlevel 1 goto :fail

echo BUILD OK: %ROOT%lingdong_tsf.dll
exit /b 0

:fail
echo BUILD FAILED
exit /b 1
