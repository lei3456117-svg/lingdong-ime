# 本文件是 LingDong.iss 里 -EncodedCommand 的明文源，两者必须一致。
# 编码：[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes((Get-Content -Raw prekill.ps1)))

$ErrorActionPreference = 'SilentlyContinue'
$deadline = (Get-Date).AddSeconds(30)
$round = 0
$names = 'LingDongWatchdog|LingDongBar|LingDongDock|LingDongTray|LingDongSettings|voice_server'
do {
    $round++
    # 先杀看护/壳脚本：它们会在安装途中把语音服务拉回来，导致 pkgs\*.pyd 一直被占用
    Get-CimInstance Win32_Process |
        Where-Object { $_.CommandLine -and ($_.CommandLine -match $names) } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    # 再按端口兜底（命令行读不到时唯一可靠的办法）
    Get-NetTCPConnection -LocalPort 47821 -State Listen -ErrorAction SilentlyContinue |
        ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 300
    $port = Get-NetTCPConnection -LocalPort 47821 -State Listen -ErrorAction SilentlyContinue
    # 以前只看端口：设置窗/悬浮条已经退出但文件句柄还没释放，Inno 去删 .ico/.pyd 就撞
    # "being used (32)" → 整包回滚（实测 2026-12-13 22:37 因此失败）。
    $left = @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and ($_.CommandLine -match $names) })
} while (($port -or $left.Count -gt 0) -and (Get-Date) -lt $deadline)
Start-Sleep -Milliseconds 600   # 让最后一批句柄关闭

$log = Join-Path $env:TEMP 'ld_prekill.log'
("prekill {0} rounds={1} port_alive={2} left={3}" -f (Get-Date -Format 'HH:mm:ss'), $round, [bool]$port, $left.Count) |
    Set-Content $log -Encoding UTF8
