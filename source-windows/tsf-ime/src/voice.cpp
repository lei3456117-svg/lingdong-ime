// 语音链路实现：Winsock 客户端 + 流式字幕浮层
#include <winsock2.h>   // 必须在 windows.h 之前
#include <ws2tcpip.h>
#include "voice.h"
#include <gdiplus.h>
#include "viz_render.h"

#include <atomic>
#include <mutex>
#include <thread>
#include <vector>
#include <cmath>
#include <cstdarg>
#include <cstdio>

static void LogV(const wchar_t* fmt, ...);   // 定义在文件末尾，自测日志用

#pragma comment(lib, "ws2_32.lib")

namespace {

// 动效浮层（定义在后面）
extern std::atomic<float> g_levelIn_ext;
void VizShow(bool force = false);
void VizHide();
void VizReviseFlash();

// 语音 UI 消息（定义在文件后部）
enum : UINT {
    WM_VD_START = WM_APP + 101,
    WM_VD_STOP,
    WM_VD_CANCEL,
    WM_VD_LEVEL,
    WM_VD_PARTIAL,
    WM_VD_FINAL,
    WM_VD_REVISE,   // 2.7.3 两段式：定稿完成后原位修订已上屏的流式文本
    WM_VD_ERROR,
    WM_VD_QUIT,
};
inline bool PostUi(UINT msg, WPARAM wp, LPARAM lp);

constexpr int kPort = 47821;
const wchar_t* kSubClass = L"LingDongTSFSubtitle";

SOCKET g_sock = INVALID_SOCKET;
HANDLE g_pipe = INVALID_HANDLE_VALUE;    // 命名管道（主传输）
std::atomic<bool> g_connected{false};
std::atomic<bool> g_stopping{false};
std::atomic<bool> g_recvRunning{false};
std::mutex g_connMutex;
PROCESS_INFORMATION g_serverProc{};
HANDLE g_serverJob = nullptr;

std::function<void(const std::wstring&)> g_onPartial;
std::function<void(const std::wstring&)> g_onFinal;
std::mutex g_cbLock;
struct RevisePayload { std::wstring oldText, newText; };

HWND g_subWnd = nullptr;
std::wstring g_subText;
HINSTANCE g_hInst = nullptr;

// 字幕样式：深色圆角条 + 白字（与候选框同一套观感）
const COLORREF kSubBg = RGB(28, 28, 30);
const COLORREF kSubText = RGB(245, 245, 245);
const int kSubPadX = 14;
const int kSubPadY = 9;
const int kSubFontH = 22;


// --- 极简 JSON 取值（只处理我们自己的定长消息，够用且无依赖）---
std::string JsonStr(const std::string& js, const char* key) {
    std::string pat = std::string("\"") + key + "\"";
    size_t p = js.find(pat);
    if (p == std::string::npos) return std::string();
    p = js.find(':', p + pat.size());
    if (p == std::string::npos) return std::string();
    ++p;
    while (p < js.size() && (js[p] == ' ' || js[p] == '\t')) ++p;
    if (p >= js.size() || js[p] != '"') return std::string();
    ++p;
    std::string out;
    while (p < js.size()) {
        char c = js[p];
        if (c == '\\' && p + 1 < js.size()) {
            char n = js[p + 1];
            switch (n) {
                case 'n': out.push_back('\n'); break;
                case 'r': out.push_back('\r'); break;
                case 't': out.push_back('\t'); break;
                case 'b': out.push_back('\b'); break;
                case 'f': out.push_back('\f'); break;
                case '"': out.push_back('"'); break;
                case '\\': out.push_back('\\'); break;
                case '/': out.push_back('/'); break;
                case 'u': {
                    if (p + 5 < js.size()) {
                        unsigned cp = (unsigned)strtoul(js.substr(p + 2, 4).c_str(), nullptr, 16);
                        if (cp < 0x80) {
                            out.push_back((char)cp);
                        } else if (cp < 0x800) {
                            out.push_back((char)(0xC0 | (cp >> 6)));
                            out.push_back((char)(0x80 | (cp & 0x3F)));
                        } else {
                            out.push_back((char)(0xE0 | (cp >> 12)));
                            out.push_back((char)(0x80 | ((cp >> 6) & 0x3F)));
                            out.push_back((char)(0x80 | (cp & 0x3F)));
                        }
                        p += 4;
                    }
                    break;
                }
                default: out.push_back(n);
            }
            p += 2;
            continue;
        }
        if (c == '"') break;
        out.push_back(c);
        ++p;
    }
    return out;
}

double JsonNum(const std::string& js, const char* key, double dflt) {
    std::string pat = std::string("\"") + key + "\"";
    size_t p = js.find(pat);
    if (p == std::string::npos) return dflt;
    p = js.find(':', p + pat.size());
    if (p == std::string::npos) return dflt;
    return atof(js.c_str() + p + 1);
}

std::string JsonEsc(const std::string& in) {
    std::string out;
    for (char c : in) {
        if (c == '"' || c == '\\') { out.push_back('\\'); out.push_back(c); }
        else if (c == '\n') out += "\\n";
        else if (c == '\r') out += "\\r";
        else if (c == '\t') out += "\\t";
        else out.push_back(c);
    }
    return out;
}

bool SendLine(const char* line) {
    std::string s(line);
    s += "\n";
    if (g_pipe != INVALID_HANDLE_VALUE) {
        DWORD wrote = 0;
        BOOL ok = WriteFile(g_pipe, s.data(), (DWORD)s.size(), &wrote, nullptr);
        return ok != 0;
    }
    if (g_sock == INVALID_SOCKET) return false;
    int left = (int)s.size();
    const char* p = s.c_str();
    while (left > 0) {
        int n = send(g_sock, p, left, 0);
        if (n <= 0) return false;
        p += n;
        left -= n;
    }
    return true;
}

LRESULT CALLBACK SubWndProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    switch (msg) {
        case WM_PAINT: {
            PAINTSTRUCT ps;
            HDC dc = BeginPaint(hwnd, &ps);
            RECT rc;
            GetClientRect(hwnd, &rc);
            HBRUSH bg = CreateSolidBrush(kSubBg);
            FillRect(dc, &rc, bg);
            DeleteObject(bg);
            SetBkMode(dc, TRANSPARENT);
            HFONT font = CreateFontW(kSubFontH, 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE,
                                     DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                                     CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_DONTCARE,
                                     L"Microsoft YaHei UI");
            HFONT old = (HFONT)SelectObject(dc, font);
            SetTextColor(dc, kSubText);
            RECT tr = rc;
            tr.left += kSubPadX;
            tr.top += kSubPadY;
            DrawTextW(dc, g_subText.c_str(), (int)g_subText.size(), &tr,
                      DT_LEFT | DT_TOP | DT_SINGLELINE | DT_END_ELLIPSIS);
            SelectObject(dc, old);
            DeleteObject(font);
            EndPaint(hwnd, &ps);
            return 0;
        }
        case WM_ERASEBKGND:
            return 1;
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

void EnsureSubClass() {
    static bool done = false;
    if (done) return;
    WNDCLASSW wc = {};
    wc.lpfnWndProc = SubWndProc;
    wc.hInstance = g_hInst ? g_hInst : GetModuleHandle(nullptr);
    wc.lpszClassName = kSubClass;
    wc.hbrBackground = nullptr;
    wc.style = CS_DROPSHADOW;
    RegisterClassW(&wc);
    done = true;
}

void PositionSubWindow(int w, int h) {
    int x = 100, y = 100;
    GUITHREADINFO gti = {};
    gti.cbSize = sizeof(gti);
    HWND fg = GetForegroundWindow();
    if (fg) {
        DWORD tid = GetWindowThreadProcessId(fg, nullptr);
        if (GetGUIThreadInfo(tid, &gti) && gti.hwndCaret) {
            POINT pt = {gti.rcCaret.left, gti.rcCaret.top};
            ClientToScreen(gti.hwndCaret, &pt);
            x = pt.x;
            y = pt.y - h - 10;   // 字幕放在光标上方，不挡住正在输入的行
            if (y < 8) y = pt.y + 28;
        }
    }
    if (!g_subWnd) {
        g_subWnd = CreateWindowExW(WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_NOACTIVATE,
                                   kSubClass, L"", WS_POPUP, x, y, w, h,
                                   nullptr, nullptr, g_hInst ? g_hInst : GetModuleHandle(nullptr),
                                   nullptr);
    }
    if (g_subWnd) {
        SetWindowPos(g_subWnd, HWND_TOPMOST, x, y, w, h, SWP_SHOWWINDOW | SWP_NOACTIVATE);
        HRGN rgn = CreateRoundRectRgn(0, 0, w + 1, h + 1, 14, 14);
        SetWindowRgn(g_subWnd, rgn, TRUE);
        InvalidateRect(g_subWnd, nullptr, TRUE);
        UpdateWindow(g_subWnd);
    }
}

void ShowSubtitle(const std::wstring& text) {
    if (text.empty()) {
        if (g_subWnd) { DestroyWindow(g_subWnd); g_subWnd = nullptr; }
        return;
    }
    EnsureSubClass();
    g_subText = text;
    HDC dc = GetDC(nullptr);
    HFONT font = CreateFontW(kSubFontH, 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE,
                             DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                             CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_DONTCARE, L"Microsoft YaHei UI");
    HFONT old = (HFONT)SelectObject(dc, font);
    SIZE sz = {};
    GetTextExtentPoint32W(dc, text.c_str(), (int)text.size(), &sz);
    SelectObject(dc, old);
    DeleteObject(font);
    ReleaseDC(nullptr, dc);

    int w = sz.cx + kSubPadX * 2;
    int h = kSubFontH + kSubPadY * 2;
    if (w < 120) w = 120;
    if (w > 900) w = 900;
    PositionSubWindow(w, h);
}

void HideSubtitle() {
    if (g_subWnd) { DestroyWindow(g_subWnd); g_subWnd = nullptr; }
    g_subText.clear();
}

std::wstring Widen(const std::string& s) {
    if (s.empty()) return L"";
    int n = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), nullptr, 0);
    std::wstring out((size_t)n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), &out[0], n);
    return out;
}

