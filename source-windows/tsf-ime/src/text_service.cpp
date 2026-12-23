#include "text_service.h"
#include "voice.h"
#include "secure.h"
#include "version.h"
#include <mutex>
#include <algorithm>
#include "display_attr.h"
#include "guids.h"
#include "dict_engine.h"

#include <windows.h>
#include <strsafe.h>
#include <algorithm>
#include <cstdarg>
#include <cstdio>
#include <cwchar>
#include <cwctype>
#include <string>
#include <vector>
#include <atomic>
#include <thread>
#include <functional>
#include <memory>
#include <deque>
#include <unordered_map>

static HINSTANCE g_hInst = nullptr;
static HWND g_candWnd = nullptr;
static std::wstring g_candText;
static std::wstring g_candCode;   // pinyin shown above candidates
static std::vector<int> g_candConsume;  // 每个候选吃掉几个字母

// 候选窗口样式（2.7.3 苹果风：毛玻璃圆角卡 + 胶囊选中 + SF 系配色，Windows 原生 Acrylic）
static const COLORREF kBg        = RGB(255, 255, 255);      // 亚克力不可用时的实底兜底
static const COLORREF kTextColor = RGB(29, 29, 31);         // Apple label
static const COLORREF kCodeColor = RGB(138, 138, 142);       // Apple secondaryLabel
static const COLORREF kAccent    = RGB(0, 122, 255);         // Apple systemBlue #007AFF
static const COLORREF kBorder    = RGB(216, 216, 220);       // hairline
static const int      kPad       = 10;
static const int      kCodeFontH = 26;
static const int      kCandFontH = 24;
static const wchar_t* kFontName  = L"Segoe UI";   // GDI 安全（不可用可变字体命名实例！）
static bool g_candAcrylic = false;   // 毛玻璃改 opt-in：默认实底白卡，建 %LOCALAPPDATA%\LingDongTSF\acrylic 文件才开
static int g_candSel = 0;
static int g_candPage = 0;                 // 当前页（0 起）
static std::vector<std::wstring> g_candidates;

static int g_pageSize = 9;                 // 每页候选数（5/7/9，config.json 可改）
static const int kMaxCandidates = 90;      // 一次最多取 10 页
static std::wstring g_lastWord;            // C2：上一个上屏词/句（原版 pinyin_engine previous）

static inline size_t PageStart() { return (size_t)g_candPage * (size_t)g_pageSize; }
static inline int PageTotal() {
    return (int)((g_candidates.size() + (size_t)g_pageSize - 1) / (size_t)g_pageSize);
}
static inline int PageSelCount() {
    int remain = (int)g_candidates.size() - (int)PageStart();
    if (remain < 0) remain = 0;
    return remain < g_pageSize ? remain : g_pageSize;
}


static const wchar_t* kCandClass = L"LingDongTSFCandidate";

// ---------------------------------------------------------------------------
// Win10/11 原生 Acrylic（SetWindowCompositionAttribute，ACCENT_ENABLE_ACRYLICBLURBEHIND）。
// 未导出 API，动态取；失败时窗口退回实底白卡（老系统也能用）。
static bool EnableAcrylic(HWND hwnd, BYTE alpha, COLORREF rgb) {
    typedef struct { int AccentState; int AccentFlags; DWORD GradientColor; int AnimationId; } ACCENT_POLICY;
    typedef struct { int Attribute; void* pData; unsigned long dataSize; } WINCOMPATTRDATA;
    HMODULE u32 = GetModuleHandleW(L"user32.dll");
    if (!u32) return false;
    auto set = (BOOL(WINAPI*)(HWND, WINCOMPATTRDATA*))GetProcAddress(u32, "SetWindowCompositionAttribute");
    if (!set) return false;
    ACCENT_POLICY pol = {};
    pol.AccentState = 4;   // ACCENT_ENABLE_ACRYLICBLURBEHIND
    pol.GradientColor = ((DWORD)alpha << 24) | (DWORD)rgb;   // 0xAABBGGRR
    WINCOMPATTRDATA data = { 19 /* WCA_ACCENT_POLICY */, &pol, sizeof(pol) };   // NOLINT
    return set(hwnd, &data) != FALSE;
}

class CLingDongTextService;                       // 前向声明
static CLingDongTextService* PickVoiceServiceForForeground(DWORD* outFgTid = nullptr);
static std::atomic<CLingDongTextService*> g_voiceTarget{nullptr};
// 同一进程里可能有好几个输入法实例（每个文档/线程一个）。
// 语音定稿必须交给「拥有当前前台线程」的那个实例，否则拿不到文档上下文，
// 表现就是日志里的 "Commit: no context"。
static std::mutex g_instLock;
static std::vector<CLingDongTextService*> g_instances;
static bool IsLiveInstance(CLingDongTextService* p) {
    if (!p) return false;
    std::lock_guard<std::mutex> lk(g_instLock);
    return std::find(g_instances.begin(), g_instances.end(), p) != g_instances.end();
}

// 2.7.3 两段式上屏：记住最近一次语音上屏的文字与上下文。
// SenseVoice 定稿晚到时（revise），只有这段文字还原位未动才允许替换。
// 只在 UI 线程（编辑会话内）读写。
static std::wstring g_lastVoiceText;
static ITfContext* g_lastVoiceContext = nullptr;
static std::atomic<DWORD> g_lastVoiceThreadId{0};
static void ClearVoiceTail() {
    g_lastVoiceText.clear();
    g_lastVoiceThreadId.store(0);
    if (g_lastVoiceContext) { g_lastVoiceContext->Release(); g_lastVoiceContext = nullptr; }
}
static void RecordVoiceTail(ITfContext* ctx, const std::wstring& text) {
    ClearVoiceTail();
    // C2：语音上屏同样作为「上一个词」参与组合加成（原版 talk.on_final → previous）
    if (!text.empty()) g_lastWord = text;
    if (ctx && !text.empty()) {
        g_lastVoiceText = text;
        g_lastVoiceContext = ctx;
        g_lastVoiceThreadId.store(GetCurrentThreadId());
        ctx->AddRef();
    }
}

// 热键状态（A4 长按即说 / A5 双击常开 / A6 只认右侧修饰键）
static std::atomic<ULONGLONG> g_pressAt{0};
static std::atomic<ULONGLONG> g_lastTapAt{0};
static std::atomic<unsigned> g_pressGen{0};
static std::atomic<bool> g_alwaysOn{false};
static const ULONGLONG kLongPressMs = 200;   // 超过即长按
static const ULONGLONG kDoubleTapMs = 420;   // 两次短按间隔阈值

// E5 中英瞬切：单按 Shift 切换（Shift+字母 不算）
static std::atomic<bool> g_english{false};
static std::atomic<bool> g_shiftClean{false};
static std::atomic<ULONGLONG> g_shiftAt{0};
static std::atomic<ULONGLONG> g_modeSyncAt{0};   // 按键节流重读 mode/config 的上次时刻
static HWND g_modeWnd = nullptr;
static bool g_modeTipEn = false;

static void LogLine(const wchar_t* fmt, ...);   // 定义在下面

static std::wstring ModeFilePath() {
    wchar_t buf[MAX_PATH] = {};
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", buf, MAX_PATH);
    std::wstring dir = n ? std::wstring(buf, n) : std::wstring(L".");
    dir += L"\\LingDongTSF";
    CreateDirectoryW(dir.c_str(), nullptr);
    return dir + L"\\mode.txt";
}

static void SaveMode(bool english) {
    std::wstring path = ModeFilePath();
    HANDLE h = CreateFileW(path.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS,
                           FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) return;
    const char* v = english ? "en" : "zh";
    DWORD wrote = 0;
    WriteFile(h, v, 2, &wrote, nullptr);
    CloseHandle(h);
}

static void LoadMode() {
    std::wstring path = ModeFilePath();
    HANDLE h = CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING,
                           FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) return;
    char buf[8] = {};
    DWORD got = 0;
    if (ReadFile(h, buf, 2, &got, nullptr) && got >= 2) {
        g_english.store(buf[0] == 'e' && buf[1] == 'n');
    }
    CloseHandle(h);
}

// ---- 用户设置（%LOCALAPPDATA%\LingDongTSF\config.json，与「灵动输入法设置」窗口共享）----
static std::atomic<bool> g_punctFull{true};     // 中文标点全角
static std::atomic<bool> g_voiceEnabled{true};  // 语音输入开关
static std::atomic<UINT> g_voiceVk{VK_RMENU};   // 「按住说话」键（voice_key，默认右 Alt）
static std::atomic<bool> g_shiftToggle{true};   // 单按 Shift 切换中英文

static std::wstring ConfigFilePath() {
    wchar_t buf[MAX_PATH] = {};
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", buf, MAX_PATH);
    std::wstring dir = n ? std::wstring(buf, n) : std::wstring(L".");
    dir += L"\\LingDongTSF";
    CreateDirectoryW(dir.c_str(), nullptr);
    return dir + L"\\config.json";
}

// 设置窗正在「录制语音按键」时会写一个临时标记文件，录制期间暂停热键触发，
// 防止用户按旧热键/组合键时一边录制一边拉起录音。超 60 秒视为陈旧标记自动忽略。
static bool IsKeyRecordingActive() {
    wchar_t buf[MAX_PATH] = {};
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", buf, MAX_PATH);
    std::wstring path = (n ? std::wstring(buf, n) : std::wstring(L".")) + L"\\LingDongTSF\\recording_key";
    WIN32_FILE_ATTRIBUTE_DATA fad = {};
    if (!GetFileAttributesExW(path.c_str(), GetFileExInfoStandard, &fad)) return false;
    FILETIME nowFt = {};
    GetSystemTimeAsFileTime(&nowFt);
    ULARGE_INTEGER uNow = {}, uMod = {};
    uNow.LowPart = nowFt.dwLowDateTime; uNow.HighPart = nowFt.dwHighDateTime;
    uMod.LowPart = fad.ftLastWriteTime.dwLowDateTime; uMod.HighPart = fad.ftLastWriteTime.dwHighDateTime;
    if (uNow.QuadPart > uMod.QuadPart && (uNow.QuadPart - uMod.QuadPart) > 60ULL * 10000000ULL) return false;
    return true;
}

// 极简取值：只认三个数字键，不引第三方 JSON 解析器
static int ConfigInt(const std::string& s, const char* key, int def) {
    std::string k = std::string("\"") + key + "\"";
    size_t p = s.find(k);
    if (p == std::string::npos) return def;
    p = s.find(':', p + k.size());
    if (p == std::string::npos) return def;
    ++p;
    while (p < s.size() && (s[p] == ' ' || s[p] == '\t')) ++p;
    int v = 0;
    bool any = false;
    while (p < s.size() && s[p] >= '0' && s[p] <= '9') { v = v * 10 + (s[p] - '0'); ++p; any = true; }
    return any ? v : def;
}

// 取字符串值（只认简单 "key":"value"，value 里不含引号）
static std::string ConfigStr(const std::string& s, const char* key, const char* def) {
    std::string k = std::string("\"") + key + "\"";
    size_t p = s.find(k);
    if (p == std::string::npos) return def;
    p = s.find(':', p + k.size());
    if (p == std::string::npos) return def;
    ++p;
    while (p < s.size() && (s[p] == ' ' || s[p] == '\t')) ++p;
    if (p >= s.size() || s[p] != '"') return def;
    ++p;
    size_t e = s.find('"', p);
    if (e == std::string::npos) return def;
    return s.substr(p, e - p);
}

// ---- 语音键解析：支持任意组合键，如 "ctrl+shift+f9" / "alt+space" / "ralt" ----
static UINT VoiceNameToVk(const std::string& n) {
    if (n.size() == 1) {
        char c = n[0];
        if (c >= 'a' && c <= 'z') return (UINT)(c - 'a' + 'A');
        if (c >= '0' && c <= '9') return (UINT)c;
        return 0;
    }
    if (n.size() >= 2 && n[0] == 'f' && n.size() <= 3) {
        int num = 0;
        bool ok = true;
        for (size_t i = 1; i < n.size(); ++i) {
            if (n[i] < '0' || n[i] > '9') { ok = false; break; }
            num = num * 10 + (n[i] - '0');
        }
        if (ok && num >= 1 && num <= 24) return (UINT)(VK_F1 + num - 1);
    }
    static const struct { const char* n; UINT vk; } tab[] = {
        {"ralt", VK_RMENU}, {"lalt", VK_LMENU}, {"alt", VK_MENU},
        {"rctrl", VK_RCONTROL}, {"lctrl", VK_LCONTROL}, {"ctrl", VK_CONTROL},
        {"rshift", VK_RSHIFT}, {"lshift", VK_LSHIFT}, {"shift", VK_SHIFT},
        {"rwin", VK_RWIN}, {"lwin", VK_LWIN}, {"win", VK_LWIN},
        {"space", VK_SPACE}, {"tab", VK_TAB}, {"enter", VK_RETURN}, {"return", VK_RETURN},
        {"backspace", VK_BACK}, {"insert", VK_INSERT}, {"delete", VK_DELETE},
        {"home", VK_HOME}, {"end", VK_END}, {"pageup", VK_PRIOR}, {"pagedown", VK_NEXT},
        {"up", VK_UP}, {"down", VK_DOWN}, {"left", VK_LEFT}, {"right", VK_RIGHT},
        {"backtick", VK_OEM_3}, {"grave", VK_OEM_3},
        {"minus", VK_OEM_MINUS}, {"equal", VK_OEM_PLUS},
        {"lbracket", VK_OEM_4}, {"rbracket", VK_OEM_6}, {"backslash", VK_OEM_5},
        {"semicolon", VK_OEM_1}, {"quote", VK_OEM_7},
        {"comma", VK_OEM_COMMA}, {"period", VK_OEM_PERIOD}, {"slash", VK_OEM_2},
    };
    for (const auto& e : tab) if (n == e.n) return e.vk;
    return 0;
}

