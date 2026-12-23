# 灵动输入法 2.9.8 安装后置脚本（由 setup.exe 以管理员身份调用）
# 只做「注册 + 部署运行时组件」，主程序目录由 Inno 直接铺到 {app}。
param(
    [Parameter(Mandatory = $true)][string]$Product,
    [Parameter(Mandatory = $true)][string]$Files
)
$ErrorActionPreference = "Stop"
$CLSID   = "{1BD7A6C0-4E3F-4A21-9C88-5F2B7D31E9A0}"
$PROFILE = "{6E4C2A11-9B7D-4E33-8A55-C1D2E3F49077}"
$DEST    = Join-Path $env:LOCALAPPDATA "LingDongTSF"
function Say($m) { Write-Host $m }

Say "[1/7] 部署输入法组件到 $DEST"
New-Item -ItemType Directory -Path $DEST -Force | Out-Null
function Put-File($name) {
    $dst = Join-Path $DEST $name
    # 先清掉以前升级留下的备份：每次覆盖都会把旧的改名为 old_N_<name>，
    # 不清的话每升级一次就多囤一份（ld_dict.bin 95MB），几次下来几百 MB。
    Get-ChildItem -LiteralPath $DEST -Filter ("old_*_" + $name) -ErrorAction SilentlyContinue |
        ForEach-Object {
            try { Remove-Item -LiteralPath $_.FullName -Force -ErrorAction Stop } catch { }
        }
    if (Test-Path $dst) {
        # 能删就直接删（词库这种没被映射的文件），删不掉才改名（DLL 被宿主进程加载着）
        $removed = $false
        try { Remove-Item -LiteralPath $dst -Force -ErrorAction Stop; $removed = $true } catch { }
        if (-not $removed) {
            $n = 1
            while (Test-Path (Join-Path $DEST ("old_{0}_{1}" -f $n, $name))) { $n++ }
            try { Rename-Item -LiteralPath $dst -NewName ("old_{0}_{1}" -f $n, $name) -ErrorAction Stop } catch { }
        }
    }
    Copy-Item (Join-Path $Files $name) $dst -Force
}
Put-File "lingdong_tsf.dll"
Put-File "lingdong_tsf_x86.dll"
Put-File "ld_dict.bin"
if (Test-Path (Join-Path $Files "english_words.txt")) { Put-File "english_words.txt" }
Copy-Item (Join-Path $Files "voice_server.py") (Join-Path $Product "voice_server.py") -Force
Say "      OK"

Say "[2/7] 写 InstallDir + 语音服务自启"
New-Item -Path "HKLM:\SOFTWARE\LingDong" -Force | Out-Null
New-ItemProperty -Path "HKLM:\SOFTWARE\LingDong" -Name InstallDir -PropertyType String -Value $Product -Force | Out-Null
$pyx = Join-Path $Product "Python\python.exe"
$srv = Join-Path $Product "voice_server.py"
# 生成启动器 .vbs：纯 ASCII + 自定位（用脚本自身所在目录），不写死含中文的安装路径。
# 老写法是把完整路径塞进 vbs 的双引号里（-File ""D:\Program Files\灵动\x.ps1""），
# 只要写文件时的编码和 wscript 读的编码有一点偏差，路径就变成乱码、脚本静默不启动
# （实测：LingDongWatchdog.vbs 内路径损坏 → 看护从未真正跑过 → 悬浮条死了没人拉起）。
function New-LauncherVbs([string]$Ps1Name) {
    @(
        "' self-locating launcher: no hardcoded path, pure ASCII (avoids wscript encoding traps)",
        'Set fso = CreateObject("Scripting.FileSystemObject")',
        'Set sh  = CreateObject("WScript.Shell")',
        'sh.CurrentDirectory = fso.GetParentFolderName(WScript.ScriptFullName)',
        ('sh.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ' + $Ps1Name + '", 0, False')
    ) -join "`r`n"
}

