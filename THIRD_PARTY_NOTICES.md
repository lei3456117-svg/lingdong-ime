# 第三方开源组件与模型声明（Third-Party Notices）

灵动输入法（Lingdong Input Method）自研源码与构建脚本以 **GNU General Public License v3.0（GPL-3.0）** 开源发布，完整许可文本见根目录 [LICENSE](LICENSE)。

`Copyright (C) 2026 @lei3456117-svg (https://github.com/lei3456117-svg | https://x.com/Jonworklei)`

本仓库公开发布 macOS `v2.3.84` 与 Windows `v2.9.8` 自研源码（`source-python/`、`source-swift/`、`source-windows/`、`tools/`）、产品介绍页、使用说明、第三方开源协议声明以及 GitHub Releases 中的 macOS / Windows 安装包。

灵动输入法安装包内集成的以下第三方开源项目、词库与预训练模型各自遵循其上游原始协议，不包含在单一版权归属内，亦不由本项目的 GPL-3.0 重新授权；再分发安装包时，请一并保留对应的版权声明与许可文本。

| 组件 / 模型 | 用途 | 上游仓库 / 模型卡 | 许可协议 |
|---|---|---|---|
| **Rime / librime** | macOS 拼音输入法引擎 | https://github.com/rime/librime | `BSD-3-Clause` |
| **雾凇拼音（rime-ice）** | 简体拼音方案与词库（macOS / Windows 共用词库来源） | https://github.com/iDvel/rime-ice | `GPL-3.0`（全文见根目录 [LICENSE](LICENSE)） |
| **sherpa-onnx** | 本地语音推理运行时 | https://github.com/k2-fsa/sherpa-onnx | `Apache-2.0` |
| **Zipformer（icefall）** | 流式语音预览模型框架 | https://github.com/k2-fsa/icefall | `Apache-2.0`（预训练权重以对应模型卡为准） |
| **SenseVoice** | 整句语音识别定稿模型 | https://github.com/QwenAudio/SenseVoice | 源码 `MIT`；官方 `SenseVoiceSmall` 权重遵循 *FunASR Model Open Source License Agreement v1.1* |
| **Silero VAD** | 语音活动检测 | https://github.com/snakers4/silero-vad | `MIT` |
| **3D-Speaker** | 本机声纹比对模型 | https://github.com/modelscope/3D-Speaker | `Apache-2.0` |
| **Qwen2.5-0.5B-Instruct** | 可选本地文本润色模型 | https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct | `Apache-2.0` |
| **llama.cpp / llama-cpp-python** | 本地 GGUF 文本润色推理运行时 | https://github.com/abetlen/llama-cpp-python | `MIT` |
| **Inno Setup** | Windows 安装包打包引擎 | https://jrsoftware.org/isinfo.php | `Inno Setup License` |

## 说明

1. 本仓库根目录 [LICENSE](LICENSE) 中的 `GPL-3.0` 仅适用于本项目的自研源码与构建脚本；随包分发的第三方组件及预训练模型权重（如 `SenseVoiceSmall` 的 *FunASR Model Open Source License Agreement v1.1*、`Qwen2.5-0.5B-Instruct` 的 `Apache-2.0` 等）各自受其上游协议约束。
2. 本文件仅记录第三方开源协议归属，不替代各上游项目的完整 `LICENSE` / 模型卡条款。
3. 本仓库与公开发布的 `.pkg` / `.exe` 安装包均不包含任何个人声纹档案、输入历史、本机私有词库或签名私钥。