// 修饰键位：0x01 LCtrl 0x02 RCtrl 0x04 LAlt 0x08 RAlt 0x10 LShift 0x20 RShift 0x40 LWin 0x80 RWin
// 通用位（左右任一）：0x01 Ctrl 0x02 Alt 0x04 Shift 0x08 Win
static std::atomic<UINT> g_voiceSpecMask{0};
static std::atomic<UINT> g_voiceGenMask{0};
static std::atomic<bool> g_voiceHeld{false};
static std::atomic<bool> g_voicePure{false};   // 纯修饰键组合（如 ctrl+alt）

static bool IsModName(const std::string& n) {
    return n == "lctrl" || n == "rctrl" || n == "lalt" || n == "ralt" ||
           n == "lshift" || n == "rshift" || n == "lwin" || n == "rwin" ||
           n == "ctrl" || n == "alt" || n == "shift" || n == "win";
}

static bool ModMasks(const std::string& n, UINT& sm, UINT& gm) {
    if (n == "lctrl") sm |= 0x01;
    else if (n == "rctrl") sm |= 0x02;
    else if (n == "lalt") sm |= 0x04;
    else if (n == "ralt") sm |= 0x08;
    else if (n == "lshift") sm |= 0x10;
    else if (n == "rshift") sm |= 0x20;
    else if (n == "lwin") sm |= 0x40;
    else if (n == "rwin") sm |= 0x80;
    else if (n == "ctrl") gm |= 0x01;
    else if (n == "alt") gm |= 0x02;
    else if (n == "shift") gm |= 0x04;
    else if (n == "win") gm |= 0x08;
    else return false;
    return true;
}

static void ParseVoiceKey(const std::string& specIn) {
    std::string spec = specIn.empty() ? std::string("ralt") : specIn;
    std::vector<std::string> toks;
    size_t p = 0;
    while (true) {
        size_t q = spec.find('+', p);
        if (q == std::string::npos) q = spec.size();
        std::string t = spec.substr(p, q - p);
        while (!t.empty() && (t.front() == ' ' || t.front() == '\t')) t.erase(t.begin());
        while (!t.empty() && (t.back() == ' ' || t.back() == '\t')) t.pop_back();
        for (auto& c : t) { if (c >= 'A' && c <= 'Z') c = (char)(c - 'A' + 'a'); }
        if (!t.empty()) toks.push_back(t);
        if (q == spec.size()) break;
        p = q + 1;
    }
    UINT vk = VK_RMENU, sm = 0, gm = 0;
    bool pure = false;
    bool allMods = true;
    for (const auto& t : toks) if (!IsModName(t)) { allMods = false; break; }
    if (allMods) {
        bool singleSpecific = (toks.size() == 1 && toks[0] != "ctrl" && toks[0] != "alt" &&
                               toks[0] != "shift" && toks[0] != "win");
        if (singleSpecific) {
            vk = VoiceNameToVk(toks[0]);            // 具体某一侧的单键（ralt/lalt…）
            if (!vk) vk = VK_RMENU;
        } else {
            pure = true;                            // 纯修饰键组合（ctrl+alt 等）
            for (const auto& t : toks) {
                if (!ModMasks(t, sm, gm)) { sm = gm = 0; break; }
            }
        }
    } else if (toks.size() == 1) {
        vk = VoiceNameToVk(toks[0]);
        if (!vk) vk = VK_RMENU;
    } else {
        bool bad = false;
        for (size_t i = 0; i + 1 < toks.size(); ++i) {
            if (!ModMasks(toks[i], sm, gm)) { bad = true; break; }
        }
        UINT v = VoiceNameToVk(toks.back());
        if (bad || !v) { vk = VK_RMENU; sm = gm = 0; }
        else vk = v;
    }
    g_voiceVk.store(pure ? 0 : vk);
    g_voiceSpecMask.store(sm);
    g_voiceGenMask.store(gm);
    g_voicePure.store(pure);
}

static bool VkDown(UINT vk) { return (GetAsyncKeyState((int)vk) & 0x8000) != 0; }

static bool VoiceModsMatch() {
    UINT sm = g_voiceSpecMask.load(), gm = g_voiceGenMask.load();
    if ((sm & 0x01) && !VkDown(VK_LCONTROL)) return false;
    if ((sm & 0x02) && !VkDown(VK_RCONTROL)) return false;
    if ((sm & 0x04) && !VkDown(VK_LMENU)) return false;
    if ((sm & 0x08) && !VkDown(VK_RMENU)) return false;
    if ((sm & 0x10) && !VkDown(VK_LSHIFT)) return false;
    if ((sm & 0x20) && !VkDown(VK_RSHIFT)) return false;
    if ((sm & 0x40) && !VkDown(VK_LWIN)) return false;
    if ((sm & 0x80) && !VkDown(VK_RWIN)) return false;
    if (gm & 0x01) { if (!VkDown(VK_LCONTROL) && !VkDown(VK_RCONTROL)) return false; }
    if (gm & 0x02) { if (!VkDown(VK_LMENU) && !VkDown(VK_RMENU) && !VkDown(VK_MENU)) return false; }
    if (gm & 0x04) { if (!VkDown(VK_LSHIFT) && !VkDown(VK_RSHIFT)) return false; }
    if (gm & 0x08) { if (!VkDown(VK_LWIN) && !VkDown(VK_RWIN)) return false; }
    return true;
}

// 组合里的修饰键：松开它就结束说话
static bool VoiceIsModKey(UINT vk) {
    UINT sm = g_voiceSpecMask.load(), gm = g_voiceGenMask.load();
    switch (vk) {
        case VK_LCONTROL: return (sm & 0x01) || (gm & 0x01);
        case VK_RCONTROL: return (sm & 0x02) || (gm & 0x01);
        case VK_LMENU:    return (sm & 0x04) || (gm & 0x02);
        case VK_RMENU:    return (sm & 0x08) || (gm & 0x02);
        case VK_LSHIFT:   return (sm & 0x10) || (gm & 0x04);
        case VK_RSHIFT:   return (sm & 0x20) || (gm & 0x04);
        case VK_LWIN:     return (sm & 0x40) || (gm & 0x08);
        case VK_RWIN:     return (sm & 0x80) || (gm & 0x08);
        default: return false;
    }
}

static bool VoiceIsMainKey(UINT vk) {
    UINT main = g_voiceVk.load();
    if (vk == main) return true;
    // 远控兼容：右 Alt 也可能报成左 Alt / 通用 Alt
    if (main == VK_RMENU && (vk == VK_LMENU || vk == VK_MENU)) return true;
    return false;
}

// 按下语音键（或纯修饰键组合里的任一键）：统一在这里开录
static void VoicePressBegin(UINT vk) {
    if (!g_voiceEnabled.load()) return;
    if (IsKeyRecordingActive()) return;     // 设置窗正在录制热键，暂停触发
    if (!VoiceModsMatch()) return;          // 组合里的修饰键没一起按住
    if (g_voiceHeld.load()) return;         // 长按自动重复
    if (g_alwaysOn.load()) {                // 常开模式中再按一次 = 停止
        LogLine(L"voice always-on stop (hotkey down)");
        g_alwaysOn.store(false);
        VoiceStop();
        return;
    }
    ULONGLONG now = GetTickCount64();
    g_pressAt.store(now);
    unsigned gen = ++g_pressGen;
    g_voiceHeld.store(true);
    LogLine(L"voice press (hotkey vk=0x%X down)", vk);
    if (!VoiceStart()) {                    // 立即开录，避免丢掉开头 200ms
        LogLine(L"voice start failed");
    }
    std::thread([gen] {
        Sleep(200);
        if (g_pressGen.load() == gen) LogLine(L"voice long-press confirmed");
    }).detach();
}

static void LoadConfig() {
    std::wstring path = ConfigFilePath();
    HANDLE h = CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                           nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) return;
    char buf[2048] = {};
    DWORD got = 0;
    ReadFile(h, buf, sizeof(buf) - 1, &got, nullptr);
    CloseHandle(h);
    if (!got) return;
    std::string s(buf, got);
    g_punctFull.store(ConfigInt(s, "punct_full", 1) != 0);
    g_voiceEnabled.store(ConfigInt(s, "voice_enabled", 1) != 0);
    int page = ConfigInt(s, "cand_page", 9);
    if (page != 5 && page != 7 && page != 9) page = 9;
    g_pageSize = page;

    // 语音按键：支持组合键（ctrl+shift+f9 / alt+space / ralt …）
    std::string vkName = ConfigStr(s, "voice_key", "ralt");
    UINT prevVk = g_voiceVk.load();
    UINT prevSm = g_voiceSpecMask.load();
    UINT prevGm = g_voiceGenMask.load();
    bool prevPure = g_voicePure.load();
    ParseVoiceKey(vkName);
    if (prevVk != g_voiceVk.load() || prevSm != g_voiceSpecMask.load() ||
        prevGm != g_voiceGenMask.load() || prevPure != g_voicePure.load()) {
        g_voiceHeld.store(false);
        LogLine(L"config voice_key '%hs' -> vk=0x%X spec=0x%X gen=0x%X pure=%d",
                vkName.c_str(), g_voiceVk.load(), g_voiceSpecMask.load(),
                g_voiceGenMask.load(), g_voicePure.load() ? 1 : 0);
    }
    g_shiftToggle.store(ConfigInt(s, "shift_toggle", 1) != 0);
}

