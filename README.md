# 灵动输入法（Lingdong Input Method）

灵动是一款面向 macOS 的离线输入法，将 **Rime 拼音输入** 与 **本地大模型语音听写** 集成在同一个输入框中。按住右 Command 说话、松手定稿，支持本地声纹抗干扰过滤与可选的本地 Qwen 文本润色，断网可用。

- **在线展示与交互演示页**：https://lei3456117-svg.github.io/lingdong-ime/
- **安装包下载（macOS v2.3.73）**：https://github.com/lei3456117-svg/lingdong-ime/releases/tag/v2.3.73

> 本仓库提供产品展示页、使用说明、第三方开源组件协议声明以及 **macOS v2.3.73** 双架构安装包下载；核心应用源码暂不随本仓库公开。

## 下载（v2.3.73）

前往 [Releases · v2.3.73](https://github.com/lei3456117-svg/lingdong-ime/releases/tag/v2.3.73) 下载对应芯片的安装包：

| 平台 / 架构 | 文件名 | 大小 | SHA-256 | 状态 |
|---|---|---|---|---|
| macOS Apple Silicon（M 系列） | `LingdongInputMethod-2.3.73-macOS-arm64.pkg` | 929.9 MiB | `077ddeea22789edd74ed2c449cbbdeebe68dcbace2bc95a094058d85be589e8b` | 已实机装机验证 |
| macOS Intel（x86_64） | `LingdongInputMethod-2.3.73-macOS-x86_64.pkg` | 898.8 MiB | `e5213d8ac21edd8e9cfcee77c6ad263affd0ad4fdaf37683baf77af68a229ebb` | 测试包（Rosetta 冒烟通过，待 Intel 真机验收） |
| Windows | — | — | — | 待更新（暂留空） |

## 安装方法（macOS）

1. 下载与你 Mac 芯片匹配的 `.pkg` 安装包并双击安装（应用本体已完成本地签名，`.pkg` 外层未做 Apple 公证；若系统拦截，可在「系统设置 → 隐私与安全性」中点击允许打开）。
2. 打开「系统设置 → 键盘 → 文本输入 → 编辑」，添加「灵动输入法」，然后从顶部菜单栏输入法菜单中切换选用。
3. 首次使用语音听写与跨应用上屏时，按提示授予麦克风权限与辅助功能权限。

## 仓库文件说明

- [index.html](index.html)：产品交互演示与功能介绍网页（可在浏览器离线打开，内置短句、连续听写、声纹与拼音演示）。
- [灵动输入法-产品介绍.md](灵动输入法-产品介绍.md)：完整产品功能与按键说明。
- [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 与 [LICENSES/GPL-3.0.txt](LICENSES/GPL-3.0.txt)：集成第三方开源引擎、词库与模型的协议声明。

## 隐私与安全声明

- 语音识别、声纹比对与可选文本润色均在本地离线执行，无需云端语音 API。
- 本仓库与 `.pkg` 安装包不包含任何个人声纹档案、输入历史、本机私有词库或开发者签名证书。

## 联系方式

- GitHub: [@lei3456117-svg](https://github.com/lei3456117-svg)
- X (Twitter): [@Jonworklei](https://x.com/Jonworklei)
