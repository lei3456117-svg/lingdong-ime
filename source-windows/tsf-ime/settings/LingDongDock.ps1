# 灵动输入法 桌面常驻动效 v3 —— 「紫色光核」（屏幕右下角，124x124）
# 形态：透明玻璃球（细亮边缘 + 内侧微光）+ 一颗紫色光核在球内游动（带拖尾）+ 30 颗颗粒漂浮。
# 说话时：整球轻微胀大、边缘明显变亮、核变大变白、颗粒更活跃、从球心甩出涟漪，
#         并在球外沿长出一圈 40 根随音量起伏的辐射声波条（这是"按住说话"最直观的反馈）。
# 渲染：C# 像素级高斯光斑 + 加色叠加（WriteableBitmap 单次整帧写入），帧循环用 CompositionTarget.Rendering 跟垂直同步。
# 单实例（互斥体）；由 viz.txt 控制：4=本动效，其它值=不显示。音量来自 viz_level.txt（500ms 无更新视为安静）。
# 本文件需 UTF-8 BOM（PS 5.1 中文要求）。

Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase

$mutex = $null
$gotMutex = $false
try { $mutex = New-Object System.Threading.Mutex($false, 'LingDongDockSingleInstance') } catch { }
if ($mutex) {
    try { $gotMutex = $mutex.WaitOne(0) }
    catch [System.Threading.AbandonedMutexException] { $gotMutex = $true }
    catch { $gotMutex = $false }
}
if (-not $gotMutex) { exit }

$confDir = Join-Path $env:LOCALAPPDATA 'LingDongTSF'
New-Item -ItemType Directory -Force -Path $confDir | Out-Null
$vizPath = Join-Path $confDir 'viz.txt'
$lvlPath = Join-Path $confDir 'viz_level.txt'
$dockLog = Join-Path $env:TEMP 'ld_dock.log'
try { if ((Test-Path $dockLog) -and ((Get-Item $dockLog).Length -gt 262144)) { [System.IO.File]::WriteAllText($dockLog, '') } } catch { }
function Write-DockLog([string]$m) {
    try { Add-Content -Path $dockLog -Value ("[{0:HH:mm:ss.fff}] {1}" -f (Get-Date), $m) -Encoding UTF8 } catch { }
}
$ErrorActionPreference = 'Stop'
trap { Write-DockLog ("FATAL " + ($_ | Out-String)); break }

function Get-VizPref {
    try {
        $t = (Get-Content $vizPath -Raw -Encoding ASCII).Trim()
        if ($t -match '^([0-9])') { return [int]$Matches[1] }
    } catch { }
    return 1
}

# ---------------- 像素渲染器（纯计算，不依赖 WPF） ----------------
$cs = @'
using System;

public class LDDockRender
{
    public int W, H;
    public byte[] px;           // 输出 BGRA（直通 alpha）
    float[] acc;                // 每像素 b,g,r 权重和 与 alpha 权重和

    public float CX, CY, R, sc;

    const int NP = 30;
    float[] pX = new float[NP], pY = new float[NP], pVX = new float[NP], pVY = new float[NP];
    float[] pRad = new float[NP], pBase = new float[NP], pTw = new float[NP], pPh = new float[NP];
    int[] pWhite = new int[NP];

    float[] trailX = new float[8], trailY = new float[8];
    int trailN = 0;

    float[] ripR = new float[4], ripA = new float[4];
    int ripCount = 0;
    float prevLevel = 0, smoothLevel = 0;

    Random rnd = new Random(20261207);

    public LDDockRender(int w, int h, float cx, float cy, float r)
    {
        W = w; H = h; CX = cx; CY = cy; R = r; sc = r / 74f;
        px = new byte[w * h * 4];
        acc = new float[w * h * 4];
        for (int i = 0; i < NP; i++)
        {
            float ang = (float)(rnd.NextDouble() * 6.2832);
            float rad = (float)(0.15 + rnd.NextDouble() * 0.6) * R;
            pX[i] = CX + (float)Math.Cos(ang) * rad;
            pY[i] = CY + (float)Math.Sin(ang) * rad;
            pRad[i] = (1.1f + (float)rnd.NextDouble() * 1.5f) * sc;
            pBase[i] = 0.35f + (float)rnd.NextDouble() * 0.45f;
            pTw[i] = 0.4f + (float)rnd.NextDouble() * 1.1f;
            pPh[i] = (float)(rnd.NextDouble() * 6.2832);
            pWhite[i] = rnd.NextDouble() < 0.25 ? 1 : 0;
        }
    }

