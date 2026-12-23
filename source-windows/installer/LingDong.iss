; 灵动输入法 2.9.8 安装包（Inno Setup 6）
; 用法：ISCC.exe LingDong.iss
; 产物：..\output\LingDongIME-2.9.8-setup.exe

#define AppName "灵动输入法"
#define AppVer "2.9.8"
#define SrcDir "..\LingDongIME-2.9.8-full"

[Setup]
AppId={{8E2C4B71-3F5A-4C2D-9A61-7D3E5B0C9A14}
AppName={#AppName}
AppVersion={#AppVer}
AppVerName={#AppName} {#AppVer}
; 默认装 D 盘（有 D 盘时），否则退回系统盘的 Program Files；
; 向导里可以自己改路径，升级时沿用上次选的目录
DefaultDirName={code:DefDir}
DisableDirPage=no
UsePreviousAppDir=yes
DirExistsWarning=yes
DefaultGroupName=灵动输入法
DisableProgramGroupPage=yes
PrivilegesRequired=admin
OutputDir=..\output
OutputBaseFilename=LingDongIME-2.9.8-setup
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName={#AppName} {#AppVer}
UninstallDisplayIcon={app}\glossyorb.ico
SetupLogging=yes

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Files]
; 主程序：整个产品目录铺到 {app}
; 不加 ignoreversion：Inno 会先比时间戳，没变的文件直接跳过。
; 原因是 Pythons 的 pkgs\*.pyd 一旦被进程占用，删旧换新就会「拒绝访问」并让安装回滚
; （实测 2.9.6 覆盖安装因此失败，exit=5）。只有真变了的文件才需要被替换。
Source: "{#SrcDir}\app\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs; Excludes: "glossyorb.ico"
; 图标是静态资源、永不变；用 onlyifdoesntexist，安装时不再尝试删除它
; （设置窗/资源管理器可能正拿着句柄，删就会 sharing violation → 整包回滚）
Source: "{#SrcDir}\app\glossyorb.ico"; DestDir: "{app}"; Flags: onlyifdoesntexist
; 输入法组件（DLL/词库/服务）先放临时目录，由 register.ps1 部署到 %LOCALAPPDATA%\LingDongTSF
Source: "{#SrcDir}\files\*"; DestDir: "{tmp}\ldfiles"; Flags: ignoreversion
; 说明书与一键诊断工具随包落地，用户随时能看/能跑
Source: "{#SrcDir}\说明文档.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\诊断\一键诊断.bat"; DestDir: "{app}"; Flags: ignoreversion
; 语音"能识别但没字"时的自救工具（提权重启语音服务）
Source: "..\诊断\重启语音服务.bat"; DestDir: "{app}"; Flags: ignoreversion
Source: "register.ps1"; DestDir: "{tmp}"; Flags: ignoreversion
Source: "LingDong.cer"; DestDir: "{tmp}"; Flags: ignoreversion

[Run]
; 信任本安装包的签名证书（自签名：装进本机受信任根与受信任发布者，之后不再提示"未知发布者"）
Filename: "{sys}\certutil.exe"; Parameters: "-addstore -f Root ""{tmp}\LingDong.cer"""; Flags: runhidden; StatusMsg: "正在信任发布者证书..."
Filename: "{sys}\certutil.exe"; Parameters: "-addstore -f TrustedPublisher ""{tmp}\LingDong.cer"""; Flags: runhidden
; 注册 TIP / regsvr32 / 语言列表 / 自启 / 启动服务（安装器已是管理员，直接跑）
Filename: "powershell.exe"; \
  Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{tmp}\register.ps1"" -Product ""{app}"" -Files ""{tmp}\ldfiles"""; \
  StatusMsg: "正在注册输入法、词库与语音服务（约 30 秒）..."; \
  Flags: waituntilterminated runhidden

[UninstallRun]
Filename: "{sys}\certutil.exe"; Parameters: "-delstore Root 1F0773897E1F63481A2BD6A9CF9A5DC9E4AE285B"; Flags: runhidden; RunOnceId: "DelCertRoot"
Filename: "{sys}\certutil.exe"; Parameters: "-delstore TrustedPublisher 1F0773897E1F63481A2BD6A9CF9A5DC9E4AE285B"; Flags: runhidden; RunOnceId: "DelCertPub"
Filename: "regsvr32.exe"; Parameters: "/u /s ""{localappdata}\LingDongTSF\lingdong_tsf.dll"""; Flags: runhidden; RunOnceId: "UnregX64"
Filename: "{syswow64}\regsvr32.exe"; Parameters: "/u /s ""{localappdata}\LingDongTSF\lingdong_tsf_x86.dll"""; Flags: runhidden; RunOnceId: "UnregX86"

[UninstallDelete]
Type: files; Name: "{localappdata}\LingDongTSF\lingdong_tsf.dll"
Type: files; Name: "{localappdata}\LingDongTSF\lingdong_tsf_x86.dll"
Type: files; Name: "{localappdata}\LingDongTSF\ld_dict.bin"
Type: files; Name: "{localappdata}\LingDongTSF\english_words.txt"

[Code]
// 默认安装目录：D 盘存在就用 D:\Program Files\灵动（老用户习惯），
// 否则用系统盘的 Program Files，避免没有 D 盘的机器一进来就报错。
function DefDir(Param: String): String;
begin
  if DirExists('D:\') then
    Result := 'D:\Program Files\灵动'
  else
    Result := ExpandConstant('{autopf}\灵动');
end;


// 安装前先关掉我们自己的常驻进程，否则 python.exe / ps1 被占用会覆盖失败
procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
begin
  if CurStep = ssInstall then
  begin
    // 清场。两个坑都踩过，写法是验证过的：
    //  1) 不能调 {tmp} 里的脚本——ssInstall 阶段 [Files] 还没解开，{tmp}\x.ps1 不存在，Exec 静默失败；
    //  2) 不能只杀 voice_server——看护脚本 LingDongWatchdog 会在安装途中把服务拉回来，
    //     于是 pkgs\*.pyd 一直被占用，Inno 删不掉就「拒绝访问」并整包回滚（实测 exit=5）。
    // 顺序：看护/壳脚本 -> 主进程 -> 按端口 47821 兜底 -> 循环确认端口真的释放。
    // 结束后写 %TEMP%\ld_prekill.log，用来确认这一步到底有没有跑。
    // 清场（关键）：必须内联、且用 -EncodedCommand 传入。
    // 明文源见同目录 prekill.ps1（改动后用 [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes(...)) 重新编码）。
    // 用 -Command 加双引号会在 Inno 转义时被吃掉一层，PowerShell 里 $d/$_ 提前展开 → 整条命令失效
    //（实测：安装日志里 prekill 一次都没执行，numpy 的 .pyd 仍被占用 → exit=5 回滚）。
    // 不能只杀 voice_server：看护脚本 LingDongWatchdog 会在安装途中把它拉回来。
    Exec('powershell.exe', '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -EncodedCommand CgAkAEUAcgByAG8AcgBBAGMAdABpAG8AbgBQAHIAZQBmAGUAcgBlAG4AYwBlACAAPQAgACcAUwBpAGwAZQBuAHQAbAB5AEMAbwBuAHQAaQBuAHUAZQAnAAoAJABkAGUAYQBkAGwAaQBuAGUAIAA9ACAAKABHAGUAdAAtAEQAYQB0AGUAKQAuAEEAZABkAFMAZQBjAG8AbgBkAHMAKAAzADAAKQAKACQAcgBvAHUAbgBkACAAPQAgADAACgAkAG4AYQBtAGUAcwAgAD0AIAAnAEwAaQBuAGcARABvAG4AZwBXAGEAdABjAGgAZABvAGcAfABMAGkAbgBnAEQAbwBuAGcAQgBhAHIAfABMAGkAbgBnAEQAbwBuAGcARABvAGMAawB8AEwAaQBuAGcARABvAG4AZwBUAHIAYQB5AHwATABpAG4AZwBEAG8AbgBnAFMAZQB0AHQAaQBuAGcAcwB8AHYAbwBpAGMAZQBfAHMAZQByAHYAZQByACcACgBkAG8AIAB7AAoAIAAgACAAIAAkAHIAbwB1AG4AZAArACsACgAgACAAIAAgACMAIABIUUBnC3ekYi8A81gagSxnGv+DW+xOGk8oV4lbxYgUkC1OimLti/OXDWehUsli3lZlZwz//Fv0gSAAcABrAGcAcwBcACoALgBwAHkAZAAgAABO9HariGBTKHUKACAAIAAgACAARwBlAHQALQBDAGkAbQBJAG4AcwB0AGEAbgBjAGUAIABXAGkAbgAzADIAXwBQAHIAbwBjAGUAcwBzACAAfAAKACAAIAAgACAAIAAgACAAIABXAGgAZQByAGUALQBPAGIAagBlAGMAdAAgAHsAIAAkAF8ALgBDAG8AbQBtAGEAbgBkAEwAaQBuAGUAIAAtAGEAbgBkACAAKAAkAF8ALgBDAG8AbQBtAGEAbgBkAEwAaQBuAGUAIAAtAG0AYQB0AGMAaAAgACQAbgBhAG0AZQBzACkAIAB9ACAAfAAKACAAIAAgACAAIAAgACAAIABGAG8AcgBFAGEAYwBoAC0ATwBiAGoAZQBjAHQAIAB7ACAAUwB0AG8AcAAtAFAAcgBvAGMAZQBzAHMAIAAtAEkAZAAgACQAXwAuAFAAcgBvAGMAZQBzAHMASQBkACAALQBGAG8AcgBjAGUAIAAtAEUAcgByAG8AcgBBAGMAdABpAG8AbgAgAFMAaQBsAGUAbgB0AGwAeQBDAG8AbgB0AGkAbgB1AGUAIAB9AAoAIAAgACAAIAAjACAAjVEJY+9641NcUZVeCP99VOROTIj7iw1OMFL2ZS9VAE7vU2CXhHaeUtVsCf8KACAAIAAgACAARwBlAHQALQBOAGUAdABUAEMAUABDAG8AbgBuAGUAYwB0AGkAbwBuACAALQBMAG8AYwBhAGwAUABvAHIAdAAgADQANwA4ADIAMQAgAC0AUwB0AGEAdABlACAATABpAHMAdABlAG4AIAAtAEUAcgByAG8AcgBBAGMAdABpAG8AbgAgAFMAaQBsAGUAbgB0AGwAeQBDAG8AbgB0AGkAbgB1AGUAIAB8AAoAIAAgACAAIAAgACAAIAAgAEYAbwByAEUAYQBjAGgALQBPAGIAagBlAGMAdAAgAHsAIABTAHQAbwBwAC0AUAByAG8AYwBlAHMAcwAgAC0ASQBkACAAJABfAC4ATwB3AG4AaQBuAGcAUAByAG8AYwBlAHMAcwAgAC0ARgBvAHIAYwBlACAALQBFAHIAcgBvAHIAQQBjAHQAaQBvAG4AIABTAGkAbABlAG4AdABsAHkAQwBvAG4AdABpAG4AdQBlACAAfQAKACAAIAAgACAAUwB0AGEAcgB0AC0AUwBsAGUAZQBwACAALQBNAGkAbABsAGkAcwBlAGMAbwBuAGQAcwAgADMAMAAwAAoAIAAgACAAIAAkAHAAbwByAHQAIAA9ACAARwBlAHQALQBOAGUAdABUAEMAUABDAG8AbgBuAGUAYwB0AGkAbwBuACAALQBMAG8AYwBhAGwAUABvAHIAdAAgADQANwA4ADIAMQAgAC0AUwB0AGEAdABlACAATABpAHMAdABlAG4AIAAtAEUAcgByAG8AcgBBAGMAdABpAG8AbgAgAFMAaQBsAGUAbgB0AGwAeQBDAG8AbgB0AGkAbgB1AGUACgAgACAAIAAgACMAIADlTk1S6lMLd+9641Ma/76Lbn+Xei8ArGBubWFn8l3PfgCQ+lFGT4dl9k7lU8Rn2I+hbMqRPmUM/0kAbgBuAG8AIAC7UyBSIAAuAGkAYwBvAC8ALgBwAHkAZAAgADFcnmQKACAAIAAgACAAIwAgACIAYgBlAGkAbgBnACAAdQBzAGUAZAAgACgAMwAyACkAIgAgAJIhIAB0ZQVT3lbabgj/nltLbSAAMgAwADIANgAtADEAMgAtADEAMwAgADIAMgA6ADMANwAgAOBWZGsxWSWNCf8CMAoAIAAgACAAIAAkAGwAZQBmAHQAIAA9ACAAQAAoAEcAZQB0AC0AQwBpAG0ASQBuAHMAdABhAG4AYwBlACAAVwBpAG4AMwAyAF8AUAByAG8AYwBlAHMAcwAgAHwAIABXAGgAZQByAGUALQBPAGIAagBlAGMAdAAgAHsAIAAkAF8ALgBDAG8AbQBtAGEAbgBkAEwAaQBuAGUAIAAtAGEAbgBkACAAKAAkAF8ALgBDAG8AbQBtAGEAbgBkAEwAaQBuAGUAIAAtAG0AYQB0AGMAaAAgACQAbgBhAG0AZQBzACkAIAB9ACkACgB9ACAAdwBoAGkAbABlACAAKAAoACQAcABvAHIAdAAgAC0AbwByACAAJABsAGUAZgB0AC4AQwBvAHUAbgB0ACAALQBnAHQAIAAwACkAIAAtAGEAbgBkACAAKABHAGUAdAAtAEQAYQB0AGUAKQAgAC0AbAB0ACAAJABkAGUAYQBkAGwAaQBuAGUAKQAKAFMAdABhAHIAdAAtAFMAbABlAGUAcAAgAC0ATQBpAGwAbABpAHMAZQBjAG8AbgBkAHMAIAA2ADAAMAAgACAAIAAjACAAqYsAZw5UAE55YuVTxGdzUe2VCgAKACQAbABvAGcAIAA9ACAASgBvAGkAbgAtAFAAYQB0AGgAIAAkAGUAbgB2ADoAVABFAE0AUAAgACcAbABkAF8AcAByAGUAawBpAGwAbAAuAGwAbwBnACcACgAoACIAcAByAGUAawBpAGwAbAAgAHsAMAB9ACAAcgBvAHUAbgBkAHMAPQB7ADEAfQAgAHAAbwByAHQAXwBhAGwAaQB2AGUAPQB7ADIAfQAgAGwAZQBmAHQAPQB7ADMAfQAiACAALQBmACAAKABHAGUAdAAtAEQAYQB0AGUAIAAtAEYAbwByAG0AYQB0ACAAJwBIAEgAOgBtAG0AOgBzAHMAJwApACwAIAAkAHIAbwB1AG4AZAAsACAAWwBiAG8AbwBsAF0AJABwAG8AcgB0ACwAIAAkAGwAZQBmAHQALgBDAG8AdQBuAHQAKQAgAHwACgAgACAAIAAgAFMAZQB0AC0AQwBvAG4AdABlAG4AdAAgACQAbABvAGcAIAAtAEUAbgBjAG8AZABpAG4AZwAgAFUAVABGADgACgA=',
      '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
end;
