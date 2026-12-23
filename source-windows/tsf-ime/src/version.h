#pragma once
// 单一版本号来源：rc 资源、日志、安装包都引用这里，避免各处不同步。
#define LD_VER_MAJOR 2
#define LD_VER_MINOR 9
#define LD_VER_PATCH 8
#define LD_VER_BUILD 0

#ifndef RC_INVOKED
#define LD_VER_WSTR L"2.9.8"
#endif
#define LD_VER_STR  "2.9.8"
