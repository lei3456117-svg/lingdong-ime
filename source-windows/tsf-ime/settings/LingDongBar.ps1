# 灵动输入法悬浮工具条 — 贴任务栏紧凑胶囊（白卡圆角 + 紫色 + 图标化，抗锯齿自绘，可拖动+位置记忆）
# 中英小分段 + 麦克风(语音开关) + 小扳手(开全部设置)；右键菜单含退出/自启/声纹。
# 不用 Region(锯齿根源)：圆角交给 DWM(Win11 抗锯齿)，控件全部 OnPaint GDI+ 抗锯齿自绘。
# 单实例；开机自启 HKCU Run(LingDongBar) 走无窗口 wscript；点击不抢焦点(WS_EX_NOACTIVATE)。需 UTF-8 BOM。
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()
trap { try { ("BAR ERROR: " + ($_ | Out-String)) | Out-File -FilePath (Join-Path $env:TEMP 'ld_bar_error.log') -Encoding UTF8 -Append } catch { }; continue }
$ErrorActionPreference = 'Stop'

$mutex = $null
$gotMutex = $false
try { $mutex = New-Object System.Threading.Mutex($false, 'LingDongBarSingleInstance') } catch { }
if ($mutex) {
    try { $gotMutex = $mutex.WaitOne(0) }
    catch [System.Threading.AbandonedMutexException] { $gotMutex = $true }
    catch { $gotMutex = $false }
}
if (-not $gotMutex) { exit }

$confDir = Join-Path $env:LOCALAPPDATA 'LingDongTSF'
New-Item -ItemType Directory -Force -Path $confDir | Out-Null
$modePath = Join-Path $confDir 'mode.txt'
$cfgPath  = Join-Path $confDir 'config.json'
$vpPath   = Join-Path $confDir 'voiceprint.json'
$vpFlag   = Join-Path $confDir 'enroll_request'
$posPath  = Join-Path $confDir 'bar_pos.txt'
$runKey   = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$runName  = 'LingDongBar'
$vbsPath  = Join-Path $PSScriptRoot 'LingDongBar.vbs'
$runValue = 'wscript.exe //B //Nologo "' + $vbsPath + '"'

$hadOld = $null -ne (Get-ItemProperty -Path $runKey -Name 'LingDongTray' -ErrorAction SilentlyContinue)
if ($hadOld) { Remove-ItemProperty -Path $runKey -Name 'LingDongTray' -ErrorAction SilentlyContinue }
if ((Test-Path $vbsPath) -and ($null -eq (Get-ItemProperty -Path $runKey -Name $runName -ErrorAction SilentlyContinue))) {
    New-ItemProperty -Path $runKey -Name $runName -Value $runValue -PropertyType String -Force | Out-Null
}

function Get-Mode { try { if ((Get-Content $modePath -Raw -Encoding ASCII) -match 'en') { return 'en' } } catch { }; return 'zh' }
function Set-Mode([string]$m) { [System.IO.File]::WriteAllText($modePath, $m, [System.Text.Encoding]::ASCII) }
function Get-Cfg {
    $c = [ordered]@{ punct_full = 1; cand_page = 9; voice_enabled = 1 }
    if (Test-Path $cfgPath) {
        try {
            $j = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
            foreach ($p in $j.PSObject.Properties) { $c[$p.Name] = $p.Value }
        } catch { }
    }
    return $c
}
function Set-Cfg($c) { $json = $c | ConvertTo-Json; [System.IO.File]::WriteAllText($cfgPath, $json, (New-Object System.Text.UTF8Encoding($false))) }

$colCard   = [System.Drawing.Color]::FromArgb(255, 255, 255)
$colTrack  = [System.Drawing.Color]::FromArgb(233, 233, 239)
$colTrackH = [System.Drawing.Color]::FromArgb(234, 232, 244)
$colPurple = [System.Drawing.Color]::FromArgb(139, 92, 246)
$colPurpD  = [System.Drawing.Color]::FromArgb(120, 76, 224)
$colGray   = [System.Drawing.Color]::FromArgb(158, 158, 166)
$colLabel  = [System.Drawing.Color]::FromArgb(96, 96, 104)
$colGlyph  = [System.Drawing.Color]::FromArgb(88, 88, 96)
$colBorder = [System.Drawing.Color]::FromArgb(228, 227, 234)
$colThumbBorder = [System.Drawing.Color]::FromArgb(214, 214, 220)

