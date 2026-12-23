# 灵动输入法设置 — 微信输入法风格的设置窗口（左侧导航 + 右侧卡片，紫色开关）
# 注意：本文件需以 UTF-8 BOM 保存（Windows PowerShell 5.1 读中文的硬性要求）。
# 配置：%LOCALAPPDATA%\LingDongTSF\mode.txt (zh/en) + config.json（DLL 焦点切换/按键时重读）

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

# 出错时给可读对话框 + 写日志（%TEMP%\ld_settings.log），方便定位
$ldLog = Join-Path $env:TEMP 'ld_settings.log'
function Write-LdLog([string]$msg) {
    try { Add-Content -Path $ldLog -Value ('[{0}] {1}' -f (Get-Date -Format 'HH:mm:ss'), $msg) -Encoding UTF8 } catch { }
}
trap {
    $msg = '设置窗口出错：' + [Environment]::NewLine + $_.Exception.Message
    Write-LdLog ('ERROR: ' + ($_ | Out-String))
    try { [System.Windows.Forms.MessageBox]::Show($msg, '灵动输入法设置', 'OK', 'Error') | Out-Null } catch { }
    break
}
Write-LdLog ('start pid=' + $PID + ' pwd=' + (Get-Location).Path)

# 单实例：连点两次「打开设置」时，第二次直接提示，不重复建窗
$settingsMutex = New-Object System.Threading.Mutex($false, 'LingDongSettingsWin')
$gotMutex = $false
try { $gotMutex = $settingsMutex.WaitOne(0) }
catch [System.Threading.AbandonedMutexException] { $gotMutex = $true; Write-LdLog 'mutex was abandoned (previous crash) - reclaimed' }
if (-not $gotMutex) {
    # 以前这里弹 MessageBox：用户因为窗口没出现而连点，结果被弹窗挡住、进程还挂着不退，
    # 越点越乱。改成把已有窗口直接叫到前台，然后安静退出。
    Write-LdLog 'another settings window is open - bring to front'
    try {
        Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices;
public class LDSettingsWin {
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern IntPtr FindWindow(string cls, string title);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int n);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
}' -ErrorAction SilentlyContinue
        # 用「同名进程的 MainWindowHandle」找窗口：FindWindow 按标题在本机实测返回 0（找不到），
        # 按进程句柄最稳。
        $other = @(Get-CimInstance Win32_Process | Where-Object {
            $_.ProcessId -ne $PID -and $_.CommandLine -and $_.CommandLine -match 'LingDongSettings\.ps1'
        })
        foreach ($o in $other) {
            $h = (Get-Process -Id $o.ProcessId -ErrorAction SilentlyContinue).MainWindowHandle
            if ($h -and $h -ne [IntPtr]::Zero) {
                [void][LDSettingsWin]::ShowWindow($h, 9)   # SW_RESTORE：最小化也能还原
                [void][LDSettingsWin]::SetForegroundWindow($h)
                break
            }
        }
    } catch { }
    return
}

$confDir = Join-Path $env:LOCALAPPDATA 'LingDongTSF'
New-Item -ItemType Directory -Force -Path $confDir | Out-Null
$modePath = Join-Path $confDir 'mode.txt'
$cfgPath = Join-Path $confDir 'config.json'
$vpPath = Join-Path $confDir 'voiceprint.json'
$vpFlag = Join-Path $confDir 'enroll_request'
$vizPath = Join-Path $confDir 'viz.txt'
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$runName = 'LingDongBar'
$runValue = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + (Join-Path $PSScriptRoot 'LingDongBar.ps1') + '"'
$ver = '2.9.8'

$cfg = @{ punct_full = 1; cand_page = 9; voice_enabled = 1; shift_toggle = 1; voice_key = 'ralt' }
if (Test-Path $cfgPath) {
    try {
        $j = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($k in @('punct_full', 'cand_page', 'voice_enabled', 'shift_toggle')) {
            if ($null -ne $j.$k) { $cfg[$k] = [int]$j.$k }
        }
        if ($null -ne $j.voice_key -and "$($j.voice_key)" -ne '') { $cfg['voice_key'] = "$($j.voice_key)" }
    } catch { }
}
$mode = 'zh'
if (Test-Path $modePath) {
    try { if ((Get-Content $modePath -Raw -Encoding ASCII) -match 'en') { $mode = 'en' } } catch { }
}
# 语音动效 viz.txt：0=关 4=桌面常驻粒子球（1/2/3 已于 2.9.4 下线）；文件不存在=4
$viz = 4
if (Test-Path $vizPath) {
    try { $vc = (Get-Content $vizPath -Raw -Encoding ASCII).Trim(); if ($vc -match '^([0-4])') { $viz = [int]$Matches[1] } } catch { }
}
$vizMap = @(0, 4)

