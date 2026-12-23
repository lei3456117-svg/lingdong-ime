@echo off
setlocal
set "ROOT=%~dp0"
rem Fast x64 build: skip the ~95MB dict rebuild (only src/*.cpp changed).
set "VCVARS=C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"

echo [1/2] Loading MSVC x64 environment...
call "%VCVARS%"
if errorlevel 1 goto :fail

echo [2/2] Compiling lingdong_tsf.dll (x64, no dict rebuild)...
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