static LRESULT CALLBACK ModeWndProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    switch (msg) {
        case WM_TIMER:
            KillTimer(hwnd, 1);
            DestroyWindow(hwnd);
            g_modeWnd = nullptr;
            return 0;
        case WM_PAINT: {
            PAINTSTRUCT ps;
            HDC dc = BeginPaint(hwnd, &ps);
            RECT rc; GetClientRect(hwnd, &rc);
            HBRUSH bg = CreateSolidBrush(g_modeTipEn ? RGB(0, 122, 255) : RGB(40, 44, 52));
            FillRect(dc, &rc, bg);
            DeleteObject(bg);
            SetBkMode(dc, TRANSPARENT);
            SetTextColor(dc, RGB(255, 255, 255));
            HFONT f = CreateFontW(22, 0, 0, 0, FW_SEMIBOLD, 0, 0, 0, DEFAULT_CHARSET,
                                  OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
                                  DEFAULT_PITCH | FF_DONTCARE, kFontName);
            HFONT old = (HFONT)SelectObject(dc, f);
            const wchar_t* txt = g_modeTipEn ? L"英" : L"中";
            DrawTextW(dc, txt, 1, &rc, DT_CENTER | DT_VCENTER | DT_SINGLELINE);
            SelectObject(dc, old);
            DeleteObject(f);
            EndPaint(hwnd, &ps);
            return 0;
        }
        case WM_ERASEBKGND:
            return 1;
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

static void ShowModeTip(bool english) {
    static bool registered = false;
    if (!registered) {
        WNDCLASSW wc = {};
        wc.lpfnWndProc = ModeWndProc;
        wc.hInstance = GetModuleHandleW(nullptr);
        wc.lpszClassName = L"LingDongModeTip";
        wc.hbrBackground = nullptr;
        RegisterClassW(&wc);
        registered = true;
    }
    if (g_modeWnd) { DestroyWindow(g_modeWnd); g_modeWnd = nullptr; }
    g_modeTipEn = english;
    int x = 200, y = 200, w = 46, h = 38;
    GUITHREADINFO gti = {}; gti.cbSize = sizeof(gti);
    HWND fg = GetForegroundWindow();
    if (fg) {
        DWORD tid = GetWindowThreadProcessId(fg, nullptr);
        if (GetGUIThreadInfo(tid, &gti) && gti.hwndCaret) {
            POINT pt = {gti.rcCaret.left, gti.rcCaret.top};
            ClientToScreen(gti.hwndCaret, &pt);
            x = pt.x; y = pt.y - h - 44;
            if (y < 4) y = pt.y + 30;
        }
    }
    g_modeWnd = CreateWindowExW(WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_NOACTIVATE,
                                L"LingDongModeTip", L"", WS_POPUP, x, y, w, h,
                                nullptr, nullptr, GetModuleHandleW(nullptr), nullptr);
    LogLine(L"modeTip create hwnd=%p err=%lu at (%d,%d)", (void*)g_modeWnd, GetLastError(), x, y);
    if (g_modeWnd) {
        HRGN rgn = CreateRoundRectRgn(0, 0, w + 1, h + 1, (h + 1) / 2, (h + 1) / 2);   // 苹果胶囊：圆角=半高
        SetWindowRgn(g_modeWnd, rgn, TRUE);
        ShowWindow(g_modeWnd, SW_SHOWNOACTIVATE);
        SetTimer(g_modeWnd, 1, 750, nullptr);
    }
}

// 产品安装目录：优先读注册表，回退到默认安装路径
static std::wstring LingDongProductRoot() {
    HKEY key = nullptr;
    if (RegOpenKeyExW(HKEY_LOCAL_MACHINE, L"SOFTWARE\\LingDong", 0, KEY_READ, &key) == ERROR_SUCCESS) {
        wchar_t buf[MAX_PATH] = {};
        DWORD cb = sizeof(buf) - sizeof(wchar_t);
        DWORD type = 0;
        if (RegQueryValueExW(key, L"InstallDir", nullptr, &type, (LPBYTE)buf, &cb) == ERROR_SUCCESS) {
            RegCloseKey(key);
            return std::wstring(buf);
        }
        RegCloseKey(key);
    }
    return L"D:\\Program Files\\lingdong";
}

static void LogLine(const wchar_t* fmt, ...) {
    // Win32-only logging: no CRT FILE* here.  A DLL hosted by a process with a
    // different CRT must not share stdio state with its host.
    wchar_t body[1024];
    va_list ap;
    va_start(ap, fmt);
    StringCchVPrintfW(body, 1024, fmt, ap);
    va_end(ap);
    // 毫秒时间戳：诊断「异步会话何时真正执行」「松手到落字多久」全靠它。
    SYSTEMTIME st;
    GetLocalTime(&st);
    wchar_t line[1100];
    StringCchPrintfW(line, 1100, L"[%02d:%02d:%02d.%03d] %s",
                     st.wHour, st.wMinute, st.wSecond, st.wMilliseconds, body);
    wchar_t dir[MAX_PATH];
    GetTempPathW(MAX_PATH, dir);
    wchar_t path[MAX_PATH];
    StringCchPrintfW(path, MAX_PATH, L"%sld_tsf_%lu.log", dir, GetCurrentProcessId());
    HANDLE h = CreateFileW(path, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE,
                           nullptr, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) return;
    SetFilePointer(h, 0, nullptr, FILE_END);
    char utf8[4096];
    int len = WideCharToMultiByte(CP_UTF8, 0, line, -1, utf8, (int)sizeof(utf8), nullptr, nullptr);
    DWORD written = 0;
    if (len > 1) WriteFile(h, utf8, (DWORD)(len - 1), &written, nullptr);
    WriteFile(h, "\n", 1, &written, nullptr);
    CloseHandle(h);
}

void LingDongSetInstance(HINSTANCE hInst) { g_hInst = hInst; }

// ---------------------------------------------------------------------------
// UI 线程工作泵（语音定稿/修订必须及时执行）：
// 语音收包线程没有编辑权限——TF_ES_SYNC 跨线程直接 TF_E_SYNCHRONOUS，
// 旧的 TF_ES_ASYNC 要等宿主泵：Chrome 泵得勤立即执行；Electron 空闲时
// 要等下一次输入事件，表现为「松手不按空格就不上屏」。
// 方案：激活时在 UI 线程建隐藏消息窗；收包线程 PostMessage 把工作排回来，
// UI 线程上直接跑 SYNC 编辑会话，完全不依赖宿主何时泵。
// ---------------------------------------------------------------------------
struct ThreadPump {
    HWND hwnd = nullptr;
    std::deque<std::function<void()>> queue;
};
// 每 UI 线程独立泵窗：多实例跨线程（如 comdlg32 选文件夹弹窗）时绝不能把 B 线程任务投回 A 线程，
// 否则 PumpWndProc 里 `GetCurrentThreadId() != m_uiThread` 永远为真，导致同线程 SendMessage 无限递归卡死。
static std::mutex g_pumpLock;
static std::unordered_map<DWORD, ThreadPump> g_pumps;
#define WM_LD_PUMP (WM_APP + 0x273)

static LRESULT CALLBACK PumpWndProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    if (msg == WM_LD_PUMP) {
        DWORD tid = GetCurrentThreadId();
        for (;;) {
            std::function<void()> fn;
            {
                std::lock_guard<std::mutex> lk(g_pumpLock);
                auto it = g_pumps.find(tid);
                if (it == g_pumps.end() || it->second.queue.empty()) break;
                fn = std::move(it->second.queue.front());
                it->second.queue.pop_front();
            }
            if (fn) fn();
        }
        return 0;
    }
    if (msg == WM_NCDESTROY) {
        {
            std::lock_guard<std::mutex> lk(g_pumpLock);
            g_pumps.erase(GetCurrentThreadId());
        }
        return DefWindowProcW(hwnd, msg, wp, lp);
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

static void EnsurePumpWnd() {
    DWORD tid = GetCurrentThreadId();
    {
        std::lock_guard<std::mutex> lk(g_pumpLock);
        auto it = g_pumps.find(tid);
        if (it != g_pumps.end() && it->second.hwnd) return;
        static bool reg = false;
        if (!reg) {
            WNDCLASSW wc = {};
            wc.lpfnWndProc = PumpWndProc;
            wc.hInstance = GetModuleHandleW(nullptr);
            wc.lpszClassName = L"LingDongPump";
            RegisterClassW(&wc);
            reg = true;
        }
    }
    HWND hwnd = CreateWindowExW(0, L"LingDongPump", L"", 0, 0, 0, 0, 0,
                                HWND_MESSAGE, nullptr, GetModuleHandleW(nullptr), nullptr);
    DWORD err = GetLastError();
    if (hwnd) {
        std::lock_guard<std::mutex> lk(g_pumpLock);
        g_pumps[tid].hwnd = hwnd;
    }
    LogLine(L"pump window created tid=%lu hwnd=%p err=%lu", tid, (void*)hwnd, err);
}

static void RunOnUiThread(DWORD tid, std::function<void()> fn) {
    if (!tid || GetCurrentThreadId() == tid) { fn(); return; }
    HWND hwnd = nullptr;
    {
        std::lock_guard<std::mutex> lk(g_pumpLock);
        auto it = g_pumps.find(tid);
        if (it != g_pumps.end() && it->second.hwnd) {
            hwnd = it->second.hwnd;
            it->second.queue.push_back(std::move(fn));
        }
    }
    if (!hwnd) {
        LogLine(L"RunOnUiThread SKIP: no pump window for tid=%lu", tid);
        return;
    }
    // WinUI3 宿主（Win11 记事本等）空闲时不派发 PostMessage 到消息-only 窗口，
    // 跨线程优先 SendMessageTimeoutW；超时/失败再退回 PostMessageW。
    DWORD_PTR res = 0;
    if (!SendMessageTimeoutW(hwnd, WM_LD_PUMP, 0, 0,
                             SMTO_ABORTIFHUNG | SMTO_NORMAL, 2000, &res))
        PostMessageW(hwnd, WM_LD_PUMP, 0, 0);
}

// ---------------------------------------------------------------------------
// Candidate popup (plain Win32, topmost, never activates).
// ---------------------------------------------------------------------------
static LRESULT CALLBACK CandWndProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    switch (msg) {
        case WM_PAINT: {
            PAINTSTRUCT ps;
            HDC dc = BeginPaint(hwnd, &ps);
            RECT rc;
            GetClientRect(hwnd, &rc);
            // 苹果风毛玻璃：Acrylic 激活则不画实底，露出系统模糊；否则白卡兜底
            if (!g_candAcrylic) {
                HBRUSH bg = CreateSolidBrush(kBg);
                FillRect(dc, &rc, bg);
                DeleteObject(bg);
            }
            SetBkMode(dc, TRANSPARENT);

            // 拼音串（顶部，灰色小字）
            HFONT fCode = CreateFontW(kCodeFontH, 0, 0, 0, FW_SEMIBOLD, FALSE, FALSE, FALSE,
                                      DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                                      CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_DONTCARE, kFontName);
            HFONT oldFont = (HFONT)SelectObject(dc, fCode);
            SetTextColor(dc, kCodeColor);
            TextOutW(dc, kPad, kPad - 1, g_candCode.c_str(), (int)g_candCode.size());

            // 候选（横向，选中项蓝底白字）
            HFONT fCand = CreateFontW(kCandFontH, 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE,
                                      DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                                      CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_DONTCARE, kFontName);
            SelectObject(dc, fCand);
            int x = kPad;
            const int cy = kPad + kCodeFontH + 4;
            const size_t pBegin = PageStart();
            size_t pEnd = pBegin + g_pageSize;
            if (pEnd > g_candidates.size()) pEnd = g_candidates.size();
            for (size_t i = pBegin; i < pEnd; ++i) {
                wchar_t label[64];
                StringCchPrintfW(label, 64, L"%d  %s", (int)(i - pBegin + 1), g_candidates[i].c_str());
                SIZE sz = {};
                GetTextExtentPoint32W(dc, label, (int)wcslen(label), &sz);
                const int itemW = sz.cx + 14;
                if ((int)(i - pBegin) == g_candSel) {
                    // 苹果胶囊：systemBlue、圆角=半高
                    HBRUSH accent = CreateSolidBrush(kAccent);
                    HRGN rgn = CreateRoundRectRgn(x - 3, cy - 3, x + itemW, cy + kCandFontH + 5,
                                                  (kCandFontH + 8) / 2, (kCandFontH + 8) / 2);
                    FillRgn(dc, rgn, accent);
                    DeleteObject(rgn);
                    DeleteObject(accent);
                    SetTextColor(dc, RGB(255, 255, 255));
                } else {
                    SetTextColor(dc, kTextColor);
                }
                TextOutW(dc, x + 4, cy, label, (int)wcslen(label));
                x += itemW;
                if (x > rc.right - kPad - 20) break;   // 超宽就停，不再挤
            }
            // 页码：有多页才显示
            if (PageTotal() > 1) {
                wchar_t pageInfo[32];
                StringCchPrintfW(pageInfo, 32, L"%d/%d", g_candPage + 1, PageTotal());
                SelectObject(dc, fCode);
                SetTextColor(dc, kCodeColor);
                SIZE ps2 = {};
                GetTextExtentPoint32W(dc, pageInfo, (int)wcslen(pageInfo), &ps2);
                TextOutW(dc, rc.right - kPad - ps2.cx, cy + kCandFontH - kCodeFontH, pageInfo,
                         (int)wcslen(pageInfo));
            }

            SelectObject(dc, oldFont);
            DeleteObject(fCode);
            DeleteObject(fCand);

            // 1px hairline 描边（毛玻璃上的细边，苹果风）
            HPEN pen = CreatePen(PS_SOLID, 1, kBorder);
            HPEN oldPen = (HPEN)SelectObject(dc, pen);
            HBRUSH hollow = (HBRUSH)GetStockObject(NULL_BRUSH);
            HBRUSH oldBr = (HBRUSH)SelectObject(dc, hollow);
            RoundRect(dc, 0, 0, rc.right, rc.bottom, 14, 14);
            SelectObject(dc, oldPen);
            SelectObject(dc, oldBr);
            DeleteObject(pen);

            EndPaint(hwnd, &ps);
            return 0;
        }
        case WM_ERASEBKGND:
            return 1;
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

static void RegisterCandClass() {
    static bool done = false;
    if (done) return;
    WNDCLASSW wc = {};
    wc.lpfnWndProc = CandWndProc;
    wc.hInstance = g_hInst ? g_hInst : GetModuleHandle(nullptr);
    wc.lpszClassName = kCandClass;
    wc.hbrBackground = nullptr;           // 全自绘，避免闪白
    wc.style = CS_DROPSHADOW;             // 系统投影
    RegisterClassW(&wc);
    done = true;
}

static void UpdateCandText() {
    g_candText.clear();
    size_t begin = PageStart();
    size_t end = begin + g_pageSize;
    if (end > g_candidates.size()) end = g_candidates.size();
    for (size_t i = begin; i < end; ++i) {
        wchar_t buf[64];
        StringCchPrintfW(buf, 64, L"%d. %s", (int)(i - begin + 1), g_candidates[i].c_str());
        g_candText += buf;
        g_candText += L'\n';
    }
    if (!g_candText.empty()) g_candText.pop_back();
}


// ---------------------------------------------------------------------------
// 候选窗定位（2.7.3 修复「候选字不在输入文字下面」）：
// Chromium/Electron 的网页输入框不上报系统 caret（GetGUIThreadInfo 拿不到
// hwndCaret），旧逻辑回退到鼠标位置画候选窗。TSF 自己的版面接口
// ITfContextView::GetTextExt 在这些宿主里是准确的：直接问「组字末尾」的
// 屏幕坐标；拿不到再退回系统 caret / 鼠标位置（保持旧行为兜底）。
// ---------------------------------------------------------------------------
static ITfContext* g_candCtx = nullptr;    // 最近一次拼音组字的上下文
static ITfRange* g_candRange = nullptr;    // 最近一次拼音组字范围（末尾=光标位）

static void SetCandTrack(ITfContext* ctx, ITfRange* range) {
    if (g_candRange) { g_candRange->Release(); g_candRange = nullptr; }
    if (g_candCtx) { g_candCtx->Release(); g_candCtx = nullptr; }
    if (ctx && range) {
        g_candCtx = ctx; g_candCtx->AddRef();
        g_candRange = range; g_candRange->AddRef();
    }
}

// 只读会话：取「组字末尾（无组字则选区末尾）」的屏幕矩形
class CCaretPosSession : public ITfEditSession {
public:
    CCaretPosSession(ITfContext* ctx, ITfRange* range, POINT* out)
        : m_ref(1), m_ctx(ctx), m_range(range), m_out(out) {
        if (m_ctx) m_ctx->AddRef();
        if (m_range) m_range->AddRef();
    }
    ~CCaretPosSession() {
        if (m_range) m_range->Release();
        if (m_ctx) m_ctx->Release();
    }
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (riid == IID_IUnknown || riid == IID_ITfEditSession) *ppv = static_cast<ITfEditSession*>(this);
        else return E_NOINTERFACE;
        AddRef(); return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_ref); }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = InterlockedDecrement(&m_ref);
        if (!r) delete this;
        return r;
    }
    STDMETHODIMP DoEditSession(TfEditCookie ec) override {
        if (!m_out || !m_ctx) return S_OK;
        ITfContextView* view = nullptr;
        if (FAILED(m_ctx->GetActiveView(&view)) || !view) return S_OK;
        // Chromium/Electron 的 GetTextExt 要求查询区间非空（折叠区间直接
        // 返回 TS_E_NOLAYOUT，2.7.3 第一版折叠后查询就是这个坑），
        // 所以整段组字范围原样去问，坐标取矩形左下角（组字文本左端下方）。
        ITfRange* r = nullptr;
        if (m_range && SUCCEEDED(m_range->Clone(&r)) && r) {
            // 保留组字范围（start..end），不 Collapse
        }
        if (!r) {                                    // 没有组字范围：用当前选区
            TF_SELECTION sel; ULONG n = 0;
            if (SUCCEEDED(m_ctx->GetSelection(ec, TF_DEFAULT_SELECTION, 1, &sel, &n)) && n && sel.range) {
                if (SUCCEEDED(sel.range->Clone(&r)) && r) { /* 同样保留原区间 */ }
                sel.range->Release();
            }
        }
        if (r) {
            // 空区间（选区已折叠）向后扩 1 个字符再查，折叠区间宿主不认
            wchar_t probe[2] = {}; ULONG got = 0;
            if (SUCCEEDED(r->GetText(ec, 0, probe, 1, &got)) && got == 0) {
                LONG shifted = 0;
                r->ShiftStart(ec, -1, &shifted, nullptr);
            }
            RECT rc = {}; BOOL clipped = FALSE;
            HRESULT hr = view->GetTextExt(ec, r, &rc, &clipped);
            if (SUCCEEDED(hr) && rc.bottom > 0) {
                m_out->x = rc.left;
                m_out->y = rc.bottom;
            } else {
                LogLine(L"candPos GetTextExt unavailable hr=0x%08X rc=(%ld,%ld,%ld,%ld) -> fallback",
                        hr, rc.left, rc.top, rc.right, rc.bottom);
            }
            r->Release();
        }
        view->Release();
        return S_OK;
    }
private:
    LONG m_ref;
    ITfContext* m_ctx;
    ITfRange* m_range;
    POINT* m_out;
};

