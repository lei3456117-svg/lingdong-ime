// 组字的显示样式（蓝色下划线）。
// TSF 不会自己画输入法的组字样式：宿主应用向 TIP 索取 ITfDisplayAttributeProvider，
// 拿到 GUID_PROP_COMPOSING 对应的 TF_DISPLAYATTRIBUTE 才按我们的样式渲染。
#include "display_attr.h"

#include <msctf.h>
#include <new>

// 系统约定：组字范围用这个 GUID 标记，显示属性也用同一个 GUID 匹配
static const GUID GUID_PROP_COMPOSING_ =
    {0xE12ACD0A, 0x08D8, 0x4E04, {0x8B, 0x4B, 0x8F, 0x6E, 0x0D, 0x1F, 0x0C, 0x4B}};

const GUID* LingDongComposingGuid() { return &GUID_PROP_COMPOSING_; }

// ---------------------------------------------------------------------------
class CDisplayAttributeInfo : public ITfDisplayAttributeInfo {
public:
    CDisplayAttributeInfo() : m_ref(1) {}

    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (riid == IID_IUnknown || riid == IID_ITfDisplayAttributeInfo) {
            *ppv = static_cast<ITfDisplayAttributeInfo*>(this);
        } else {
            return E_NOINTERFACE;
        }
        AddRef();
        return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_ref); }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = InterlockedDecrement(&m_ref);
        if (!r) delete this;
        return r;
    }

    STDMETHODIMP GetGUID(GUID* pguid) override {
        if (!pguid) return E_POINTER;
        *pguid = GUID_PROP_COMPOSING_;
        return S_OK;
    }

    STDMETHODIMP GetDescription(BSTR* pbstr) override {
        if (!pbstr) return E_POINTER;
        *pbstr = SysAllocString(L"灵动拼音 组字");
        return *pbstr ? S_OK : E_OUTOFMEMORY;
    }

    STDMETHODIMP GetAttributeInfo(TF_DISPLAYATTRIBUTE* pda) override {
        if (!pda) return E_POINTER;
        // 蓝字 + 蓝色实线下划线，和主流输入法一致
        const COLORREF kBlue = RGB(0, 120, 215);
        pda->crText.type = TF_CT_COLORREF;
        pda->crText.cr = kBlue;
        pda->crBk.type = TF_CT_NONE;
        pda->crBk.cr = 0;
        pda->lsStyle = TF_LS_SOLID;      // 实线
        pda->fBoldLine = TRUE;           // 加粗一点，弱视力也能看清
        pda->crLine.type = TF_CT_COLORREF;
        pda->crLine.cr = kBlue;
        pda->bAttr = TF_ATTR_INPUT;      // 尚未转换的输入
        return S_OK;
    }

    STDMETHODIMP SetAttributeInfo(const TF_DISPLAYATTRIBUTE*) override { return E_NOTIMPL; }
    STDMETHODIMP Reset() override { return S_OK; }

private:
    LONG m_ref;
};

// ---------------------------------------------------------------------------
class CDisplayAttributeEnumerator : public IEnumTfDisplayAttributeInfo {
public:
    CDisplayAttributeEnumerator() : m_ref(1), m_used(false) {}

    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (riid == IID_IUnknown || riid == IID_IEnumTfDisplayAttributeInfo) {
            *ppv = static_cast<IEnumTfDisplayAttributeInfo*>(this);
        } else {
            return E_NOINTERFACE;
        }
        AddRef();
        return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_ref); }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = InterlockedDecrement(&m_ref);
        if (!r) delete this;
        return r;
    }

    STDMETHODIMP Clone(IEnumTfDisplayAttributeInfo** ppEnum) override {
        if (!ppEnum) return E_POINTER;
        auto* e = new (std::nothrow) CDisplayAttributeEnumerator();
        if (!e) return E_OUTOFMEMORY;
        e->m_used = m_used;
        *ppEnum = e;
        return S_OK;
    }

    STDMETHODIMP Next(ULONG ulCount, ITfDisplayAttributeInfo** rgInfo, ULONG* pcFetched) override {
        if (!rgInfo) return E_POINTER;
        ULONG fetched = 0;
        if (ulCount > 0 && !m_used) {
            auto* info = new (std::nothrow) CDisplayAttributeInfo();
            if (!info) return E_OUTOFMEMORY;
            rgInfo[0] = info;
            fetched = 1;
            m_used = true;
        }
        if (pcFetched) *pcFetched = fetched;
        return fetched == ulCount ? S_OK : S_FALSE;
    }

    STDMETHODIMP Reset() override { m_used = false; return S_OK; }
    STDMETHODIMP Skip(ULONG ulCount) override {
        if (ulCount == 0) return S_OK;
        if (!m_used) { m_used = true; return S_OK; }
        return S_FALSE;
    }

private:
    LONG m_ref;
    bool m_used;
};

// ---------------------------------------------------------------------------
STDMETHODIMP CDisplayAttributeProvider::QueryInterface(REFIID riid, void** ppv) {
    if (!ppv) return E_POINTER;
    *ppv = nullptr;
    if (riid == IID_IUnknown || riid == IID_ITfDisplayAttributeProvider) {
        *ppv = static_cast<ITfDisplayAttributeProvider*>(this);
    } else {
        return E_NOINTERFACE;
    }
    AddRef();
    return S_OK;
}

STDMETHODIMP_(ULONG) CDisplayAttributeProvider::AddRef() {
    return InterlockedIncrement(&m_ref);
}

STDMETHODIMP_(ULONG) CDisplayAttributeProvider::Release() {
    ULONG r = InterlockedDecrement(&m_ref);
    if (!r) delete this;
    return r;
}

STDMETHODIMP CDisplayAttributeProvider::EnumDisplayAttributeInfo(
        IEnumTfDisplayAttributeInfo** ppEnum) {
    if (!ppEnum) return E_POINTER;
    auto* e = new (std::nothrow) CDisplayAttributeEnumerator();
    if (!e) return E_OUTOFMEMORY;
    *ppEnum = e;
    return S_OK;
}

STDMETHODIMP CDisplayAttributeProvider::GetDisplayAttributeInfo(
        REFGUID guid, ITfDisplayAttributeInfo** ppInfo) {
    if (!ppInfo) return E_POINTER;
    *ppInfo = nullptr;
    if (!IsEqualGUID(guid, GUID_PROP_COMPOSING_)) return E_INVALIDARG;
    auto* info = new (std::nothrow) CDisplayAttributeInfo();
    if (!info) return E_OUTOFMEMORY;
    *ppInfo = info;
    return S_OK;
}
