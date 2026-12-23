# 灵动输入法托盘 — 常驻通知区图标 + 右键菜单（微信输入法式入口）
# 单实例（互斥体）；开机自启走 HKCU Run（无需管理员）。
# 设置窗口直接内嵌（dot-source LingDongSettings.ps1），不再依赖桌面快捷方式。
# 本文件需 UTF-8 BOM（PS 5.1 中文要求），安装脚本负责转换。

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$mutex = New-Object System.Threading.Mutex($false, 'LingDongTraySingleInstance')
if (-not $mutex.WaitOne(0)) { exit }

$confDir = Join-Path $env:LOCALAPPDATA 'LingDongTSF'
New-Item -ItemType Directory -Force -Path $confDir | Out-Null
$modePath = Join-Path $confDir 'mode.txt'
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$runName = 'LingDongTray'
$runValue = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + (Join-Path $PSScriptRoot 'LingDongTray.ps1') + '"'

function Get-Mode {
    try { if ((Get-Content $modePath -Raw -Encoding ASCII) -match 'en') { return 'en' } } catch { }
    return 'zh'
}
function Set-Mode([string]$m) {
    [System.IO.File]::WriteAllText($modePath, $m, [System.Text.Encoding]::ASCII)
}

$icon = New-Object System.Windows.Forms.NotifyIcon
try {
    $ico = Join-Path $PSScriptRoot 'glossyorb.ico'
    if (Test-Path $ico) { $icon.Icon = New-Object System.Drawing.Icon($ico) }
    else { $icon.Icon = [System.Drawing.SystemIcons]::Application }
} catch { $icon.Icon = [System.Drawing.SystemIcons]::Application }
$icon.Text = '灵动输入法'
$icon.Visible = $true

$menu = New-Object System.Windows.Forms.ContextMenuStrip
$menu.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 9)

$miSettings = $menu.Items.Add('设置…')
[void]$menu.Items.Add('-')
$miZh = $menu.Items.Add('中文模式')
$miEn = $menu.Items.Add('英文模式')
$miVp = $menu.Items.Add('声纹注册…')
$miVpClear = $menu.Items.Add('清除声纹')
[void]$menu.Items.Add('-')
$miAuto = $menu.Items.Add('开机自启')
$miAuto.CheckOnClick = $true
[void]$menu.Items.Add('-')
$miExit = $menu.Items.Add('退出')

$menu.Add_Opening({
    $m = Get-Mode
    $miZh.Checked = ($m -eq 'zh')
    $miEn.Checked = ($m -eq 'en')
    $miAuto.Checked = $null -ne (Get-ItemProperty -Path $runKey -Name $runName -ErrorAction SilentlyContinue)
})

$miSettings.Add_Click({ . (Join-Path $PSScriptRoot 'LingDongSettings.ps1') })
$miZh.Add_Click({ Set-Mode 'zh' })
$miEn.Add_Click({ Set-Mode 'en' })
# 2.7.3 声纹（voice_server.py 读 voiceprint.json / enroll_request）
$vpPath = Join-Path $confDir 'voiceprint.json'
$vpFlag = Join-Path $confDir 'enroll_request'
$miVp.Add_Click({
    [System.IO.File]::WriteAllText($vpFlag, '3', [System.Text.Encoding]::ASCII)
    [System.Windows.Forms.MessageBox]::Show('已开始声纹注册：接下来按住右 Alt 正常说 3 句话即可（说完自动完成，语音服务日志可见进度）。', '灵动输入法', 'OK', 'Information')
})
$miVpClear.Add_Click({
    if (Test-Path $vpPath) {
        $r = [System.Windows.Forms.MessageBox]::Show('确定删除已注册的声纹？删除后语音不再做声纹校验。', '灵动输入法', 'YesNo', 'Warning')
        if ($r -eq [System.Windows.Forms.DialogResult]::Yes) {
            Remove-Item $vpPath, $vpFlag -ErrorAction SilentlyContinue
            [System.Windows.Forms.MessageBox]::Show('声纹已清除。', '灵动输入法', 'OK', 'Information')
        }
    } else {
        [System.Windows.Forms.MessageBox]::Show('尚未注册声纹。', '灵动输入法', 'OK', 'Information')
    }
})
$miAuto.Add_Click({
    if ($miAuto.Checked) {
        New-ItemProperty -Path $runKey -Name $runName -Value $runValue -PropertyType String -Force | Out-Null
    } else {
        Remove-ItemProperty -Path $runKey -Name $runName -ErrorAction SilentlyContinue
    }
})
$miExit.Add_Click({
    $icon.Visible = $false
    $icon.Dispose()
    [System.Windows.Forms.Application]::Exit()
})

$icon.ContextMenuStrip = $menu
$icon.Add_MouseClick({
    param($s, $e)
    if ($e.Button -eq [System.Windows.Forms.MouseButtons]::Left) {
        . (Join-Path $PSScriptRoot 'LingDongSettings.ps1')
    }
})

[System.Windows.Forms.Application]::Run()
$mutex.ReleaseMutex()
