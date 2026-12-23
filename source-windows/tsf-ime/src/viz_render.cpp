// 语音动效渲染器：A=发光球+声波 / B=粒子云+光核（macOS 聆听动效复刻）
// 与离线预览 render_v32.py 同一套实测数据与运动公式：
//  - 光盘/光核精灵 = 原版帧实测径向色阶（viz_data.h），对白色背景反预乘成
//    逐像素 alpha，浅色宿主上逐像素还原原版观感，深色宿主上是柔光。
//  - A 状态切换用锐利门（说话时紫层归零，原版如此；线性 1-L 会透紫）。
//  - 波形逐列竖线段绘制在独立透明层上再整体合成（同层逐列 alpha 叠加会
//    比预览更浓，先画不透明再整层调 alpha 才与预览一致）。
#include "viz_render.h"
#include "viz_data.h"

#include <cmath>
#include <algorithm>
#include <mutex>
#include <vector>

#pragma comment(lib, "gdiplus.lib")

namespace viz {
namespace {

namespace gp = Gdiplus;

constexpr float kCX = 187.0f, kCY = 210.0f;          // B 画布中心
constexpr float kACX = 181.5f, kACY = 198.5f;        // A 实测真实中心
constexpr float kBG = 252.0f;
constexpr float kPI = 3.14159265358979f;
constexpr float kSS = 2.0f;                          // 精灵超采样

float clampf(float v, float a = 0.0f, float b = 1.0f) { return v < a ? a : (v > b ? b : v); }
float lerpf(float a, float b, float t) { return a + (b - a) * t; }
float smf(float x) { x = clampf(x); return x * x * (3 - 2 * x); }

// ---- 实测径向色阶 → PARGB 精灵 ----
void interpProf(const float prof[][4], int n, float r, float out[3]) {
    if (r <= prof[0][0]) { out[0] = prof[0][1]; out[1] = prof[0][2]; out[2] = prof[0][3]; return; }
    for (int i = 1; i < n; ++i) {
        if (r <= prof[i][0]) {
            float t = (r - prof[i - 1][0]) / (prof[i][0] - prof[i - 1][0]);
            for (int k = 0; k < 3; ++k)
                out[k] = lerpf(prof[i - 1][k + 1], prof[i][k + 1], t);
            return;
        }
    }
    out[0] = prof[n - 1][1]; out[1] = prof[n - 1][2]; out[2] = prof[n - 1][3];
}

gp::Bitmap* buildDisc(const float prof[][4], int n, float R) {
    int S = (int)(R * 2 * kSS) + 4;
    auto* bmp = new gp::Bitmap(S, S, PixelFormat32bppPARGB);
    gp::Rect rc(0, 0, S, S);
    gp::BitmapData bd;
    if (bmp->LockBits(&rc, gp::ImageLockModeWrite, PixelFormat32bppPARGB, &bd) != gp::Ok)
        return bmp;
    float c = S / 2.0f;
    for (int y = 0; y < S; ++y) {
        BYTE* row = (BYTE*)bd.Scan0 + y * bd.Stride;
        for (int x = 0; x < S; ++x) {
            float r = sqrtf((x - c) * (x - c) + (y - c) * (y - c)) / kSS;
            BYTE* px = row + x * 4;
            px[0] = px[1] = px[2] = px[3] = 0;
            if (r > R) continue;
            float col[3];
            interpProf(prof, n, r, col);
            if (r > R - 3) {
                float t = (R - r) / 3.0f;
                for (int k = 0; k < 3; ++k) col[k] = lerpf(kBG, col[k], t);
            }
            int cr = (int)col[0], cg = (int)col[1], cb = (int)col[2];
            // 对白色反预乘：a = 最大偏差，stored = col - 255 + a
            int dev = std::max(255 - cr, std::max(255 - cg, 255 - cb));
            px[0] = (BYTE)std::max(0, cb - 255 + dev);
            px[1] = (BYTE)std::max(0, cg - 255 + dev);
            px[2] = (BYTE)std::max(0, cr - 255 + dev);
            px[3] = (BYTE)dev;
        }
    }
    bmp->UnlockBits(&bd);
    return bmp;
}

ULONG_PTR g_gdip = 0;
gp::Bitmap* g_discIdle = nullptr;
gp::Bitmap* g_discSpeak = nullptr;
gp::Bitmap* g_coreIdle = nullptr;
gp::Bitmap* g_coreSpeak = nullptr;
std::once_flag g_initOnce;

// 每线程一块波形临时层（UI 线程与预览线程互不干扰）
gp::Bitmap* threadTmp() {
    static thread_local gp::Bitmap* tmp = nullptr;
    if (!tmp) tmp = new gp::Bitmap(kW, kH, PixelFormat32bppPARGB);
    return tmp;
}

void drawSprite(gp::Graphics& g, gp::Bitmap* spr, float cx, float cy,
                float scale, float alpha) {
    if (!spr || alpha <= 0.004f) return;
    // 精灵按 kSS 超采样构建，绘制时缩回逻辑尺寸
    float w = spr->GetWidth() * scale / kSS;
    if (w < 2) return;
    gp::ImageAttributes ia;
    gp::ColorMatrix cm = {};
    cm.m[0][0] = cm.m[1][1] = cm.m[2][2] = 1.0f;
    cm.m[3][3] = alpha;
    cm.m[4][4] = 1.0f;
    ia.SetColorMatrix(&cm);
    g.DrawImage(spr, gp::RectF(cx - w / 2, cy - w / 2, w, w),
                0, 0, (float)spr->GetWidth(), (float)spr->GetHeight(),
                gp::UnitPixel, &ia);
}

void drawRing(gp::Graphics& g, float cx, float cy, float R,
              int r, int gc, int b, float alpha) {
    if (alpha <= 0.004f) return;
    gp::Pen pen(gp::Color((BYTE)(alpha * 255), r, gc, b), 1.0f);
    g.DrawEllipse(&pen, cx - R, cy - R, R * 2, R * 2);
}

// ---- A 波形（与 render_v32.py WaveA 同公式同相位） ----
float envf(float x, float span) {
    if (fabsf(x) >= span) return 0.0f;
    float v = cosf(kPI * x / (2 * span));
    return v * v;
}

float yMain(float x, float t, float L) {
    float e = envf(x, 78);
    if (e <= 0) return 0.0f;
    float s = 0.0f;
    for (auto& m : kWaveMain) {
        float a = m[1] * (0.82f + 0.18f * sinf(t * m[4] + m[5]));
        s += a * sinf(2 * kPI * x / m[0] + m[3] + t * m[2]);
    }
    return e * s * L;
}

float ySec(float x, float t, float L) {
    float e = envf(x, 74);
    if (e <= 0) return 0.0f;
    float s = 0.0f;
    for (auto& m : kWaveSec)
        s += m[1] * sinf(2 * kPI * x / m[0] + m[3] + t * m[2]);
    return e * s * L;
}

void yIdle(float x, float t, float& y1, float& y2) {
    float e = envf(x, 52);
    if (e <= 0) { y1 = y2 = 0; return; }
    float c = 3.0f * sinf(2 * kPI * x / 90.0f + t * 0.7f + kIdlePh);
    float s = 6.8f * sinf(2 * kPI * (x + 8.0f) / 110.0f + t * 0.25f);
    s *= 0.58f + 0.42f * sinf(2 * kPI * 0.13f * t + kIdlePh);
    float y0 = e * c;
    y1 = y0 + e * s;
    y2 = y0 - e * s;
}

// 逐列竖线段画进透明临时层（不透明），再整层按 alpha 合成 —— 与预览
// 的 overlay+alpha_composite 语义一致，避免逐列 alpha 叠加变浓。
// taper: 0=待机 e^0.8, 1=副波 0.35+0.65e, 2=主波 0.30+0.70e
void waveLayer(gp::Graphics& dst, float cx, float cy, int span,
               float (*yfn)(float, float, float), float t, float L,
               float wdt, int r, int gc, int b, float alpha, int taperMode,
               bool idleStrands) {
    if (alpha <= 0.008f) return;
    gp::Bitmap* tmp = threadTmp();
    gp::Graphics tg(tmp);
    tg.Clear(gp::Color(0, 0, 0, 0));
    tg.SetSmoothingMode(gp::SmoothingModeAntiAlias);
    gp::Pen pen(gp::Color(255, r, gc, b), 1.0f);
    pen.SetStartCap(gp::LineCapRound);
    pen.SetEndCap(gp::LineCapRound);
    for (int xi = -span; xi <= span; ++xi) {
        float x = (float)xi;
        float e = envf(x, (float)span);
        float taper;
        if (taperMode == 0) taper = powf(e, 0.8f);
        else if (taperMode == 1) taper = 0.35f + 0.65f * e;
        else taper = 0.30f + 0.70f * e;
        float w = wdt * taper;
        if (w < 0.5f) continue;
        pen.SetWidth(w);
        if (idleStrands) {
            float y1, y2;
            yIdle(x, t, y1, y2);
            tg.DrawLine(&pen, cx + xi, cy + y1 - w / 2, cx + xi, cy + y1 + w / 2);
            tg.DrawLine(&pen, cx + xi, cy + y2 - w / 2, cx + xi, cy + y2 + w / 2);
        } else {
            float y = yfn(x, t, L);
            tg.DrawLine(&pen, cx + xi, cy + y - w / 2, cx + xi, cy + y + w / 2);
        }
    }
    gp::ImageAttributes ia;
    gp::ColorMatrix cm = {};
    cm.m[0][0] = cm.m[1][1] = cm.m[2][2] = 1.0f;
    cm.m[3][3] = alpha;
    cm.m[4][4] = 1.0f;
    ia.SetColorMatrix(&cm);
    dst.DrawImage(tmp, gp::Rect(0, 0, kW, kH), 0, 0, kW, kH, gp::UnitPixel, &ia);
}

void renderA(gp::Graphics& g, float t, float L) {
    // 锐利状态门：说话时紫层归零（原版说话帧实测紫像素=0）。
    // 门限按服务端电平（RMS 归一）标定：静≈0，正常说话≈0.3-0.8。
    float idle_w = clampf(1.0f - L / 0.14f);
    float speak_w = clampf((L - 0.05f) / 0.20f);
    float Lamp = clampf(L * 1.35f);   // 波形幅度补偿（视频电平中位数 0.89）
    drawSprite(g, g_discIdle, kACX, kACY, 1.0f, idle_w);
    // v2.8.1：收敛说话态红光铺底——深色宿主上旧值（speak_w 满幅）观感「整个背景
    // 都是红色」。光盘 alpha 降到 0.6×，波形/ rings 仍满幅，动感不减只是不再糊片。
    drawSprite(g, g_discSpeak, kACX, kACY, 1.0f, speak_w * 0.6f);
    drawRing(g, kACX, kACY, 63, 150, 110, 245, 0.05f * idle_w);
    drawRing(g, kACX, kACY, 88, 244, 110, 158, 0.09f * speak_w);
    if (idle_w > 0.02f) {
        waveLayer(g, kACX, kACY, 52, nullptr, t, 0, 8.5f, 170, 140, 250,
                  60.0f / 255 * idle_w, 0, true);
        waveLayer(g, kACX, kACY, 52, nullptr, t, 0, 3.0f, 150, 110, 245,
                  185.0f / 255 * idle_w, 0, true);
    }
    if (speak_w > 0.02f) {
        waveLayer(g, kACX, kACY, 74, ySec, t, Lamp, 2.2f, 244, 84, 134,
                  190.0f / 255 * speak_w, 1, false);
        waveLayer(g, kACX, kACY, 78, yMain, t, Lamp, 9.0f, 250, 140, 175,
                  45.0f / 255 * speak_w, 2, false);
        waveLayer(g, kACX, kACY, 78, yMain, t, Lamp, 5.0f, 244, 84, 134,
                  225.0f / 255 * speak_w, 2, false);
        waveLayer(g, kACX, kACY, 78, yMain, t, Lamp, 2.6f, 255, 180, 210,
                  235.0f / 255 * speak_w, 2, false);
        waveLayer(g, kACX, kACY, 78, yMain, t, Lamp, 1.4f, 255, 242, 250,
                  250.0f / 255 * speak_w, 2, false);
    }
}

// ---- B 粒子云（与 render_v32.py CloudB 同分布同运动） ----
float g_angY = 0.0f, g_angX = 0.35f;

struct Proj { float z, sx, sy, sz; int r, g, b; BYTE al; };

void renderB(gp::Graphics& g, float t, float L, float dt) {
    g_angY += (0.03f + 0.35f * L) * dt;   // 说话≈22°/s，待机≈1.7°/s
    g_angX += 0.05f * dt;
    float R = lerpf(80.0f, 135.0f, L) * (1 + 0.03f * sinf(t * 2 * kPI * 0.25f) * L);
    float coreR = lerpf(45.0f, 62.0f, L);
    float puls = 1 + 0.04f * sinf(t * 2 * kPI * 0.7f);
    drawSprite(g, g_coreIdle, kCX, kCY, puls, 1 - L);
    drawSprite(g, g_coreSpeak, kCX, kCY, puls, L * 0.6f);   // v2.8.1 同 A：收敛红光铺底

    float cay = cosf(g_angY), say = sinf(g_angY);
    float cax = cosf(g_angX), sax = sinf(g_angX);
    std::vector<Proj> proj;
    proj.reserve(180);
    for (const auto& p : kCloud) {
        if (p.act > 0.58f + 0.42f * L) continue;
        float x = p.p[0] + p.jx * sinf(t * 2 * kPI * p.jfx + p.jpx);
        float y = p.p[1] + p.jy * sinf(t * 2 * kPI * p.jfy + p.jpy);
        float z = p.p[2] + p.jz * sinf(t * 2 * kPI * p.jfz + p.jpz);
        float x1 = x * cay + z * say, z1 = -x * say + z * cay;
        float y1 = y * cax - z1 * sax, z2 = y * sax + z1 * cax;
        float sc = 3.2f / (3.2f - z2);
        float sx = kCX + x1 * R * sc, sy = kCY + y1 * R * sc;
        float depth = clampf((z2 + 1.2f) / 2.4f);
        float sz = p.s0 * (0.7f + 0.5f * depth) *
                   (0.82f + 0.30f * sinf(t * 2 * kPI * p.tw_s + p.tw_sp));
        sz *= lerpf(0.85f, 1.15f, L);
        float al = (0.55f + 0.45f * depth) *
                   (0.80f + 0.20f * sinf(t * 2 * kPI * p.tw_a + p.tw_ap));
        float r2 = sqrtf(x1 * R * sc * x1 * R * sc + y1 * R * sc * y1 * R * sc);
        if (z2 < 0 && r2 < coreR)
            al *= smf((r2 - coreR * 0.4f) / (coreR * 0.6f)) * 0.55f + 0.05f;
        float ir = lerpf(lerpf(123, 150, p.hue), lerpf(244, 248, p.hue), L);
        float ig = lerpf(lerpf(92, 118, p.hue), lerpf(84, 118, p.hue), L);
        float ib = lerpf(lerpf(255, 250, p.hue), lerpf(134, 160, p.hue), L);
        Proj q;
        q.z = z2; q.sx = sx; q.sy = sy; q.sz = std::max(sz, 0.4f);
        q.r = (int)ir; q.g = (int)ig; q.b = (int)ib;
        q.al = (BYTE)(clampf(al) * 245);
        proj.push_back(q);
    }
    std::sort(proj.begin(), proj.end(),
              [](const Proj& a, const Proj& b) { return a.z < b.z; });
    // 与预览一致：粒子以替换式(SourceCopy)画进同一透明层（重叠不叠加变浓），
    // 再整层 SourceOver 合成到场景。
    gp::Bitmap* tmp = threadTmp();
    gp::Graphics tg(tmp);
    tg.Clear(gp::Color(0, 0, 0, 0));
    tg.SetSmoothingMode(gp::SmoothingModeAntiAlias);
    tg.SetCompositingMode(gp::CompositingModeSourceCopy);
    for (const auto& q : proj) {
        if (q.al < 4) continue;
        gp::SolidBrush br(gp::Color(q.al, q.r, q.g, q.b));
        tg.FillEllipse(&br, q.sx - q.sz, q.sy - q.sz, q.sz * 2, q.sz * 2);
    }
    g.DrawImage(tmp, gp::Rect(0, 0, kW, kH), 0, 0, kW, kH, gp::UnitPixel);
}

}  // namespace

bool Init() {
    std::call_once(g_initOnce, [] {
        gp::GdiplusStartupInput si;
        gp::GdiplusStartup(&g_gdip, &si, nullptr);
        g_discIdle  = buildDisc(kProfDiscIdle,  kProfDiscIdle_n,  kProfDiscIdle_R);
        g_discSpeak = buildDisc(kProfDiscSpeak, kProfDiscSpeak_n, kProfDiscSpeak_R);
        g_coreIdle  = buildDisc(kProfCoreIdle,  kProfCoreIdle_n,  kProfCoreIdle_R);
        g_coreSpeak = buildDisc(kProfCoreSpeak, kProfCoreSpeak_n, kProfCoreSpeak_R);
    });
    return g_discIdle && g_discSpeak;
}

void ResetCloud() { g_angY = 0.0f; g_angX = 0.35f; }

void RenderFrame(gp::Bitmap& out, float t, float L, int mode, float dt) {
    gp::Graphics g(&out);
    g.Clear(gp::Color(0, 0, 0, 0));
    g.SetSmoothingMode(gp::SmoothingModeAntiAlias);
    g.SetInterpolationMode(gp::InterpolationModeHighQualityBicubic);
    g.SetPixelOffsetMode(gp::PixelOffsetModeHighQuality);
    L = clampf(L);
    if (mode == 1) renderB(g, t, L, dt);
    else renderA(g, t, L);
}

}  // namespace viz