// 同步只读会话在键回调里是安全的（SyncComposition 本来就用 SYNC|READWRITE），
// 失败（宿主拒绝/无版面）返回 false，调用方走旧定位逻辑。
static bool QueryCaretScreenPos(POINT* out) {
    if (!g_candCtx || !out) return false;
    POINT pt = {0, 0};
    auto* sess = new CCaretPosSession(g_candCtx, g_candRange, &pt);
    HRESULT phr = S_OK;
    HRESULT hr = g_candCtx->RequestEditSession(0, sess, TF_ES_SYNC | TF_ES_READ, &phr);
    sess->Release();
    if (SUCCEEDED(hr) && SUCCEEDED(phr) && (pt.x || pt.y)) { *out = pt; return true; }
    return false;
}

static void ShowCandWindow() {
    if (g_candidates.empty()) {
        if (g_candWnd) { DestroyWindow(g_candWnd); g_candWnd = nullptr; }
        return;
    }
    UpdateCandText();
    RegisterCandClass();

    int x = 100, y = 100;
    bool placed = false;
    POINT tsfPt = {};
    // 首选：TSF 版面接口直接问宿主要「组字末尾」的屏幕坐标。
    // Chromium/Electron 网页输入框不上报系统 caret，旧逻辑会退到鼠标位置，
    // 表现为「候选字不在输入文字下面」。
    if (QueryCaretScreenPos(&tsfPt)) {
        x = tsfPt.x; y = tsfPt.y + 4; placed = true;
    }
    if (!placed) {
        GUITHREADINFO gti = {};
        gti.cbSize = sizeof(gti);
        HWND fg = GetForegroundWindow();
        if (fg) {
            DWORD tid = GetWindowThreadProcessId(fg, nullptr);
            if (GetGUIThreadInfo(tid, &gti) && gti.hwndCaret) {
                x = gti.rcCaret.left;
                y = gti.rcCaret.bottom + 4;
            }
        }
        // 客户端坐标 -> 屏幕坐标（原代码直接用 rcCaret 的客户区坐标是 bug，窗口会错位）
        if (gti.hwndCaret) {
            POINT pt = { gti.rcCaret.left, gti.rcCaret.bottom + 6 };
            ClientToScreen(gti.hwndCaret, &pt);
            x = pt.x; y = pt.y;
        } else {
            POINT cur = {};
            GetCursorPos(&cur);          // 拿不到光标就用鼠标位置，别贴左上角
            x = cur.x; y = cur.y + 20;
        }
    }

    // 量一下内容宽度，卡片自适应
    HDC measure = GetDC(nullptr);
    HFONT fM = CreateFontW(kCandFontH, 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE,
                           DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                           CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_DONTCARE, kFontName);
    HFONT oldM = (HFONT)SelectObject(measure, fM);
    int totalW = kPad;
    {
    size_t mBegin = PageStart();
    size_t mEnd = mBegin + g_pageSize;
    if (mEnd > g_candidates.size()) mEnd = g_candidates.size();
    for (size_t i = mBegin; i < mEnd; ++i) {
        wchar_t label[64];
        StringCchPrintfW(label, 64, L"%d  %s", (int)(i - mBegin + 1), g_candidates[i].c_str());
        SIZE sz = {};
        GetTextExtentPoint32W(measure, label, (int)wcslen(label), &sz);
        totalW += sz.cx + 14;
        if (totalW > 900) break;
    }
    }
    if (PageTotal() > 1) totalW += 56;   // 给页码留位置
    SelectObject(measure, oldM);
    DeleteObject(fM);
    ReleaseDC(nullptr, measure);

    int w = totalW + kPad;
    if (w < 180) w = 180;
    int h = kPad + kCodeFontH + 4 + kCandFontH + kPad;
    // 聊天输入框常贴屏幕底部：放不下就整体上移，保证完整可见
    {
        int vTop = GetSystemMetrics(SM_YVIRTUALSCREEN);
        int vBottom = vTop + GetSystemMetrics(SM_CYVIRTUALSCREEN);
        if (y + h > vBottom) {
            y = vBottom - h - 8;
            if (y < vTop) y = vTop;
        }
    }
    if (!g_candWnd) {
        // 注意：不能加 WS_EX_LAYERED —— 分层窗口的 GDI 内容 alpha=0，配合亚克力会整窗透明（字看不见）。
        // 亚克力（SetWindowCompositionAttribute）在普通窗口上就能工作。
        g_candWnd = CreateWindowExW(WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_NOACTIVATE,
                                    kCandClass, L"", WS_POPUP,
                                    x, y, w, h, nullptr, nullptr,
                                    g_hInst ? g_hInst : GetModuleHandle(nullptr), nullptr);
        if (g_candWnd) {
            // 毛玻璃改为 opt-in：默认实底白卡（GDI 文字最清晰）；想尝鲜就建
            // %LOCALAPPDATA%\LingDongTSF\acrylic 空文件（实测定版前先默认关）。
            wchar_t kb[MAX_PATH] = {};
            DWORD kn = GetEnvironmentVariableW(L"LOCALAPPDATA", kb, MAX_PATH);
            bool wantAcr = false;
            if (kn) {
                std::wstring kf = std::wstring(kb, kn) + L"\\LingDongTSF\\acrylic";
                wantAcr = GetFileAttributesW(kf.c_str()) != INVALID_FILE_ATTRIBUTES;
            }
            g_candAcrylic = false;   // 先复位：删了 acrylic 文件后再弹窗不能停留旧 true（窗类无背景刷，会漏底）
            if (wantAcr) {
                g_candAcrylic = EnableAcrylic(g_candWnd, 232, RGB(252, 252, 253));
            }
            LogLine(L"cand acrylic=%d wantAcr=%d", (int)g_candAcrylic, (int)wantAcr);
        }
    }
    if (g_candWnd) {
        SetWindowPos(g_candWnd, HWND_TOPMOST, x, y, w, h, SWP_SHOWWINDOW | SWP_NOACTIVATE);
        HRGN rgn = CreateRoundRectRgn(0, 0, w + 1, h + 1, 14, 14);
        SetWindowRgn(g_candWnd, rgn, TRUE);   // 圆角，rgn 归系统所有
        InvalidateRect(g_candWnd, nullptr, TRUE);
    }
}

static void HideCandWindow() {
    if (g_candWnd) { DestroyWindow(g_candWnd); g_candWnd = nullptr; }
}

// ---------------------------------------------------------------------------
// Edit session: insert committed text at the current selection.
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// 替换式组字：把已输入的拼音写进文档并随键入更新，空格时整段替换成汉字。
// 没有 ITfComposition 的下划线，但用户在输入框里能直接看见自己打了什么。
// ---------------------------------------------------------------------------


// ---------------------------------------------------------------------------
// 真正的 TSF 组字：ITfContextComposition::StartComposition
// 这样系统会给组字加下划线，用户在输入框里能直接看见正在打的拼音。
// ---------------------------------------------------------------------------
class CCompEditSession : public ITfEditSession {
public:
    enum Mode { START, UPDATE, FINISH };

    CCompEditSession(ITfContext* ctx, Mode mode, const std::wstring& text,
                     ITfComposition** compSlot, ITfRange** rangeSlot, ITfCompositionSink* sink,
                     bool voice = false)
        : m_ref(1), m_ctx(ctx), m_mode(mode), m_text(text),
          m_comp(compSlot), m_range(rangeSlot), m_sink(sink), m_voice(voice) {
        if (m_ctx) m_ctx->AddRef();
    }
    ~CCompEditSession() { if (m_ctx) m_ctx->Release(); }

    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (riid == IID_IUnknown || riid == IID_ITfEditSession) *ppv = static_cast<ITfEditSession*>(this);
        else return E_NOINTERFACE;
        AddRef(); return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_ref); }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = InterlockedDecrement(&m_ref);
        if (!r) delete this;
        return r;
    }

    STDMETHODIMP DoEditSession(TfEditCookie ec) override {
        if (!m_comp || !m_range) return E_FAIL;

        // 防御：已有组字对象时又来一个 START（流式 partial 在首个 START 会话
        // 执行前连续到达的历史竞态，日志实测出现过双 START），一律降级为
        // UPDATE —— 绝不再建第二个组字：第一个会变孤儿留在文档里，FINISH 后
        // 同一段文字重复上屏（「把前面的内容复制出来」）。
        if (m_mode == START && *m_comp && *m_range) {
            LogLine(L"composition START dedup -> UPDATE");
            m_mode = UPDATE;
        } else if (m_mode == START && *m_comp) {
            LogLine(L"composition START dedup -> drop (no range)");
            return E_FAIL;
        }

        if (m_mode == START) {
            TF_SELECTION sel;
            ULONG n = 0;
            if (FAILED(m_ctx->GetSelection(ec, TF_DEFAULT_SELECTION, 1, &sel, &n)) || n == 0) {
                LogLine(L"StartComp: no selection");
                return E_FAIL;
            }
            ITfContextComposition* cc = nullptr;
            HRESULT hr = m_ctx->QueryInterface(IID_ITfContextComposition, (void**)&cc);
            if (FAILED(hr) || !cc) {
                sel.range->Release();
                LogLine(L"StartComp: no ITfContextComposition hr=0x%08X", hr);
                return E_FAIL;
            }
            ITfComposition* comp = nullptr;
            hr = cc->StartComposition(ec, sel.range, m_sink, &comp);
            cc->Release();
            sel.range->Release();
            if (FAILED(hr) || !comp) {
                LogLine(L"StartComposition failed hr=0x%08X", hr);
                return E_FAIL;
            }
            *m_comp = comp;
            comp->GetRange(m_range);
            if (*m_range && !m_text.empty())
                (*m_range)->SetText(ec, 0, m_text.c_str(), (LONG)m_text.size());
            // 标记为「组字中」，宿主据此套用我们的显示属性（蓝色下划线）
            if (*m_range) {
                ITfProperty* prop = nullptr;
                if (SUCCEEDED(m_ctx->GetProperty(*LingDongComposingGuid(), &prop)) && prop) {
                    VARIANT v;
                    VariantInit(&v);
                    v.vt = VT_I4;
                    v.lVal = 1;
                    prop->SetValue(ec, *m_range, &v);
                    prop->Release();
                }
            }
            LogLine(L"composition START '%s'", m_text.c_str());
            return S_OK;
        }

        if (m_mode == UPDATE) {
            if (!*m_range) return E_FAIL;
            HRESULT hr = (*m_range)->SetText(ec, 0, m_text.c_str(), (LONG)m_text.size());
            // SetText 之后组字属性会被清掉，宿主就不再画下划线 ——
            // 实测"下划线时有时无"就是这个原因，所以每次更新都要重设。
            ITfProperty* prop = nullptr;
            if (SUCCEEDED(m_ctx->GetProperty(*LingDongComposingGuid(), &prop)) && prop) {
                VARIANT v;
                VariantInit(&v);
                v.vt = VT_I4;
                v.lVal = 1;
                prop->SetValue(ec, *m_range, &v);
                prop->Release();
            }
            return hr;
        }

        // FINISH：写入最终文字（取消时传空串）再结束组字。
        // 兜底：如果 START 会话还没执行（异步排队中），这里没有组字对象，
        // 那就直接把文字插到当前选区，绝不能把用户说的话丢掉。
        if (!*m_comp && !*m_range) {
            if (!m_text.empty()) {
                TF_SELECTION sel;
                ULONG n = 0;
                if (SUCCEEDED(m_ctx->GetSelection(ec, TF_DEFAULT_SELECTION, 1, &sel, &n)) && n) {
                    sel.range->SetText(ec, 0, m_text.c_str(), (LONG)m_text.size());
                    sel.range->Collapse(ec, TF_ANCHOR_END);
                    m_ctx->SetSelection(ec, 1, &sel);
                    sel.range->Release();
                }
            }
            LogLine(L"composition FINISH(直接插入) '%s'", m_text.c_str());
            if (m_voice) RecordVoiceTail(m_ctx, m_text);
            else if (!m_text.empty()) ClearVoiceTail();
            return S_OK;
        }
        if (*m_range)
            (*m_range)->SetText(ec, 0, m_text.c_str(), (LONG)m_text.size());
        if (*m_comp) {
            (*m_comp)->EndComposition(ec);
            (*m_comp)->Release();
            *m_comp = nullptr;
        }
        if (*m_range) {
            // 组字结束后把光标收拢到文字末尾。不收拢的话选区仍覆盖刚上屏的文字：
            // ① 再按一个键会把整段替换掉；② 两段式 revise 的前置检查会误判"光标后有字"而跳过。
            (*m_range)->Collapse(ec, TF_ANCHOR_END);
            TF_SELECTION sel;
            sel.range = *m_range;
            sel.style.ase = TF_AE_NONE;
            sel.style.fInterimChar = FALSE;
            m_ctx->SetSelection(ec, 1, &sel);
            (*m_range)->Release();
            *m_range = nullptr;
        }
        LogLine(L"composition FINISH '%s'", m_text.c_str());
        if (m_voice) RecordVoiceTail(m_ctx, m_text);
        else if (!m_text.empty()) ClearVoiceTail();
        return S_OK;
    }

