#include "text_service.h"
#include "guids.h"

#include <windows.h>
#include <msctf.h>
#include <objbase.h>
#include <shlwapi.h>
#include <cstdio>
#include <cwchar>
#include <string>

static LONG g_serverLocks = 0;
static HMODULE g_dllModule = nullptr;

// HRESULT_FROM_WIN32 equivalent for self-registration failures.
static const HRESULT kSelfRegFail = HRESULT_FROM_WIN32(ERROR_MOD_NOT_FOUND);

// GUID_TFCAT_TIP_KEYBOARD (declared locally so we don't depend on uuid.lib for it).
static const GUID kTfCatTipKeyboard = {
    0x34745c63, 0xb2f0, 0x4784, {0x8b, 0x67, 0x5e, 0x12, 0xc8, 0x70, 0x1a, 0x31}};

class CClassFactory : public IClassFactory {
public:
    CClassFactory() : m_ref(1) {}
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (riid == IID_IUnknown || riid == IID_IClassFactory) *ppv = static_cast<IClassFactory*>(this);
        else return E_NOINTERFACE;
        AddRef(); return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_ref); }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = InterlockedDecrement(&m_ref);
        if (!r) delete this;
        return r;
    }
    STDMETHODIMP CreateInstance(IUnknown* pOuter, REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (pOuter) return CLASS_E_NOAGGREGATION;
        return CreateLingDongService(riid, ppv);
    }
    STDMETHODIMP LockServer(BOOL fLock) override {
        if (fLock) InterlockedIncrement(&g_serverLocks);
        else InterlockedDecrement(&g_serverLocks);
        return S_OK;
    }
private:
    LONG m_ref;
};

STDAPI DllGetClassObject(REFCLSID rclsid, REFIID riid, void** ppv) {
    if (!ppv) return E_POINTER;
    *ppv = nullptr;
    if (rclsid != CLSID_LingDongTSF) return CLASS_E_CLASSNOTAVAILABLE;
    CClassFactory* factory = new CClassFactory();
    HRESULT hr = factory->QueryInterface(riid, ppv);
    factory->Release();
    return hr;
}

STDAPI DllCanUnloadNow() {
    // Never unload: TSF keeps interface pointers alive across edit sessions.
    return g_serverLocks ? S_FALSE : S_FALSE;
}

static std::wstring GuidString(const GUID& g) {
    wchar_t buf[64];
    StringFromGUID2(g, buf, 64);
    return std::wstring(buf);
}

static bool WriteReg(HKEY root, const std::wstring& sub, const wchar_t* name,
                     DWORD type, const void* data, DWORD len) {
    HKEY key = nullptr;
    if (RegCreateKeyExW(root, sub.c_str(), 0, nullptr, 0, KEY_WRITE, nullptr, &key, nullptr) != ERROR_SUCCESS)
        return false;
    bool ok = RegSetValueExW(key, name, 0, type, (const BYTE*)data, len) == ERROR_SUCCESS;
    RegCloseKey(key);
    return ok;
}

static bool DeleteTree(HKEY root, const std::wstring& sub) {
    LONG r = RegDeleteTreeW(root, sub.c_str());
    return r == ERROR_SUCCESS || r == ERROR_FILE_NOT_FOUND;
}

