# Vision

- **Service**: `vision/service.py`, one process: MCP at `/mcp` for the model, HTTP for Aurora.
- **Model**: any GGUF image model + mmproj, on its own `llama-server`; with LFM2-VL-450M Q8 about 0.7 s per frame on a 4-core CPU (64 image tokens).
- **Camera**: opened only while a watch or snapshot needs it; grabs constantly, decodes only when asked.
- **Pipeline**: quality → motion gate → faces → describe; still frames skip the model.
- **Readings**: last n (`VISION_KEEP`, 8); a still scene extends one line's time range instead of adding lines.
- **Frames**: last x stored (`VISION_FRAMES`, 40), referred to by id (`f12`).
- **Button**: starts a watch until turned off; live MJPEG preview; readings go with the next user message.

## Tools

- **`use_vision`**: snapshot now (camera, file, URL or data URI), or `mode="watch"` for up to 5 min.
- **`describe_frame`**: ask about a stored frame, optional crop box.
- **`ocr`**: real text via the `tesseract` command (English; set `VISION_OCR_LANG=eng+swa` after `apt install tesseract-ocr-swa`). Small images are enlarged and dark ones inverted first; words under `VISION_OCR_CONF` (35) are dropped. Without tesseract it suggests a crop + `describe_frame`. RapidOCR/PP-OCRv5 can replace it later.
- **`get_events`** / **`stop_watch`**: read the watch; stop the model's own watch (never the user's).

## HTTP (Aurora)

- `POST /watch`, `GET /events`, `GET /preview.mjpeg`, `GET /status`, `GET|POST /config`.

## Placeholders

- `detect`, `track`, `tag`, `read_text` in `vision/service.py`: return nothing until their model is added.
