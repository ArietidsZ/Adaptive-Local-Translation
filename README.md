# OBS 实时中文字幕

> **已停止开发并归档（2026-12-02）**  
> 本项目基于 Windows/Python + `auto-gptq` + `HY-MT1.5-1.8B-GPTQ-Int4`，依赖栈偏重且维护成本高，已被更成熟、持续维护的开源方案覆盖，因此停止后续开发（不再升级至 HY-MT3）并将仓库归档，仅保留历史代码与离线契约测试作为参考。
>
> **推荐替代开源项目**：
> - **OBS 原生本地语音识别与实时字幕插件**：[`royshil/obs-localvocal`](https://github.com/royshil/obs-localvocal)（原生 C++ OBS 音频滤镜，内置 `whisper.cpp` + Silero VAD + 本地翻译，无需 Python/CUDA 扩展编译）。
> - **Windows 系统音频实时翻译（可直连本地 Hy-MT3）**：[`SakiRinn/LiveCaptions-Translator`](https://github.com/SakiRinn/LiveCaptions-Translator)，可对接本地 OpenAI 兼容服务端（例如使用 `llama-server` / Ollama 运行 Apache-2.0 协议、支持 102 种语言的 [`tencent/Hy-MT3-1.8B-GGUF`](https://huggingface.co/tencent/Hy-MT3-1.8B-GGUF)）。
> - **通用本地流式 ASR 与实时翻译服务**：[`QuentinFuxa/WhisperLiveKit`](https://github.com/QuentinFuxa/WhisperLiveKit)。

---

实时捕获系统音频 → 语音识别 → 中文翻译 → OBS 字幕显示。
专为 **Windows + NVIDIA GPU** 优化。

## 依赖

- Windows 10/11
- NVIDIA GPU + CUDA 12.x
- OBS Studio 28+ (内置 WebSocket v5)
- Python 3.11+

## 安装

```bash
set BUILD_CUDA_EXT=0 && python -m pip install -r requirements.txt
```

说明：
- `requirements.txt` 已锁定为当前最新且相互兼容的一组版本。
- `BUILD_CUDA_EXT=0` 用于避免 `auto-gptq` 在 Windows 上强制编译 CUDA 扩展导致安装失败。

## 两种运行模式

### 模式 A：独立运行（推荐调试用）

通过 OBS WebSocket 推送字幕，需先在 OBS 中启用 WebSocket。

```bash
python main.py
```

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--asr-model` | `Qwen/Qwen3-ASR-0.6B` | ASR 模型名称 |
| `--asr-language` | 自动检测 | 源语言（如 `en` / `ja` / `zh`） |
| `--target-lang` | `zh` | 目标语言 |
| `--obs-source` | `subtitle` | OBS 文本源名称 |
| `--obs-password` | (空) | WebSocket 密码 |
| `-v` | off | 调试日志 |

### 模式 B：OBS 插件（推荐生产用）

直接在 OBS 内运行，无需 WebSocket，延迟更低。

1. OBS → **工具** → **脚本**
2. Python 设置 → 配置 Python 安装路径
3. 点击 **+** → 选择 `obs_script.py`
4. 配置参数（模型、语言、文本源名称）
5. 点击 **▶ 启动**

### 模式 C：本地调试面板

浏览器仪表盘通过 WebSocket 连接 `/ws`，前后端共用 `subtitle_runtime` 的 session core，适合在本地联调运行状态、日志和字幕结果。

```bash
python web_server.py --port 8080
```

启动后访问 `http://localhost:8080`，页面会加载 `web/index.html` 并通过共享运行时会话控制启动 / 停止流程。

## OBS 设置

1. **创建文本源**：场景 → 来源 → **+** → 文本 (GDI+)，命名为 `subtitle`
2. **模式 A 额外步骤**：工具 → WebSocket 服务器设置 → 勾选启用

## 架构

共享运行时逻辑已经收敛到 `subtitle_runtime/` 包，入口层只负责组装适配器：

```
subtitle_runtime/
|- domain/        # RuntimeState / RuntimeStatus / SubtitleEvent
|- application/   # session, speech_pipeline, audio_ingress, ports
|- adapters/      # audio / vad / asr / translator / OBS sinks
`- entrypoints/   # cli.py, obs_plugin.py

main.py           # CLI 入口，走 WebSocket 推送字幕到 OBS
obs_script.py     # OBS 脚本入口，直接通过 obspython 更新文本源
pipeline.py       # 兼容旧调用路径的轻量包装
engine.py         # 兼容旧运行时状态导入路径
```

数据流仍然保持不变：

```
系统音频 -> WASAPI Loopback -> Silero VAD -> Qwen3-ASR-0.6B -> HY-MT1.5 翻译 -> OBS 字幕
```

### Model-loading settings

The dashboard and Python `Config` share `model_cache_dir`, `offline_only`, and
`translation_trust_remote_code`. Partial dashboard updates preserve audio/OBS
settings. Invalid setting types are rejected without replacing the configuration.
Remote model code is disabled by default; enable it only for code you have reviewed.

Qwen ASR resolves a complete Hugging Face snapshot before loading because its
0.0.6 wrapper does not forward cache/offline arguments to the processor. In offline
mode the snapshot must already exist, or loading fails without an online retry.
In offline mode, both translation loaders likewise receive the resolved local
path: Transformers 4.57.6 may otherwise query Hub metadata for large tokenizers
such as HY-MT despite `local_files_only=True`. Both use the same trust policy.
Online first load can download model files; the offline tests do not download or
execute models and are not GPU, audio-device, or OBS acceptance evidence.

Offline startup also bypasses Torch Hub's network path for VAD: it loads a trusted
local `silero_vad.jit` directly (dashboard `vad_model_path`), or the existing
standard Torch Hub cache path. If absent, startup fails instead of fetching it.
The Hugging Face cache directory does not relocate the Torch Hub cache. Online
VAD loading retains the existing Torch Hub behavior; no weights are bundled.

The dashboard binds to `127.0.0.1`, not the LAN. Browser WebSocket control must
use a local Host and matching Origin; cross-origin pages and rebinding Host
names are rejected before connection. Non-browser local clients without Origin
remain supported. This is a local trust boundary, not multi-user authentication;
do not expose the service through a public reverse proxy.

### Dashboard shutdown behavior

Dashboard start, stop, and server cleanup are serialized. Cancelling a client
request does not discard an in-flight audio stop: subsequent lifecycle operations
wait for the same task, and a failed stop retains the session for retry.
On normal server shutdown, the session is stopped and its final subtitle flush is
allowed up to five seconds to finish sending before WebSockets close. This is a
bounded best effort, not a delivery acknowledgement: disconnected or stalled
clients, failed session cleanup, and forced process termination can still lose the
last subtitle. Cleanup retries do not reopen closed client connections.

The OBS script still clears the displayed subtitle on Stop. If capture cleanup
fails, it retains the session and declines Start until a later Stop succeeds;
this avoids starting a second capture over a still-running worker.