    void Clear() { Array.Clear(acc, 0, acc.Length); }

    // 高斯光斑：中心(x,y)，视觉半径 rad px，颜色 0~255，强度 0~1
    void Sprite(float x, float y, float rad, float cr, float cg, float cb, float strength)
    {
        if (strength <= 0.004f || rad <= 0.1f) return;
        float box = rad * 1.2f;
        int x0 = (int)Math.Floor(x - box), x1 = (int)Math.Ceiling(x + box);
        int y0 = (int)Math.Floor(y - box), y1 = (int)Math.Ceiling(y + box);
        if (x0 < 0) x0 = 0; if (y0 < 0) y0 = 0;
        if (x1 > W - 1) x1 = W - 1; if (y1 > H - 1) y1 = H - 1;
        float inv = 1f / (2f * 0.16f * rad * rad);
        for (int yy = y0; yy <= y1; yy++)
        {
            float dy = yy + 0.5f - y; float dy2 = dy * dy;
            int row = yy * W;
            for (int xx = x0; xx <= x1; xx++)
            {
                float dx = xx + 0.5f - x;
                float k = strength * (float)Math.Exp(-(dx * dx + dy2) * inv);
                if (k < 0.003f) continue;
                int i = (row + xx) * 4;
                acc[i] += cr * k; acc[i + 1] += cg * k; acc[i + 2] += cb * k; acc[i + 3] += k;
            }
        }
    }

    // 玻璃球：细亮边缘 + 内侧微光 + 外侧柔光 + 极淡填充 + 涟漪
    // 说话时整球胀大，边缘、内侧、外侧光晕一起随音量增强
    void Ball(float level, float t)
    {
        float Rr = R * (1f + 0.11f * level);
        float box = Rr * 1.02f;
        int x0 = (int)Math.Max(0, (int)Math.Floor(CX - box));
        int x1 = (int)Math.Min(W - 1, (int)Math.Ceiling(CX + box));
        int y0 = (int)Math.Max(0, (int)Math.Floor(CY - box));
        int y1 = (int)Math.Min(H - 1, (int)Math.Ceiling(CY + box));
        float breathe = 0.5f + 0.5f * (float)Math.Sin(t * 1.3);
        float rimA = 0.30f + 0.08f * breathe + 0.70f * level;
        float rimSig = 0.014f + 0.009f * level;
        float innerA = 0.08f + 0.66f * level;
        float hazeA = 0.05f + 0.16f * level;
        float cr = 190f + 22f * level, cg = 130f + 34f * level, cb = 255f;
        for (int yy = y0; yy <= y1; yy++)
        {
            float dy = yy + 0.5f - CY; float dy2 = dy * dy;
            int row = yy * W;
            for (int xx = x0; xx <= x1; xx++)
            {
                float dx = xx + 0.5f - CX;
                float q = (float)Math.Sqrt(dx * dx + dy2);
                float d = q / Rr;
                float uy = dy / (q + 0.001f);
                float a = 0f;
                if (d < 1.0f)
                {
                    float e = (1.0f - d) / (0.10f + 0.16f * level);
                    a += innerA * (float)Math.Exp(-e * e);
                    a += hazeA * (0.4f + 0.6f * (1.0f - d));
                }
                float rd = (d - 0.975f) / rimSig;
                float hy = uy < 0f ? -uy : 0f;
                a += rimA * (float)Math.Exp(-rd * rd) * (1f + 0.75f * hy * hy);
                // 涟漪只在球内走，到球壁自然淡出（不出球）
                if (d < 0.995f)
                {
                    for (int r = 0; r < ripCount; r++)
                    {
                        float dd = d * Rr - ripR[r]; float er = dd / (3.0f * sc);
                        a += ripA[r] * (float)Math.Exp(-er * er) * (1.0f - d * d);
                    }
                }
                if (a < 0.003f) continue;
                int i = (row + xx) * 4;
                acc[i] += cr * a; acc[i + 1] += cg * a; acc[i + 2] += cb * a; acc[i + 3] += a;
            }
        }
    }

