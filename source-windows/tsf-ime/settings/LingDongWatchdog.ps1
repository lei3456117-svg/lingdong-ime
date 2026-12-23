# 灵动输入法 · 看护进程（隐藏运行）
# 职责：悬浮条进程（LingDongBar.ps1）或语音服务（47821）不在了就重新拉起。
# 用命名互斥体判断进程是否存在——提权进程的 CommandLine 普通权限读不到，WMI 匹配会误判。
# 本文件需 UTF-8 BOM。

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

# 单实例。这里必须处理 AbandonedMutexException：
# 安装器清场时会把看护强杀，它手里的互斥体变成"被遗弃"状态，下一次 WaitOne 会抛异常。
# 老写法把 WaitOne 放在 try 外面 → 新看护一启动就崩、而且不留任何日志，
# 表现就是「悬浮条死了没人管，桌面一直空着」（实测 2026-12-13 12:17 就是这么丢的）。
$watchdogMutex = $null
$gotMutex = $false
try { $watchdogMutex = New-Object System.Threading.Mutex($false, 'LingDongWatchdogSingleInstance') } catch { }
if ($watchdogMutex) {
    try { $gotMutex = $watchdogMutex.WaitOne(0) }
    catch [System.Threading.AbandonedMutexException] { $gotMutex = $true }   # 前任被强杀，由我接管
    catch { $gotMutex = $false }
}
if (-not $gotMutex) { exit }

$logPath = Join-Path $env:TEMP 'ld_watchdog.log'
function Write-Log([string]$m) {
    try { Add-Content -Path $logPath -Value ('[{0:MM-dd HH:mm:ss}] {1}' -f (Get-Date), $m) -Encoding UTF8 } catch { }
}

function Test-MutexAlive([string]$name) {
    $alive = $false
    try {
        $m = New-Object System.Threading.Mutex($false, $name)
        try { $alive = -not $m.WaitOne(0) }
        catch [System.Threading.AbandonedMutexException] { $alive = $false }
        if (-not $alive) { try { $m.ReleaseMutex() } catch { } }
        $m.Dispose()
    } catch { }
    return $alive
}

$barScript = Join-Path $PSScriptRoot 'LingDongBar.ps1'
$py = Join-Path $PSScriptRoot 'Python\python.exe'
$svc = Join-Path $PSScriptRoot 'voice_server.py'
$lastSvcTry = [DateTime]::MinValue

Write-Log 'watchdog started'
$tick = 0
while ($true) {
    Start-Sleep -Seconds 5
    $tick++
    if ($tick % 120 -eq 0) { Write-Log ('alive (tick {0})' -f $tick) }   # 每 10 分钟一条心跳
    try {
        if (-not (Test-MutexAlive 'LingDongBarSingleInstance')) {
            if (Test-Path $barScript) {
                Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', 'LingDongBar.ps1') -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
                Write-Log 'bar not running -> restarted'
                Start-Sleep -Seconds 3
            }
        }
    } catch { Write-Log ('bar check error: ' + $_.Exception.Message) }

    try {
        if (((Get-Date) - $lastSvcTry).TotalSeconds -gt 20) {
            $listening = $false
            try { $listening = @(Get-NetTCPConnection -LocalPort 47821 -State Listen -ErrorAction SilentlyContinue).Count -gt 0 } catch { }
            if (-not $listening -and (Test-Path $py) -and (Test-Path $svc)) {
                $lastSvcTry = Get-Date
                Start-Process -FilePath $py -ArgumentList @('voice_server.py', '.') -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
                Write-Log 'voice service not listening -> started'
            }
        }
    } catch { Write-Log ('voice check error: ' + $_.Exception.Message) }
}