$fontName = 'Segoe UI'
try { $null = New-Object System.Drawing.FontFamily('Segoe UI Variable Text'); $fontName = 'Segoe UI Variable Text' } catch { }
$fontReg  = New-Object System.Drawing.Font($fontName, 9)
$fontBold = New-Object System.Drawing.Font($fontName, 9, [System.Drawing.FontStyle]::Bold)
$fontGly  = New-Object System.Drawing.Font('Segoe MDL2 Assets', 11)
$fontSeg  = New-Object System.Drawing.Font('Microsoft YaHei UI', 9)
$fmtC = New-Object System.Drawing.StringFormat
$fmtC.Alignment = 'Center'; $fmtC.LineAlignment = 'Center'; $fmtC.FormatFlags = 'NoWrap'; $fmtC.Trimming = 'None'

function New-RoundPath([single]$x, [single]$y, [single]$w, [single]$h, [single]$r) {
    $p = New-Object System.Drawing.Drawing2D.GraphicsPath
    $d = $r * 2
    $p.AddArc($x, $y, $d, $d, 180, 90)
    $p.AddArc($x + $w - $d, $y, $d, $d, 270, 90)
    $p.AddArc($x + $w - $d, $y + $h - $d, $d, $d, 0, 90)
    $p.AddArc($x, $y + $h - $d, $d, $d, 90, 90)
    $p.CloseFigure()
    return $p
}

Add-Type -TypeDefinition @'
using System;
using System.Windows.Forms;
using System.Runtime.InteropServices;
public class LDNoActivateForm : Form {
    public LDNoActivateForm() {
        this.DoubleBuffered = true;
        this.SetStyle(ControlStyles.OptimizedDoubleBuffer | ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint, true);
        this.UpdateStyles();
    }
    protected override CreateParams CreateParams {
        get { CreateParams cp = base.CreateParams; cp.ExStyle |= 0x08000000; cp.ExStyle |= 0x00000080; cp.ClassStyle |= 0x00020000; return cp; }
    }
    protected override bool ShowWithoutActivation { get { return true; } }
    protected override void WndProc(ref Message m) {
        // 拖动时不抢焦点：左键按下不激活窗口
        if (m.Msg == 0x0021) { m.Result = (IntPtr)2; return; } // WM_MOUSEACTIVATE -> MA_NOACTIVATE
        base.WndProc(ref m);
    }
}
public static class LDWin32 {
    [DllImport("dwmapi.dll")]
    public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);
}
'@ -ReferencedAssemblies 'System.Windows.Forms.dll','System.Drawing.dll'

$barW = 108; $barH = 30
$segX = 6; $segY = 6; $segW = 44; $segH = 18; $segHalf = 22
$micX = 54; $micY = 4; $micS = 22
$wrX = 80; $wrY = 4; $wrS = 22

$bar = New-Object LDNoActivateForm
$bar.FormBorderStyle = 'None'
$bar.TopMost = $true
$bar.ShowInTaskbar = $false
$bar.StartPosition = 'Manual'
$bar.AutoScaleMode = 'None'
$bar.BackColor = $colCard
$bar.Size = New-Object System.Drawing.Size($barW, $barH)