    // 每帧：t 秒，rawLevel 0~1（原始音量），dt 秒
    public void Frame(double tIn, double rawLevel, double dtIn)
    {
        float t = (float)tIn;
        float dt = (float)dtIn;
        if (dt <= 0f || dt > 0.1f) dt = 0.016f;
        float level = (float)rawLevel; if (level > 1f) level = 1f; if (level < 0f) level = 0f;

        // 上升快（说话立刻响应）、回落慢（松手后缓慢收敛）
        float follow = level > smoothLevel ? (1f - (float)Math.Exp(-dt * 55f)) : (1f - (float)Math.Exp(-dt * 14.0f));
        smoothLevel += (level - smoothLevel) * follow;

        // 能量跃升时从球心甩一圈涟漪
        if (smoothLevel - prevLevel > 0.045f && ripCount < 3)
        {
            ripR[ripCount] = 0f; ripA[ripCount] = 0.45f + 0.55f * smoothLevel; ripCount++;
        }
        prevLevel = smoothLevel;
        int n = 0;
        for (int r = 0; r < ripCount; r++)
        {
            ripR[r] += R * 1.1f * dt; ripA[r] *= (float)Math.Exp(-dt * 1.1f);
            if (ripA[r] > 0.012f && ripR[r] < R * 1.02f) { ripR[n] = ripR[r]; ripA[n] = ripA[r]; n++; }
        }
        ripCount = n;

        Clear();
        Ball(smoothLevel, t);

        // 颗粒：各自随机漂浮 + 轻微绕核旋转，始终留在球内 0.8R
        for (int i = 0; i < NP; i++)
        {
            float energy = 1f + 3.2f * smoothLevel;
            float ax = ((float)rnd.NextDouble() - 0.5f) * 70f * sc * energy;
            float ay = ((float)rnd.NextDouble() - 0.5f) * 70f * sc * energy;
            float rx = pX[i] - CX, ry = pY[i] - CY;
            ax += -ry * (0.12f + 1.4f * smoothLevel);
            ay += rx * (0.12f + 1.4f * smoothLevel);
            float dist = (float)Math.Sqrt(rx * rx + ry * ry);
            float lim = R * 0.80f;
            if (dist > lim) { float push = (dist - lim) * 25f / (dist + 0.001f); ax -= rx * push; ay -= ry * push; }
            float damp = (float)Math.Exp(-dt * 1.5f);
            pVX[i] = (pVX[i] + ax * dt) * damp;
            pVY[i] = (pVY[i] + ay * dt) * damp;
            float sp = (float)Math.Sqrt(pVX[i] * pVX[i] + pVY[i] * pVY[i]);
            float maxSp = (6f + 46f * smoothLevel) * sc;
            if (sp > maxSp) { pVX[i] *= maxSp / sp; pVY[i] *= maxSp / sp; }
            pX[i] += pVX[i] * dt; pY[i] += pVY[i] * dt;

            float tw = 0.65f + 0.35f * (float)Math.Sin(t * pTw[i] * 2.0 + pPh[i]);
            float a = pBase[i] * tw * (1f + 2.1f * smoothLevel);
            float rad = pRad[i] * (1f + 0.55f * smoothLevel);
            float cr = pWhite[i] == 1 ? 245f : 205f;
            float cg = pWhite[i] == 1 ? 230f : 150f;
            Sprite(pX[i], pY[i], rad * 2.6f, cr, cg, 255f, a * 0.45f);
            Sprite(pX[i], pY[i], rad, cr, cg, 255f, a);
        }

        // 光核：球内慢速游动（Lissajous），说话时摆幅和体积明显变大；带短拖尾
        float amp = R * (0.18f + 0.42f * smoothLevel);
        float nx = (float)(Math.Sin(t * 0.9) * Math.Sin(t * 0.37 + 1.1)) * amp + (float)Math.Sin(t * 0.23) * amp * 0.3f;
        float ny = (float)(Math.Sin(t * 0.7 + 0.5) * Math.Sin(t * 0.29 + 2.0)) * amp * 0.85f + (float)Math.Cos(t * 0.19) * amp * 0.25f;
        float cx = CX + nx, cy = CY + ny;
        float coreRad = (3.2f + 4.4f * smoothLevel) * sc;
        trailX[trailN % 8] = cx; trailY[trailN % 8] = cy; trailN++;
        for (int k = 1; k <= 5; k++)
        {
            int back = k * 2;
            if (trailN < back + 1) break;
            int idx = (trailN - 1 - back + 800) % 8;
            Sprite(trailX[idx], trailY[idx], coreRad * (1.7f - k * 0.18f), 180f, 110f, 255f,
                   0.07f * (6 - k) * (0.5f + 1.6f * smoothLevel));
        }
        Sprite(cx, cy, coreRad * 3.6f, 158f, 92f, 255f, 0.42f + 0.70f * smoothLevel);
        Sprite(cx, cy, coreRad * 1.35f, 205f, 150f, 255f, 0.72f + 0.28f * smoothLevel);
        Sprite(cx, cy, coreRad * 0.55f, 248f, 236f, 255f, 0.95f);
    }