# start_voice.vbs 与开机自启 LingDongVoice.vbs 均纯 ASCII，避免中文安装路径编码陷阱
$vbsBody = @(
    "' self-locating voice server launcher (pure ASCII)",
    'Set fso = CreateObject("Scripting.FileSystemObject")',
    'Set sh  = CreateObject("WScript.Shell")',
    'dir = fso.GetParentFolderName(WScript.ScriptFullName)',
    'sh.CurrentDirectory = dir',
    'sh.Run """Python\python.exe"" ""voice_server.py"" """ & dir & """", 0, False'
) -join "`r`n"
$vbs = Join-Path $Product "start_voice.vbs"
[IO.File]::WriteAllText($vbs, $vbsBody + "`r`n", [Text.Encoding]::ASCII)
$startupVbsBody = @(
    "' startup voice server launcher: reads InstallDir from registry (pure ASCII)",
    'Set sh = CreateObject("WScript.Shell")',
    'dir = sh.RegRead("HKLM\SOFTWARE\LingDong\InstallDir")',
    'sh.CurrentDirectory = dir',
    'sh.Run """Python\python.exe"" ""voice_server.py"" """ & dir & """", 0, False'
) -join "`r`n"
$startup = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
[IO.File]::WriteAllText((Join-Path $startup "LingDongVoice.vbs"), $startupVbsBody + "`r`n", [Text.Encoding]::ASCII)
Say "      OK"

Say "[3/7] 悬浮条开机自启（不装托盘图标）"
$barVbs = Join-Path $Product "LingDongBar.vbs"
[IO.File]::WriteAllText($barVbs, (New-LauncherVbs 'LingDongBar.ps1'), [Text.Encoding]::ASCII)
$runKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
New-ItemProperty -Path $runKey -Name "LingDongBar" -Value ('wscript.exe //B //Nologo "' + $barVbs + '"') -PropertyType String -Force | Out-Null
Remove-ItemProperty -Path $runKey -Name "LingDongTray" -ErrorAction SilentlyContinue

# 看护进程：悬浮条 / 语音服务掉线自动拉起（隐藏运行，登录自启）
$wdVbs = Join-Path $Product "LingDongWatchdog.vbs"
[IO.File]::WriteAllText($wdVbs, (New-LauncherVbs 'LingDongWatchdog.ps1'), [Text.Encoding]::ASCII)
New-ItemProperty -Path $runKey -Name "LingDongWatch" -Value ('wscript.exe //B //Nologo "' + $wdVbs + '"') -PropertyType String -Force | Out-Null
Say "      OK"

Say "[4/7] 注册 64 位 COM 与 TSF 语言档案"
$dll64 = Join-Path $DEST "lingdong_tsf.dll"
$c = "HKLM:\SOFTWARE\Classes\CLSID\$CLSID\InprocServer32"
New-Item -Path $c -Force | Out-Null
Set-ItemProperty -Path $c -Name "(default)" -Value $dll64
New-ItemProperty -Path $c -Name ThreadingModel -PropertyType String -Value "Apartment" -Force | Out-Null
$tipk = "HKLM:\SOFTWARE\Microsoft\CTF\TIP\$CLSID"
New-Item -Path "$tipk\LanguageProfile\0x00000804\$PROFILE" -Force | Out-Null
New-ItemProperty -Path $tipk -Name Enable -PropertyType DWord -Value 1 -Force | Out-Null
# IconFile 不在这里写：regsvr32 会覆盖它，见 [5/7] 之后的归一。
New-ItemProperty -Path $tipk -Name IconIndex -PropertyType DWord -Value 0 -Force | Out-Null
New-ItemProperty -Path "$tipk\LanguageProfile\0x00000804\$PROFILE" -Name Enable -PropertyType DWord -Value 1 -Force | Out-Null
New-ItemProperty -Path "$tipk\LanguageProfile\0x00000804\$PROFILE" -Name "Display Description" -PropertyType String -Value "灵动拼音" -Force | Out-Null

