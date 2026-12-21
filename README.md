# Aurora

A local desktop AI assistant for Linux: React/Electron interface, FastAPI backend, and any
OpenAI-compatible or Ollama language model. Optional local voice (Piper, sherpa-onnx), camera
vision, and MCP tools.

Nothing is preconfigured: no model, no API key, no voice, no tools. Short design notes are in
[`docs/`](docs/README.md).

> **Read this first.** Aurora runs the model's Bash, Python and tool calls **automatically** by
> default; only commands matching a list of risky patterns wait for your approval. That list cannot
> catch everything. To approve every run yourself, switch off the bolt button. The backend on
> `127.0.0.1:8765` has no authentication, so do not expose it to a network.

## Prerequisites

| Need | Version / detail | Does `install.sh` handle it? |
| --- | --- | --- |
| Linux with a graphical desktop | x86_64 or arm64, glibc 2.28+ | No |
| X11, or Wayland with XWayland | Electron is started with `--ozone-platform=x11` | No |
| Node.js and npm | **Node 22.12 or newer** (Electron requires it) | Yes: downloads a private copy if yours is older or missing |
| Python | 3.10 to 3.14, with `venv` (voice and vision libraries do not support newer yet) | Yes on apt and dnf; other distributions may need it by hand |
| Electron system libraries | GTK 3, NSS, GBM, ALSA, AT-SPI, CUPS, XSS | Yes on apt, dnf, pacman, zypper (needs sudo) |
| `curl`, `tar`, `xz` | | Yes on the same distributions |
| Internet access | nodejs.org, registry.npmjs.org, github.com, pypi.org | No |
| A language model server | llama.cpp, Ollama, LM Studio, or a hosted API | No |
| About 2 GB of free disk | more for voice and vision models | No |

Optional programs, installed on a best-effort basis: `ffmpeg` (audio and video attachments),
`tesseract` (OCR), `pandoc` and `pdftotext` (document attachments), `xprop` (KDE blur), a word
list in `/usr/share/dict` (mixed-language speech), and `llama-server` for camera vision
(not installed by the script).

Debian, Ubuntu and derivatives have had the most attention. The package lists for other
distributions are untested. If your distribution is not listed, install the rows above by hand
and run `./install.sh --no-system-packages`.

### npm notes (the usual Electron failures)

- **Do not use `sudo npm`** or run the installer with `sudo`. It leaves root-owned files in the
  project and in `~/.npm`. To repair: `sudo chown -R "$USER" ~/.npm ~/.cache/electron .`
- **Old distribution Node** (`apt install nodejs`) is usually too old for Electron. The installer
  notices this and uses its own copy in `~/.local/share/aurora/node`; your system Node is untouched.
- **`electron` installed but "Electron failed to install correctly"**: the program itself is a
  separate download from GitHub. The installer fetches it explicitly. By hand:
  `cd electron && node node_modules/electron/install.js`.
- **Proxy or blocked GitHub**: set `HTTPS_PROXY` and `ELECTRON_GET_USE_PROXY=1`, or point
  `ELECTRON_MIRROR` at a mirror, then run the installer again.
- **`NODE_ENV=production`, `ignore-scripts=true`** in your shell or `.npmrc` break plain
  `npm install` (no Vite, no build scripts). The installer overrides both.

## Install

```bash
git clone https://github.com/Kevinscki/aurora.git
cd aurora
./install.sh            # add --service to also start Aurora at login
./run.sh
```

The installer creates a Python environment in `.venv`, installs the npm packages, downloads
Electron, builds the interface, and copies `env.example` to `~/.config/aurora/env`. It is safe to
run again, and running it again is the first thing to try when something is broken.

| Option | Effect |
| --- | --- |
| `--service` | Start Aurora at login with a systemd user service |
| `--minimal` | Skip the voice and vision Python packages |
| `--no-system-packages` | Never use sudo or the package manager |

## Start at login

```bash
./install.sh --service
systemctl --user status aurora.service
journalctl --user -u aurora.service -f
./electron/systemd/uninstall.sh          # remove it again
```

This needs a desktop that activates systemd's `graphical-session.target` (GNOME and KDE Plasma
do). Some window managers do not; add `run.sh` to their autostart list instead.