private:
    LONG m_ref;
    ITfContext* m_ctx;
    Mode m_mode;
    std::wstring m_text;
    ITfComposition** m_comp;
    ITfRange** m_range;
    ITfCompositionSink* m_sink;
    bool m_voice;   // 语音组字：FINISH 后记录尾巴，供 revise 原位修订
};

class CCommitEditSession : public ITfEditSession {
public:
    CCommitEditSession(ITfContext* ctx, const std::wstring& text, bool voice = false)
        : m_ref(1), m_ctx(ctx), m_text(text), m_voice(voice) { if (m_ctx) m_ctx->AddRef(); }
    ~CCommitEditSession() { if (m_ctx) m_ctx->Release(); }

    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (riid == IID_IUnknown || riid == IID_ITfEditSession) *ppv = static_cast<ITfEditSession*>(this);
        else return E_NOINTERFACE;
        AddRef(); return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_ref); }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = InterlockedDecrement(&m_ref);
        if (!r) delete this;
        return r;
    }
    STDMETHODIMP DoEditSession(TfEditCookie ec) override {
        LogLine(L"DoEditSession enter ec=%u", ec);
        ITfInsertAtSelection* ins = nullptr;
        if (FAILED(m_ctx->QueryInterface(IID_ITfInsertAtSelection, (void**)&ins)) || !ins) return E_FAIL;
        ITfRange* range = nullptr;
        // Query-only gives us a zero-length range at the insertion point;
        // SetText performs the actual commit without creating a composition.
        HRESULT hr = ins->InsertTextAtSelection(ec, TF_IAS_QUERYONLY,
                                                m_text.c_str(), (LONG)m_text.size(), &range);
        ins->Release();
        if (SUCCEEDED(hr) && range) {
            hr = range->SetText(ec, 0, m_text.c_str(), (LONG)m_text.size());
            range->Release();
        }
        LogLine(L"DoEditSession commit='%s' hr=0x%08X", m_text.c_str(), hr);
        if (SUCCEEDED(hr)) {
            if (m_voice) RecordVoiceTail(m_ctx, m_text);
            else if (!m_text.empty()) ClearVoiceTail();   // 拼音上屏使语音修订失效
        }
        return hr;
    }
private:
    LONG m_ref;
    ITfContext* m_ctx;
    std::wstring m_text;
    bool m_voice;
};