void DispatchLine(const std::string& line) {
    // 诊断：把收到的每一行原样落盘，先确认"有没有收到"，再谈解析
    {
        wchar_t p[MAX_PATH] = {};
        DWORD n = GetEnvironmentVariableW(L"TEMP", p, MAX_PATH);
        std::wstring f = std::wstring(p, n) + L"\\ld_dispatch_" + std::to_wstring(GetCurrentProcessId()) + L".log";
        FILE* fp = nullptr;
        if (_wfopen_s(&fp, f.c_str(), L"a") == 0 && fp) {
            fprintf(fp, "%s\n", line.c_str());
            fclose(fp);
        }
    }
    if (line.empty()) return;
    if (line == "READY" || line == "PONG") return;
    // 纯文本旧协议兜底：PARTIAL:xxx / FINAL:xxx
    if (line.rfind("PARTIAL:", 0) == 0) {
        PostUi(WM_VD_PARTIAL, 0, (LPARAM)new std::wstring(Widen(line.substr(8))));
        return;
    }
    if (line.rfind("FINAL:", 0) == 0) {
        PostUi(WM_VD_FINAL, 0, (LPARAM)new std::wstring(Widen(line.substr(6))));
        return;
    }
    if (line.find("\"t\"") == std::string::npos) return;
    std::string t = JsonStr(line, "t");
    if (t == "partial") {
        PostUi(WM_VD_PARTIAL, 0, (LPARAM)new std::wstring(Widen(JsonStr(line, "text"))));
    } else if (t == "final") {
        PostUi(WM_VD_FINAL, 0, (LPARAM)new std::wstring(Widen(JsonStr(line, "text"))));
    } else if (t == "revise") {
        auto* rp = new RevisePayload{Widen(JsonStr(line, "old")), Widen(JsonStr(line, "new"))};
        LogV(L"revise RECV old=%zu new=%zu", rp->oldText.size(), rp->newText.size());
        if (!PostUi(WM_VD_REVISE, 0, reinterpret_cast<LPARAM>(rp))) delete rp;
    } else if (t == "level") {
        float v = (float)JsonNum(line, "v", 0.0);
        if (v < 0) v = 0;
        if (v > 1) v = 1;
        PostUi(WM_VD_LEVEL, (WPARAM)(int)(v * 1000.0f), 0);
    } else if (t == "error") {
        PostUi(WM_VD_ERROR, 0, (LPARAM)new std::wstring(Widen(JsonStr(line, "msg"))));
    }
}