# ---- 自绘控件（圆角卡片 / 紫色开关 / 导航项 / 胶囊按钮）----
if (-not ('LDUi.Card' -as [type])) {
Add-Type -ReferencedAssemblies System.Windows.Forms, System.Drawing -TypeDefinition @'
using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Windows.Forms;

namespace LDUi {
    public static class Gfx {
        public static Color C(string hex) { return ColorTranslator.FromHtml(hex); }
        public static GraphicsPath Round(Rectangle r, int rad) {
            GraphicsPath p = new GraphicsPath();
            int d = rad * 2;
            if (d <= 0) { p.AddRectangle(r); p.CloseFigure(); return p; }
            // 关键：直径夹到短边，而不是退回椭圆 —— 开关/胶囊按钮要的是「两端半圆 + 中间直边」
            if (d > r.Width) d = r.Width;
            if (d > r.Height) d = r.Height;
            p.AddArc(r.X, r.Y, d, d, 180, 90);
            p.AddArc(r.Right - d, r.Y, d, d, 270, 90);
            p.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
            p.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
            p.CloseFigure();
            return p;
        }
    }

    // 紫色开关
    public class Toggle : Control {
        private bool _on;
        public bool On {
            get { return _on; }
            set { if (_on != value) { _on = value; Invalidate(); if (Changed != null) Changed(this, EventArgs.Empty); } }
        }
        public event EventHandler Changed;
        public Toggle() {
            Size = new Size(44, 24); Cursor = Cursors.Hand; BackColor = Color.White;
            SetStyle(ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer, true);
        }
        protected override void OnPaint(PaintEventArgs e) {
            e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
            Rectangle r = new Rectangle(0, 0, Width - 1, Height - 1);
            using (GraphicsPath path = Gfx.Round(r, Height / 2)) {
                using (SolidBrush b = new SolidBrush(_on ? Gfx.C("#7C3AED") : Gfx.C("#D9DCE1"))) e.Graphics.FillPath(b, path);
            }
            int d = Height - 8;
            Rectangle kr = new Rectangle(_on ? Width - d - 4 : 4, 4, d, d);
            using (SolidBrush kb = new SolidBrush(Color.White)) e.Graphics.FillEllipse(kb, kr);
        }
        protected override void OnClick(EventArgs e) { On = !On; base.OnClick(e); }
    }

    // 白底圆角卡片
    public class Card : Panel {
        public Card() {
            BackColor = Color.Transparent;
            SetStyle(ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer | ControlStyles.ResizeRedraw, true);
        }
        protected override void OnPaint(PaintEventArgs e) {
            e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
            Rectangle r = new Rectangle(0, 0, Width - 1, Height - 1);
            using (GraphicsPath path = Gfx.Round(r, 12)) {
                using (SolidBrush b = new SolidBrush(Color.White)) e.Graphics.FillPath(b, path);
                using (Pen p = new Pen(Gfx.C("#E9E9EC"))) e.Graphics.DrawPath(p, path);
            }
            base.OnPaint(e);
        }
    }

    // 左侧导航项（选中 = 紫色圆角条 + 白字）
    public class NavItem : Control {
        private bool _active;
        public bool Active {
            get { return _active; }
            set { if (_active != value) { _active = value; Invalidate(); } }
        }
        public NavItem() {
            Height = 38; Cursor = Cursors.Hand; BackColor = Color.White;
            Font = new Font("Microsoft YaHei UI", 10.5f);
            SetStyle(ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint | ControlStyles.OptimizedDoubleBuffer, true);
        }
        protected override void OnPaint(PaintEventArgs e) {
            e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
            Rectangle r = new Rectangle(0, 0, Width - 1, Height - 1);
            bool hover = ClientRectangle.Contains(PointToClient(Cursor.Position));
            if (_active) {
                using (SolidBrush b = new SolidBrush(Gfx.C("#7C3AED"))) e.Graphics.FillPath(b, Gfx.Round(r, 9));
            } else if (hover) {
                using (SolidBrush b = new SolidBrush(Gfx.C("#F3EFFC"))) e.Graphics.FillPath(b, Gfx.Round(r, 9));
            }
            Color tc = _active ? Color.White : Gfx.C("#3C3F45");
            TextRenderer.DrawText(e.Graphics, Text, Font, new Rectangle(14, 0, Width - 14, Height), tc,
                TextFormatFlags.VerticalCenter | TextFormatFlags.Left | TextFormatFlags.EndEllipsis);
        }
        protected override void OnMouseEnter(EventArgs e) { base.OnMouseEnter(e); Invalidate(); }
        protected override void OnMouseLeave(EventArgs e) { base.OnMouseLeave(e); Invalidate(); }
    }

    // 胶囊按钮：Control 自绘（不用 Button，避免原生绘制叠加出重影）
    public class PillButton : Control {
        public string FillHex = "#FFFFFF";
        public string HoverHex = "#F6F2FF";
        public string BorderHex = "#DADCE3";
        public string TextHex = "#3C3F45";
        private bool _hover;
        private bool _down;
        public PillButton() {
            Height = 32; Cursor = Cursors.Hand; TabStop = false; BackColor = Color.White;
            Font = new Font("Microsoft YaHei UI", 8.5f);
            SetStyle(ControlStyles.UserPaint | ControlStyles.AllPaintingInWmPaint |
                     ControlStyles.OptimizedDoubleBuffer | ControlStyles.ResizeRedraw, true);
        }
        protected override void OnPaint(PaintEventArgs e) {
            Graphics g = e.Graphics;
            g.Clear(BackColor);                 // 先铺满父色，杜绝透明底造成的毛边
            g.SmoothingMode = SmoothingMode.AntiAlias;
            g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.AntiAlias;
            Rectangle r = new Rectangle(0, 0, Width - 1, Height - 1);
            string fill = (_hover || _down) ? HoverHex : FillHex;
            using (GraphicsPath path = Gfx.Round(r, Height / 2)) {
                using (SolidBrush b = new SolidBrush(Gfx.C(fill))) g.FillPath(b, path);
                if (BorderHex != "") { using (Pen pen = new Pen(Gfx.C(BorderHex))) g.DrawPath(pen, path); }
            }
            using (StringFormat sf = new StringFormat()) {
                sf.Alignment = StringAlignment.Center;
                sf.LineAlignment = StringAlignment.Center;
                sf.FormatFlags = StringFormatFlags.NoWrap;
                sf.Trimming = StringTrimming.EllipsisCharacter;
                using (SolidBrush tb = new SolidBrush(Gfx.C(TextHex)))
                    g.DrawString(Text, Font, tb, new RectangleF(8, 0, Width - 16, Height), sf);
            }
        }
        protected override void OnMouseEnter(EventArgs e) { _hover = true; Invalidate(); base.OnMouseEnter(e); }
        protected override void OnMouseLeave(EventArgs e) { _hover = false; _down = false; Invalidate(); base.OnMouseLeave(e); }
        protected override void OnMouseDown(MouseEventArgs e) { _down = true; Invalidate(); base.OnMouseDown(e); }
        protected override void OnMouseUp(MouseEventArgs e) { _down = false; Invalidate(); base.OnMouseUp(e); }
    }
}
'@
}