# 位置：优先用上次拖动保存的，否则默认贴任务栏上沿居中；并夹到虚拟屏内防丢
$wa = [System.Windows.Forms.SystemInformation]::WorkingArea
$scr = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$defX = $wa.Left + [int](($wa.Width - $barW) / 2)
if ($wa.Top -gt $scr.Top) { $defY = $wa.Top } else { $defY = $wa.Bottom - $barH }
$px = $defX; $py = $defY
if (Test-Path $posPath) {
    try {
        $parts = ((Get-Content $posPath -Raw).Trim()) -split ','
        if ($parts.Count -eq 2) {
            $tx = [int]$parts[0]; $ty = [int]$parts[1]
            $vs = [System.Windows.Forms.SystemInformation]::VirtualScreen
            if ($tx -ge ($vs.Left - 40) -and $tx -le ($vs.Right - 20) -and $ty -ge $vs.Top -and $ty -le ($vs.Bottom - 20)) { $px = $tx; $py = $ty }
        }
    } catch { }
}
# 夹进工作区：任务栏占用的条带不能进（否则被任务栏盖住，表现就是「悬浮条消失」）
if ($px -lt $wa.Left) { $px = $wa.Left }
if ($py -lt $wa.Top) { $py = $wa.Top }
if ($px + $barW -gt $wa.Right) { $px = $wa.Right - $barW }
if ($py + $barH -gt $wa.Bottom) { $py = $wa.Bottom - $barH }
$bar.Location = New-Object System.Drawing.Point($px, $py)
try { [System.IO.File]::WriteAllText($posPath, ("{0},{1}" -f $px, $py), [System.Text.Encoding]::ASCII) } catch { }
$bar.Add_Shown({ try { $pref = 2; [LDWin32]::DwmSetWindowAttribute($bar.Handle, 33, [ref]$pref, 4) | Out-Null } catch { } })

$script:mode = 'zh'; $script:voiceOn = $true; $script:hover = ''
function Open-Settings {
    # 独立进程打开：设置脚本出错/崩溃不会把悬浮条带走，也不污染本进程的变量
    try {
        # CreateNoWindow：连"隐藏的控制台"都不创建。
        # 以前用 -WindowStyle Hidden，控制台窗口仍会被创建（只是隐藏），
        # 任务栏按钮就跟着用上了 powershell 的终端图标，用户看到的是"终端图标"。
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = 'powershell.exe'
        $psi.Arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File LingDongSettings.ps1'
        $psi.WorkingDirectory = $PSScriptRoot
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $sp = [System.Diagnostics.Process]::Start($psi)
        ('[{0}] open settings pid={1}' -f (Get-Date -Format 'HH:mm:ss'), $sp.Id) | Out-File -FilePath (Join-Path $env:TEMP 'ld_bar_settings.log') -Encoding UTF8 -Append
    } catch {
        try { ('[{0}] open settings FAILED: {1}' -f (Get-Date -Format 'HH:mm:ss'), ($_ | Out-String)) | Out-File -FilePath (Join-Path $env:TEMP 'ld_bar_settings.log') -Encoding UTF8 -Append } catch { }
        [System.Windows.Forms.MessageBox]::Show('打开设置失败：' + $_.Exception.Message, '灵动输入法') | Out-Null
    }
}

function Read-State { $script:mode = Get-Mode; $script:voiceOn = ((Get-Cfg)['voice_enabled'] -ne 0) }
Read-State

function Hit-Zone([int]$x) {
    if ($x -ge 4 -and $x -lt 28) { return 'zh' }
    if ($x -ge 28 -and $x -lt 52) { return 'en' }
    if ($x -ge 52 -and $x -lt 78) { return 'voice' }
    if ($x -ge 78 -and $x -lt 106) { return 'wrench' }
    return ''
}

