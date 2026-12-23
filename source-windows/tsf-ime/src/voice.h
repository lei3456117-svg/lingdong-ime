// 语音链路：TCP 客户端 + 流式字幕窗
// 协议见 voice_server.py：START / STOP / PARTIAL:<text> / FINAL:<text> / ERROR:<msg>
#pragma once
#include <windows.h>
#include <functional>
#include <string>

// 连接（必要时自动拉起 Python 语音服务）。失败返回 false，err 带原因。
bool VoiceConnect(const std::wstring& productRoot, std::wstring* err);
void VoiceShutdown();
bool VoiceAvailable();

// 按住右 Alt 期间调用
bool VoiceStart();
void VoiceStop();
void VoiceCancel();
void VoiceAck(bool ok, const char* reason);
void VoiceShowHint(const wchar_t* text);   // 借字幕条弹一句提示   // §7.3 提交回执（200ms 内）   // 短按误触：丢掉这段，不吐字

void VoiceSetInstance(HINSTANCE hInst);
void VoiceSetCallbacks(std::function<void(const std::wstring&)> onPartial,
                       std::function<void(const std::wstring&)> onFinal);
// 2.7.3 两段式上屏的修订：把刚上屏且未被改动的 oldText 原位换成 newText
void VoiceRevise(const std::wstring& oldText, const std::wstring& newText);
// v2.8.1 语音浮层定位：取光标屏幕坐标（Electron/Chromium 无 GDI caret，走 TSF GetTextExt）。
// 在 TSF UI 线程同步执行；失败返回 false，调用方退回 GetGUIThreadInfo/默认位。
bool VoiceCaretScreenPos(POINT* out);