HANDLE TryConnectPipe(std::wstring* err);
SOCKET TryConnect(std::wstring* err);
bool EnsureUi();

// 断线重连：语音服务重启或崩溃后，DLL 必须自己接回来。
// 以前只在 Activate 时连一次，服务一重启这个连接就死了，
// 热键找不到会话，表现就是"按右 Alt 完全没反应"。
bool ReconnectOnce() {
    g_pipe = TryConnectPipe(nullptr);
    if (g_pipe == INVALID_HANDLE_VALUE) g_sock = TryConnect(nullptr);
    if (g_pipe == INVALID_HANDLE_VALUE && g_sock == INVALID_SOCKET) return false;
    char hello[96];
    sprintf_s(hello, sizeof(hello),
              "{\"t\":\"hello\",\"pid\":%lu}", (unsigned long)GetCurrentProcessId());
    if (!SendLine(hello)) {
        if (g_pipe != INVALID_HANDLE_VALUE) { CloseHandle(g_pipe); g_pipe = INVALID_HANDLE_VALUE; }
        if (g_sock != INVALID_SOCKET) { closesocket(g_sock); g_sock = INVALID_SOCKET; }
        return false;
    }
    g_connected.store(true);
    LogV(L"voice reconnected pid=%lu", (unsigned long)GetCurrentProcessId());
    return true;
}

void RecvLoop() {
    std::string buf;
    char tmp[4096];
    // 外层：断线重连；内层：收包。必须两层，
    // 否则内层的 break 会直接退出整个函数，永远走不到重连。
    while (!g_stopping.load()) {
        if (g_pipe == INVALID_HANDLE_VALUE && g_sock == INVALID_SOCKET) {
            LogV(L"voice waiting for server, reconnecting...");
            while (!g_stopping.load() && !ReconnectOnce()) Sleep(1500);
            if (g_stopping.load()) break;
            EnsureUi();
            continue;
        }
        bool broken = false;
        while (!g_stopping.load()) {
            int n = 0;
            if (g_pipe != INVALID_HANDLE_VALUE) {
                // 同步管道句柄上的并发 I/O 会被串行化：阻塞 ReadFile 挂着时 WriteFile 会卡住，
                // 所以先 Peek，有数据才读。
                DWORD avail = 0;
                if (!PeekNamedPipe(g_pipe, nullptr, 0, nullptr, &avail, nullptr)) { broken = true; break; }
                if (avail == 0) { Sleep(15); continue; }
                DWORD got = 0;
                DWORD want = avail < sizeof(tmp) ? avail : (DWORD)sizeof(tmp);
                if (!ReadFile(g_pipe, tmp, want, &got, nullptr) || got == 0) { broken = true; break; }
                n = (int)got;
            } else {
                n = recv(g_sock, tmp, sizeof(tmp), 0);
                if (n == SOCKET_ERROR) {
                    int e = WSAGetLastError();
                    if (e == WSAEWOULDBLOCK) { Sleep(15); continue; }
                    broken = true; break;
                }
                if (n == 0) { broken = true; break; }
            }
            buf.append(tmp, tmp + n);
            size_t pos;
            while ((pos = buf.find('\n')) != std::string::npos) {
                std::string line = buf.substr(0, pos);
                buf.erase(0, pos + 1);
                if (!line.empty() && line.back() == '\r') line.pop_back();
                DispatchLine(line);
            }
        }
        if (g_stopping.load() || !broken) break;

        // 断线：关掉旧句柄，回到外层顶部统一重连
        g_connected.store(false);
        if (g_pipe != INVALID_HANDLE_VALUE) { CloseHandle(g_pipe); g_pipe = INVALID_HANDLE_VALUE; }
        if (g_sock != INVALID_SOCKET) { closesocket(g_sock); g_sock = INVALID_SOCKET; }
        buf.clear();
    }
    g_connected.store(false);
}

// 连接命名管道；管道忙时重试（服务端每次只挂一个实例，accept 后立刻建下一个）
HANDLE TryConnectPipe(std::wstring* err) {
    for (int i = 0; i < 40; ++i) {
        HANDLE h = CreateFileW(L"\\\\.\\pipe\\lingdong_voice_v1",
                               GENERIC_READ | GENERIC_WRITE, 0, nullptr,
                               OPEN_EXISTING, 0, nullptr);
        if (h != INVALID_HANDLE_VALUE) return h;
        DWORD e = GetLastError();
        if (e == ERROR_PIPE_BUSY) { WaitNamedPipeW(L"\\\\.\\pipe\\lingdong_voice_v1", 200); continue; }
        if (err) *err = L"管道连接失败";
        return INVALID_HANDLE_VALUE;
    }
    if (err) *err = L"管道忙";
    return INVALID_HANDLE_VALUE;
}