STDAPI DllRegisterServer() {
    wchar_t module[MAX_PATH];
    GetModuleFileNameW(g_dllModule ? g_dllModule : GetModuleHandle(nullptr), module, MAX_PATH);

    const std::wstring clsid = GuidString(CLSID_LingDongTSF);
    const std::wstring regClsid = L"CLSID\\" + clsid;
    const std::wstring inproc = regClsid + L"\\InprocServer32";
    if (!WriteReg(HKEY_CLASSES_ROOT, inproc, nullptr, REG_SZ, module,
                  (DWORD)((wcslen(module) + 1) * sizeof(wchar_t))))
        return kSelfRegFail;
    const wchar_t* apt = L"Apartment";
    if (!WriteReg(HKEY_CLASSES_ROOT, inproc, L"ThreadingModel", REG_SZ, apt,
                  (DWORD)((wcslen(apt) + 1) * sizeof(wchar_t))))
        return kSelfRegFail;

    // Category registration (HKLM; write directly, requires elevation).
    // Mirror the reference IME (WeType): a keyboard TIP must declare all of these
    // categories or the language bar never offers it as a selectable input method.
    static const wchar_t* const kCategories[] = {
        L"{046B8C80-1647-40F7-9B21-B93B81AABC1B}",  // TIPCAP_IMMERSIVESUPPORT
        L"{13A016DF-560B-46CD-947A-4C3AF1E0E35D}",  // TIPCAP_SYSTRAYSUPPORT
        L"{25504FB4-7BAB-4BC1-9C69-CF81890F0EF5}",  // TIPCAP_UIELEMENTENABLED
        L"{34745C63-B2F0-4784-8B67-5E12C8701A31}",  // TIP_KEYBOARD
        L"{364215D9-75BC-11D7-A6EF-00065B84435C}",  // TIPCAP_COMLESS
        L"{49D2F9CE-1F5E-11D7-A6D3-00065B84435C}",  // TIPCAP_LOCALSERVER
        L"{49D2F9CF-1F5E-11D7-A6D3-00065B84435C}",  // TIPCAP_SECUREMODE
        L"{CCF05DD7-4A87-11D7-A6E2-00065B84435C}",  // TIPCAP_INPUTMODECOMPARTMENT
    };
    for (const wchar_t* cat : kCategories) {
        // Two mirrors are required. CTF *enumerates* TIPs from Category\Item\
        // {clsid}\{catid}; Category\Category\{catid}\{clsid} alone leaves the
        // IME invisible in the language bar / Win+Space switcher (verified by
        // diffing an installed IME that does show up).
        const std::wstring itemPath = L"SOFTWARE\\Microsoft\\CTF\\TIP\\" + clsid +
            L"\\Category\\Item\\" + clsid + L"\\" + cat;
        WriteReg(HKEY_LOCAL_MACHINE, itemPath, nullptr, REG_SZ, L"", sizeof(wchar_t));
        const std::wstring catPath = L"SOFTWARE\\Microsoft\\CTF\\TIP\\" + clsid +
            L"\\Category\\Category\\" + cat + L"\\" + clsid;
        WriteReg(HKEY_LOCAL_MACHINE, catPath, nullptr, REG_SZ, L"", sizeof(wchar_t));
    }

    CoInitialize(nullptr);
    ITfInputProcessorProfiles* profiles = nullptr;
    HRESULT hr = CoCreateInstance(CLSID_TF_InputProcessorProfiles, nullptr, CLSCTX_INPROC_SERVER,
                                  IID_ITfInputProcessorProfiles, (void**)&profiles);
    if (SUCCEEDED(hr) && profiles) {
        hr = profiles->Register(CLSID_LingDongTSF);
        if (SUCCEEDED(hr)) {
            const wchar_t* display = L"灵动拼音";   // 不要带 (TSF) 后缀：那个后缀会直接显示在
            // 任务栏/输入法列表里（实测注册表 Description 与 Display Description 都被写成
            // "灵动拼音 (TSF)"），用户看到的就是多余的一坨。
            profiles->AddLanguageProfile(CLSID_LingDongTSF, 0x0804, GUID_LingDongProfile,
                                         display, (ULONG)wcslen(display), nullptr, 0, 0);
            // AddLanguageProfile only writes Description; an IME the language bar
            // will actually offer also needs Enable=1 (DWORD), matching WeType.
            const std::wstring lpPath = L"SOFTWARE\\Microsoft\\CTF\\TIP\\" + clsid +
                L"\\LanguageProfile\\0x00000804\\" + GuidString(GUID_LingDongProfile);
            DWORD one = 1;
            DWORD zero = 0;
            WriteReg(HKEY_LOCAL_MACHINE, lpPath, L"Enable", REG_DWORD, &one, sizeof(one));
            WriteReg(HKEY_LOCAL_MACHINE, lpPath, L"IconFile", REG_SZ, module,
                     (DWORD)((wcslen(module) + 1) * sizeof(wchar_t)));
            WriteReg(HKEY_LOCAL_MACHINE, lpPath, L"IconIndex", REG_DWORD, &zero, sizeof(zero));
            WriteReg(HKEY_LOCAL_MACHINE, lpPath, L"Display Description", REG_SZ, display,
                     (DWORD)((wcslen(display) + 1) * sizeof(wchar_t)));
        }
        profiles->Release();
    }
    CoUninitialize();
    // Registration against HKLM fails with 0x80004005 when not elevated.
    return SUCCEEDED(hr) ? S_OK : kSelfRegFail;
}

STDAPI DllUnregisterServer() {
    CoInitialize(nullptr);
    ITfInputProcessorProfiles* profiles = nullptr;
    if (SUCCEEDED(CoCreateInstance(CLSID_TF_InputProcessorProfiles, nullptr, CLSCTX_INPROC_SERVER,
                                   IID_ITfInputProcessorProfiles, (void**)&profiles)) && profiles) {
        profiles->RemoveLanguageProfile(CLSID_LingDongTSF, 0x0804, GUID_LingDongProfile);
        profiles->Unregister(CLSID_LingDongTSF);
        profiles->Release();
    }
    CoUninitialize();

    const std::wstring clsid = GuidString(CLSID_LingDongTSF);
    DeleteTree(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\CTF\\TIP\\" + clsid);
    DeleteTree(HKEY_CLASSES_ROOT, L"CLSID\\" + clsid);
    DeleteTree(HKEY_CURRENT_USER, L"SOFTWARE\\Microsoft\\CTF\\TIP\\" + clsid);
    return S_OK;
}

BOOL APIENTRY DllMain(HMODULE hModule, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) {
        g_dllModule = hModule;
        LingDongSetInstance((HINSTANCE)hModule);
        DisableThreadLibraryCalls(hModule);
    }
    return TRUE;
}