# ---- 调色板 / 字体 ----
$cBg      = [System.Drawing.Color]::FromArgb(243, 244, 246)
$cText    = [System.Drawing.Color]::FromArgb(31, 35, 41)
$cSub     = [System.Drawing.Color]::FromArgb(138, 143, 152)
$cDivider = [System.Drawing.Color]::FromArgb(239, 239, 242)
$fBody  = New-Object System.Drawing.Font('Microsoft YaHei UI', 10)
$fSub   = New-Object System.Drawing.Font('Microsoft YaHei UI', 8.5)
$fTitle = New-Object System.Drawing.Font('Microsoft YaHei UI', 15, [System.Drawing.FontStyle]::Bold)
$fBrand = New-Object System.Drawing.Font('Microsoft YaHei UI', 12.5, [System.Drawing.FontStyle]::Bold)
$fMono  = New-Object System.Drawing.Font('Consolas', 10)

# ---- 窗体 ----
$form = New-Object System.Windows.Forms.Form
# 任务栏按钮的图标取自"应用"而非窗口：powershell.exe 这类控制台进程会被当成终端，
# 于是任务栏一直显示终端图标（哪怕 $form.Icon 已经设成紫色「灵」）。
# 给本进程设置显式 AppUserModelID 后，任务栏才会用窗口自己的图标。
try {
    if (-not ('LDAumid' -as [type])) {
        Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices;
public class LDAumid {
  [DllImport("shell32.dll", CharSet=CharSet.Unicode)] public static extern int SetCurrentProcessExplicitAppUserModelID(string id);
}'
    }
    [void][LDAumid]::SetCurrentProcessExplicitAppUserModelID('LingDongIME.Settings')
} catch { }

$form.Text = '灵动输入法设置'
$form.ClientSize = New-Object System.Drawing.Size(780, 640)
$form.StartPosition = 'CenterScreen'
$form.FormBorderStyle = 'FixedSingle'
$form.MaximizeBox = $false
$form.TopMost = $false
$form.ShowInTaskbar = $true
$form.BackColor = $cBg
$form.Font = $fBody
# 图标：优先用输入法 DLL 自带的图标（蓝底「灵」字），跟任务栏托盘、语言列表保持一致；
# 取不到才退回产品目录里的 glossyorb.ico。
try {
    $purple = Join-Path $PSScriptRoot 'lingdong_purple.ico'
    if (Test-Path $purple) {
        $form.Icon = New-Object System.Drawing.Icon($purple)
    } else {
        $dllIco = Join-Path $confDir 'lingdong_tsf_x86.dll'
        if (-not (Test-Path $dllIco)) { $dllIco = Join-Path $confDir 'lingdong_tsf.dll' }
        if (Test-Path $dllIco) { $form.Icon = [System.Drawing.Icon]::ExtractAssociatedIcon($dllIco) }
    }
    if (-not $form.Icon) {
        $ico = Join-Path $PSScriptRoot 'glossyorb.ico'
        if (Test-Path $ico) { $form.Icon = New-Object System.Drawing.Icon($ico) }
    }
} catch { }

