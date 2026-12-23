#pragma once
#include <windows.h>

// 指定窗口是否密码/安全输入框
bool IsSecureHwnd(HWND focus);

// 当前焦点是否在密码/安全输入框里。是的话输入法必须拒绝提交。
bool IsSecureFieldFocused();
