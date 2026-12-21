# Voice

- **Speak (TTS)**: Piper ONNX voices, streamed word by word as the reply arrives (`voice_streaming.py`).
- **Voices**: every `.onnx` with a matching `.onnx.json` in `AURORA_MODELS`; picked in Settings.
- **Listen (STT)**: sherpa-onnx, Parakeet TDT by default (`SHERPA_KIND=nemo_ctc` for NeMo CTC).
- **Voice activation**: Silero VAD detects speech end; *Live listening pause before send* sets the silence.
- **Modes**: Live (hands-free, VAD) or Record (push to talk).
- **Audio files**: attached audio is transcribed with the same recognizer, split at pauses.
- **Expand**: voice messages do not open Aurora unless *Open Aurora by itself* is on (Controls).

## Planned

- **Wake word** + action keywords ("stop", "camera off") via the sherpa-onnx keyword spotter, before VAD.