# ---- 控件工厂 ----
function New-Card($parent, $x, $y, $w, $h) {
    $c = New-Object LDUi.Card
    $c.Location = New-Object System.Drawing.Point($x, $y)
    $c.Size = New-Object System.Drawing.Size($w, $h)
    $parent.Controls.Add($c)
    return $c
}
function New-Divider($parent, $x, $y, $w) {
    $l = New-Object System.Windows.Forms.Panel
    $l.Location = New-Object System.Drawing.Point($x, $y)
    $l.Size = New-Object System.Drawing.Size($w, 1)
    $l.BackColor = $cDivider
    $parent.Controls.Add($l)
    return $l
}
function New-RowText($parent, $text, $x, $y, $w) {
    $l = New-Object System.Windows.Forms.Label
    $l.Text = $text
    $l.Location = New-Object System.Drawing.Point($x, $y)
    $l.Size = New-Object System.Drawing.Size($w, 22)
    $l.BackColor = [System.Drawing.Color]::White
    $l.ForeColor = $cText
    $l.Font = $fBody
    $parent.Controls.Add($l)
    return $l
}
function New-SubText($parent, $text, $x, $y, $w) {
    $h = 22
    if ($args.Count -ge 1) { $h = [int]$args[0] }
    $l = New-Object System.Windows.Forms.Label
    $l.Text = $text
    $l.Location = New-Object System.Drawing.Point($x, $y)
    $l.Size = New-Object System.Drawing.Size($w, $h)
    $l.BackColor = [System.Drawing.Color]::White
    $l.ForeColor = $cSub
    $l.Font = $fSub
    $parent.Controls.Add($l)
    return $l
}
function New-Toggle($parent, $x, $y, $on) {
    $t = New-Object LDUi.Toggle
    $t.Location = New-Object System.Drawing.Point($x, $y)
    $t.On = $on
    $parent.Controls.Add($t)
    return $t
}
function New-Pill($parent, $text, $x, $y, $w) {
    $b = New-Object LDUi.PillButton
    $b.Text = $text
    $b.Location = New-Object System.Drawing.Point($x, $y)
    $b.Size = New-Object System.Drawing.Size($w, 32)
    $parent.Controls.Add($b)
    return $b
}

# ---- 左侧栏 ----
$side = New-Object System.Windows.Forms.Panel
$side.Location = New-Object System.Drawing.Point(0, 0)
$side.Size = New-Object System.Drawing.Size(196, 640)
$side.Anchor = 'Top,Bottom,Left'
$side.BackColor = [System.Drawing.Color]::White
$form.Controls.Add($side)

$brand = New-Object System.Windows.Forms.Label
$brand.Text = '灵动输入法'
$brand.Location = New-Object System.Drawing.Point(16, 26)
$brand.Size = New-Object System.Drawing.Size(130, 24)
$brand.Font = $fBrand
$brand.ForeColor = $cText
$brand.BackColor = [System.Drawing.Color]::White
$side.Controls.Add($brand)

$navNames = @('输入', '语音', '外观', '关于')
$navItems = @()
for ($i = 0; $i -lt $navNames.Count; $i++) {
    $n = New-Object LDUi.NavItem
    $n.Text = $navNames[$i]
    $n.Location = New-Object System.Drawing.Point(12, (84 + $i * 46))
    $n.Size = New-Object System.Drawing.Size(172, 38)
    $n.Tag = $i
    $side.Controls.Add($n)
    $navItems += $n
}

$lblVer = New-Object System.Windows.Forms.Label
$lblVer.Text = '版本 ' + $ver
$lblVer.Location = New-Object System.Drawing.Point(16, 606)
$lblVer.Size = New-Object System.Drawing.Size(160, 20)
$lblVer.Font = $fSub
$lblVer.ForeColor = $cSub
$lblVer.BackColor = [System.Drawing.Color]::White
$side.Controls.Add($lblVer)

# ---- 右侧内容区 ----
$lblPageTitle = New-Object System.Windows.Forms.Label
$lblPageTitle.Location = New-Object System.Drawing.Point(220, 40)
$lblPageTitle.Size = New-Object System.Drawing.Size(400, 34)
$lblPageTitle.Font = $fTitle
$lblPageTitle.ForeColor = $cText
$lblPageTitle.BackColor = $cBg
$form.Controls.Add($lblPageTitle)

$pages = @()
foreach ($nm in $navNames) {
    $p = New-Object System.Windows.Forms.Panel
    $p.Location = New-Object System.Drawing.Point(220, 84)
    $p.Size = New-Object System.Drawing.Size(544, 500)
    $p.BackColor = $cBg
    $p.Visible = $false
    $form.Controls.Add($p)
    $pages += $p
}

# ===== 页 1：输入 =====
$pg = $pages[0]
$card = New-Card $pg 0 0 544 96
$rbZh = New-Object System.Windows.Forms.RadioButton
$rbZh.Text = '中文'
$rbZh.Location = New-Object System.Drawing.Point(24, 22)
$rbZh.Size = New-Object System.Drawing.Size(80, 24)
$rbZh.Font = $fBody
$rbZh.BackColor = [System.Drawing.Color]::White
$rbZh.Checked = ($mode -eq 'zh')
$card.Controls.Add($rbZh)
$rbEn = New-Object System.Windows.Forms.RadioButton
$rbEn.Text = '英文'
$rbEn.Location = New-Object System.Drawing.Point(150, 22)
$rbEn.Size = New-Object System.Drawing.Size(80, 24)
$rbEn.Font = $fBody
$rbEn.BackColor = [System.Drawing.Color]::White
$rbEn.Checked = ($mode -eq 'en')
$card.Controls.Add($rbEn)
[void](New-Divider $card 16 62 512)
[void](New-RowText $card '每页候选数' 24 68 200)
$cmbPage = New-Object System.Windows.Forms.ComboBox
$cmbPage.DropDownStyle = 'DropDownList'
$cmbPage.Location = New-Object System.Drawing.Point(432, 64)
$cmbPage.Size = New-Object System.Drawing.Size(88, 28)
$cmbPage.Font = $fBody
$cmbPage.BackColor = [System.Drawing.Color]::White
[void]$cmbPage.Items.AddRange(@('5', '7', '9'))
$cmbPage.SelectedItem = [string]$cfg['cand_page']
if ($null -eq $cmbPage.SelectedItem) { $cmbPage.SelectedItem = '9' }
$card.Controls.Add($cmbPage)