    public bool IsActive() { return smoothLevel > 0.005f || ripCount > 0; }

    // 权重和 -> 直通 alpha 的 BGRA 字节
    // 球外像素一律清零（1px 羽化），保证动效绝对不出圆
    public void Finish()
    {
        for (int y = 0; y < H; y++)
        {
            float dy = y + 0.5f - CY;
            float dy2 = dy * dy;
            int row = y * W;
            for (int x = 0; x < W; x++)
            {
                int i = (row + x) * 4;
                float dx = x + 0.5f - CX;
                float d = (float)Math.Sqrt(dx * dx + dy2) / R;
                float clip = 1f;
                if (d > 1.0f) clip = d < 1.006f ? (1.006f - d) / 0.006f : 0f;
                if (clip <= 0f) { px[i] = 0; px[i + 1] = 0; px[i + 2] = 0; px[i + 3] = 0; continue; }
                float w = acc[i + 3];
                if (w < 0.004f) { px[i] = 0; px[i + 1] = 0; px[i + 2] = 0; px[i + 3] = 0; continue; }
                float a = w > 1f ? 1f : w;
                a *= clip;
                float inv = 1f / w;
                px[i]     = (byte)Math.Min(255, acc[i + 2] * inv + 0.5f);   // B
                px[i + 1] = (byte)Math.Min(255, acc[i + 1] * inv + 0.5f);   // G
                px[i + 2] = (byte)Math.Min(255, acc[i]     * inv + 0.5f);   // R
                px[i + 3] = (byte)(a * 255f + 0.5f);
            }
        }
    }
}
'@
Add-Type -TypeDefinition $cs

# ---------------- 窗口：无边框、透明、置顶、不激活、点击穿透 ----------------
$W = 124; $H = 124
$win = New-Object System.Windows.Window
$win.WindowStyle = 'None'
$win.AllowsTransparency = $true
$win.Background = [System.Windows.Media.Brushes]::Transparent
$win.Topmost = $true
$win.ShowInTaskbar = $false
$win.ResizeMode = 'NoResize'
$win.ShowActivated = $false
$win.Focusable = $false
$win.IsHitTestVisible = $false
$win.Width = $W; $win.Height = $H
# ---------------- 位置：默认右下角，可拖动，拖完记住 ----------------
# 开场踩过的坑：刚登录时显示器还没就绪，WPF 拿到的 WorkArea 是 1024x720 的假值，
# 球就被摆到 844,546（屏幕中间）。所以位置不写死，等真工作区出来后再自动归位。
$posPath = Join-Path $confDir 'dock_pos.txt'   # 用户拖动后保存的位置 "x,y"；文件不存在=默认右下角

