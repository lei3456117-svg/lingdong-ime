// 密码框识别：TSF 没有直接的「这个上下文是密码框」查询，只能从窗口/自动化层判断。
//   快路径：前台焦点窗口是经典 Edit/RichEdit 且带 ES_PASSWORD
//   慢路径：UIA 的 UiaHostProviderFromHwnd + UIA_IsPasswordPropertyId（覆盖 WinForms/浏览器/WPF）
#include "secure.h"

#include <windows.h>
#include <oleauto.h>

namespace {

const int kUiaIsPassword = 7605;   // UIA_IsPasswordPropertyId   // UIA_IsPasswordPropertyId

// IRawElementProviderSimple 的最小 vtable（IUnknown 3 + 5）
struct IRawProviderSimple {
    virtual HRESULT STDMETHODCALLTYPE QueryInterface(REFIID, void**) = 0;
    virtual ULONG STDMETHODCALLTYPE AddRef() = 0;
    virtual ULONG STDMETHODCALLTYPE Release() = 0;
    virtual HRESULT STDMETHODCALLTYPE get_ProviderOptions(int*) = 0;
    virtual HRESULT STDMETHODCALLTYPE GetPatternProvider(int, IUnknown**) = 0;
    virtual HRESULT STDMETHODCALLTYPE GetPropertyValue(int, VARIANT*) = 0;
    virtual HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawProviderSimple**) = 0;
};

typedef HRESULT(WINAPI* PFN_UiaHostProviderFromHwnd)(HWND, IRawProviderSimple**);

bool UiaSaysPassword(HWND hwnd) {
    if (!hwnd) return false;
    HMODULE mod = LoadLibraryW(L"uiautomationcore.dll");
    if (!mod) return false;
    auto fn = (PFN_UiaHostProviderFromHwnd)GetProcAddress(mod, "UiaHostProviderFromHwnd");
    if (!fn) { FreeLibrary(mod); return false; }

    IRawProviderSimple* prov = nullptr;
    bool result = false;
    if (SUCCEEDED(fn(hwnd, &prov)) && prov) {
        VARIANT v;
        VariantInit(&v);
        if (SUCCEEDED(prov->GetPropertyValue(kUiaIsPassword, &v))) {
            if (v.vt == VT_BOOL) result = (v.boolVal != VARIANT_FALSE);
        }
        VariantClear(&v);
        prov->Release();
    }
    FreeLibrary(mod);
    return result;
}

bool IsPasswordClass(const wchar_t* cls) {
    static const wchar_t* kClasses[] = {
        L"Edit", L"RichEdit20W", L"RichEdit20A", L"RICHEDIT50W", L"TEdit",
        L"WindowsForms10.EDIT.app", L"Scintilla",
    };
    for (const wchar_t* c : kClasses) {
        if (_wcsicmp(cls, c) == 0) return true;
    }
    // WinForms / WPF / Chromium 的类名带前缀，用子串兜一下
    return wcsstr(cls, L"WindowsForms10.EDIT") != nullptr;
}

}  // namespace

bool IsSecureHwnd(HWND focus) {
    if (!focus) return false;
    wchar_t cls[128] = {};
    GetClassNameW(focus, cls, 128);

    // 快路径：经典密码编辑框
    if (IsPasswordClass(cls)) {
        LONG_PTR style = GetWindowLongPtrW(focus, GWL_STYLE);
        if (style & ES_PASSWORD) return true;
    }
    // 慢路径：问 UIA（浏览器、WPF、Electron 之类都靠这个）
    return UiaSaysPassword(focus);
}

bool IsSecureFieldFocused() {
    HWND fg = GetForegroundWindow();
    if (!fg) return false;
    DWORD tid = GetWindowThreadProcessId(fg, nullptr);

    HWND focus = nullptr;
    GUITHREADINFO gti = {};
    gti.cbSize = sizeof(gti);
    if (GetGUIThreadInfo(tid, &gti)) focus = gti.hwndFocus ? gti.hwndFocus : gti.hwndCaret;
    if (!focus) focus = fg;

    if (IsSecureHwnd(focus)) return true;
    if (focus != fg && IsSecureHwnd(fg)) return true;
    return false;
}