$card = New-Card $pg 0 112 544 152
[void](New-RowText $card '中文标点使用全角（，。！）' 24 20 420)
[void](New-SubText $card '中文模式下 ，。？！ 自动输出全角' 24 42 420)
$tgPunct = New-Toggle $card 484 24 ($cfg['punct_full'] -ne 0)
[void](New-Divider $card 16 76 512)
[void](New-RowText $card '单按 Shift 切换中英文' 24 88 420)
[void](New-SubText $card '关闭后 Shift 只用于打大写，Shift+字母 不受影响' 24 110 440)
$tgShift = New-Toggle $card 484 92 ($cfg['shift_toggle'] -ne 0)

$card = New-Card $pg 0 280 544 84
[void](New-RowText $card '开机自动启动悬浮工具条' 24 20 440)
[void](New-SubText $card '登录 Windows 后自动显示胶囊工具条' 24 42 440)
$autoOn = $null -ne (Get-ItemProperty -Path $runKey -Name $runName -ErrorAction SilentlyContinue)
$tgAuto = New-Toggle $card 484 24 $autoOn

# ===== 页 2：语音 =====
$pg = $pages[1]
$card = New-Card $pg 0 0 544 202
[void](New-RowText $card '启用语音输入' 24 20 440)
[void](New-SubText $card '关掉后语音键恢复原来的功能' 24 42 440)
$tgVoice = New-Toggle $card 484 24 ($cfg['voice_enabled'] -ne 0)
[void](New-Divider $card 16 78 512)
[void](New-RowText $card '语音按键' 24 90 120)
$txtKey = New-Object System.Windows.Forms.TextBox
$txtKey.Location = New-Object System.Drawing.Point(150, 86)
$txtKey.Size = New-Object System.Drawing.Size(220, 27)
$txtKey.Text = [string]$cfg['voice_key']
$txtKey.Font = $fMono
$txtKey.BackColor = [System.Drawing.Color]::White
$txtKey.BorderStyle = [System.Windows.Forms.BorderStyle]::FixedSingle
$card.Controls.Add($txtKey)
$btnKeyRec = New-Pill $card '录制…' 370 83 78
$btnKeyReset = New-Pill $card '默认' 456 83 64
[void](New-SubText $card '按住这组键说话、松手定稿；可单键（ralt），也可组合（alt+q / ctrl+alt）' 24 124 500 22)
[void](New-SubText $card '换键后，正在运行的程序需重启才会彻底交还旧键' 24 150 500 22)

$card = New-Card $pg 0 212 544 120
[void](New-RowText $card '声纹校验' 24 20 100)
$lblVpStatus = New-Object System.Windows.Forms.Label
$lblVpStatus.Location = New-Object System.Drawing.Point(120, 22)
$lblVpStatus.Size = New-Object System.Drawing.Size(160, 22)
$lblVpStatus.Font = $fBody
$lblVpStatus.BackColor = [System.Drawing.Color]::White
$card.Controls.Add($lblVpStatus)
$btnVpEnroll = New-Pill $card '注册声纹…' 358 15 100
$btnVpClear = New-Pill $card '清除' 462 15 64
[void](New-SubText $card '注册后只认你的声音，避免别人的话也被录进输入框' 24 62 500)

# ===== 页 3：外观 =====
$pg = $pages[2]
$card = New-Card $pg 0 0 544 110
[void](New-RowText $card '语音动效' 24 20 200)
$cmbViz = New-Object System.Windows.Forms.ComboBox
$cmbViz.DropDownStyle = 'DropDownList'
$cmbViz.Location = New-Object System.Drawing.Point(360, 16)
$cmbViz.Size = New-Object System.Drawing.Size(160, 28)
$cmbViz.Font = $fBody
$cmbViz.BackColor = [System.Drawing.Color]::White
[void]$cmbViz.Items.AddRange(@('关闭动效', '桌面常驻粒子球'))
$vizIdx = [Array]::IndexOf($vizMap, $viz)
if ($vizIdx -lt 0) { $vizIdx = [Array]::IndexOf($vizMap, 4) }
$cmbViz.SelectedIndex = $vizIdx
$card.Controls.Add($cmbViz)
[void](New-SubText $card '桌面常驻粒子球：说话时球随音量胀大、变亮、粒子变活跃' 24 52 500)

# ===== 页 4：关于 =====
$pg = $pages[3]
$card = New-Card $pg 0 0 544 176
$lblAppName = New-Object System.Windows.Forms.Label
$lblAppName.Text = '灵动输入法'
$lblAppName.Location = New-Object System.Drawing.Point(24, 20)
$lblAppName.Size = New-Object System.Drawing.Size(300, 28)
$lblAppName.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 14, [System.Drawing.FontStyle]::Bold)
$lblAppName.ForeColor = $cText
$lblAppName.BackColor = [System.Drawing.Color]::White
$card.Controls.Add($lblAppName)
[void](New-SubText $card ('版本 ' + $ver + ' · Windows 系统级输入法（TSF）') 24 50 400)
[void](New-Divider $card 16 84 512)
[void](New-SubText $card '语音：按住自定义语音键说话，松手定稿上屏' 24 94 500 22)
[void](New-SubText $card '按键：左侧「语音」→ 语音按键 → 录制…（支持组合键，如 ctrl+alt）' 24 120 500 22)