// ---------------------------------------------------------------------------
// The text service.
// ---------------------------------------------------------------------------
class CLingDongTextService :
    public ITfTextInputProcessor,
    public ITfThreadMgrEventSink,
    public ITfKeyEventSink,
    public ITfCompositionSink,
    public ITfDisplayAttributeProvider
{
public:
    CLingDongTextService() : m_ref(1), m_tid(0), m_pThreadMgr(nullptr), m_pDocMgr(nullptr),
                             m_threadCookie(0), m_uiThread(GetCurrentThreadId()) {}
    ~CLingDongTextService() {
        if (m_pThreadMgr) m_pThreadMgr->Release();
        if (m_pDocMgr) m_pDocMgr->Release();
    }

    // IUnknown
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (riid == IID_IUnknown || riid == IID_ITfTextInputProcessor)
            *ppv = static_cast<ITfTextInputProcessor*>(this);
        else if (riid == IID_ITfThreadMgrEventSink)
            *ppv = static_cast<ITfThreadMgrEventSink*>(this);
        else if (riid == IID_ITfKeyEventSink)
            *ppv = static_cast<ITfKeyEventSink*>(this);
        else if (riid == IID_ITfCompositionSink)
            *ppv = static_cast<ITfCompositionSink*>(this);
        else if (riid == IID_ITfDisplayAttributeProvider)
            *ppv = static_cast<ITfDisplayAttributeProvider*>(this);
        else return E_NOINTERFACE;
        AddRef();
        return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_ref); }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = InterlockedDecrement(&m_ref);
        if (!r) delete this;
        return r;
    }

    // ITfTextInputProcessor
    STDMETHODIMP Activate(ITfThreadMgr* ptim, TfClientId tid) override {
        LogLine(L"Activate tid=%u  [IME v" LD_VER_WSTR L"]", tid);
        m_tid = tid;
        m_pThreadMgr = ptim;
        if (m_pThreadMgr) m_pThreadMgr->AddRef();
        // 语音定稿/修订要排回本线程同步执行（每线程独立隐藏消息泵窗）
        EnsurePumpWnd();

        if (!DictEngine::Instance().Ready()) {
            wchar_t path[MAX_PATH];
            GetModuleFileNameW(g_hInst ? g_hInst : GetModuleHandle(nullptr), path, MAX_PATH);
            wchar_t* slash = wcsrchr(path, L'\\');
            if (slash) {
                wcscpy_s(slash + 1, MAX_PATH - (slash + 1 - path), L"ld_dict.bin");
                bool ok = DictEngine::Instance().Load(path);
                LogLine(L"load dict '%s' => %d, entries=%zu", path, ok, DictEngine::Instance().EntryCount());
                // v2.8.1 中英混输：英文词表与 ld_dict.bin 同目录
                wcscpy_s(slash + 1, MAX_PATH - (slash + 1 - path), L"english_words.txt");
                bool eok = DictEngine::Instance().LoadEnglish(path);
                LogLine(L"load english_words => %d", eok);
                // C1 词频学习：user_freq.json 与 mode/config 同目录（%LOCALAPPDATA%\LingDongTSF）
                wchar_t ubuf[MAX_PATH] = {};
                DWORD un = GetEnvironmentVariableW(L"LOCALAPPDATA", ubuf, MAX_PATH);
                if (un) {
                    std::wstring udir = std::wstring(ubuf, un) + L"\\LingDongTSF";
                    CreateDirectoryW(udir.c_str(), nullptr);
                    bool uok = DictEngine::Instance().LoadUserFreq(udir + L"\\user_freq.json");
                    LogLine(L"load user_freq => %d", uok);
                    // v2.9.0 个人词库：常用的提序 + 主词库没有的专有名词补词
                    bool pok = DictEngine::Instance().LoadPersonal(
                        (udir + L"\\personal_dict.txt").c_str());
                    LogLine(L"load personal_dict => %d", pok);
                    bool cok = DictEngine::Instance().LoadContext(
                        (udir + L"\\context_dict.txt").c_str());
                    LogLine(L"load context_dict => %d", cok);
                }
            }
        }

        if (m_pThreadMgr) {
            ITfSource* source = nullptr;
            if (SUCCEEDED(m_pThreadMgr->QueryInterface(IID_ITfSource, (void**)&source)) && source) {
                source->AdviseSink(IID_ITfThreadMgrEventSink,
                                   static_cast<ITfThreadMgrEventSink*>(this), &m_threadCookie);
                source->Release();
            }
            ITfKeystrokeMgr* km = nullptr;
            if (SUCCEEDED(m_pThreadMgr->QueryInterface(IID_ITfKeystrokeMgr, (void**)&km)) && km) {
                HRESULT hr = km->AdviseKeyEventSink(tid, static_cast<ITfKeyEventSink*>(this), TRUE);
                LogLine(L"AdviseKeyEventSink hr=0x%08X", hr);
                km->Release();
            }
        }
        // 语音：注册回调 + 后台连接（加载模型要十几秒，不能阻塞 Activate）
        LoadMode();
        LoadConfig();
        {
            std::lock_guard<std::mutex> lk(g_instLock);
            if (std::find(g_instances.begin(), g_instances.end(), this) == g_instances.end()) {
                g_instances.push_back(this);
            }
            g_voiceTarget.store(this);
            LogLine(L"Activate inst=%p uiTid=%lu (实例数 %zu)", (void*)this, m_uiThread, g_instances.size());
        }
        VoiceSetCallbacks(
            [](const std::wstring& partial) {
                CLingDongTextService* svc = PickVoiceServiceForForeground();
                if (svc && !partial.empty()) svc->VoiceCompose(partial, false);
            },
            [](const std::wstring& finalText) {
                DWORD fgTid = 0;
                CLingDongTextService* svc = PickVoiceServiceForForeground(&fgTid);
                LogLine(L"voice final '%s' fgTid=%u svc=%p (实例数 %zu)",
                        finalText.c_str(), fgTid, (void*)svc,
                        [&]{ std::lock_guard<std::mutex> lk(g_instLock); return g_instances.size(); }());
                if (svc) svc->CommitVoice(finalText);
            });
        std::thread([] {
            std::wstring err;
            if (VoiceConnect(LingDongProductRoot(), &err)) {
                LogLine(L"voice connected");
            } else {
                LogLine(L"voice connect failed: %s", err.c_str());
            }
        }).detach();
        return S_OK;
    }

    // 语音定稿走这里（来自收包线程）
    void CommitVoice(const std::wstring& text) {
        if (text.empty()) return;
        // 收包线程：排回 UI 线程同步落字。绝不依赖宿主泵——Chrome 泵得勤，
        // Electron 空闲时要等下一次输入（「松手不按空格就不上屏」的根因）。
        if (GetCurrentThreadId() != m_uiThread) {
            RunOnUiThread(m_uiThread, [this, text]() {
                if (IsLiveInstance(this)) CommitVoice(text);
                else LogLine(L"CommitVoice SKIP: inst=%p not live", (void*)this);
            });
            return;
        }
        // §7.3 安全输入框绝不写入，并回执告诉语音侧把文字留在自己的浮条里
        if (IsSecureFieldFocused()) {
            LogLine(L"CommitVoice REFUSED: secure field");
            VoiceAck(false, "not_editable");
            VoiceShowHint(L"密码框不输入");
            return;
        }
        // 2.7.3 竞态修复：同步记录语音尾巴。两段式下 revise 比 final 晚 ~300-500ms 到，
        // 而异步上屏会话（RecordVoiceTail 原在其 DoEditSession 内）此刻可能还没被宿主泵到，
        // 导致 g_lastVoiceText 为空、revise 被闸门挡掉。这里在请求上屏的同时就把尾巴记上；
        // TSF 异步会话按 FIFO 排队，revise 会话必在上屏会话之后执行（那时文本已落盘），
        // 若上屏最终没执行，revise 的反向精确匹配找不到原文会自动 SKIP，绝不会损坏文本。
        {
            ITfContext* tctx = AcquireContext();
            if (tctx) { RecordVoiceTail(tctx, text); tctx->Release(); }
        }
        if (m_voiceActive || m_voiceComp || m_voiceRange) {
            // 只请求定稿，绝不能在这里清空指针：
            // 会话是异步的，提前清空会让 FINISH 走"直接插入"兜底，
            // 而组字里的文字还在 —— 于是同一句话上屏两次。
            // 指针由 FINISH 会话自己释放并置空。
            VoiceCompose(text, true);
        } else {
            Reset();
            Commit(nullptr, text, /*voice=*/true);
        }
        VoiceAck(true, nullptr);
    }

    STDMETHODIMP Deactivate() override {
        LogLine(L"Deactivate");
        HideCandWindow();
        ClearVoiceTail();
        SetCandTrack(nullptr, nullptr);
        {
            std::lock_guard<std::mutex> lk(g_instLock);
            g_instances.erase(std::remove(g_instances.begin(), g_instances.end(), this),
                              g_instances.end());
            if (g_voiceTarget.load() == this) {
                // 另一实例仍存活时必须回落，否则其后续语音会被全部静默丢弃。
                g_voiceTarget.store(g_instances.empty() ? nullptr : g_instances.back());
            }
            LogLine(L"Deactivate inst=%p -> target=%p (实例数 %zu)",
                    (void*)this, (void*)g_voiceTarget.load(), g_instances.size());
        }
        if (m_pThreadMgr) {
            ITfKeystrokeMgr* km = nullptr;
            if (SUCCEEDED(m_pThreadMgr->QueryInterface(IID_ITfKeystrokeMgr, (void**)&km)) && km) {
                km->UnadviseKeyEventSink(m_tid);
                km->Release();
            }
            ITfSource* source = nullptr;
            if (m_threadCookie && SUCCEEDED(m_pThreadMgr->QueryInterface(IID_ITfSource, (void**)&source)) && source) {
                source->UnadviseSink(m_threadCookie);
                source->Release();
            }
            m_threadCookie = 0;
        }
        return S_OK;
    }

    // ITfThreadMgrEventSink
    STDMETHODIMP OnInitDocumentMgr(ITfDocumentMgr*) override { return S_OK; }
    STDMETHODIMP OnUninitDocumentMgr(ITfDocumentMgr*) override { return S_OK; }
    STDMETHODIMP OnSetFocus(ITfDocumentMgr* pdimFocus, ITfDocumentMgr*) override {
        if (m_pDocMgr) { m_pDocMgr->Release(); m_pDocMgr = nullptr; }
        m_pDocMgr = pdimFocus;
        if (m_pDocMgr) m_pDocMgr->AddRef();
        return S_OK;
    }
    STDMETHODIMP OnPushContext(ITfContext*) override { return S_OK; }
    STDMETHODIMP OnPopContext(ITfContext*) override { return S_OK; }

    // ITfKeyEventSink (thread-manager side focus)
    STDMETHODIMP OnSetFocus(BOOL fForeground) override {
        LogLine(L"key sink OnSetFocus fg=%d", fForeground);
        if (!fForeground) { g_voiceHeld.store(false); Reset(); }
        // 2.7.3：切到前台时重读共享 mode.txt，让中英模式跨进程同步。
        // g_english 是每进程一份，以前只在 Activate 读一次——在 A 程序切英文后，
        // 已经在跑的 B 程序仍是旧模式（而模式提示窗是 TOPMOST 全局可见），
        // 用户就看到"英文状态却打出中文"。焦点回到本程序时重新同步即可。
        else { if (IsLiveInstance(this)) g_voiceTarget.store(this); LoadMode(); LoadConfig(); }
        return S_OK;
    }

    STDMETHODIMP OnTestKeyDown(ITfContext*, WPARAM wp, LPARAM, BOOL* pfEaten) override {
        UINT vk = (UINT)wp;
        // 2.7.3 修：Electron 宿主的 OnSetFocus(TRUE) 只在 Activate 触发一次，
        // 挂在那里的重读永不复跑 → 跨进程中英切换/设置保存后切窗口生效都落空。
        // 这里是唯一每个键都经过的回调：按 >1s 节流重读共享 mode.txt + config.json。
        ULONGLONG nowSync = GetTickCount64();
        if (nowSync - g_modeSyncAt.load() >= 1000) {
            g_modeSyncAt.store(nowSync);
            bool wasEn = g_english.load();
            LoadMode();
            LoadConfig();
            bool en = g_english.load();
            if (en != wasEn) {
                if (en && !m_code.empty()) Reset();   // 别处切了英文：收掉半截拼音
                LogLine(L"mode sync -> %s (keydown resync)", en ? L"EN" : L"ZH");
            }
        }
        // 这里是唯一「每个键都会经过」的地方。OnKeyDown 只对我们说要看的键回调，
        // 所以「单按 Shift」的打断判定必须放这儿，否则 Shift+数字打「！」这类
        // 我们不接管的键不会清掉标志，松手就被误判成中英切换。
        if (vk != VK_SHIFT && vk != VK_LSHIFT && vk != VK_RSHIFT)
            g_shiftClean.store(false);
        // 语音键（含组合里的修饰键）/ Shift 必须报「想看」，否则 Electron 等宿主
        // 根本不会回调 OnKeyDown/OnKeyUp。真正吃不吃在 OnKeyDown 里决定（都返回 FALSE）。
        bool voiceWant = g_voiceEnabled.load() &&
                         ((VoiceIsMainKey(vk) && VoiceModsMatch()) || VoiceIsModKey(vk));
        bool want = WantToEat(vk) || voiceWant ||
                    vk == VK_SHIFT || vk == VK_LSHIFT || vk == VK_RSHIFT;
        // v2.9.4 Shift+字母 = 直接打英文大写，不接管（否则会被当成拼音）；
        // 若当前正好命中含 Shift 的自定义语音组合键，则保留给语音链路观察。
        if (!voiceWant && vk >= 0x41 && vk <= 0x5A && (GetKeyState(VK_SHIFT) & 0x8000)) want = false;
        if (pfEaten) *pfEaten = want ? TRUE : FALSE;
        return S_OK;
    }

    STDMETHODIMP OnKeyDown(ITfContext* pic, WPARAM wp, LPARAM, BOOL* pfEaten) override {
        UINT vk = (UINT)wp;
        if (vk == VK_SHIFT || vk == VK_LSHIFT || vk == VK_RSHIFT) {
            // 只观察，绝不吞 Shift
            if (pfEaten) *pfEaten = FALSE;
            g_shiftAt.store(GetTickCount64());
            g_shiftClean.store(true);
            // 纯修饰键组合里含 Shift：Shift 也可能是最后按下的那个触发键
            if (g_voicePure.load() && VoiceIsModKey(vk)) VoicePressBegin(vk);
            return S_OK;
        }
        g_shiftClean.store(false);     // 任何其他键打断「单按 Shift」
        // 纯修饰键组合（ctrl+alt）：按到组合里任一键且全部按住；普通组合：按到主键且修饰键齐。
        // 2.9.7 修：必须同时满足 VoiceModsMatch()，否则绑定 alt+space / alt+q 后平时不按修饰键
        // 打空格或 q 也会误入此分支直接 return，导致候选选词/拼音字母截死。
        bool voiceKeyMatch = g_voicePure.load() ? VoiceIsModKey(vk) : VoiceIsMainKey(vk);
        bool voiceTrigger = g_voiceEnabled.load() && voiceKeyMatch && VoiceModsMatch();
        if (voiceTrigger) {           // 语音键（单键、修饰键组合、或普通组合的最后那个键）
            if (pfEaten) *pfEaten = FALSE;
            VoicePressBegin(vk);
            return S_OK;
        }
        LogLine(L"OnKeyDown vk=0x%X eat=%d", vk, WantToEat(vk));
        if (pfEaten) *pfEaten = FALSE;
        if (!WantToEat(vk)) return S_OK;
        if (pfEaten) *pfEaten = TRUE;

        if (vk >= 0x41 && vk <= 0x5A) {
            // v2.9.4：Shift+字母 = 英文大写直通，不进拼音缓冲。
            // 之前这里无条件 push 成小写拼音，导致「按住 Shift 打英文」永远出中文。
            if (GetKeyState(VK_SHIFT) & 0x8000) {
                if (!m_code.empty()) Reset();     // 半截拼音先收掉，别残留
                if (pfEaten) *pfEaten = FALSE;    // 不吞，让宿主插入大写字母
                LogLine(L"shift+letter pass-through vk=0x%X", vk);
                return S_OK;
            }
            if (m_code.size() >= 40) return S_OK;      // 防止越积越长再也退不回来
            m_code.push_back((wchar_t)(vk - 0x41 + L'a'));
            SyncComposition(pic);
            RefreshCandidates();
            return S_OK;
        }
        if (vk == VK_BACK) {
            if (!m_code.empty()) {
                m_code.pop_back();
                SyncComposition(pic);
                RefreshCandidates();
            }
            return S_OK;
        }
        if (vk == VK_ESCAPE) { Reset(); return S_OK; }
        // 翻页
        if (vk == VK_OEM_PLUS || vk == VK_ADD || vk == VK_NEXT) {    // + PageDown
            if (PageTotal() > 1 && g_candPage + 1 < PageTotal()) {
                ++g_candPage;
                g_candSel = 0;
                ShowCandWindow();
                LogLine(L"page -> %d/%d (vk=0x%X)", g_candPage + 1, PageTotal(), vk);
            }
            return S_OK;
        }
        if (vk == VK_OEM_MINUS || vk == VK_SUBTRACT || vk == VK_PRIOR) {   // - PageUp
            if (PageTotal() > 1 && g_candPage > 0) {
                --g_candPage;
                g_candSel = 0;
                ShowCandWindow();
                LogLine(L"page -> %d/%d (vk=0x%X)", g_candPage + 1, PageTotal(), vk);
            }
            return S_OK;
        }
        // 组字中打标点：先把候选上屏，再把标点交给程序（主流输入法的行为）。
        // 关键：这里必须 eaten=FALSE —— 我们只是"顺便"上屏，标点本身不该被吞。
        // 非组字状态下打标点：中文模式直接上屏全角符号
        if (m_code.empty() && !g_english.load() && g_punctFull.load() && IsPunctuation(vk)) {
            const bool shift = (GetKeyState(VK_SHIFT) & 0x8000) != 0;
            const wchar_t* zh = ChinesePunctFor(vk, shift);
            if (zh) {
                ITfContext* c = pic;
                if (!c) c = AcquireContext();
                if (c) {
                    Commit(c, zh);
                    if (c != pic) c->Release();
                    LogLine(L"中文标点 vk=0x%X -> '%s'", vk, zh);
                    return S_OK;
                }
            }
        }
        if (IsPunctuation(vk)) {
            if (!m_code.empty() && !g_candidates.empty()) {
                PickCandidate(pic, PageStart());
            } else if (!m_code.empty()) {
                Commit(pic, m_code);
                Reset();
            }
            if (pfEaten) *pfEaten = FALSE;
            LogLine(L"punct vk=0x%X -> 放行(先上屏)", vk);
            return S_OK;
        }

        // 空格 = 选第一个候选；回车 = 直接把拼音原样上屏（打英文）
        // 主流输入法都这样：回车永远能拿到你打的那串字母，不会被吞。
        if (vk == VK_RETURN) {
            if (!m_code.empty()) {
                Commit(pic, m_code);
                LogLine(L"Enter -> 原样上屏 '%s'", m_code.c_str());
            }
            Reset();
            return S_OK;
        }
        if (vk == VK_SPACE) {
            if (!g_candidates.empty()) {
                size_t idx = PageStart() + (size_t)g_candSel;
                if (idx >= g_candidates.size()) idx = 0;
                PickCandidate(pic, idx);
                return S_OK;
            } else if (!m_code.empty()) {
                // 没有候选：把原始拼音原样上屏，绝不吞掉用户输入
                Commit(pic, m_code);
            }
            Reset();
            return S_OK;
        }
        if (vk >= '0' && vk <= '9' && !g_candidates.empty()) {
            size_t sel = (vk == '0') ? 9 : (size_t)(vk - '1');
            size_t idx = PageStart() + sel;
            if (sel < (size_t)PageSelCount() && idx < g_candidates.size()) {
                PickCandidate(pic, idx);
            }
            return S_OK;
        }
        return S_OK;
    }

    STDMETHODIMP OnTestKeyUp(ITfContext*, WPARAM, LPARAM, BOOL* pfEaten) override {
        if (pfEaten) *pfEaten = FALSE;
        return S_OK;
    }
    STDMETHODIMP OnKeyUp(ITfContext*, WPARAM wp, LPARAM, BOOL* pfEaten) override {
        if (pfEaten) *pfEaten = FALSE;
        UINT uvk = (UINT)wp;
        if (uvk == VK_SHIFT || uvk == VK_LSHIFT || uvk == VK_RSHIFT) {
            // 纯修饰键组合：松开 Shift 也要结束说话（Shift 的松手在别处不会走到语音分支）
            if (g_voiceHeld.load() && g_voicePure.load() && VoiceIsModKey(uvk)) {
                g_voiceHeld.store(false);
                LogLine(L"voice stop (shift released)");
                VoiceStop();
            }
            ULONGLONG dt = GetTickCount64() - g_shiftAt.load();
            if (g_shiftToggle.load() && g_shiftClean.load() && dt > 0 && dt < 250) {
                bool en = !g_english.load();
                g_english.store(en);
                SaveMode(en);
                ShowModeTip(en);
                if (en) Reset();            // 切英文时收掉半截拼音
                LogLine(L"mode -> %s (shift tap %llu ms)", en ? L"EN" : L"ZH", dt);
            }
            g_shiftClean.store(false);
            return S_OK;
        }
        bool mainUp = VoiceIsMainKey(uvk);
        bool held = g_voiceHeld.load();
        // 2.9.7 修：仅当确实处于按住语音键状态时，松开主键或修饰键才算结束说话；
        // 否则（例如绑定 alt+space 后平时敲空格）绝不误发 VoiceStop/误触发双击常开。
        if (!held) return S_OK;
        if (!mainUp && !VoiceIsModKey(uvk)) return S_OK;
        g_voiceHeld.store(false);
        if (g_alwaysOn.load()) return S_OK;   // 常开模式松手不停

        ULONGLONG now = GetTickCount64();
        ULONGLONG dt = now - g_pressAt.load();
        g_pressGen.fetch_add(1);              // 让看门狗失效
        if (dt < kLongPressMs) {
            // 短按：这段录音作废
            LogLine(L"voice tap %llu ms -> cancel", dt);
            VoiceCancel();
            ULONGLONG last = g_lastTapAt.load();
            if (last && now - last <= kDoubleTapMs) {
                g_lastTapAt.store(0);
                g_alwaysOn.store(true);
                LogLine(L"voice double-tap -> always-on");
                if (!VoiceStart()) LogLine(L"voice start failed (always-on)");
            } else {
                g_lastTapAt.store(now);
            }
        } else {
            LogLine(L"voice stop %llu ms -> commit", dt);
            VoiceStop();
        }
        return S_OK;
    }
    STDMETHODIMP OnPreservedKey(ITfContext*, REFGUID, BOOL* pfEaten) override {
        if (pfEaten) *pfEaten = FALSE;
        return S_OK;
    }

    // v2.8.1：语音浮层取光标屏幕坐标。Electron/Chromium 无 GDI caret，
    // GetGUIThreadInfo 拿不到，必须走 TSF GetTextExt（CCaretPosSession 已对折叠
    // 选区向后扩 1 字符，宿主才认）。须在 TSF UI 线程同步执行。
    bool QueryCaretForVoice(POINT* out) {
        if (!out) return false;
        ITfContext* ctx = AcquireContext();
        if (!ctx) return false;
        POINT pt = {0, 0};
        auto* sess = new CCaretPosSession(ctx, nullptr, &pt);
        HRESULT phr = E_FAIL;
        HRESULT hr = ctx->RequestEditSession(0, sess, TF_ES_SYNC | TF_ES_READ, &phr);
        bool ok = SUCCEEDED(hr) && SUCCEEDED(phr) && (pt.x || pt.y);
        sess->Release();
        ctx->Release();
        if (ok) *out = pt;
        return ok;
    }