SOCKET TryConnect(std::wstring* err) {
    SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (s == INVALID_SOCKET) { if (err) *err = L"socket() 失败"; return INVALID_SOCKET; }
    sockaddr_in addr = {};
    addr.sin_family = AF_INET;
    addr.sin_port = htons((u_short)kPort);
    inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);
    if (connect(s, (sockaddr*)&addr, sizeof(addr)) != 0) {
        closesocket(s);
        if (err) *err = L"连接语音服务失败";
        return INVALID_SOCKET;
    }
    u_long nb = 1;
    ioctlsocket(s, FIONBIO, &nb);   // 收线程用非阻塞，避免卡住
    return s;
}

bool LaunchServer(const std::wstring& productRoot, std::wstring* err) {
    std::wstring py = productRoot + L"\\Python\\python.exe";
    std::wstring script = productRoot + L"\\voice_server.py";
    if (GetFileAttributesW(py.c_str()) == INVALID_FILE_ATTRIBUTES) {
        if (err) *err = L"找不到 " + py;
        return false;
    }
    if (GetFileAttributesW(script.c_str()) == INVALID_FILE_ATTRIBUTES) {
        if (err) *err = L"找不到 " + script;
        return false;
    }
    std::wstring cmd = L"\"" + py + L"\" \"" + script + L"\" \"" + productRoot + L"\"";
    STARTUPINFOW si = {};
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_HIDE;
    std::vector<wchar_t> mutableCmd(cmd.begin(), cmd.end());
    mutableCmd.push_back(L'\0');
    if (!CreateProcessW(nullptr, mutableCmd.data(), nullptr, nullptr, FALSE,
                        CREATE_NO_WINDOW, nullptr, productRoot.c_str(), &si, &g_serverProc)) {
        if (err) *err = L"启动语音服务失败";
        return false;
    }
    return true;
}

}  // namespace

// ---------------------------------------------------------------------------
// 语音动效浮层 v2.8：macOS 风发光球+声波(A) / 粒子云+光核(B)
// 逐像素透明分层窗 + GDI+ 60fps。渲染器在 viz_render.cpp（与离线预览
// render_v32.py 同一套实测色阶/运动公式）。旧深色胶囊声纹条退役。
// ---------------------------------------------------------------------------
namespace {

const wchar_t* kVizClass = L"LingDongTSFViz";
HWND g_vizWnd = nullptr;
std::atomic<float> g_levelIn_ext{0.0f};   // 服务推来的原始电平
float g_levelSmooth = 0.0f;               // 平滑后的显示电平

const int kVizW = 140;   // v2.9.8：较原 187x210 缩小约 25%（保持 374:420 比例）
const int kVizH = 158;

int g_vizPref = 1;          // viz.txt：0关 1=A(默认) 2=聆听A+修订B 3=B
int g_vizMode = 0;          // 当前渲染模式 0=A 1=B
bool g_vizHybridB = false;  // 修订期临时切 B
ULONGLONG g_vizBUntil = 0;
ULONGLONG g_vizT0 = 0, g_vizLast = 0;

Gdiplus::Bitmap* g_vizScene = nullptr;  // 374x420 PARGB 渲染目标
Gdiplus::Bitmap* g_vizSmall = nullptr;  // 187x210，直接包裹 DIB 内存
HBITMAP g_vizDib = nullptr;
HDC g_vizDibDC = nullptr;
void* g_vizDibBits = nullptr;

LRESULT CALLBACK VizWndProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp);

void VizEnsureClass() {
    static bool done = false;
    if (done) return;
    WNDCLASSW wc = {};
    wc.lpfnWndProc = VizWndProc;
    wc.hInstance = g_hInst ? g_hInst : GetModuleHandle(nullptr);
    wc.lpszClassName = kVizClass;
    wc.hbrBackground = nullptr;
    RegisterClassW(&wc);
    done = true;
}

// viz.txt 每次显示时重读（改文件即生效，无需重启宿主）：
//   0=关  1/A=发光球+声波(默认)  2/AB=聆听A+定稿修订时B  3/B=粒子云
//   文件不存在 = 开（A）。旧版默认关，2.8 起动效默认开。
int VizPref() {
    wchar_t buf[MAX_PATH] = {};
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", buf, MAX_PATH);
    if (!n) return 1;
    std::wstring f = std::wstring(buf, n) + L"\\LingDongTSF\\viz.txt";
    HANDLE h = CreateFileW(f.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr,
                           OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) return 1;
    char b[8] = {}; DWORD got = 0;
    ReadFile(h, b, 7, &got, nullptr);
    CloseHandle(h);
    if (got == 0) return 1;
    if (b[0] == '0') return 0;
    if (b[0] == '2') return 2;
    if (b[0] == '3' || b[0] == 'B' || b[0] == 'b') return 3;
    // v2.9.3：4 = 桌面常驻粒子，由 LingDongDock.ps1 画；DLL 自己的浮层不出现
    if (b[0] == '4') return 0;
    return 1;
}

void VizReleaseTargets() {
    if (g_vizSmall) { delete g_vizSmall; g_vizSmall = nullptr; }
    if (g_vizScene) { delete g_vizScene; g_vizScene = nullptr; }
    if (g_vizDibDC) { DeleteDC(g_vizDibDC); g_vizDibDC = nullptr; }
    if (g_vizDib) { DeleteObject(g_vizDib); g_vizDib = nullptr; }
    g_vizDibBits = nullptr;
}

