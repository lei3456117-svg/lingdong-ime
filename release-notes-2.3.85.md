## macOS v2.3.85 安装包

本版仅发布 macOS v2.3.85 双架构安装包；Windows 最新版仍为 [win-v2.9.8](https://github.com/lei3456117-svg/lingdong-ime/releases/tag/win-v2.9.8)。

### 本版更新

- **修复衍生单字词库权重过高抢占常用字候选**：`tools/derive_single_chars.py` 中 `DEFAULT_WEIGHT` 由 `200000` 下调为 `10`，并更新 `derived_single.dict.yaml` 版本标记为 `"2"`（1,074 条衍生单字权重统一为 `10`），避免生僻衍生字排在常用字（如 `yi` 下的「遗 / 益 / 宜 / 椅 / 仪」等）之前；字库更新后 `librime` 启动时自动重建用户目录 `lingdong_ice.table.bin`。
- **补齐 `PageUp` / `PageDown`（`Fn+上` / `Fn+下`）候选翻页键映射**：在 `LingdongInputController.swift` 中新增 `keyCode 116 -> 0xff55` 与 `keyCode 121 -> 0xff56`。
- **保留 v2.3.84 全部系统兼容性与安全稳定性修复**：
  - Apple Silicon（arm64）最低支持 **macOS 14.0**（159 个 Mach-O 最高 `minos = 14.0`）；
  - Intel（x86_64）最低支持 **macOS 13.0**（2017+ Intel Mac；使用官方 `rime/librime 1.17.0` 通用包单架构 `librime.1.dylib`，`minos = 10.15`，87 个 Mach-O 最高 `minos = 13.0`）；
  - 包含 v2.3.83 / v2.3.84 的焦点与密码框校验、组合键取消丢弃语义、IPC 私有目录与 token 鉴权、`commit` 超时查证及源码/runtime 一致性校验等修复。

### 安装包与校验（SHA-256）

| 架构 | 文件名 | 大小 | SHA-256 | 说明 |
|---|---|---|---|---|
| Apple Silicon（M 系列） | `LingdongInputMethod-2.3.85-macOS-arm64.pkg` | 930.4 MiB | `6d9919b54a801986a7c15860765908732fc0cf7551a48695e9735ae5d4762c6c` | macOS 14.0+；已在本机装机验证（离线验包、minos 扫描、包内自检、冒烟与实机输入通过；未在外部 macOS 26.5.1 机器复测） |
| Intel（x86_64） | `LingdongInputMethod-2.3.85-macOS-x86_64.pkg` | 898.0 MiB | `38cab0b6944d733fae5d67ebd089bd24a2fd185e98ed1d30a37d8dd1524b97f3` | 测试包，macOS 13.0+（2017+ Intel Mac；仅通过 Rosetta 包内测试，未上 Intel 真机 / macOS 13 实测） |

### 安装说明

1. 双击运行对应芯片的 `.pkg` 安装包（应用本体为本地自签 `Lingdong Local Codesign`，`.pkg` 外层未签名且未做 Apple 公证；若系统拦截提示未知开发者，请在「系统设置 → 隐私与安全性」中点击允许打开）。
2. 安装完成后，在「系统设置 → 键盘 → 文本输入 → 编辑」中添加「灵动输入法」，并从菜单栏输入法菜单选中。
3. 首次使用语音听写与跨应用上屏时，按系统提示授予麦克风和辅助功能权限。

### 说明

- 仓库 `source-python/`、`source-swift/`、`tools/` 当前停留在 `v2.3.84`，`v2.3.85` 对应源码改动尚未同步至本公开仓库（既有公开源码按 `GNU GPL-3.0` 发布，见根目录 [`LICENSE`](https://github.com/lei3456117-svg/lingdong-ime/blob/main/LICENSE)）。
- 随包集成的第三方开源组件与预训练模型权重各自遵循其上游原始协议，不由本项目的 GPL-3.0 重新授权，详见仓库根目录 [`THIRD_PARTY_NOTICES.md`](https://github.com/lei3456117-svg/lingdong-ime/blob/main/THIRD_PARTY_NOTICES.md)。