$bar.Add_Paint({
    param($s, $e)
    $g = $e.Graphics
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.TextRenderingHint = [System.Drawing.Text.TextRenderingHint]::AntiAliasGridFit
    $g.Clear($colCard)

    $bp = New-RoundPath 0.5 0.5 ($barW - 1) ($barH - 1) 8
    $pen = New-Object System.Drawing.Pen($colBorder, 1); $g.DrawPath($pen, $bp); $pen.Dispose(); $bp.Dispose()

    $tp = New-RoundPath $segX $segY $segW $segH 6
    $tb = New-Object System.Drawing.SolidBrush($colTrack); $g.FillPath($tb, $tp); $tb.Dispose(); $tp.Dispose()
    if ($script:mode -eq 'en') { $thumbX = $segX + $segHalf } else { $thumbX = $segX }
    $gp = New-RoundPath ($thumbX + 2) ($segY + 2) ($segHalf - 4) ($segH - 4) 5
    $gwb = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::White); $g.FillPath($gwb, $gp); $gwb.Dispose()
    $gpen = New-Object System.Drawing.Pen($colThumbBorder, 1); $g.DrawPath($gpen, $gp); $gpen.Dispose(); $gp.Dispose()
    $rL = New-Object System.Drawing.RectangleF($segX, $segY, $segHalf, $segH)
    $rR = New-Object System.Drawing.RectangleF(($segX + $segHalf), $segY, $segHalf, $segH)
    $pB = New-Object System.Drawing.SolidBrush($colPurple)
    $lB = New-Object System.Drawing.SolidBrush($colLabel)
    if ($script:mode -eq 'en') { $g.DrawString('中', $fontSeg, $lB, $rL, $fmtC); $g.DrawString('英', $fontSeg, $pB, $rR, $fmtC) }
    else { $g.DrawString('中', $fontSeg, $pB, $rL, $fmtC); $g.DrawString('英', $fontSeg, $lB, $rR, $fmtC) }
    $pB.Dispose(); $lB.Dispose()

    if ($script:hover -eq 'voice') { $vp = New-RoundPath $micX $micY $micS $micS 6; $vb = New-Object System.Drawing.SolidBrush($colTrack); $g.FillPath($vb, $vp); $vb.Dispose(); $vp.Dispose() }
    $mcol = $(if ($script:voiceOn) { $colPurple } else { $colGray })
    $mB = New-Object System.Drawing.SolidBrush($mcol)
    $mR = New-Object System.Drawing.RectangleF($micX, $micY, $micS, $micS)
    $g.DrawString([string][char]0xE720, $fontGly, $mB, $mR, $fmtC); $mB.Dispose()

    if ($script:hover -eq 'wrench') { $wp = New-RoundPath $wrX $wrY $wrS $wrS 6; $wb = New-Object System.Drawing.SolidBrush($colTrack); $g.FillPath($wb, $wp); $wb.Dispose(); $wp.Dispose() }
    $gB = New-Object System.Drawing.SolidBrush($colGlyph)
    $wR = New-Object System.Drawing.RectangleF($wrX, $wrY, $wrS, $wrS)
    $g.DrawString([string][char]0xE90F, $fontGly, $gB, $wR, $fmtC); $gB.Dispose()
})

# ---- 拖动 + 点击（用屏幕坐标，避免 no-activate 下相对坐标不动的问题）----
$script:dragging = $false
$script:startSX = 0; $script:startSY = 0; $script:origX = 0; $script:origY = 0

$bar.Add_MouseDown({
    param($s, $e)
    if ($e.Button -eq [System.Windows.Forms.MouseButtons]::Left) {
        $p = [System.Windows.Forms.Control]::MousePosition
        $script:startSX = $p.X; $script:startSY = $p.Y
        $script:origX = $bar.Left; $script:origY = $bar.Top
        $script:dragging = $false
    }
})
$bar.Add_MouseMove({
    param($s, $e)
    if ($e.Button -eq [System.Windows.Forms.MouseButtons]::Left) {
        $p = [System.Windows.Forms.Control]::MousePosition
        $dx = $p.X - $script:startSX; $dy = $p.Y - $script:startSY
        if (-not $script:dragging -and ([Math]::Abs($dx) -gt 4 -or [Math]::Abs($dy) -gt 4)) { $script:dragging = $true }
        if ($script:dragging) { $bar.Location = New-Object System.Drawing.Point(($script:origX + $dx), ($script:origY + $dy)); return }
    }
    $z = Hit-Zone $e.X
    if ($z -ne $script:hover) { $script:hover = $z; $bar.Invalidate() }
})
$bar.Add_MouseUp({
    param($s, $e)
    if ($e.Button -ne [System.Windows.Forms.MouseButtons]::Left) { return }
    if ($script:dragging) {
        $script:dragging = $false
        try { [System.IO.File]::WriteAllText($posPath, ($bar.Left.ToString() + ',' + $bar.Top.ToString()), [System.Text.Encoding]::ASCII) } catch { }
        return
    }
    $z = Hit-Zone $e.X
    if ($z -eq 'zh') { Set-Mode 'zh' }
    elseif ($z -eq 'en') { Set-Mode 'en' }
    elseif ($z -eq 'voice') { $c = Get-Cfg; if ($c['voice_enabled'] -ne 0) { $c['voice_enabled'] = 0 } else { $c['voice_enabled'] = 1 }; Set-Cfg $c }
    elseif ($z -eq 'wrench') { Open-Settings; return }
    Read-State; $bar.Invalidate()
})
$bar.Add_MouseLeave({ if ($script:hover -ne '') { $script:hover = ''; $bar.Invalidate() } })