bool VizEnsureTargets() {
    if (g_vizScene && g_vizSmall && g_vizDibDC) return true;
    VizReleaseTargets();
    g_vizScene = new Gdiplus::Bitmap(viz::kW, viz::kH, PixelFormat32bppPARGB);
    BITMAPINFO bi = {};
    bi.bmiHeader.biSize = sizeof(bi.bmiHeader);
    bi.bmiHeader.biWidth = kVizW;
    bi.bmiHeader.biHeight = -kVizH;   // top-down，与 GDI+ 位图同向
    bi.bmiHeader.biPlanes = 1;
    bi.bmiHeader.biBitCount = 32;
    bi.bmiHeader.biCompression = BI_RGB;
    g_vizDib = CreateDIBSection(nullptr, &bi, DIB_RGB_COLORS, &g_vizDibBits, nullptr, 0);
    if (!g_vizDib || !g_vizDibBits) { VizReleaseTargets(); return false; }
    g_vizDibDC = CreateCompatibleDC(nullptr);
    SelectObject(g_vizDibDC, g_vizDib);
    // 用 DIB 内存直接建 PARGB 位图：缩放合成一步到位，免二次拷贝
    g_vizSmall = new Gdiplus::Bitmap(kVizW, kVizH, kVizW * 4,
                                     PixelFormat32bppPARGB, (BYTE*)g_vizDibBits);
    return true;
}

void VizTick(HWND hwnd) {
    float target = g_levelIn_ext.load();
    g_levelSmooth += (target - g_levelSmooth) * 0.28f;
    if (g_levelSmooth < 0.004f) g_levelSmooth = 0.0f;
    ULONGLONG now = GetTickCount64();
    float t = (float)(now - g_vizT0) / 1000.0f;
    float dt = (float)(now - g_vizLast) / 1000.0f;
    g_vizLast = now;
    if (dt > 0.1f) dt = 0.1f;
    float L = g_levelSmooth;
    if (g_vizHybridB) {
        if (g_vizBUntil && now >= g_vizBUntil) { VizHide(); return; }
        L = 0.85f;   // 修订期：饱满的粉色粒子云
    }
    if (!VizEnsureTargets()) return;
    viz::RenderFrame(*g_vizScene, t, L, g_vizMode, dt);
    {
        Gdiplus::Graphics gs(g_vizSmall);
        gs.SetInterpolationMode(Gdiplus::InterpolationModeHighQualityBicubic);
        gs.SetPixelOffsetMode(Gdiplus::PixelOffsetModeHighQuality);
        gs.DrawImage(g_vizScene, Gdiplus::Rect(0, 0, kVizW, kVizH));
    }
    SIZE sz = {kVizW, kVizH};
    POINT src = {0, 0};
    BLENDFUNCTION bf = {AC_SRC_OVER, 0, 255, AC_SRC_ALPHA};
    UpdateLayeredWindow(hwnd, nullptr, nullptr, &sz, g_vizDibDC, &src, 0, &bf, ULW_ALPHA);
}

