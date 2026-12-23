# 灵动输入法（Lingdong Input Method）

灵动是一款面向 **macOS** 与 **Windows** 的离线输入法，将 **拼音输入** 与 **本地大模型语音听写** 集成在同一个输入框中。按住语音键说话（macOS 默认右 Command / 右 Option，Windows 默认右 Alt）、松手定稿，支持本地声纹抗干扰过滤与可选的本地 Qwen 文本润色，断网可用。

- **在线展示与交互演示页**：https://lei3456117-svg.github.io/lingdong-ime/
- **安装包下载（macOS v2.3.85）**：https://github.com/lei3456117-svg/lingdong-ime/releases/tag/v2.3.85
- **安装包下载（Windows v2.9.8）**：https://github.com/lei3456117-svg/lingdong-ime/releases/tag/win-v2.9.8

> 本仓库以 **GNU GPL-3.0** 协议开源 **灵动输入法 macOS（当前仓库源码 `v2.3.84`，`v2.3.85` 源码待同步）** 与 **Windows v2.9.8** 自研源码与构建脚本，并提供产品展示页、使用说明、第三方开源协议声明以及双端安装包下载。

## 下载

- macOS 前往 [Releases · v2.3.85](https://github.com/lei3456117-svg/lingdong-ime/releases/tag/v2.3.85) 下载对应芯片的安装包
- Windows 前往 [Releases · win-v2.9.8](https://github.com/lei3456117-svg/lingdong-ime/releases/tag/win-v2.9.8) 下载一键安装器

| 平台 / 架构 | 文件名 | 大小 | SHA-256 | 状态 |
|---|---|---|---|---|
| macOS Apple Silicon（M 系列） | `LingdongInputMethod-2.3.85-macOS-arm64.pkg` | 930.4 MiB | `6d9919b54a801986a7c15860765908732fc0cf7551a48695e9735ae5d4762c6c` | macOS 14.0+；已在本机装机验证（未在外部 26.5.1 机器复测） |
| macOS Intel（x86_64） | `LingdongInputMethod-2.3.85-macOS-x86_64.pkg` | 898.0 MiB | `38cab0b6944d733fae5d67ebd089bd24a2fd185e98ed1d30a37d8dd1524b97f3` | 测试包，macOS 13.0+（2017+ Intel Mac；仅过 Rosetta 包内测试，未上 Intel 真机 / macOS 13 实测） |
| Windows 10 / 11（64 位，含 x64 + x86 宿主） | `LingDongIME-2.9.8-setup.exe` | 881.6 MiB | `b546a4eca9a65c5e8732f345bca97b370fa394f257565b45060ea39b487a2296` | Win11 实机构建签名与自检通过（待全新 Win10/11 机器复测） |

## 安装方法（macOS）

1. 下载与你 Mac 芯片匹配的 `.pkg` 安装包并双击安装（应用本体为本地自签 `Lingdong Local Codesign`，`.pkg` 外层未签名且未做 Apple 公证；若系统拦截，可在「系统设置 → 隐私与安全性」中点击允许打开）。
2. 打开「系统设置 → 键盘 → 文本输入 → 编辑」，添加「灵动输入法」，然后从顶部菜单栏输入法菜单中切换选用。
3. 首次使用语音听写与跨应用上屏时，按提示授予麦克风权限与辅助功能权限。

## 安装方法（Windows）

1. 下载并双击 `LingDongIME-2.9.8-setup.exe`（需管理员权限；安装包为自签名证书，若弹出 SmartScreen「Windows 已保护你的电脑」，点击「更多信息 → 仍要运行」）。
2. 安装器自动注册 64 位 + 32 位 TSF 输入法组件、部署本地模型与词库并启动底部悬浮条和语音服务（约 30 秒，**无需重启电脑**；已打开的旧窗口关闭重开即可生效）。
3. 按 `Win + 空格` 或 `Ctrl + Shift` 切换至「灵动拼音」，等待约 10 秒本地模型加载后即可按住 **右 Alt** 说话（可在底部悬浮条 🔧 设置中自定义快捷键）。老版本（2.9.4+）可直接双击新版覆盖升级，保留设置与声纹。

## 仓库文件说明

- [index.html](index.html)：产品交互演示与功能介绍网页（可在浏览器离线打开，内置短句、连续听写、声纹与拼音演示）。
- [灵动输入法-产品介绍.md](灵动输入法-产品介绍.md)：完整产品功能与按键说明。
- [release-notes-2.3.85.md](release-notes-2.3.85.md) / [release-notes-2.9.8-windows.md](release-notes-2.9.8-windows.md)：macOS 与 Windows 版本发布说明（历史 macOS 说明见 [release-notes-2.3.84.md](release-notes-2.3.84.md)）。
- `source-python/`：macOS Python 识别、纠错、声纹过滤与更新检查后台源码（GPL-3.0）。
- `source-swift/`：macOS 原生输入法外壳（InputMethodKit）、Rime 桥接与候选窗源码（GPL-3.0）。
- `source-windows/`：Windows 原生系统级输入法（C++ TSF）、语音服务、桌面粒子球、悬浮条、设置界面与 Inno Setup 安装脚本源码（GPL-3.0）。
- `tools/`：macOS 构建、打包、冒烟与回归测试脚本（GPL-3.0）。
- [LICENSE](LICENSE)：本仓库自研源码与构建脚本许可协议（GNU GPL-3.0）。
- [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)：随包集成的第三方开源引擎、词库与预训练模型的协议归属声明。

## 开源协议与适用边界

- **自研源码与构建脚本（GPL-3.0）**：本仓库内的 macOS（`v2.3.84`）与 Windows（`v2.9.8`）自研源码（`source-python/`、`source-swift/`、`source-windows/`、`tools/`）以 [GNU General Public License v3.0（GPL-3.0）](LICENSE) 开源发布。基于本仓库的修改或再分发须保留原作者署名，并继续按 GPL-3.0 公开对应源码。
- **第三方组件与预训练模型边界**：安装包内集成的第三方开源库、词库与预训练模型权重（例如 `librime` 为 BSD-3-Clause、`rime-ice` 为 GPL-3.0、`SenseVoiceSmall` 权重遵循 FunASR Model Open Source License Agreement v1.1、`Qwen2.5-0.5B-Instruct` 为 Apache-2.0 等）各自遵循其上游原协议，不由本项目的 GPL-3.0 重新授权，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 隐私与安全声明

- 语音识别、声纹比对与可选文本润色均在本地离线执行，无需云端语音 API。
- macOS 版唯一的联网行为是「检查更新」：在菜单中手动点击，或启动后及每天一次静默查询 GitHub 公开 Releases API 读取最新版本号（见应用菜单栏「🔄 检查更新…」）；不上传任何本机数据（声纹、词库、输入历史），也不自动下载或静默安装。Windows 版全程本地离线运行。
- 本仓库与 `.pkg` / `.exe` 安装包均不包含任何个人声纹档案、输入历史、本机私有词库或开发者签名私钥。

## 联系方式

- GitHub: [@lei3456117-svg](https://github.com/lei3456117-svg)
- X (Twitter): [@Jonworklei](https://x.com/Jonworklei)