# 当前用户级的启用标记。Win10 上如果只写 HKLM，语言列表里能看见这个输入法，
# 但 ctfmon 不会真正加载它（表现为「能看见、打不出字」）。这里补 HKCU 一份。
# 注意：注册表路径必须逐级创建 —— 一次性建四级深路径在本机实测会静默失败。
$hkcuRoot = "HKCU:\SOFTWARE\Microsoft\CTF\TIP\$CLSID"
foreach ($k in @(
    $hkcuRoot,
    "$hkcuRoot\LanguageProfile",
    "$hkcuRoot\LanguageProfile\0x00000804",
    "$hkcuRoot\LanguageProfile\0x00000804\$PROFILE"
)) {
    if (-not (Test-Path $k)) { New-Item -Path $k -Force | Out-Null }
}
New-ItemProperty -Path $hkcuRoot -Name Enable -PropertyType DWord -Value 1 -Force | Out-Null
$hkcuProf = "$hkcuRoot\LanguageProfile\0x00000804\$PROFILE"
New-ItemProperty -Path $hkcuProf -Name Enable -PropertyType DWord -Value 1 -Force | Out-Null
New-ItemProperty -Path $hkcuProf -Name "Display Description" -PropertyType String -Value "灵动拼音" -Force | Out-Null
if (Test-Path $hkcuProf) { Say "      HKCU 启用标记 OK" } else { Say "      [!] HKCU 启用标记写入失败" }
$cats = @(
    "{046B8C80-1647-40F7-9B21-B93B81AABC1B}",
    "{13A016DF-560B-46CD-947A-4C3AF1E0E35D}",
    "{25504FB4-7BAB-4BC1-9C69-CF81890F0EF5}",
    "{34745C63-B2F0-4784-8B67-5E12C8701A31}",
    "{364215D9-75BC-11D7-A6EF-00065B84435C}",
    "{534C48C1-0607-4098-A521-4FC899C73E90}"
)
foreach ($cat in $cats) { New-Item -Path "$tipk\Category\$cat" -Force | Out-Null }
Say "      OK"

Say "[5/7] 注册 32 位组件 + regsvr32"
$k32 = "HKLM:\SOFTWARE\WOW6432Node\Classes\CLSID\$CLSID\InprocServer32"
New-Item -Path $k32 -Force | Out-Null
Set-ItemProperty -Path $k32 -Name "(default)" -Value (Join-Path $DEST "lingdong_tsf_x86.dll")
New-ItemProperty -Path $k32 -Name ThreadingModel -PropertyType String -Value "Apartment" -Force | Out-Null
$dstTip = "HKLM:\SOFTWARE\WOW6432Node\Microsoft\CTF\TIP\$CLSID"
if (-not (Test-Path $dstTip)) {
    New-Item -Path $dstTip -Force | Out-Null
    Copy-Item -Path "$tipk\*" -Destination $dstTip -Recurse -Force
}
$r1 = Start-Process regsvr32 -ArgumentList "/s", "`"$dll64`"" -Wait -PassThru
$r2 = Start-Process "$env:SystemRoot\SysWOW64\regsvr32.exe" -ArgumentList "/s", "`"$(Join-Path $DEST 'lingdong_tsf_x86.dll')`"" -Wait -PassThru

# regsvr32 会用 DLL 里写死的描述覆盖这两个值（当前 DLL 里是 "灵动拼音 (TSF)"），
# 那个后缀会原样显示在任务栏/输入法列表里。所以**必须放在 regsvr32 之后**再归一一次
# （放在 [4/7] 里曾被 regsvr32 覆盖，实测装完又变回 (TSF)）。
foreach ($k in @("$tipk\LanguageProfile\0x00000804\$PROFILE", $hkcuProf)) {
    if (Test-Path $k) {
        foreach ($n in @('Description','Display Description')) {
            New-ItemProperty -Path $k -Name $n -PropertyType String -Value '灵动拼音' -Force | Out-Null
        }
    }
}

# 图标同理：regsvr32 会把 IconFile 写回 DLL（蓝色「灵」），注册完再改回紫色 ico。
# 托盘图标由这里决定；改完要重启 explorer.exe 才刷新。
$purpleIco = Join-Path $Product 'lingdong_purple.ico'
if (Test-Path $purpleIco) {
    # 注意：图标在 LanguageProfile 键上（TIP 根键上的 IconFile 不起作用），
    # 64 位视图和 WOW6432Node 各有一份，regsvr32 会把两份都写回 DLL。
    foreach ($ik in @(
        "$tipk\LanguageProfile\0x00000804\$PROFILE",
        "HKLM:\SOFTWARE\WOW6432Node\Microsoft\CTF\TIP\$CLSID\LanguageProfile\0x00000804\$PROFILE")) {
        if (Test-Path $ik) {
            New-ItemProperty -Path $ik -Name IconFile -PropertyType String -Value $purpleIco -Force | Out-Null
            New-ItemProperty -Path $ik -Name IconIndex -PropertyType DWord -Value 0 -Force | Out-Null
        }
    }
}
Say "      x64=$($r1.ExitCode)  x86=$($r2.ExitCode)  (0 表示成功)"
# 尝试重启输入法宿主。实测 Stop-Process 会被系统拒绝（拒绝访问），所以不再静默失败：
# 杀不掉就不用动它 —— 新开的程序自己会加载新版 DLL，不影响升级。
try { Stop-Process -Name ctfmon -Force -ErrorAction Stop } catch { }
Start-Sleep -Seconds 1
if (-not (Get-Process ctfmon -ErrorAction SilentlyContinue)) {
    Start-Process "$env:SystemRoot\System32\ctfmon.exe"
}