LRESULT CALLBACK VizWndProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    switch (msg) {
        case WM_TIMER:
            if (wp == 1) VizTick(hwnd);
            return 0;
        case WM_PAINT: {
            PAINTSTRUCT ps;
            BeginPaint(hwnd, &ps);   // 分层窗由 UpdateLayeredWindow 呈现
            EndPaint(hwnd, &ps);
            return 0;
        }
        case WM_ERASEBKGND:
            return 1;
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

void VizShow(bool force) {
    int pref = VizPref();
    if (!force && pref == 0) return;
    if (!viz::Init()) return;
    VizEnsureClass();
    g_vizPref = pref;
    g_vizMode = (pref == 3) ? 1 : 0;
    g_vizHybridB = false;
    g_vizBUntil = 0;
    if (!g_vizWnd) {
        // 位置：球心落在光标上方约 64px，夹在工作区内
        int x = 100, y = 100;
        bool haveCaret = false;
        GUITHREADINFO gti = {};
        gti.cbSize = sizeof(gti);
        HWND fg = GetForegroundWindow();
        if (fg) {
            DWORD tid = GetWindowThreadProcessId(fg, nullptr);
            if (GetGUIThreadInfo(tid, &gti) && gti.hwndCaret) {
                POINT pt = {gti.rcCaret.left, gti.rcCaret.top};
                ClientToScreen(gti.hwndCaret, &pt);
                x = pt.x - kVizW / 2;
                y = pt.y - 64 - kVizH / 2;
                haveCaret = true;
            }
        }
        // v2.8.1：Electron/Chromium 无 GDI caret（hwndCaret 空）→ 走 TSF GetTextExt
        // （与候选窗同源，折叠选区自动扩 1 字符），修浮层固定落在 (100,100) 左上角。
        if (!haveCaret) {
            POINT cp = {0, 0};
            if (VoiceCaretScreenPos(&cp)) {
                x = cp.x - kVizW / 2;
                y = cp.y - 64 - kVizH / 2;
                haveCaret = true;
            }
        }
        RECT wa = {};
        SystemParametersInfoW(SPI_GETWORKAREA, 0, &wa, 0);
        if (x < wa.left) x = wa.left;
        if (x + kVizW > wa.right) x = wa.right - kVizW;
        if (y < wa.top) y = wa.top;
        if (y + kVizH > wa.bottom) y = wa.bottom - kVizH;
        g_vizWnd = CreateWindowExW(WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_NOACTIVATE,
                                   kVizClass, L"", WS_POPUP, x, y, kVizW, kVizH,
                                   nullptr, nullptr, g_hInst ? g_hInst : GetModuleHandle(nullptr),
                                   nullptr);
        if (g_vizWnd) {
            g_vizT0 = g_vizLast = GetTickCount64();
            g_levelSmooth = 0.0f;
            viz::ResetCloud();
            SetTimer(g_vizWnd, 1, 16, nullptr);
            LogV(L"viz v2.8.1 show mode=%d pref=%d at %d,%d caret=%d", g_vizMode, pref, x, y, haveCaret ? 1 : 0);
        }
    }
    if (g_vizWnd) {
        SetWindowPos(g_vizWnd, HWND_TOPMOST, 0, 0, 0, 0,
                     SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW | SWP_NOACTIVATE);
    }
}

void VizHide() {
    if (g_vizWnd) {
        KillTimer(g_vizWnd, 1);
        DestroyWindow(g_vizWnd);
        g_vizWnd = nullptr;
    }
    VizReleaseTargets();
    g_vizHybridB = false;
    g_vizBUntil = 0;
    g_levelIn_ext.store(0.0f);
    g_levelSmooth = 0.0f;
}

// 混合模式（viz.txt=2）：定稿修订期短暂展示 B 粒子云，1.4s 后自动收起
void VizReviseFlash() {
    if (g_vizPref != 2) return;
    if (!g_vizWnd) VizShow(true);
    if (!g_vizWnd) return;
    g_vizMode = 1;
    g_vizHybridB = true;
    g_vizBUntil = GetTickCount64() + 1400;
    viz::ResetCloud();
}


// ---------------------------------------------------------------------------
// 语音 UI 线程：字幕条/动效窗都归它创建，所有操作 post 进来。
// Win32 窗口有线程亲和性，收包线程直接碰窗口会崩（0xC0000409）。
// ---------------------------------------------------------------------------
HWND g_ctrl = nullptr;
static bool g_partialLogged = false;
static std::wstring g_lastPartial;
// 逐字揭示：流式模型一次吐好几个字，直接整块写进去就是"蹦"一下。
// 这里把新到的文字按 25ms 一个字补进组字，观感才是滚动式的。
static std::wstring g_revealTarget;
static size_t g_revealShown = 0;
static const UINT kRevealTimer = 1;
static const UINT kRevealMs = 25;
static const UINT kVizSafetyTimer = 2;   // v2.8.1 松手后处理态安全网（无 final 自动收起）
std::thread g_uiThread;
std::atomic<bool> g_uiReady{false};

LRESULT CALLBACK CtrlProc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    switch (msg) {
        case WM_VD_START:
            HideSubtitle();
            VizShow();
            return 0;
        case WM_VD_STOP:
            // v2.8.1：松手不立即收浮层——SenseVoice 定稿还要 0.5-2s（SENSE_WAIT_SEC=2.0），
            // 保留处理态（电平归零→待机动画）直到 WM_VD_FINAL 上屏，修「只有按住时才看得见」。
            // 安全网：4s 内没等到 final（空句/出错）自动收起，避免浮层滞留。
            HideSubtitle();
            if (g_vizWnd) {
                g_levelIn_ext.store(0.0f);
                SetTimer(hwnd, kVizSafetyTimer, 4000, nullptr);
            }
            return 0;
        case WM_VD_CANCEL:
            KillTimer(hwnd, kVizSafetyTimer);
            VizHide();
            HideSubtitle();
            return 0;
        case WM_VD_LEVEL:
            // 热键现在由语音进程的低级钩子负责，DLL 第一次收到电平就把动效打开
            if (!g_vizWnd) VizShow();
            g_levelIn_ext.store((float)wp / 1000.0f);
            return 0;
        case WM_VD_PARTIAL: {
            std::wstring* t = reinterpret_cast<std::wstring*>(lp);
            if (t) {
                if (!g_partialLogged || *t != g_lastPartial) {
                    g_partialLogged = true;
                    g_lastPartial = *t;
                    LogV(L"partial '%s'", t->c_str());
                }
                // 保留已显示部分的公共前缀，新字交给定时器逐字补
                const std::wstring& want = *t;
                size_t common = 0;
                while (common < g_revealShown && common < want.size() &&
                       g_revealTarget[common] == want[common]) ++common;
                g_revealTarget = want;
                g_revealShown = common;
                if (g_ctrl) SetTimer(g_ctrl, kRevealTimer, kRevealMs, nullptr);
                delete t;
            }
            return 0;
        }
        case WM_TIMER: {
            if (wp == kVizSafetyTimer) {   // 处理态超时：没等到定稿，收起浮层
                KillTimer(hwnd, kVizSafetyTimer);
                VizHide();
                return 0;
            }
            if (wp != kRevealTimer) return 0;
            if (g_revealShown >= g_revealTarget.size()) {
                KillTimer(hwnd, kRevealTimer);
                return 0;
            }
            ++g_revealShown;
            std::function<void(const std::wstring&)> cb;
            { std::lock_guard<std::mutex> lk(g_cbLock); cb = g_onPartial; }
            if (cb) cb(g_revealTarget.substr(0, g_revealShown));
            return 0;
        }
        case WM_VD_FINAL: {
            std::wstring* t = reinterpret_cast<std::wstring*>(lp);
            KillTimer(hwnd, kRevealTimer);
            KillTimer(hwnd, kVizSafetyTimer);
            g_revealTarget.clear();
            g_revealShown = 0;
            HideSubtitle();
            VizHide();
            if (t) {
                std::wstring text = *t;
                delete t;
                if (!text.empty()) {
                    std::function<void(const std::wstring&)> cb;
                    { std::lock_guard<std::mutex> lk(g_cbLock); cb = g_onFinal; }
                    if (cb) cb(text);
                }
            }
            return 0;
        }
        case WM_VD_REVISE: {
            // 2.7.3：SenseVoice 定稿晚于流式上屏时，原位替换（未改动才换）。
            auto* rp = reinterpret_cast<RevisePayload*>(lp);
            if (!rp) return 0;
            std::wstring ro = std::move(rp->oldText), rn = std::move(rp->newText);
            delete rp;
            LogV(L"WM_VD_REVISE ro=%zu rn=%zu", ro.size(), rn.size());
            if (!ro.empty() && !rn.empty() && ro != rn) {
                VizReviseFlash();   // viz.txt=2 时修订期闪一段 B 粒子云
                VoiceRevise(ro, rn);
            }
            return 0;
        }
        case WM_VD_ERROR: {
            std::wstring* t = reinterpret_cast<std::wstring*>(lp);
            KillTimer(hwnd, kVizSafetyTimer);
            VizHide();
            if (t) {
                ShowSubtitle(*t);
                delete t;
            }
            return 0;
        }
        case WM_VD_QUIT:
            VizHide();
            HideSubtitle();
            DestroyWindow(hwnd);
            g_ctrl = nullptr;
            return 0;
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

void UiThreadProc() {
    WNDCLASSW wc = {};
    wc.lpfnWndProc = CtrlProc;
    wc.hInstance = g_hInst ? g_hInst : GetModuleHandle(nullptr);
    wc.lpszClassName = L"LingDongVoiceCtrl";
    RegisterClassW(&wc);
    g_ctrl = CreateWindowExW(0, L"LingDongVoiceCtrl", L"", 0, 0, 0, 0, 0,
                             HWND_MESSAGE, nullptr, wc.hInstance, nullptr);
    g_uiReady.store(g_ctrl != nullptr);
    MSG msg;
    while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
    g_uiReady.store(false);
}

// 确保 UI 线程已经起来并有窗口
bool EnsureUi() {
    if (g_uiReady.load() && g_ctrl) return true;
    static std::once_flag once;
    std::call_once(once, [] {
        g_uiThread = std::thread(UiThreadProc);
        g_uiThread.detach();
    });
    for (int i = 0; i < 200 && !g_uiReady.load(); ++i) Sleep(10);
    return g_uiReady.load() && g_ctrl != nullptr;
}

inline bool PostUi(UINT msg, WPARAM wp = 0, LPARAM lp = 0) {
    return g_ctrl && PostMessageW(g_ctrl, msg, wp, lp) != 0;
}

}  // namespace

static void StartRecvLoopOnce() {
    bool expected = false;
    if (!g_recvRunning.compare_exchange_strong(expected, true)) return;
    std::thread([] {
        RecvLoop();
        g_recvRunning.store(false);
    }).detach();
}

bool VoiceConnect(const std::wstring& productRoot, std::wstring* err) {
    if (g_connected.load()) return true;
    std::lock_guard<std::mutex> lk(g_connMutex);
    if (g_connected.load()) return true;
    if (g_recvRunning.load()) {
        if (err) *err = L"语音服务后台重连中";
        return false;
    }

    static bool wsaInit = false;
    if (!wsaInit) {
        WSADATA wd = {};
        if (WSAStartup(MAKEWORD(2, 2), &wd) != 0) {
            if (err) *err = L"WSAStartup 失败";
            return false;
        }
        wsaInit = true;
    }

    g_stopping.store(false);

    bool ok = ReconnectOnce();
    if (!ok) {
        // 服务没起来就尝试拉起它，最多等 40 秒（模型加载较慢）
        std::wstring launchErr;
        if (LaunchServer(productRoot, &launchErr)) {
            for (int i = 0; i < 80 && !ok && !g_stopping.load(); ++i) {
                Sleep(500);
                ok = ReconnectOnce();
            }
            if (!ok && !g_stopping.load() && err) *err = L"语音服务启动超时";
        } else {
            if (err) *err = launchErr;
        }
    }
    if (g_stopping.load()) return false;
    if (!ok) {
        // 首次连接失败时也必须启动后台 RecvLoop 持续重连，否则语音服务恢复后本进程永远失联。
        LogV(L"initial VoiceConnect failed (%s), starting background reconnect loop",
             (err && !err->empty()) ? err->c_str() : L"unknown");
        StartRecvLoopOnce();
        return false;
    }
    // 连上就把语音 UI 线程建起来：否则第一次没按过热键时 g_ctrl 还是空，
    // 服务端推来的 partial/final 会被 PostUi 静默丢掉。
    EnsureUi();
    StartRecvLoopOnce();
    return true;
}

void VoiceShutdown() {
    g_stopping.store(true);
    g_connected.store(false);
    SendLine("{\"t\":\"bye\"}");
    if (g_pipe != INVALID_HANDLE_VALUE) { CloseHandle(g_pipe); g_pipe = INVALID_HANDLE_VALUE; }
    if (g_sock != INVALID_SOCKET) { closesocket(g_sock); g_sock = INVALID_SOCKET; }
    for (int i = 0; i < 100 && g_recvRunning.load(); ++i) Sleep(20);
    PostUi(WM_VD_QUIT);
    for (int i = 0; i < 100 && g_ctrl; ++i) Sleep(10);
    if (g_serverProc.hProcess) { CloseHandle(g_serverProc.hProcess); g_serverProc.hProcess = nullptr; }
    if (g_serverProc.hThread) { CloseHandle(g_serverProc.hThread); g_serverProc.hThread = nullptr; }
}

bool VoiceAvailable() { return g_connected.load() && (g_pipe != INVALID_HANDLE_VALUE || g_sock != INVALID_SOCKET); }

bool VoiceStart() {
    if (!VoiceAvailable()) return false;
    if (!EnsureUi()) return false;
    PostUi(WM_VD_START);
    return SendLine("{\"t\":\"start\"}");
}

void VoiceStop() {
    if (!VoiceAvailable()) return;
    SendLine("{\"t\":\"stop\"}");
    PostUi(WM_VD_STOP);
}

void VoiceCancel() {
    if (!VoiceAvailable()) return;
    SendLine("{\"t\":\"cancel\"}");
    PostUi(WM_VD_CANCEL);
}

void VoiceShowHint(const wchar_t* text) {
    if (!text) return;
    if (!EnsureUi()) return;
    PostUi(WM_VD_ERROR, 0, (LPARAM)new std::wstring(text));
}

void VoiceAck(bool ok, const char* reason) {
    if (!VoiceAvailable()) return;
    char buf[128];
    if (ok) {
        _snprintf_s(buf, _countof(buf), _TRUNCATE, "{\"t\":\"ack\",\"ok\":true}");
    } else {
        _snprintf_s(buf, _countof(buf), _TRUNCATE,
                    "{\"t\":\"ack\",\"ok\":false,\"reason\":\"%s\"}",
                    reason ? reason : "not_editable");
    }
    SendLine(buf);
}

void VoiceSetCallbacks(std::function<void(const std::wstring&)> onPartial,
                       std::function<void(const std::wstring&)> onFinal) {
    std::lock_guard<std::mutex> lk(g_cbLock);
    g_onPartial = std::move(onPartial);
    g_onFinal = std::move(onFinal);
}

void VoiceSetInstance(HINSTANCE h) { g_hInst = h; }


// 仅用于预览动效（不参与正常流程）：待机 1.6s -> 合成说话电平 -> 待机收尾。
// force 显示，忽略 viz.txt 的关闭开关；模式仍按 viz.txt（1=A 3=B）。
extern "C" __declspec(dllexport) void LingDongVizPreview(int seconds) {
    std::thread([seconds] {
        VizShow(true);
        if (g_vizWnd) {
            SetWindowPos(g_vizWnd, HWND_TOPMOST, 40, 40, 0, 0,
                         SWP_NOSIZE | SWP_SHOWWINDOW | SWP_NOACTIVATE);
        }
        const float idleLead = 1.6f, idleTail = 1.4f;
        float speakDur = (float)seconds - idleLead - idleTail;
        if (speakDur < 1.0f) speakDur = 1.0f;
        int ticks = (int)((idleLead + speakDur + idleTail) * 60);
        MSG msg;
        for (int i = 0; i < ticks; ++i) {
            while (PeekMessageW(&msg, nullptr, 0, 0, PM_REMOVE)) {
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
            float t = (float)i / 60.0f;
            float lv = 0.0f;
            if (t >= idleLead && t <= idleLead + speakDur) {
                float ts = t - idleLead;
                float base = 0.45f + 0.30f * sinf(ts * 3.1f) + 0.18f * sinf(ts * 7.7f + 1.2f);
                if (base < 0.05f) base = 0.05f;
                if (base > 1.0f) base = 1.0f;
                lv = base;
            }
            g_levelIn_ext.store(lv);
            Sleep(16);
        }
        VizHide();
    }).detach();
}


// ---------------------------------------------------------------------------
// 仅供自测：连接语音服务 -> start -> stop -> 记录往返，验证管道 + JSON 客户端
// ---------------------------------------------------------------------------
static void LogV(const wchar_t* fmt, ...) {
    wchar_t path[MAX_PATH] = {};
    DWORD n = GetEnvironmentVariableW(L"TEMP", path, MAX_PATH);
    if (!n) return;
    std::wstring p = std::wstring(path) + L"\\ld_voice_" + std::to_wstring(GetCurrentProcessId()) + L".log";
    HANDLE h = CreateFileW(p.c_str(), FILE_APPEND_DATA, FILE_SHARE_READ, nullptr,
                           OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (h == INVALID_HANDLE_VALUE) return;
    wchar_t buf[1024] = {};
    va_list ap;
    va_start(ap, fmt);
    _vsnwprintf_s(buf, _countof(buf), _TRUNCATE, fmt, ap);
    va_end(ap);
    std::wstring line = std::wstring(buf) + L"\r\n";
    int bytes = WideCharToMultiByte(CP_UTF8, 0, line.c_str(), (int)line.size(),
                                    nullptr, 0, nullptr, nullptr);
    std::string utf8((size_t)bytes, '\0');
    WideCharToMultiByte(CP_UTF8, 0, line.c_str(), (int)line.size(), &utf8[0], bytes, nullptr, nullptr);
    DWORD wrote = 0;
    WriteFile(h, utf8.data(), (DWORD)utf8.size(), &wrote, nullptr);
    CloseHandle(h);
}

extern "C" __declspec(dllexport) void LingDongVoiceProbe(int seconds) {
    // 自测探针会开麦克风：必须显式设置 LINGDONG_DEBUG=1 才生效
    char flag[8] = {};
    if (!GetEnvironmentVariableA("LINGDONG_DEBUG", flag, sizeof(flag))) return;
    std::thread([seconds] {
        VoiceSetCallbacks(
            [](const std::wstring& t) { LogV(L"PROBE partial '%s'", t.c_str()); },
            [](const std::wstring& t) { LogV(L"PROBE final '%s'", t.c_str()); });
        LogV(L"PROBE begin, product=%ls", L"D:\\Program Files\\lingdong");
        std::wstring err;
        bool ok = VoiceConnect(L"D:\\Program Files\\lingdong", &err);
        LogV(L"PROBE connect=%d err=%s pipe=%d sock=%d", (int)ok, err.c_str(),
             (int)(g_pipe != INVALID_HANDLE_VALUE), (int)(g_sock != INVALID_SOCKET));
        if (!ok) { LogV(L"PROBE abort: connect failed"); return; }
    LogV(L"PROBE connected ok");
        LogV(L"PROBE before raw ping");
        bool psent = SendLine("{\"t\":\"ping\"}");
        LogV(L"PROBE raw ping sent=%d", (int)psent);
        LogV(L"PROBE before VizShow");
        VizShow();
        LogV(L"PROBE after VizShow");
        LogV(L"PROBE before VoiceStart");
        bool sent = VoiceStart();
        LogV(L"PROBE start sent=%d", (int)sent);
        Sleep((DWORD)seconds * 1000);
        VoiceStop();
        LogV(L"PROBE stop sent");
        Sleep(4000);
        LogV(L"PROBE connected_after=%d", (int)VoiceAvailable());
        VoiceShutdown();
        LogV(L"PROBE done");
    }).detach();
}