function Get-WorkSig {
    $rs = [System.Windows.SystemParameters]::WorkArea
    return ("{0},{1},{2},{3}" -f [int]$rs.Left, [int]$rs.Top, [int]$rs.Width, [int]$rs.Height)
}
function Get-Bounds {
    # 允许拖到任意显示器，边界用虚拟桌面；默认落点用主屏工作区右下角
    $l = [System.Windows.SystemParameters]::VirtualScreenLeft
    $t = [System.Windows.SystemParameters]::VirtualScreenTop
    $r = $l + [System.Windows.SystemParameters]::VirtualScreenWidth
    $b = $t + [System.Windows.SystemParameters]::VirtualScreenHeight
    return @($l, $t, $r, $b)
}
function Clamp-Pos([double]$x, [double]$y) {
    $b = Get-Bounds
    $maxX = $b[2] - $W; $maxY = $b[3] - $H
    if ($x -gt $maxX) { $x = $maxX }
    if ($y -gt $maxY) { $y = $maxY }
    if ($x -lt $b[0]) { $x = $b[0] }
    if ($y -lt $b[1]) { $y = $b[1] }
    return @([math]::Round($x), [math]::Round($y))
}
function Get-DefaultPos {
    # 注意：PowerShell 变量大小写不敏感，局部千万别叫 $w —— 会盖掉宽度 $W
    $ra = [System.Windows.SystemParameters]::WorkArea
    return @([math]::Round($ra.Right - $W - 16), [math]::Round($ra.Bottom - $H - 10))
}
function Read-SavedPos {
    try {
        if (-not (Test-Path $posPath)) { return $null }
        $t = (Get-Content $posPath -Raw -Encoding ASCII).Trim()
        if ($t -notmatch '^(-?\d+)\s*,\s*(-?\d+)$') { return $null }
        return @([double]$Matches[1], [double]$Matches[2])
    } catch { return $null }
}
function Save-Pos([double]$x, [double]$y) {
    try { [IO.File]::WriteAllText($posPath, ("{0},{1}" -f [int]$x, [int]$y)) } catch { }
}
$script:userPos = Read-SavedPos
if ($script:userPos) {
    $p = Clamp-Pos $script:userPos[0] $script:userPos[1]
    $win.Left = $p[0]; $win.Top = $p[1]
} else {
    $p = Get-DefaultPos
    $win.Left = $p[0]; $win.Top = $p[1]
}
$script:placedSig = Get-WorkSig

# ---------------- 拖动：鼠标按在球上就能拖 ----------------
# 窗口本身是点击穿透的（WS_EX_TRANSPARENT），所以不做 WPF 命中测试，改为轮询光标：
# 光标进到球内 -> 暂时去掉穿透（这一下点击不会漏到下面窗口），按住左键 = 开始拖，
# 松开 = 保存位置。离开球 -> 恢复穿透。开销：每 40ms 两次 GetCursorPos/GetAsyncKeyState。
Add-Type -AssemblyName System.Windows.Forms
if (-not ('LDPin.U' -as [type])) {
    Add-Type -Namespace LDPin -Name U -MemberDefinition @'
[DllImport("user32.dll")] public static extern short GetAsyncKeyState(int vKey);
'@
}
$script:dpr = 1.0
try {
    $dipW = [System.Windows.SystemParameters]::PrimaryScreenWidth
    if ($dipW -gt 0) { $script:dpr = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds.Width / $dipW }
} catch { $script:dpr = 1.0 }
$script:dragging = $false
$script:prevDown = $false
$script:grabDX = 0.0; $script:grabDY = 0.0
$script:clickable = $false
$script:hitR = 52.0

$dragTimer = New-Object System.Windows.Threading.DispatcherTimer
$dragTimer.Interval = [TimeSpan]::FromMilliseconds(40)
$dragTimer.Add_Tick({
    try {
        if (-not $win.IsVisible) {
            $script:prevDown = $false
            if ($script:dragging) { $script:dragging = $false; Save-Pos $win.Left $win.Top }
            return
        }
        $cp = [System.Windows.Forms.Cursor]::Position
        $src = [System.Windows.PresentationSource]::FromVisual($win)
        if ($src -and $src.CompositionTarget) {
            $pt = $src.CompositionTarget.TransformFromDevice.Transform([System.Windows.Point]::new($cp.X, $cp.Y))
            $cx = $pt.X; $cy = $pt.Y
        } else {
            $cx = $cp.X / $script:dpr; $cy = $cp.Y / $script:dpr
        }
        $dx = $cx - ($win.Left + $W / 2.0); $dy = $cy - ($win.Top + $H / 2.0)
        $inside = (($dx * $dx + $dy * $dy) -le ($script:hitR * $script:hitR))
        $down = (([LDPin.U]::GetAsyncKeyState(1)) -band 0x8000) -ne 0

        if ($script:dragging) {
            if (-not $down) {
                $script:dragging = $false
                $cl = Clamp-Pos $win.Left $win.Top
                $win.Left = $cl[0]; $win.Top = $cl[1]
                $script:userPos = @($win.Left, $win.Top)
                Save-Pos $win.Left $win.Top
                Write-DockLog ("drag end -> " + [int]$win.Left + "," + [int]$win.Top)
            } else {
                $cl = Clamp-Pos ($cx - $script:grabDX) ($cy - $script:grabDY)
                $win.Left = $cl[0]; $win.Top = $cl[1]
            }
        } elseif ($down -and -not $script:prevDown -and $inside) {
            $script:dragging = $true
            $script:grabDX = $cx - $win.Left
            $script:grabDY = $cy - $win.Top
            Write-DockLog ("drag start at " + [int]$win.Left + "," + [int]$win.Top)
        }
        $script:prevDown = $down

        # 球内才接收点击，球外保持穿透
        if ($inside -ne $script:clickable -and $script:winH -ne [IntPtr]::Zero) {
            $script:clickable = $inside
            $ex = [Win32.Native]::GetWindowLong($script:winH, -20)
            if ($inside) { $ex = $ex -band (-bnot 0x20) } else { $ex = $ex -bor 0x20 }
            [Win32.Native]::SetWindowLong($script:winH, -20, $ex) | Out-Null
        }
    } catch {
        if (-not $script:tickErrShown) { $script:tickErrShown = $true; Write-DockLog ("drag tick error: " + $_.Exception.Message) }
    }
})