## Configure a language model

Open **Settings** in Aurora and configure these fields:

1. **Model server address** — the base URL of the model server.
2. **Server type** — `OpenAI-compatible` or `Ollama`.
3. **API key** — required by most hosted providers; normally blank for local
   servers.
4. **Model name** — the exact model ID exposed by the server.
5. Select **Test connection**, choose a returned model, then select
   **Save settings**.

The test requests the server's model-list endpoint. A server may still work if
it does not provide a list: type its model ID manually.

### Endpoint examples

| Server | Server type | Model server address | Model name |
| --- | --- | --- | --- |
| llama.cpp | OpenAI-compatible | `http://127.0.0.1:8080` | Optional when the server has one loaded model |
| LM Studio | OpenAI-compatible | `http://127.0.0.1:1234/v1` | Exact loaded model ID |
| Ollama | Ollama | `http://127.0.0.1:11434` | Exact Ollama tag, such as `name:tag` |
| OpenAI | OpenAI-compatible | `https://api.openai.com/v1` | A chat-capable model ID available to the API key |
| OpenRouter | OpenAI-compatible | `https://openrouter.ai/api/v1` | Provider/model ID returned by the endpoint |
| Groq | OpenAI-compatible | `https://api.groq.com` | Model ID returned by the endpoint |
| Gemini OpenAI compatibility | OpenAI-compatible | `https://generativelanguage.googleapis.com/v1beta/openai` | Model ID returned by the endpoint |

For an OpenAI-compatible server, Aurora accepts any of these URL forms:

- A server root such as `http://127.0.0.1:8080`. Aurora adds `/v1`.
- A versioned base such as `https://host.example/v1`.
- An OpenAI compatibility base ending in `/openai`.
- A complete URL ending in `/chat/completions`.

Aurora calls `/v1/models` and `/v1/chat/completions` where appropriate. Ollama
uses `/api/tags` and `/api/chat` instead.

### Which LLM model type should I use?

Use a **text chat or instruction model** that supports multi-message chat.
Aurora sends `system`, `user`, and `assistant` messages and consumes a streamed
response.

- OpenAI-compatible models must support streamed Chat Completions.
- Ollama models must support its chat API.
- Reasoning models may expose reasoning text separately; Aurora understands
  common `reasoning` and `reasoning_content` fields.
- Embedding-only, image-generation, reranking, and base completion models are
  not suitable.
- Aurora currently sends text, not image or audio input, to the LLM.

The **Thinking** setting can be Off, Auto, or Always. For local
OpenAI-compatible servers, Aurora sends llama.cpp's
`chat_template_kwargs.enable_thinking`. For Ollama it sends `think`. Hosted
providers receive neither provider-specific field.

Temperature and top-p are in **Controls**. Choose the server-default option if
a hosted reasoning model rejects sampling parameters.

### API keys and environment variables

The UI stores a saved API key in `~/.config/aurora/settings.json`, sets the file
mode to `0600`, and never returns the key to the frontend. You may provide
configuration through environment variables instead:

| Variable | Purpose | Default |
| --- | --- | --- |
| `LLM_URL` | Model server address | `http://127.0.0.1:8080` |
| `OLLAMA_URL` | Fallback server address when `LLM_URL` is unset | — |
| `LLM_API` | `openai` or `ollama` | `openai` |
| `LLM_API_KEY` | Hosted-provider API key | — |
| `OPENAI_API_KEY` | Fallback API key | — |
| `AURORA_MODEL` | Model ID | — |
| `MODEL_NAME` | Fallback model ID | — |

Put these in `~/.config/aurora/env`. Saved UI settings take precedence after they have been written.

## Configuration

Settings live in two places, both outside the repository:

- **In the app** (Settings and Controls): model server, API key, model, voice, behavior.
- **`~/.config/aurora/env`**: paths and environment variables, read by Electron at startup. See
  [`env.example`](env.example) for the full list. Restart Aurora after editing it. If you run the
  backend by hand, load it first: `set -a; . ~/.config/aurora/env; set +a` (use full paths or
  `$HOME` there, not `~`).

## Text-to-speech

