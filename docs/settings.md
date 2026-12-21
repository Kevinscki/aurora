# Settings

| Where | Setting | Does |
|---|---|---|
| Settings | Model server address | dropdown of servers used before; typing a new one adds it on save |
| Settings | API key | remembered per server; never sent back to the UI |
| Settings | Token limit for context | up to 1,000,000 |
| Settings | Vision model | any `$VISION_MODELS_DIR/<name>/` with a model `.gguf` + `mmproj` |
| Settings | Face recognition model | Off, or `$VISION_MODELS_DIR/onnx/<name>/` (Immich layout) |
| Settings | Camera checks per second | watch rate for the camera button |
| Controls | Auto-run | bolt; per-kind switches; hold risky commands |
| Controls | Open Aurora by itself | off by default; typed messages always open it |
| Controls | Temperature, top-p, transparency | live |

- **Files**: `~/.config/aurora/settings.json` (0600), `mcp.json`, `skills.json`; history in `~/.local/share/aurora/history.db`.
- **Precedence**: saved settings beat environment variables.
- **Vision env**: `VISION_*`, `VLM_*`, `FACE_*` variables at the top of `vision/service.py` and `vision/faces.py`.
- **Copy**: every message (hover), thinking, code block, XML tool call (call, result, as written), and Console run (code, output) has a Copy button; right-click on selected text gives Copy / Select all (Cut / Paste in inputs). In the app, copying goes through Electron's clipboard (`aurora:copy`).