private:

    // 中文模式下把 ASCII 标点转成全角（微信/搜狗的行为）。
    // 只在非英文模式、非组字中、非密码框时生效。
    static const wchar_t* ChinesePunctFor(UINT vk, bool shift) {
        switch (vk) {
            case VK_OEM_COMMA:  return shift ? L"《" : L"，";
            case VK_OEM_PERIOD: return shift ? L"》" : L"。";
            case VK_OEM_1:      return shift ? L"：" : L"；";
            case VK_OEM_2:      return shift ? L"？" : L"、";
            case VK_OEM_3:      return shift ? L"～" : L"·";
            case VK_OEM_4:      return shift ? L"{" : L"【";
            case VK_OEM_5:      return shift ? L"|" : L"、";
            case VK_OEM_6:      return shift ? L"}" : L"】";
            case VK_OEM_7:      return shift ? L"\"" : L"‘";
            case '1': return shift ? L"！" : nullptr;
            case '2': return shift ? L"＠" : nullptr;
            case '3': return shift ? L"＃" : nullptr;
            case '4': return shift ? L"￥" : nullptr;
            case '5': return shift ? L"％" : nullptr;
            case '6': return shift ? L"……" : nullptr;
            case '7': return shift ? L"＆" : nullptr;
            case '8': return shift ? L"＊" : nullptr;
            case '9': return shift ? L"（" : nullptr;
            case '0': return shift ? L"）" : nullptr;
            default: return nullptr;
        }
    }

    static bool IsPunctuation(UINT vk) {
        switch (vk) {
            case VK_OEM_1: case VK_OEM_2: case VK_OEM_3: case VK_OEM_4:
            case VK_OEM_5: case VK_OEM_6: case VK_OEM_7:
            case VK_OEM_COMMA: case VK_OEM_PERIOD:
                return true;
            default: return false;
        }
    }

    bool WantToEat(UINT vk) const {
        if (IsSecureFieldFocused()) return false;   // 密码框：一律不接管
        if (g_english.load()) return false;     // 英文模式：不组字，按键直通
        if (!DictEngine::Instance().Ready()) return false;
        if (GetKeyState(VK_CONTROL) & 0x8000) return false;
        if (GetKeyState(VK_MENU) & 0x8000) return false;
        if (vk >= 0x41 && vk <= 0x5A) return true;
        // 标点必须在 m_code.empty() 之前判断：
        // 中文模式下即使没在组字，也要接管标点输出全角符号。
        if (IsPunctuation(vk)) return true;
        if (m_code.empty()) return false;
        if (vk == VK_SPACE || vk == VK_RETURN || vk == VK_BACK || vk == VK_ESCAPE) return true;
        // Shift 按住时的数字是标点（!@#…），不能当候选序号
        if (vk >= '0' && vk <= '9') return (GetKeyState(VK_SHIFT) & 0x8000) ? false : true;
        // 翻页键：+ - PageUp PageDown（组字中才接管）
        if (vk == VK_OEM_PLUS || vk == VK_OEM_MINUS || vk == VK_ADD || vk == VK_SUBTRACT ||
            vk == VK_NEXT || vk == VK_PRIOR) return true;
        return false;
    }

    void RefreshCandidates() {
        g_candSel = 0;
        g_candCode = m_code;
        if (m_code.empty()) { g_candidates.clear(); HideCandWindow(); return; }
        auto list = DictEngine::Instance().CandidatesEx(m_code, kMaxCandidates, g_lastWord);
        g_candidates.clear();
        g_candConsume.clear();
        for (auto& c : list) { g_candidates.push_back(c.word); g_candConsume.push_back(c.consumed); }
        g_candPage = 0;
        LogLine(L"code='%s' cands=%zu top='%s'", m_code.c_str(), g_candidates.size(),
                g_candidates.empty() ? L"" : g_candidates[0].c_str());
        ShowCandWindow();
    }

    void Reset() {
        {
            ITfContext* ctx = nullptr;
            if (m_pDocMgr) m_pDocMgr->GetTop(&ctx);
            FinishComposition(ctx, std::wstring());
            if (ctx) ctx->Release();
        }
        m_code.clear();
        g_candidates.clear();
        g_candCode.clear();
        g_candSel = 0;
        HideCandWindow();
    }

    // 组字同步：把当前拼音写进文档并保持可见
    // 组字同步：用 TSF 的 ITfComposition，系统会画下划线
    void SyncComposition(ITfContext* pic) {
        if (m_code == m_ins) return;
        ITfContext* ctx = pic;
        if (!ctx && m_pDocMgr) m_pDocMgr->GetTop(&ctx);
        if (!ctx) return;
        if (m_code.empty()) {
            FinishComposition(ctx, std::wstring());
        } else if (m_comp == nullptr) {
            ITfEditSession* sess = new CCompEditSession(ctx, CCompEditSession::START, m_code,
                                                        &m_comp, &m_compRange,
                                                        static_cast<ITfCompositionSink*>(this));
            HRESULT phr = S_OK;
            HRESULT hr = ctx->RequestEditSession(m_tid, sess, TF_ES_SYNC | TF_ES_READWRITE, &phr);
            sess->Release();
            if (FAILED(hr)) LogLine(L"start composition hr=0x%08X", hr);
        } else {
            ITfEditSession* sess = new CCompEditSession(ctx, CCompEditSession::UPDATE, m_code,
                                                        &m_comp, &m_compRange,
                                                        static_cast<ITfCompositionSink*>(this));
            HRESULT phr = S_OK;
            ctx->RequestEditSession(m_tid, sess, TF_ES_SYNC | TF_ES_READWRITE, &phr);
            sess->Release();
        }
        m_ins = m_code;
        // 候选窗定位：记住当前组字的上下文+范围，ShowCandWindow 用它向宿主
        // 查组字末尾的屏幕坐标（Electron/Chromium 不报系统 caret）。
        SetCandTrack(ctx, m_compRange);
        if (ctx != pic) ctx->Release();
    }

    // 结束组字：text 为空表示取消（不留字）
    void FinishComposition(ITfContext* ctx, const std::wstring& text) {
        if (!m_comp && !m_compRange) { m_ins.clear(); return; }
        if (!ctx && m_pDocMgr) m_pDocMgr->GetTop(&ctx);
        if (ctx) {
            ITfEditSession* sess = new CCompEditSession(ctx, CCompEditSession::FINISH, text,
                                                        &m_comp, &m_compRange,
                                                        static_cast<ITfCompositionSink*>(this));
            HRESULT phr = S_OK;
            ctx->RequestEditSession(m_tid, sess, TF_ES_SYNC | TF_ES_READWRITE, &phr);
            sess->Release();
        }
        m_comp = nullptr;
        m_compRange = nullptr;
        m_ins.clear();
        SetCandTrack(nullptr, nullptr);
    }

    // 选中候选：如果它只覆盖输入的前一段，剩下的拼音继续组字
    void PickCandidate(ITfContext* pic, size_t idx) {
        if (idx >= g_candidates.size()) return;
        std::wstring word = g_candidates[idx];
        int consume = (idx < g_candConsume.size()) ? g_candConsume[idx] : (int)m_code.size();
        if (consume < 0) consume = 0;
        if (consume > (int)m_code.size()) consume = (int)m_code.size();
        std::wstring rest = m_code.substr((size_t)consume);
        const std::wstring fullCode = m_code;   // C1：学习记的是整串编码（原版 remember(word, code=raw)）
        Commit(pic, word);
        // C1/C2：选中即学习（渐进提序），并作为「上一个词」参与组合加成
        DictEngine::Instance().Remember(word, fullCode);
        g_lastWord = word;
        if (rest.empty()) { Reset(); return; }
        m_code = rest;
        m_ins.clear();
        SyncComposition(pic);
        RefreshCandidates();
        LogLine(L"partial commit '%s' rest='%s'", word.c_str(), rest.c_str());
    }

    // 语音定稿时缓存的 m_pDocMgr 可能正好没有活动文档（焦点在窗口上但编辑框没拿到），
    // 所以按"文档管理器 -> 线程焦点"两条路取，并短暂重试。
    ITfContext* AcquireContext() {
        for (int attempt = 0; attempt < 12; ++attempt) {
            ITfContext* ctx = nullptr;
            if (m_pDocMgr) m_pDocMgr->GetTop(&ctx);
            if (!ctx && m_pThreadMgr) {
                ITfDocumentMgr* dm = nullptr;
                if (SUCCEEDED(m_pThreadMgr->GetFocus(&dm)) && dm) {
                    dm->GetTop(&ctx);
                    dm->Release();
                }
            }
            if (ctx) return ctx;
            Sleep(25);
        }
        return nullptr;
    }

    void Commit(ITfContext* pic, const std::wstring& text, bool voice = false) {
        ITfContext* ctx = pic;
        if (!ctx) ctx = AcquireContext();
        if (!ctx) { LogLine(L"Commit: no context (docmgr=%d)", m_pDocMgr ? 1 : 0); return; }
        // 组字中：结束组字并把拼音换成汉字
        if (m_comp || m_compRange) {
            FinishComposition(ctx, text);
            m_code.clear();
            if (ctx != pic) ctx->Release();
            return;
        }
        ITfEditSession* sess = new CCommitEditSession(ctx, text, voice);
        HRESULT phr = S_OK;
        // 语音定稿来自收包线程：非 UI 线程用 SYNC 会返回 TF_E_SYNCHRONOUS(0x80040208)
        BOOL crossThread = (GetCurrentThreadId() != m_uiThread);
        DWORD flags = (crossThread ? TF_ES_ASYNC : TF_ES_SYNC) | TF_ES_READWRITE;
        HRESULT hr = ctx->RequestEditSession(m_tid, sess, flags, &phr);
        if (hr == TF_E_SYNCHRONOUS) {   // 兜底：同步被拒就重试异步
            LogLine(L"RequestEditSession SYNCHRONOUS -> retry ASYNC");
            phr = S_OK;
            hr = ctx->RequestEditSession(m_tid, sess, TF_ES_ASYNC | TF_ES_READWRITE, &phr);
        }
        sess->Release();
        LogLine(L"RequestEditSession %s hr=0x%08X phr=0x%08X text='%s'",
                crossThread ? L"ASYNC" : L"SYNC", hr, phr, text.c_str());
        if (ctx != pic) ctx->Release();
    }

    // ---- 语音：走和拼音一样的组字通道 ----
    // partial 直接写进输入位置（带蓝色下划线），松手时定稿。
    // 不再用独立浮层字幕，行为和微信输入法一致。
    ITfComposition* m_voiceComp = nullptr;
    ITfRange* m_voiceRange = nullptr;
    bool m_voiceActive = false;   // 已请求过语音组字（会话可能还在异步排队）

    void VoiceCompose(const std::wstring& text, bool finish) {
        // 收包线程：排回 UI 线程，与定稿严格 FIFO 执行。不排队的话，partial
        // 的异步会话可能晚于 FINISH 执行——迟到的 START 会在 FINISH 之后再建
        // 一个组字，同一段文字重复上屏（日志实测：双 START）。
        if (GetCurrentThreadId() != m_uiThread) {
            RunOnUiThread(m_uiThread, [this, text, finish]() {
                if (IsLiveInstance(this)) VoiceCompose(text, finish);
            });
            return;
        }
        ITfContext* ctx = AcquireContext();
        if (!ctx) { LogLine(L"VoiceCompose: no context"); return; }
        CCompEditSession::Mode mode =
            finish ? CCompEditSession::FINISH
                   : (m_voiceComp ? CCompEditSession::UPDATE : CCompEditSession::START);
        if (!finish) m_voiceActive = true; else m_voiceActive = false;
        // 流式节流：partial 常以 ~30ms 连发，密集重写组字会让宿主反复重排、视觉发顿。
        // 70ms 内的中间态丢掉——partial 是累积全文，下一个更新/定稿必带完整文本，不丢内容。
        if (mode == CCompEditSession::UPDATE) {
            static ULONGLONG lastVoiceUpdate = 0;
            ULONGLONG nowTicks = GetTickCount64();
            if (nowTicks - lastVoiceUpdate < 70) return;
            lastVoiceUpdate = nowTicks;
        }
        auto* sess = new CCompEditSession(ctx, mode, text, &m_voiceComp, &m_voiceRange,
                                          static_cast<ITfCompositionSink*>(this), /*voice=*/true);
        HRESULT phr = S_OK;
        // UI 线程（泵窗派发）上直接同步执行；收包线程的流式部分仍走异步队列。
        BOOL onUi = (GetCurrentThreadId() == m_uiThread);
        HRESULT hr = ctx->RequestEditSession(m_tid, sess, (onUi ? TF_ES_SYNC : TF_ES_ASYNC) | TF_ES_READWRITE, &phr);
        LogLine(L"VoiceCompose %s hr=0x%08X phr=0x%08X len=%zu",
                finish ? L"FINISH" : (mode == CCompEditSession::START ? L"START" : L"UPDATE"),
                hr, phr, text.size());
        sess->Release();
        ctx->Release();
    }

    // ITfDisplayAttributeProvider：给组字提供蓝色下划线样式
    static CDisplayAttributeProvider s_attrProvider;

    STDMETHODIMP EnumDisplayAttributeInfo(IEnumTfDisplayAttributeInfo** ppEnum) override {
        LogLine(L"EnumDisplayAttributeInfo 被调用");
        return s_attrProvider.EnumDisplayAttributeInfo(ppEnum);
    }
    STDMETHODIMP GetDisplayAttributeInfo(REFGUID guid, ITfDisplayAttributeInfo** ppInfo) override {
        LogLine(L"GetDisplayAttributeInfo 被调用");
        return s_attrProvider.GetDisplayAttributeInfo(guid, ppInfo);
    }

    // ITfCompositionSink：应用/TSF 主动终止组字时清理状态
    STDMETHODIMP OnCompositionTerminated(TfEditCookie, ITfComposition* pComposition) override {
        LogLine(L"OnCompositionTerminated");
        // 只清理与 pComposition 匹配的拼音槽位。
        if (m_comp && m_comp == pComposition) {
            if (m_compRange) { m_compRange->Release(); m_compRange = nullptr; }
            m_comp->Release(); m_comp = nullptr;
            SetCandTrack(nullptr, nullptr);
        }
        // 语音槽位 m_voiceComp/m_voiceRange 不在此释放：组字虽被宿主终止，对象仍由我们
        // 持有的引用保活，须留给随后泵到的 FINISH 会话做 SetText+EndComposition+Release。
        // 旧代码此处 else Release(pComposition) 属过度释放（该参数的引用不归我们所有），
        // 会把语音组字对象提前销毁，而异步 FINISH 仍握悬空指针 -> EndComposition 访问冲突
        // 0xC0000005，宿主 Chrome 崩溃。2.7.3 定稿提速改变竞态窗口，将此潜伏 bug 暴露。
        m_ins.clear();
        m_code.clear();
        // 宿主终止组字后，候选窗绝不能滞留：旧代码只清 m_code 不收窗，
        // 候选窗还挂着、m_code 已空 -> ESC 不再被接管（WantToEat 早退），
        // 用户连按 ESC 没反应、只能退格。这里同步收窗+清候选状态。
        g_candidates.clear();
        g_candCode.clear();
        g_candSel = 0;
        g_candPage = 0;
        HideCandWindow();
        return S_OK;
    }

    LONG m_ref;
    TfClientId m_tid;