$card = New-Card $pg 0 182 544 84
[void](New-RowText $card '说明文档 / 诊断工具' 24 20 300)
$btnDoc = New-Pill $card '说明文档' 342 17 96
$btnDiag = New-Pill $card '一键诊断' 444 17 88

# ---- 底部操作条 ----
$btnSave = New-Object LDUi.PillButton
$btnSave.Text = '保存'
$btnSave.Location = New-Object System.Drawing.Point(652, 596)
$btnSave.Size = New-Object System.Drawing.Size(92, 34)
$btnSave.FillHex = '#7C3AED'
$btnSave.BorderHex = '#7C3AED'
$btnSave.TextHex = '#FFFFFF'
$btnSave.HoverHex = '#6D28D9'
$btnSave.BackColor = $cBg
$form.Controls.Add($btnSave)

$lblHint = New-Object System.Windows.Forms.Label
$lblHint.Text = '保存后切一次窗口生效；换语音键后正在运行的程序需重启'
$lblHint.Location = New-Object System.Drawing.Point(220, 604)
$lblHint.Size = New-Object System.Drawing.Size(420, 22)
$lblHint.Font = $fSub
$lblHint.ForeColor = $cSub
$lblHint.BackColor = $cBg
$form.Controls.Add($lblHint)

# ---- 行为 ----
function Update-VpStatus {
    if (Test-Path $vpPath) {
        $lblVpStatus.Text = '已注册'
        $lblVpStatus.ForeColor = [System.Drawing.Color]::FromArgb(0, 140, 60)
    } else {
        $lblVpStatus.Text = '未注册'
        $lblVpStatus.ForeColor = $cSub
    }
}

function Show-Page([int]$idx) {
    for ($i = 0; $i -lt $pages.Count; $i++) {
        $pages[$i].Visible = ($i -eq $idx)
        $navItems[$i].Active = ($i -eq $idx)
    }
    $lblPageTitle.Text = $navNames[$idx]
}
foreach ($n in $navItems) {
    $n.Add_Click({ Show-Page ([int]$this.Tag) })
}

$modNames = @('ralt','lalt','rctrl','lctrl','rshift','lshift','rwin','lwin')

# 录制用 VK 表：直接查 GetAsyncKeyState，左右修饰键能分开，也不受 Alt 菜单键干扰
if (-not ('LDKeyRec.KbdProbe' -as [type])) {
    Add-Type -Name KbdProbe -Namespace LDKeyRec -MemberDefinition '[DllImport("user32.dll")] public static extern short GetAsyncKeyState(int vKey);'
}
$recKeys = New-Object System.Collections.ArrayList
foreach ($e in @(
    @(0xA5,'ralt'), @(0xA4,'lalt'), @(0xA3,'rctrl'), @(0xA2,'lctrl'),
    @(0xA1,'rshift'), @(0xA0,'lshift'), @(0x5B,'lwin'), @(0x5C,'rwin'),
    @(0x20,'space'), @(0x09,'tab'), @(0x0D,'enter'), @(0x08,'backspace'),
    @(0x2D,'insert'), @(0x2E,'delete'), @(0x24,'home'), @(0x23,'end'),
    @(0x21,'pageup'), @(0x22,'pagedown'), @(0x26,'up'), @(0x28,'down'),
    @(0x25,'left'), @(0x27,'right'),
    @(0xC0,'backtick'), @(0xBD,'minus'), @(0xBB,'equal'),
    @(0xDB,'lbracket'), @(0xDD,'rbracket'), @(0xDC,'backslash'),
    @(0xBA,'semicolon'), @(0xDE,'quote'), @(0xBC,'comma'),
    @(0xBE,'period'), @(0xBF,'slash'))) { [void]$recKeys.Add(@{ vk = $e[0]; t = $e[1] }) }
for ($c = 0x41; $c -le 0x5A; $c++) { [void]$recKeys.Add(@{ vk = $c; t = ([string][char]$c).ToLower() }) }
for ($c = 0x30; $c -le 0x39; $c++) { [void]$recKeys.Add(@{ vk = $c; t = [string]($c - 0x30) }) }
for ($c = 0x70; $c -le 0x87; $c++) { [void]$recKeys.Add(@{ vk = $c; t = 'f' + ($c - 0x6F) }) }

function Resolve-RecCombo($down) {
    $mods  = @($down | Where-Object { $modNames -contains $_ })
    $mains = @($down | Where-Object { $modNames -notcontains $_ })
    if ($mains.Count -eq 0) { return @{ action = 'none' } }
    $m = $mains[0]
    if ($mods.Count -eq 0 -and $m -notmatch '^f([1-9]|1[0-9]|2[0-4])$') {
        return @{ action = 'wait'; msg = '这个键要和 Ctrl / Alt / Shift 组合，请先按住修饰键再按它。' }
    }
    $parts = @()
    if ($mods -contains 'rctrl' -or $mods -contains 'lctrl') { $parts += 'ctrl' }
    if ($mods -contains 'rshift' -or $mods -contains 'lshift') { $parts += 'shift' }
    if ($mods -contains 'ralt' -or $mods -contains 'lalt') { $parts += 'alt' }
    if ($mods -contains 'rwin' -or $mods -contains 'lwin') { $parts += 'win' }
    return @{ action = 'capture'; key = (($parts + @($m)) -join '+') }
}

