# Aurora architecture

A local desktop assistant: Electron + React UI, FastAPI backend, any OpenAI-compatible LLM.

| Part | One line | Doc |
|---|---|---|
| Chat + agent loop | LLM replies; `bash`/`python`/`tool` blocks run and their output goes back to the model | [agent.md](agent.md) |
| Context | system prompt + skills + memory + MCP tool list + attachments + camera readings | [agent.md](agent.md) |
| Memory + skills | `remember` / `skill` blocks saved by the model, editable in the UI | [memory.md](memory.md) |
| Tools (MCP) | Aurora's own MCP client: stdio, HTTP, SSE servers from `mcp.json` | [tools.md](tools.md) |
| Safety | risky Bash/Python held for review; catastrophic commands never run | [safety.md](safety.md) |
| Voice | Piper speaks, sherpa-onnx (Parakeet) listens, Silero VAD ends utterances | [voice.md](voice.md) |
| Vision | local service: camera watch, small image-model descriptions, MCP tools | [vision.md](vision.md) |
| Faces | buffalo_l (ONNX) embeddings + local gallery; verdicts guide the model | [faces.md](faces.md) |
| Attachments | upload, drag-and-drop; path fallback when upload fails | [attachments.md](attachments.md) |
| Settings | where each setting lives and what it changes | [settings.md](settings.md) |

## Processes

| Process | Port | Started by |
|---|---|---|
| Electron window | — | `npm start` / `aurora.service` |
| Backend (`backend.py`) | 8765 | Electron |
| Vision service (`vision/`) | 8791 | backend, at startup |
| Vision model (`llama-server`) | 8790 | vision service, on first image; stops after 10 idle min |

Children get SIGTERM when their parent dies, so nothing is left behind.

## Planned

- Person memory layers (`person_set` / `unset`) and the `[swap]` privacy filter.
- Compact tool: conversation → short notes.
- Wake word + action keywords (sherpa-onnx keyword spotter).
- OCR (PP-OCRv5), detection + tracking, CLIP tags: placeholders in `vision/service.py`.
