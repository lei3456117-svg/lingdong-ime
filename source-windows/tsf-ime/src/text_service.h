#pragma once
#include <unknwn.h>
#include <msctf.h>

// Implemented in text_service.cpp; used by the class factory in dllmain.cpp.
HRESULT CreateLingDongService(REFIID riid, void** ppv);
void LingDongSetInstance(HINSTANCE hInst);