$btnKeyRec.Add_Click({
    $rf = New-Object System.Windows.Forms.Form
    $rf.Text = '录制语音按键'
    $rf.ClientSize = New-Object System.Drawing.Size(380, 150)
    $rf.StartPosition = 'CenterParent'
    $rf.FormBorderStyle = 'FixedSingle'
    $rf.MaximizeBox = $false
    $rf.MinimizeBox = $false
    $rf.TopMost = $false
    $rf.KeyPreview = $true
    $rf.Font = $fBody
    $rf.BackColor = [System.Drawing.Color]::White
    # 拦截窗口消息里的 Alt / Alt+Space / F10 / Enter 等，防止进入 Win32 系统菜单循环卡死录制窗
    $rf.Add_KeyDown({ $_.SuppressKeyPress = $true; $_.Handled = $true })
    $lbl = New-Object System.Windows.Forms.Label
    $lbl.AutoSize = $false
    $lbl.Size = New-Object System.Drawing.Size(344, 110)
    $lbl.Location = New-Object System.Drawing.Point(16, 16)
    $lbl.Font = $fBody
    $lbl.ForeColor = $cText
    $lbl.BackColor = [System.Drawing.Color]::White
    $lbl.Text = "按住要用的组合键：先按住修饰键，再按主键。`r`n`r`n例如：右 Alt + Q → alt+q；Ctrl+Alt → ctrl+alt；Ctrl+Shift+F9 → ctrl+shift+f9`r`n只按右 Alt 再松开 = ralt；按 Esc 取消。"
    $rf.Controls.Add($lbl)
    $script:capturedKey = $null
    $script:recMax = @()
    $script:recOrder = @()
    $script:recDone = $false
    $script:recWaitClear = $true   # 先等打开弹窗时残留的按键全部松开再开始录
    $timer = New-Object System.Windows.Forms.Timer
    $timer.Interval = 30
    $timer.Add_Tick({
        if ($script:recDone) { $timer.Stop(); $rf.Close(); return }
        $down = New-Object System.Collections.ArrayList
        foreach ($e in $recKeys) {
            if ([LDKeyRec.KbdProbe]::GetAsyncKeyState([int]$e.vk) -band 0x8000) { [void]$down.Add($e.t) }
        }
        if ([LDKeyRec.KbdProbe]::GetAsyncKeyState(0x1B) -band 0x8000) { $timer.Stop(); $rf.Close(); return }
        if ($script:recWaitClear) {
            if ($down.Count -eq 0) {
                $script:recWaitClear = $false
                $script:recMax = @()
                $script:recOrder = @()
            }
            return
        }
        if ($down.Count -gt $script:recMax.Count) { $script:recMax = @($down) }
        foreach ($t in $down) {
            if (($modNames -contains $t) -and ($script:recOrder -notcontains $t)) { $script:recOrder += $t }
        }
        $r = Resolve-RecCombo @($down)
        if ($r.action -eq 'capture') {
            $script:capturedKey = $r.key
            $script:recDone = $true
            $timer.Stop()
            $rf.Close()
            return
        }
        if ($r.action -eq 'wait') {
            $script:recMax = @()
            $script:recOrder = @()
            $script:recWaitClear = $true
            $msg = $r.msg + "`r`n`r`n（先松开所有键，重新按住修饰键再试）"
            if ($lbl.Text -ne $msg) { $lbl.Text = $msg }
            return
        }
        if ($down.Count -eq 0 -and $script:recMax.Count -gt 0) {
            $ord = @($script:recOrder | Where-Object { $modNames -contains $_ })
            $script:recMax = @()
            $script:recOrder = @()
            if ($ord.Count -eq 1) {
                $t = $ord[0]
                if ($t -eq 'lshift' -or $t -eq 'rshift') {
                    $msg = '单按 Shift 已经用于切换中英文，请换一个键或加组合。'
                    if ($lbl.Text -ne $msg) { $lbl.Text = $msg }
                } else {
                    $script:capturedKey = $t
                    $script:recDone = $true
                    $timer.Stop()
                    $rf.Close()
                }
                return
            }
            if ($ord.Count -gt 1) {
                $gen = @()
                foreach ($t in $ord) {
                    $g = $t -replace '^(l|r)ctrl$', 'ctrl' -replace '^(l|r)alt$', 'alt' -replace '^(l|r)shift$', 'shift' -replace '^(l|r)win$', 'win'
                    if ($gen -notcontains $g) { $gen += $g }
                }
                $script:capturedKey = ($gen -join '+')
                $script:recDone = $true
                $timer.Stop()
                $rf.Close()
                return
            }
            $msg = '没有录到按键，请先按住修饰键再按主键。'
            if ($lbl.Text -ne $msg) { $lbl.Text = $msg }
        }
    })
    $rf.Add_FormClosed({ $timer.Stop() })
    # 录制期间写标记文件，通知语音服务和输入法 DLL 暂停热键响应，避免录制与录音打架
    $recFlag = Join-Path $confDir 'recording_key'
    try {
        [System.IO.File]::WriteAllText($recFlag, [string]$PID, [System.Text.Encoding]::ASCII)
        $timer.Start()
        [void]$rf.ShowDialog($form)
    } finally {
        $timer.Stop()
        Remove-Item -LiteralPath $recFlag -Force -ErrorAction SilentlyContinue
    }
    if ($script:capturedKey) { $txtKey.Text = $script:capturedKey }
    $script:capturedKey = $null
})