$menu = New-Object System.Windows.Forms.ContextMenuStrip
$menu.Font = New-Object System.Drawing.Font($fontName, 9)
$miSettings = $menu.Items.Add('打开设置…')
[void]$menu.Items.Add('-')
$miMode = $menu.Items.Add('中英切换')
$miVoice = $menu.Items.Add('语音开关')
$miVp = $menu.Items.Add('声纹注册…')
$miVpClear = $menu.Items.Add('清除声纹')
[void]$menu.Items.Add('-')
$miReset = $menu.Items.Add('回到默认位置')
$miAuto = $menu.Items.Add('开机自启'); $miAuto.CheckOnClick = $true
$menu.Add_Opening({ $miAuto.Checked = $null -ne (Get-ItemProperty -Path $runKey -Name $runName -ErrorAction SilentlyContinue) })
$miSettings.Add_Click({ Open-Settings })
$miMode.Add_Click({ $m = Get-Mode; if ($m -eq 'en') { Set-Mode 'zh' } else { Set-Mode 'en' }; Read-State; $bar.Invalidate() })
$miVoice.Add_Click({ $c = Get-Cfg; if ($c['voice_enabled'] -ne 0) { $c['voice_enabled'] = 0 } else { $c['voice_enabled'] = 1 }; Set-Cfg $c; Read-State; $bar.Invalidate() })
$miVp.Add_Click({ [System.IO.File]::WriteAllText($vpFlag, '3', [System.Text.Encoding]::ASCII); [System.Windows.Forms.MessageBox]::Show('已开始声纹注册：接下来按住语音键正常说 3 句话即可（说完自动完成，语音服务日志可见进度）。', '灵动输入法', 'OK', 'Information') | Out-Null })
$miVpClear.Add_Click({ if (Test-Path $vpPath) { $rr = [System.Windows.Forms.MessageBox]::Show('确定删除已注册的声纹？删除后语音不再做声纹校验。', '灵动输入法', 'YesNo', 'Warning'); if ($rr -eq [System.Windows.Forms.DialogResult]::Yes) { Remove-Item $vpPath, $vpFlag -ErrorAction SilentlyContinue; [System.Windows.Forms.MessageBox]::Show('声纹已清除。', '灵动输入法', 'OK', 'Information') | Out-Null } } else { [System.Windows.Forms.MessageBox]::Show('尚未注册声纹。', '灵动输入法', 'OK', 'Information') | Out-Null } })
$miReset.Add_Click({ $bar.Location = New-Object System.Drawing.Point($defX, $defY); try { Remove-Item $posPath -ErrorAction SilentlyContinue } catch { } })
$miAuto.Add_Click({ if ($miAuto.Checked) { New-ItemProperty -Path $runKey -Name $runName -Value $runValue -PropertyType String -Force | Out-Null } else { Remove-ItemProperty -Path $runKey -Name $runName -ErrorAction SilentlyContinue } })
$bar.ContextMenuStrip = $menu