public:
    DWORD UiThread() const { return m_uiThread; }
private:
    DWORD m_uiThread;   // Activate 所在线程；跨线程提交必须走 ASYNC
    ITfThreadMgr* m_pThreadMgr;
    ITfDocumentMgr* m_pDocMgr;
    DWORD m_threadCookie;
    std::wstring m_code;
    std::wstring m_ins;      // 当前组字文本（= m_code，空表示没在组字）
    ITfComposition* m_comp = nullptr;      // 当前组字对象
    ITfRange* m_compRange = nullptr;       // 组字覆盖的文档范围
};

// 静态显示属性提供者的定义（类内只是声明）
CDisplayAttributeProvider CLingDongTextService::s_attrProvider;

// 按前台窗口所在 UI 线程选实例：partial/final 共用。
// m_tid 是 TfClientId（日志里 59/32），不是线程 ID；与 fgTid（GUI 线程 ID）比较恒不相等。
static CLingDongTextService* PickVoiceServiceForForeground(DWORD* outFgTid) {
    DWORD fgTid = 0;
    HWND fg = GetForegroundWindow();
    if (fg) fgTid = GetWindowThreadProcessId(fg, nullptr);
    if (outFgTid) *outFgTid = fgTid;
    std::lock_guard<std::mutex> lk(g_instLock);
    CLingDongTextService* tgt = g_voiceTarget.load();
    if (tgt && fgTid && tgt->UiThread() == fgTid) return tgt;
    CLingDongTextService* svc = nullptr;
    if (fgTid) {
        for (auto* inst : g_instances) {
            if (inst->UiThread() == fgTid) svc = inst;   // 同线程多实例取最近激活的
        }
    }
    if (!svc && !g_instances.empty()) svc = g_instances.back();
    if (!svc) svc = tgt;
    return svc;
}

// v2.8.1：供语音浮层（voice.cpp VizShow，跑在语音 UI 线程）取光标屏幕坐标。
// 经 RunOnUiThread 排到 TSF UI 线程同步查 GetTextExt，阻塞等结果（通常 <50ms）。
// 结果存堆上 shared_ptr：RunOnUiThread 超时退回 PostMessage 时 lambda 可能稍后才跑，
// 捕获栈变量会悬垂写坏栈，故用 shared_ptr 保证状态活到 lambda 执行完。
bool VoiceCaretScreenPos(POINT* out) {
    if (!out) return false;
    CLingDongTextService* svc = g_voiceTarget.load();
    if (!svc || !IsLiveInstance(svc)) return false;
    struct State { POINT pt{0, 0}; bool ok = false; };
    auto st = std::make_shared<State>();
    RunOnUiThread(svc->UiThread(), [svc, st]() { if (IsLiveInstance(svc)) st->ok = svc->QueryCaretForVoice(&st->pt); });
    if (st->ok) { *out = st->pt; return true; }
    return false;
}

HRESULT CreateLingDongService(REFIID riid, void** ppv) {
    if (!ppv) return E_POINTER;
    *ppv = nullptr;
    CLingDongTextService* obj = new CLingDongTextService();
    HRESULT hr = obj->QueryInterface(riid, ppv);
    obj->Release();
    if (FAILED(hr)) LogLine(L"CreateService failed 0x%08X", hr);
    return hr;
}


// 仅供预览：显示中/英提示条并泵消息 ms 毫秒（不参与正常流程）
extern "C" __declspec(dllexport) void LingDongModePreview(int english, int ms) {
    ShowModeTip(english != 0);
    MSG msg;
    ULONGLONG end = GetTickCount64() + (ULONGLONG)ms;
    while (GetTickCount64() < end) {
        while (PeekMessageW(&msg, nullptr, 0, 0, PM_REMOVE)) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        Sleep(10);
    }
}


// 仅供自测：当前焦点是否被判定为密码框
extern "C" __declspec(dllexport) int LingDongSecureCheck() {
    return IsSecureFieldFocused() ? 1 : 0;
}


// 仅供自测：对指定窗口跑密码框判定
extern "C" __declspec(dllexport) int LingDongSecureCheckHwnd(void* hwnd) {
    return IsSecureHwnd((HWND)hwnd) ? 1 : 0;
}

// ---------------------------------------------------------------------------
// 2.7.3 两段式上屏的修订：长句松手先上屏流式结果，SenseVoice 定稿晚到时
// 原位替换。安全闸门：只改「刚上屏、仍在文档末尾、逐字未动」的那段；
// 用户已经打字/移动光标/切换窗口，一律放弃修订，绝不二次插入。
// ---------------------------------------------------------------------------
class CReviseEditSession : public ITfEditSession {
public:
    CReviseEditSession(ITfContext* ctx, const std::wstring& oldText, const std::wstring& newText)
        : m_ref(1), m_ctx(ctx), m_old(oldText), m_new(newText) { if (m_ctx) m_ctx->AddRef(); }
    ~CReviseEditSession() { if (m_ctx) m_ctx->Release(); }
    STDMETHODIMP QueryInterface(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (riid == IID_IUnknown || riid == IID_ITfEditSession) *ppv = static_cast<ITfEditSession*>(this);
        else return E_NOINTERFACE;
        AddRef(); return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return InterlockedIncrement(&m_ref); }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG r = InterlockedDecrement(&m_ref);
        if (!r) delete this;
        return r;
    }
    STDMETHODIMP DoEditSession(TfEditCookie ec) override {
        // 闸门1：记录的语音尾巴必须与本次修订原文逐字一致（服务端 revise.old
        // 就是刚上屏的流式文本，逐字相同，无需空白归一化）。
        if (g_lastVoiceText != m_old) {
            LogLine(L"revise SKIP: 尾巴不匹配");
            return S_OK;
        }
        TF_SELECTION sel;
        ULONG n = 0;
        if (FAILED(m_ctx->GetSelection(ec, TF_DEFAULT_SELECTION, 1, &sel, &n)) || n == 0) {
            LogLine(L"revise SKIP: 无选区");
            return S_OK;
        }
        // 闸门2：确定要替换的范围。
        //  · 选区折叠（常规光标）：取光标往前 len(old) 个字符；
        //  · 选区未折叠且内容恰好等于 old（部分宿主上屏后保留选中）：直接用该选区；
        //  · 选区未折叠但内容不是 old：用户选了别的，放弃。
        wchar_t selBuf[4096];
        ULONG selLen = 0;
        HRESULT hr = sel.range->GetText(ec, 0, selBuf, 4096, &selLen);
        bool collapsed = (SUCCEEDED(hr) && selLen == 0);
        if (SUCCEEDED(hr) && selLen > 0 && std::wstring(selBuf, selLen) != m_old) {
            sel.range->Release();
            LogLine(L"revise SKIP: 选中内容不是刚上屏文字");
            return S_OK;
        }
        ITfRange* target = nullptr;
        hr = sel.range->Clone(&target);
        sel.range->Release();
        if (FAILED(hr) || !target) return S_OK;
        if (collapsed) {
            LONG shifted = 0;
            target->Collapse(ec, TF_ANCHOR_END);
            target->ShiftStart(ec, -(LONG)m_old.size(), &shifted, nullptr);
        }
        // 闸门3：target 现在的文字必须逐字等于 old，否则说明已被改动。
        std::wstring back(m_old.size(), L'\0');
        ULONG got = 0;
        hr = target->GetText(ec, 0, &back[0], (ULONG)m_old.size(), &got);
        if (FAILED(hr) || got != (ULONG)m_old.size() || back != m_old) {
            target->Release();
            LogLine(L"revise SKIP: 原文已被改动 (got=%u want=%zu)", got, m_old.size());
            return S_OK;
        }
        hr = target->SetText(ec, 0, m_new.c_str(), (LONG)m_new.size());
        if (SUCCEEDED(hr)) {
            target->Collapse(ec, TF_ANCHOR_END);
            TF_SELECTION ns;
            ns.range = target;
            ns.style.ase = TF_AE_NONE;
            ns.style.fInterimChar = FALSE;
            m_ctx->SetSelection(ec, 1, &ns);
            RecordVoiceTail(m_ctx, m_new);
            LogLine(L"revise OK: %zu -> %zu 字", m_old.size(), m_new.size());
        } else {
            LogLine(L"revise SetText hr=0x%08X", hr);
        }
        target->Release();
        return S_OK;
    }
private:
    LONG m_ref;
    ITfContext* m_ctx;
    std::wstring m_old, m_new;
};

void VoiceRevise(const std::wstring& oldText, const std::wstring& newText) {
    LogLine(L"VoiceRevise ENTER old=%zu new=%zu tail=%zu", oldText.size(), newText.size(), g_lastVoiceText.size());
    // 2.7.3：允许 newText 为空——语音指令「撤回上一句」与声纹拒绝撤回都用 revise(old, "")；
    // DoEditSession 的 SetText(空) 即原位清空，清空后尾巴为空，后续 revise 自动 SKIP，安全。
    if (oldText.empty() || oldText == newText) return;
    if (g_lastVoiceText.empty()) { LogLine(L"revise SKIP: 无语音尾巴"); return; }
    if (IsSecureFieldFocused()) { LogLine(L"revise SKIP: secure field"); return; }
    ITfContext* ctx = g_lastVoiceContext;
    if (!ctx) { LogLine(L"revise SKIP: 无上下文"); return; }
    // 收包线程：排回 UI 线程同步执行（同 CommitVoice，不依赖宿主泵）
    DWORD tid = g_lastVoiceThreadId.load();
    if (tid && GetCurrentThreadId() != tid) {
        RunOnUiThread(tid, [oldText, newText]() { VoiceRevise(oldText, newText); });
        return;
    }
    ctx->AddRef();
    auto* sess = new CReviseEditSession(ctx, oldText, newText);
    HRESULT phr = S_OK;
    HRESULT hr = ctx->RequestEditSession(0, sess, TF_ES_SYNC | TF_ES_READWRITE, &phr);
    LogLine(L"revise request hr=0x%08X phr=0x%08X", hr, phr);
    sess->Release();
    ctx->Release();
}

// 仅供自测：直接触发一次修订（绕过服务端，验证闸门与替换本身）
extern "C" __declspec(dllexport) void LingDongVoiceReviseTest(const wchar_t* oldText, const wchar_t* newText) {
    VoiceRevise(oldText ? oldText : L"", newText ? newText : L"");
}
