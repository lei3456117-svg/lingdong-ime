#pragma once
// 语音动效渲染器（纯 GDI+，无窗口依赖，可离线单测）。
// 复刻 macOS 聆听动效：A=发光球+声波，B=粒子云+光核。
// 光盘精灵由原版帧实测径向色阶生成（viz_data.h），运动参数与
// 离线预览 render_v32.py 完全一致。
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <gdiplus.h>

namespace viz {

constexpr int kW = 374;   // 逻辑画布（与原版视频一致）
constexpr int kH = 420;

// 初始化 GDI+ 并构建精灵（幂等，首次 VizShow/预览时调用）
bool Init();

// mode: 0=A 发光球+声波, 1=B 粒子云+光核
// out: 调用方提供的 374x420 PixelFormat32bppPARGB 位图，本函数负责清屏+绘制
// t: 秒（本次显示起算）  L: 平滑后电平 0..1  dt: 本帧步长（B 的旋转积分用）
void RenderFrame(Gdiplus::Bitmap& out, float t, float L, int mode, float dt);

// 每次显示前重置 B 的旋转状态
void ResetCloud();

}  // namespace viz