Say "[6/7] 加入中文输入法列表"
$tip = "0804:$CLSID$PROFILE"
try {
    $list = Get-WinUserLanguageList
    $zh = $list | Where-Object { $_.LanguageTag -eq "zh-Hans-CN" } | Select-Object -First 1
    if ($zh) {
        $cur = @($zh.InputMethodTips)
        $rest = @($cur | Where-Object { $_ -ne $tip })
        $zh.InputMethodTips.Clear()
        $zh.InputMethodTips.Add($tip)
        foreach ($t in $rest) { $zh.InputMethodTips.Add($t) }
        Set-WinUserLanguageList -LanguageList $list -Force
    }
    $asm = "HKCU:\Software\Microsoft\CTF\Assemblies\0x00000804\{34745C63-B2F0-4784-8B67-5E12C8701A31}"
    New-Item -Path $asm -Force | Out-Null
    Set-ItemProperty -Path $asm -Name Default -Value $CLSID
    Set-ItemProperty -Path $asm -Name Profile -Value $PROFILE
    Set-WinDefaultInputMethodOverride -InputTip $tip -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
    $now = (Get-WinUserLanguageList | Where-Object { $_.LanguageTag -eq "zh-Hans-CN" }).InputMethodTips
    if ($now -contains $tip) { Say "      OK（已在列表第一位）" } else { Say "      [!] 没能加入语言列表，请检查 regsvr32" }
} catch { Say "      [!] $($_.Exception.Message)" }

Say "[7/7] 启动语音服务与悬浮条"
# 结束旧服务。两条路都要走：
#  ① 按命令行匹配 —— 能覆盖 py -m / 带参数等启动方式；
#  ② 按端口反查 —— 命令行读不到时（提权进程/权限不足）唯一可靠的办法。
#     漏掉一个旧服务，新装的服务会因单实例保护直接退出，用户就会遇到
#     「语音能识别但没字」（服务是旧的、连接已失效）。
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "voice_server" } | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
try {
    Get-NetTCPConnection -LocalPort 47821 -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique |
        ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
} catch { }
Start-Sleep -Seconds 1
# 关键：这两个启动命令的路径都含中文，而 PowerShell 5.1 把参数交给原生程序时会按
# ANSI 转码，中文会被吃掉 —— 实测 Start-Process wscript ... 'D:\Program Files\灵动\x.vbs'
# 会静默失败（装完没有悬浮条）。改成先切到产品目录、只传 ASCII 文件名。
Push-Location $Product
try {
    Start-Process -FilePath $pyx -ArgumentList @('voice_server.py', '.') -WindowStyle Hidden
    Start-Process -FilePath 'wscript.exe' -ArgumentList @('//B', '//Nologo', 'LingDongWatchdog.vbs') -ErrorAction SilentlyContinue
    Start-Process -FilePath 'wscript.exe' -ArgumentList @('//B', '//Nologo', 'LingDongBar.vbs') -ErrorAction SilentlyContinue
} finally {
    Pop-Location
}
Say "      OK（模型加载约 10 秒）"

Write-Host ""
Write-Host "================ 安装完成 ================"
Write-Host "版本     : 灵动输入法 2.9.8（完整版）"
Write-Host "主程序   : $Product"
Write-Host "组件目录 : $DEST"
Write-Host "DLL 版本 : $((Get-Item $dll64).VersionInfo.FileVersion)"