# 每 1 秒核对工作区：开机时先拿到假值、之后才变真的，这里自动归位到右下角
$guardTimer = New-Object System.Windows.Threading.DispatcherTimer
$guardTimer.Interval = [TimeSpan]::FromMilliseconds(1000)
$guardTimer.Add_Tick({
    try {
        if ($script:dragging) { return }
        $sig = Get-WorkSig
        if ($sig -ne $script:placedSig) {
            $script:placedSig = $sig
            if ($script:userPos) { $p = Clamp-Pos $script:userPos[0] $script:userPos[1] }
            else { $p = Get-DefaultPos }
            $win.Left = $p[0]; $win.Top = $p[1]
            Write-DockLog ("workarea -> " + $sig + " pos " + [int]$p[0] + "," + [int]$p[1])
        }
    } catch { }
})

$canvas = New-Object System.Windows.Controls.Canvas
$canvas.Width = $W; $canvas.Height = $H
$win.Content = $canvas

$wb = [System.Windows.Media.Imaging.WriteableBitmap]::new($W, $H, 96.0, 96.0, [System.Windows.Media.PixelFormats]::Bgra32, $null)
$img = [System.Windows.Controls.Image]::new()
$img.Source = $wb
$img.Width = $W; $img.Height = $H
$img.Stretch = [System.Windows.Media.Stretch]::Fill
[void]$canvas.Children.Add($img)
$rect = [System.Windows.Int32Rect]::new(0, 0, $W, $H)
$stride = $W * 4

$rend = [LDDockRender]::new($W, $H, [single]($W / 2), [single]($H / 2), [single]56)

