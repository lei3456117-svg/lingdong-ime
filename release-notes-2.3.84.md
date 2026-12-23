## macOS v2.3.84 安装包

本版仅发布 macOS v2.3.84 双架构安装包；Windows 最新版仍为 [win-v2.9.8](https://github.com/lei3456117-svg/lingdong-ime/releases/tag/win-v2.9.8)。

### 本版更新

- **最低系统版本改为 macOS 14.0（修复旧包误含 macOS 27.0 动态库）**：此前 Apple Silicon 安装包配置声明 `LSMinimumSystemVersion = 12.0`，但内置了要求 `macOS 27.0` 的 `librime`/`opencc` 及 `llama`/`ggml` 动态库，导致较旧 macOS 系统无法正常加载输入法。本版将 Apple Silicon 最低支持版本设为 **macOS 14.0**（arm64 全部 159 个 Mach-O 最高 `minos = 14.0`）；Intel（x86_64）最低支持版本改为 **macOS 13.0**（改用官方 `rime/librime 1.17.0` 通用包单架构 `librime.1.dylib`，`minos = 10.15`，移除 7 个 Homebrew 依赖库，87 个 Mach-O 最高 `minos = 13.0`），并在打包脚本中按架构接入 `scan_minos.py` 门禁。
- **包含 v2.3.83 及 P0 安全/稳定性修复**（v2.3.83 未单独发布）：
  - 组合键取消统一走会话丢弃语义，禁止误定稿上屏；
  - 定稿与重试前核对焦点锚点、目标应用及密码框状态，焦点读取失败不再放行，发送上屏前再核一次密码框；
  - `commit` 超时按结果未知查证，不再盲目兜底重发；
  - 控制器路由分级比较并按应用隔离中英文态，隔离定稿与解码线程异常；
  - IPC 迁移至用户私有目录并补齐同用户校验、随机 token 鉴权、鉴权成功后保留同包后续按键、串行整帧写队列；
  - 出包前用当前源码重编 daemon 并通过 `inspect_payload` 校验源码与 `.so` 一致。
- 包含 v2.3.82 及之前版本的全部特性（系统原生候选窗跟光标、退格自学习护栏、托管 XPC 面板语音上屏、检查更新、本地声纹抗干扰、本地 Qwen 润色等）。

### 安装包与校验（SHA-256）

| 架构 | 文件名 | 大小 | SHA-256 | 说明 |
|---|---|---|---|---|
| Apple Silicon（M 系列） | `LingdongInputMethod-2.3.84-macOS-arm64.pkg` | 930.4 MiB | `c39753be1cdd98f8b07e7b59b968e7874569431bf108ec6fe20387604d6e2a55` | macOS 14.0+；已通过离线验包、minos 扫描、包内自检与冒烟测试（**未在本机装机**，待 macOS 26.5.1 / 14+ 实机复测） |
| Intel（x86_64） | `LingdongInputMethod-2.3.84-macOS-x86_64.pkg` | 898.0 MiB | `651afdf9d8d2cbeb0a8f47a17a5971b47da88846a4d795fb93e54e43a2776d87` | 测试包，macOS 13.0+（2017+ Intel Mac；仅通过 Rosetta 包内测试，未上 Intel 真机 / macOS 13 实测） |

### 安装说明

1. 双击运行对应芯片的 `.pkg` 安装包（应用本体为本地自签 `Lingdong Local Codesign`，`.pkg` 外层未签名且未做 Apple 公证；若系统拦截提示未知开发者，请在「系统设置 → 隐私与安全性」中点击允许打开）。
2. 安装完成后，在「系统设置 → 键盘 → 文本输入 → 编辑」中添加「灵动输入法」，并从菜单栏输入法菜单选中。
3. 首次使用语音听写与跨应用上屏时，按系统提示授予麦克风和辅助功能权限。

### 说明

- 仓库 `source-python/`、`source-swift/`、`tools/` 已同步至 `v2.3.84` 对应自研源码与构建脚本（`GNU GPL-3.0`，见根目录 [`LICENSE`](https://github.com/lei3456117-svg/lingdong-ime/blob/main/LICENSE)）。
- 随包集成的第三方开源组件与预训练模型权重各自遵循其上游原始协议，不由本项目的 GPL-3.0 重新授权，详见仓库根目录 [`THIRD_PARTY_NOTICES.md`](https://github.com/lei3456117-svg/lingdong-ime/blob/main/THIRD_PARTY_NOTICES.md)。