Aurora speaks with local **Piper** voices. A voice is two files in the models folder
(`~/.local/share/aurora/models`, or `AURORA_MODELS`):

```bash
mkdir -p ~/.local/share/aurora/models && cd ~/.local/share/aurora/models
base=https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium
curl -LO $base/en_US-lessac-medium.onnx
curl -LO $base/en_US-lessac-medium.onnx.json
```

Restart Aurora and pick the voice in Settings. Check each voice's licence before using it.

## Speech-to-text

Recognition is local, with **sherpa-onnx**. Live listening also needs the Silero VAD model:

```bash
cd ~/.local/share/aurora/models
rel=https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models
curl -LO $rel/silero_vad.onnx
curl -L $rel/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8.tar.bz2 | tar -xj
mv sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8 parakeet
```

- **Other folder**: set `PARAKEET_DIR` (must hold `encoder.int8.onnx`, `decoder.int8.onnx`,
  `joiner.int8.onnx`, `tokens.txt`) and `VAD_MODEL`.
- **NeMo CTC**: `SHERPA_KIND=nemo_ctc`, `SHERPA_MODEL`, `SHERPA_TOKENS`.
- **Whisper modes** (Swahili, mixed, multilingual): one sherpa-onnx int8 Whisper model per folder,
  in `stt/swahili`, `stt/swanglish` and `stt/multilingual` under the models folder (or
  `WHISPER_STT_DIR`), each with `encoder.int8.onnx`, `decoder.int8.onnx`, `tokens.txt`.

Missing models only disable the matching controls; Aurora still starts.

## Camera and vision (optional)

The backend starts a local vision service (`vision/`, port 8791). Describing images needs
llama.cpp's `llama-server` (on `PATH`, or `LLAMA_SERVER`) and an image model: a folder holding one
model `.gguf` and its `mmproj*.gguf`, under `~/.local/share/aurora/models/vision/<name>/`
(or `VISION_MODELS_DIR`). Small models such as LFM2-VL-450M work on a CPU. To use a server you
already run, set `VLM_URL` and `VLM_MODEL`.

Face recognition is off by default. To enable it, put a model in Immich's layout in
`<vision models>/onnx/<name>/{detection,recognition}/model.onnx` and pick it in Settings. Check the
model's licence (buffalo_l is non-commercial). See [docs/faces.md](docs/faces.md).

## Tools (MCP)

No tool servers are configured. Add them in the Tools tab, or in `~/.config/aurora/mcp.json`:

```json
{
  "mcpServers": {
    "vision": { "url": "http://127.0.0.1:8791/mcp" },
    "media": { "command": "/path/to/aurora/.venv/bin/python", "args": ["/path/to/aurora/media_mcp.py"] }
  }
}
```

`vision` gives the model the camera, image and OCR tools. `media` (`media_mcp.py`) adds
transcription and video frames; it needs the voice and vision packages and `ffmpeg`. Only add
servers you trust: with auto-run on, their tools run without asking.

## Files Aurora writes

| Path | Contents |
| --- | --- |
| `~/.config/aurora/env` | Local paths and environment variables |
| `~/.config/aurora/settings.json` | Model, keys (mode 0600), voice, behavior |
| `~/.config/aurora/mcp.json` | MCP server definitions |
| `~/.config/aurora/skills.json` | Saved prompt skills |
| `~/.local/share/aurora/` | History, memories, faces, models, logs |

## Troubleshooting

- **Window stays empty or "backend did not start"**: run `./run.sh` in a terminal and read the
  Python error. Running `./install.sh` again repairs the environment.
- **Black box around the window**: your compositor does not support transparency; raise
  Controls → Window transparency to 100%.
- **Logs**: `journalctl --user -u aurora.service` and `~/.local/share/aurora/vision.log`.

## Common connection errors

- **Could not reach that address** — the URL, port, server process, or network
  connection is wrong.
- **401** — the API key was rejected.
- **403** — the key does not have access to the requested service or model.
- **404** — the base URL or model name is wrong.
- **429** — the hosted account is rate-limited or out of credit.
- **Connected but no models found** — type the exact model ID manually and
  save; some compatible servers do not implement model listing.