$win.Add_SourceInitialized({
    param($s, $e)
    try {
        Add-Type -Namespace Win32 -Name Native -MemberDefinition @'
[DllImport("user32.dll")] public static extern int GetWindowLong(IntPtr hWnd, int nIndex);
[DllImport("user32.dll")] public static extern int SetWindowLong(IntPtr hWnd, int nIndex, int dwNewLong);
[DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
'@
        $h = (New-Object System.Windows.Interop.WindowInteropHelper($win)).Handle
        $script:winH = $h
        # WS_EX_TOPMOST(0x8) | WS_EX_TRANSPARENT(0x20) | WS_EX_TOOLWINDOW(0x80) | WS_EX_NOACTIVATE(0x08000000) | WS_EX_LAYERED(0x80000)
        $ex = [Win32.Native]::GetWindowLong($h, -20)
        [Win32.Native]::SetWindowLong($h, -20, ($ex -bor 0x8 -bor 0x80000 -bor 0x80 -bor 0x08000000 -bor 0x20)) | Out-Null
    } catch { Write-DockLog ("style error: " + $_.Exception.Message) }
})

# ---------------- 音量：viz_level.txt，500ms 无更新视为安静 ----------------
$script:level = 0.0
$script:lvlLastWrite = [DateTime]::MinValue
$script:lvlCached = 0.0
$script:lvlCheckT = -1.0
function Read-Level {
    try {
        if (-not [System.IO.File]::Exists($lvlPath)) { $script:lvlCached = 0.0; return 0.0 }
        $wt = [System.IO.File]::GetLastWriteTimeUtc($lvlPath)
        if (([DateTime]::UtcNow - $wt).TotalMilliseconds -gt 500) { $script:lvlCached = 0.0; return 0.0 }
        if ($wt -ne $script:lvlLastWrite) {
            $script:lvlLastWrite = $wt
            $lv = [double]([System.IO.File]::ReadAllText($lvlPath, [System.Text.Encoding]::ASCII).Trim())
            if ($lv -lt 0.0) { $lv = 0.0 }
            if ($lv -gt 1.0) { $lv = 1.0 }
            $script:lvlCached = $lv
        }
        return $script:lvlCached
    } catch { return 0.0 }
}

# ---------------- 帧循环：动态帧率（空闲 ~12fps 省电，说话 ~60fps 顺滑） ----------------
$clock = [System.Diagnostics.Stopwatch]::StartNew()
$script:lastT = 0.0
$script:topmostTick = 0.0
$script:winH = [IntPtr]::Zero
$script:hiFps = $false
$fpsTimer = New-Object System.Windows.Threading.DispatcherTimer
$fpsTimer.Interval = [TimeSpan]::FromMilliseconds(80)
$fpsTimer.Add_Tick({
    try {
        if (-not $win.IsVisible) { return }
        $t = $clock.Elapsed.TotalSeconds
        $dt = $t - $script:lastT
        if ($dt -gt 0.1) { $dt = 0.1 }
        $script:lastT = $t
        if (($t - $script:lvlCheckT) -ge 0.045) {
            $script:lvlCheckT = $t
            $script:level = (Read-Level)
        } else {
            $script:level = $script:level * 0.985
        }
        $wantHi = ($script:level -gt 0.005) -or $rend.IsActive()
        if ($wantHi -ne $script:hiFps) {
            $script:hiFps = $wantHi
            $fpsTimer.Interval = [TimeSpan]::FromMilliseconds($(if ($wantHi) { 16 } else { 80 }))
        }
        # 每 2 秒把窗口重新顶到最上层：置顶窗口之间的层序按最后激活排序，
        # 其它程序的置顶窗口一出现就会把球压到下面，用户看到的就是"球没了"（实测）。
        if (($t - $script:topmostTick) -gt 2.0 -and $script:winH -ne [IntPtr]::Zero) {
            $script:topmostTick = $t
            try {
                [Win32.Native]::SetWindowPos($script:winH, [IntPtr]::new(-1), 0,0,0,0, 0x0001 -bor 0x0002 -bor 0x0010) | Out-Null
            } catch { }
        }
        $rend.Frame($t, $script:level, $dt)
        $rend.Finish()
        $wb.Lock()
        $wb.WritePixels($rect, $rend.px, $stride, 0)
        $wb.Unlock()
    } catch { Write-DockLog ("frame error: " + $_.Exception.Message) }
})
$fpsTimer.Start()
Write-DockLog 'dynamic fps timer started (idle 80ms / active 16ms)'

# 每 800ms 看一次 viz.txt：不是 4 就隐藏（悬浮条设置里切回来会自动重新出现）
$visTimer = New-Object System.Windows.Threading.DispatcherTimer
$visTimer.Interval = [TimeSpan]::FromMilliseconds(800)
$visTimer.Add_Tick({
    try {
        $want = (Get-VizPref) -eq 4
        if ($want -and -not $win.IsVisible) {
            $win.Show()
            $script:lastT = $clock.Elapsed.TotalSeconds
            Write-DockLog ("v3 show pref=4 at " + $win.Left + "," + $win.Top + " " + $win.Width + "x" + $win.Height)
        }
        if (-not $want -and $win.IsVisible) { $win.Hide(); Write-DockLog "hide" }
    } catch { Write-DockLog ("vis error: " + $_.Exception.Message) }
})

$win.Add_Closing({
    param($s, $e)
    if (-not $script:shuttingDown) { $e.Cancel = $true; $win.Hide(); Write-DockLog "closing cancelled -> hide" }
})
$app = New-Object System.Windows.Application
$app.ShutdownMode = 'OnExplicitShutdown'
$app.Add_DispatcherUnhandledException({
    param($s, $e)
    Write-DockLog ("DISPATCHER ERROR " + $e.Exception.GetType().Name + ": " + $e.Exception.Message)
    $e.Handled = $true
})
[AppDomain]::CurrentDomain.Add_UnhandledException({
    param($s, $e)
    Write-DockLog ("APPDOMAIN ERROR " + $e.ExceptionObject)
})
$app.Add_Exit({ Write-DockLog "v3 exit" })
$visTimer.Start()
$dragTimer.Start()
$guardTimer.Start()
Write-DockLog "v3 start"
$app.Run()