$script:lastState = ''
# 置顶重申用：置顶窗口之间按"最后激活"排序，别的程序一旦有置顶窗口，
# 悬浮条就会被压到下面（用户看到的是"悬浮条不见了"）。每 2 秒重申一次最稳。
if (-not ('LDWin32' -as [type])) {
    Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices;
public class LDWin32 {
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
}'
}
$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 1000
$script:wdTick = 0
$script:lastDockTry = [DateTime]::MinValue
$timer.Add_Tick({
    $m = Get-Mode; $v = ((Get-Cfg)['voice_enabled'] -ne 0); $sig = "$m|$v"
    if ($sig -ne $script:lastState) { $script:lastState = $sig; $script:mode = $m; $script:voiceOn = $v; $bar.Invalidate() }
    # 看护动效：viz=4 但 Dock 进程不在就拉起（每 3 秒查一次，两次尝试间隔 ≥10 秒）
    $script:wdTick++
    if (($script:wdTick % 2) -eq 0) {
        try {
            # HWND_TOPMOST(-1)，SWP_NOMOVE(1)|SWP_NOSIZE(2)|SWP_NOACTIVATE(0x10)
            [LDWin32]::SetWindowPos($bar.Handle, [IntPtr]::new(-1), 0,0,0,0, 0x0001 -bor 0x0002 -bor 0x0010) | Out-Null
        } catch { }
    }
    if (($script:wdTick % 3) -eq 0) {
        try {
            $viz = (Get-Content (Join-Path $confDir 'viz.txt') -Raw -ErrorAction Stop).Trim()
            if (($viz -eq '4') -and (((Get-Date) - $script:lastDockTry).TotalSeconds -gt 10)) {
                # 用互斥体判断动效进程在不在：提权进程的 CommandLine 普通权限读不到，
                # 用 WMI 匹配会把「在跑」误判成「不在」，于是每 10 秒空拉一次。
                $dockHere = $false
                try {
                    $dm = New-Object System.Threading.Mutex($false, 'LingDongDockSingleInstance')
                    try { $dockHere = -not $dm.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $dockHere = $false }
                    if (-not $dockHere) { try { $dm.ReleaseMutex() } catch { } }
                    $dm.Dispose()
                } catch { }
                if (-not $dockHere) {
                    $script:lastDockTry = Get-Date
                    if (Test-Path (Join-Path $PSScriptRoot 'LingDongDock.ps1')) {
                        Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', 'LingDongDock.ps1') -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
                        Add-Content -Path (Join-Path $env:TEMP 'ld_bar_error.log') -Value ("[{0:HH:mm:ss}] watchdog: 动效进程不在，已重新拉起" -f (Get-Date)) -Encoding UTF8
                    }
                }
            }
        } catch { }
    }
})
$timer.Start()

# 崩溃也要留证据：UI 线程异常 / 未处理异常都写日志（否则进程静默消失，什么都没留下）
try {
    [System.Windows.Forms.Application]::SetUnhandledExceptionMode([System.Windows.Forms.UnhandledExceptionMode]::CatchException)
    [System.Windows.Forms.Application]::add_ThreadException({
        param($s2, $e2)
        try { ('[{0:HH:mm:ss}] BAR UI EXCEPTION: {1}' -f (Get-Date), $e2.Exception.ToString()) | Out-File -FilePath (Join-Path $env:TEMP 'ld_bar_error.log') -Encoding UTF8 -Append } catch { }
    })
    [AppDomain]::CurrentDomain.add_UnhandledException({
        param($s3, $e3)
        try { ('[{0:HH:mm:ss}] BAR UNHANDLED: {1}' -f (Get-Date), $e3.ExceptionObject.ToString()) | Out-File -FilePath (Join-Path $env:TEMP 'ld_bar_error.log') -Encoding UTF8 -Append } catch { }
    })
} catch { }
try {
    [System.Windows.Forms.Application]::Run($bar)
} catch {
    try { ('[{0:HH:mm:ss}] BAR RUN EXIT: {1}' -f (Get-Date), ($_ | Out-String)) | Out-File -FilePath (Join-Path $env:TEMP 'ld_bar_error.log') -Encoding UTF8 -Append } catch { }
}
$timer.Stop()
try { $mutex.ReleaseMutex() } catch { }
