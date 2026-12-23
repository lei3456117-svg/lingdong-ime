#pragma once
#include <windows.h>
#include <msctf.h>

// 组字显示样式的 GUID（GUID_PROP_COMPOSING）
const GUID* LingDongComposingGuid();

// 提供给宿主的显示属性（蓝色下划线）
class CDisplayAttributeProvider : public ITfDisplayAttributeProvider {
public:
    CDisplayAttributeProvider() : m_ref(1) {}

    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override;
    STDMETHODIMP_(ULONG) AddRef() override;
    STDMETHODIMP_(ULONG) Release() override;

    STDMETHODIMP EnumDisplayAttributeInfo(IEnumTfDisplayAttributeInfo** ppEnum) override;
    STDMETHODIMP GetDisplayAttributeInfo(REFGUID guid, ITfDisplayAttributeInfo** ppInfo) override;

private:
    LONG m_ref;
};