$btnKeyReset.Add_Click({ $txtKey.Text = 'ralt' })

$btnSave.Add_Click({
    $vkStr = "$($txtKey.Text)".Trim().ToLower()
    if ($vkStr -match '\s') { $vkStr = ($vkStr -split '\s+') -join '' }
    if ($vkStr -eq '') { $vkStr = 'ralt' }
    $singleOk = ($vkStr -match '^f([1-9]|1[0-9]|2[0-4])$') -or ($modNames -contains $vkStr) -or ($vkStr -in @('ctrl', 'alt', 'win'))
    if (-not $singleOk -and $vkStr -notmatch '\+') {
        [System.Windows.Forms.MessageBox]::Show('这个键会跟正常打字冲突。请用「录制…」按住 Ctrl / Alt / Shift 再按一个键，或改成 F1–F24 / 右 Alt 这类单键。', '灵动输入法设置', 'OK', 'Warning') | Out-Null
        return
    }
    $m = if ($rbEn.Checked) { 'en' } else { 'zh' }
    [System.IO.File]::WriteAllText($modePath, $m, [System.Text.Encoding]::ASCII)
    $obj = @{
        punct_full    = if ($tgPunct.On) { 1 } else { 0 }
        cand_page     = [int]$cmbPage.SelectedItem
        voice_enabled = if ($tgVoice.On) { 1 } else { 0 }
        shift_toggle  = if ($tgShift.On) { 1 } else { 0 }
        voice_key     = $vkStr
    }
    $json = $obj | ConvertTo-Json
    [System.IO.File]::WriteAllText($cfgPath, $json, (New-Object System.Text.UTF8Encoding($false)))
    $vizVal = $vizMap[$cmbViz.SelectedIndex]
    [System.IO.File]::WriteAllText($vizPath, [string]$vizVal, [System.Text.Encoding]::ASCII)
    [System.Windows.Forms.MessageBox]::Show('已保存。切一次窗口（焦点变化）即生效。', '灵动输入法设置') | Out-Null
})

$tgAuto.Add_Changed({
    if ($tgAuto.On) {
        New-ItemProperty -Path $runKey -Name $runName -Value $runValue -PropertyType String -Force | Out-Null
    } else {
        Remove-ItemProperty -Path $runKey -Name $runName -ErrorAction SilentlyContinue
    }
})

$btnVpEnroll.Add_Click({
    [System.IO.File]::WriteAllText($vpFlag, '3', [System.Text.Encoding]::ASCII)
    [System.Windows.Forms.MessageBox]::Show('已开始声纹注册：接下来按住语音键正常说 3 句话即可（说完自动完成，语音服务日志可见进度）。', '灵动输入法', 'OK', 'Information') | Out-Null
})

$btnVpClear.Add_Click({
    if (Test-Path $vpPath) {
        $r = [System.Windows.Forms.MessageBox]::Show('确定删除已注册的声纹？删除后语音不再做声纹校验。', '灵动输入法', 'YesNo', 'Warning')
        if ($r -eq [System.Windows.Forms.DialogResult]::Yes) {
            Remove-Item $vpPath, $vpFlag -ErrorAction SilentlyContinue
            Update-VpStatus
            [System.Windows.Forms.MessageBox]::Show('声纹已清除。', '灵动输入法', 'OK', 'Information') | Out-Null
        }
    } else {
        [System.Windows.Forms.MessageBox]::Show('尚未注册声纹。', '灵动输入法', 'OK', 'Information') | Out-Null
    }
})

$btnDoc.Add_Click({
    $doc = Join-Path (Split-Path $PSScriptRoot -Parent) '说明文档.txt'
    if (-not (Test-Path $doc)) { $doc = Join-Path $PSScriptRoot '说明文档.txt' }
    if (Test-Path $doc) { Start-Process notepad.exe $doc } else { [System.Windows.Forms.MessageBox]::Show('没找到说明文档。', '灵动输入法') | Out-Null }
})

$btnDiag.Add_Click({
    $bat = Join-Path (Split-Path $PSScriptRoot -Parent) '一键诊断.bat'
    if (-not (Test-Path $bat)) { $bat = Join-Path $PSScriptRoot '一键诊断.bat' }
    if (Test-Path $bat) { Start-Process $bat } else { [System.Windows.Forms.MessageBox]::Show('没找到一键诊断.bat。', '灵动输入法') | Out-Null }
})

Update-VpStatus
Show-Page 0
Write-LdLog 'form built - showing'
$form.Add_Shown({
    Write-LdLog 'shown'
    # 关键：悬浮条是用 -WindowStyle Hidden 拉起本脚本的，Windows 把 SW_HIDE 传给了第一个窗口，
    # 于是窗体"已显示"但其实不可见 —— 用户以为没反应就连点，第二次就撞上单实例。
    # 这里显式 SW_SHOWNORMAL(1) 再叫到前台，跟启动方式无关。
    try {
        if (-not ('LDSettingsWin' -as [type])) {
            Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices;
public class LDSettingsWin {
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int n);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
}'
        }
        [void][LDSettingsWin]::ShowWindow($form.Handle, 1)
        [void][LDSettingsWin]::SetForegroundWindow($form.Handle)
    } catch { }
    $form.Activate()
})
[void]$form.ShowDialog()
Write-LdLog 'closed'
