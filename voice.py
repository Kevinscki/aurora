"""Speech-to-text (sherpa-onnx + Silero VAD), live mic session, and the text filter for TTS.
Everything here loads lazily and fails soft: if sherpa-onnx or a model is missing, Aurora
still starts and /voice/status reports what is unavailable."""
import asyncio, io, json, logging, os, time, wave
from pathlib import Path
from threading import Lock

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None
try:
    import sherpa_onnx
except Exception:
    sherpa_onnx = None

log = logging.getLogger("aurora.voice")
if not log.handlers:  # so each live segment shows up in the journal (nothing else configures logging)
    log.addHandler(logging.StreamHandler())
    log.setLevel(logging.INFO)

MODEL_DIR = Path(os.getenv("AURORA_MODELS") or Path.home() / ".local/share/aurora/models").expanduser()
SAMPLE_RATE = 16000
STT_KIND = os.getenv("SHERPA_KIND", "parakeet_tdt")  # parakeet_tdt | nemo_ctc
PARAKEET_DIR = Path(os.getenv("PARAKEET_DIR", MODEL_DIR / "parakeet"))
SHERPA_MODEL = os.getenv("SHERPA_MODEL", str(MODEL_DIR / "sherpa/model.int8.onnx"))
SHERPA_TOKENS = os.getenv("SHERPA_TOKENS", str(MODEL_DIR / "sherpa/tokens.txt"))
VAD_MODEL = os.getenv("VAD_MODEL", str(MODEL_DIR / "silero_vad.onnx"))
ASR_THREADS = int(os.getenv("ASR_THREADS", "4"))
WHISPER_DIR = Path(os.getenv("WHISPER_STT_DIR", MODEL_DIR / "stt"))

# Speech recognition modes offered in Settings. "english" is the fast recognizer chosen by SHERPA_KIND;
# the others are Whisper small models in sherpa-onnx format, one folder each under WHISPER_DIR.
STT_MODES = {
    "english":      {"label": "parakeet(english)"},
    "swahili":      {"label": "whisper-swahili-small(swahili)", "dir": "swahili", "language": "sw"},
    "swanglish":    {"label": "ASR-Swahili-Small(swa-nglish)", "dir": "swanglish", "language": "sw"},
    "multilingual": {"label": "whisper-small(multilingual)", "dir": "multilingual", "language": ""},
}
WHISPER_FILES = ("encoder.int8.onnx", "decoder.int8.onnx", "tokens.txt")
WHISPER_MAX_SECONDS = 19  # one Whisper pass; leaves room for the padding below inside its 30 s window


def mode_available(mode: str) -> bool:
    spec = STT_MODES.get(mode)
    if spec is None:
        return False
    return "dir" not in spec or all((WHISPER_DIR / spec["dir"] / n).is_file() for n in WHISPER_FILES)


def split_for_whisper(samples):
    """Pieces of at most WHISPER_MAX_SECONDS, cut at the quietest moment of each piece's last 5 seconds."""
    limit, window, step = WHISPER_MAX_SECONDS * SAMPLE_RATE, 5 * SAMPLE_RATE, SAMPLE_RATE // 10
    while samples.size > limit:
        tail = samples[limit - window:limit]
        quietest = min(range(0, window, step), key=lambda i: float(np.abs(tail[i:i + step]).mean()))
        cut = limit - window + quietest + step // 2
        yield samples[:cut]
        samples = samples[cut:]
        if samples.size < SAMPLE_RATE // 2:  # a leftover sliver makes Whisper invent repeated words
            return
    yield samples


def cut_loop(text: str) -> str:
    """Whisper, given noise or unclear audio, can repeat a word or short phrase until it runs out of room
    ("kwa kwa kwa ..."). Cut the text where such a loop starts; drop it all if almost nothing came before."""
    words = text.split()
    key = [w.strip(".,!?;:").lower() for w in words]
    for i in range(len(words)):
        for n in range(1, 7):
            repeats = 1
            while key[i + repeats * n:i + (repeats + 1) * n] == key[i:i + n]:
                repeats += 1
            if repeats >= 4:
                return " ".join(words[:i]) if i >= 3 else ""
    return text


def has_speech(samples) -> bool:
    """Whether Silero VAD hears any speech. True when VAD is unavailable."""
    try:
        vad = make_vad(0.5, 30.0)
        for i in range(0, samples.size - samples.size % 512, 512):
            vad.accept_waveform(samples[i:i + 512])
            if vad.is_speech_detected() or not vad.empty():
                return True
        vad.flush()
        return not vad.empty()
    except Exception:
        return True


class SpeechEngine:
    def __init__(self):
        self.recognizer = None
        self.mode = "english"  # the mode of the loaded recognizer
        self.error = ""
        self.loading = True
        self._lock = Lock()

    @property
    def ready(self):
        return self.recognizer is not None

    def load(self, mode: str = "english"):
        """Blocking (a few seconds). Run in a thread. Replaces the recognizer when the mode changes; the old
        one keeps working until the new one is ready."""
        with self._lock:
            if mode not in STT_MODES:
                mode = "english"
            if self.ready and self.mode == mode:
                return
            self.loading, self.error = True, ""
            try:
                if sherpa_onnx is None or np is None:
                    raise RuntimeError("sherpa-onnx or numpy is not installed in Aurora's Python environment")
                spec = STT_MODES[mode]
                if "dir" in spec:
                    d = WHISPER_DIR / spec["dir"]
                    if not mode_available(mode):
                        raise FileNotFoundError(f"Whisper model files missing in {d}")
                    recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(
                        encoder=str(d / "encoder.int8.onnx"), decoder=str(d / "decoder.int8.onnx"),
                        tokens=str(d / "tokens.txt"), language=spec["language"], task="transcribe",
                        num_threads=ASR_THREADS)
                elif STT_KIND == "parakeet_tdt":
                    d = PARAKEET_DIR
                    files = [d / n for n in ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt")]
                    missing = [str(p) for p in files if not p.is_file()]
                    if missing:
                        raise FileNotFoundError("Parakeet model file missing: " + ", ".join(missing))
                    recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
                        encoder=str(d / "encoder.int8.onnx"), decoder=str(d / "decoder.int8.onnx"),
                        joiner=str(d / "joiner.int8.onnx"), tokens=str(d / "tokens.txt"),
                        num_threads=ASR_THREADS, sample_rate=SAMPLE_RATE, feature_dim=80,
                        decoding_method="greedy_search", model_type="nemo_transducer")
                elif STT_KIND == "nemo_ctc":
                    missing = [p for p in (Path(SHERPA_MODEL), Path(SHERPA_TOKENS)) if not p.is_file()]
                    if missing:
                        raise FileNotFoundError("NeMo model file missing: " + ", ".join(map(str, missing)))
                    recognizer = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
                        model=SHERPA_MODEL, tokens=SHERPA_TOKENS, num_threads=ASR_THREADS, debug=False)
                else:
                    raise ValueError(f"Unknown SHERPA_KIND '{STT_KIND}'")
                self.recognizer, self.mode = recognizer, mode
                log.info("Speech engine loaded (%s)", mode)
            except Exception as e:
                log.exception("Failed to load speech engine")
                self.recognizer, self.mode, self.error = None, mode, str(e)[:300]
            finally:
                self.loading = False

    def transcribe(self, samples):
        """Blocking. float32 mono @16kHz in [-1, 1]. Call via a thread. Raises if recognition fails."""
        recognizer, mode = self.recognizer, self.mode  # a mode switch must not change them mid-way
        if recognizer is None or samples.size == 0:
            return ""
        whisper = "dir" in STT_MODES[mode]
        if whisper and not has_speech(samples):  # Whisper invents text for silence and noise
            return ""
        try:
            texts = []
            for piece in (split_for_whisper(samples) if whisper else (samples,)):
                if whisper:
                    # sherpa-onnx caps Whisper's output by audio length (about 6 tokens a second), which cuts
                    # Swahili sentences off. Trailing silence raises the cap.
                    silence = max(3 * SAMPLE_RATE, piece.size // 2)
                    piece = np.concatenate([piece, np.zeros(silence, dtype=np.float32)])
                stream = recognizer.create_stream()
                stream.accept_waveform(SAMPLE_RATE, piece)
                recognizer.decode_stream(stream)
                text = stream.result.text.strip()
                texts.append(cut_loop(text) if whisper else text)
            return " ".join(t for t in texts if t)
        except Exception:
            log.exception("Transcription error")
            raise


speech = SpeechEngine()


def pcm16_to_float(b: bytes):
    if len(b) % 2:
        b = b[:-1]
    return np.frombuffer(b, dtype=np.int16).astype(np.float32) / 32768.0


def decode_audio_upload(data: bytes):
    """WAV (any rate/channels, 16-bit) or raw PCM16 @16kHz mono."""
    if data[:4] != b"RIFF":
        return pcm16_to_float(data)
    with wave.open(io.BytesIO(data), "rb") as wf:
        ch, width, rate = wf.getnchannels(), wf.getsampwidth(), wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    if width != 2:
        raise ValueError("Only 16-bit WAV is supported")
    s = pcm16_to_float(frames)
    if ch > 1:
        s = s.reshape(-1, ch).mean(axis=1)
    if rate != SAMPLE_RATE:
        n = int(len(s) * SAMPLE_RATE / rate)
        s = np.interp(np.linspace(0, len(s) - 1, n), np.arange(len(s)), s).astype(np.float32)
    return s


def decode_audio_file(path, max_seconds: float):
    """Any format ffmpeg reads -> float32 mono @16kHz, cut at max_seconds. Returns (samples, was_cut)."""
    import shutil, subprocess
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is not installed")
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-t", str(max_seconds + 1),
                        "-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-"],
                       capture_output=True, timeout=max(120, max_seconds))
    if r.returncode != 0:
        raise RuntimeError("ffmpeg could not decode it: " + r.stderr.decode(errors="replace").strip()[-200:])
    samples = pcm16_to_float(r.stdout)
    cut = samples.size > max_seconds * SAMPLE_RATE
    return samples[: int(max_seconds * SAMPLE_RATE)], cut


def transcribe_samples(samples) -> str:
    """Blocking. Long audio is split at pauses with Silero VAD (fixed 25 s chunks if VAD is unavailable),
    because the recognizer is meant for utterances, not hour-long streams."""
    try:
        vad, window, segments = make_vad(0.6, 25.0), 512, []
        for i in range(0, samples.size - samples.size % window, window):
            vad.accept_waveform(samples[i:i + window])
            while not vad.empty():
                segments.append(np.array(vad.front.samples, dtype=np.float32)); vad.pop()
        vad.flush()
        while not vad.empty():
            segments.append(np.array(vad.front.samples, dtype=np.float32)); vad.pop()
    except Exception:
        step = 25 * SAMPLE_RATE
        segments = [samples[i:i + step] for i in range(0, samples.size, step)]
    texts = []
    for s in segments:
        try:
            texts.append(speech.transcribe(s))
        except Exception:  # already logged; keep the rest of the recording
            pass
    return " ".join(t for t in texts if t).strip()


def make_vad(silence_seconds: float = 2.5, max_speech_seconds: float = 45.0):
    if sherpa_onnx is None:
        raise RuntimeError("sherpa-onnx is not installed")
    if not Path(VAD_MODEL).is_file():
        raise FileNotFoundError(f"Silero VAD model is missing: {VAD_MODEL}")
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = VAD_MODEL
    cfg.silero_vad.threshold = 0.5
    # Give speakers room to hesitate, search for a word, or speak quietly.  The
    # old 0.5 second endpoint made live mode submit mid-sentence.
    cfg.silero_vad.min_silence_duration = silence_seconds
    cfg.silero_vad.min_speech_duration = 0.25
    cfg.silero_vad.max_speech_duration = max_speech_seconds
    cfg.silero_vad.window_size = 512
    cfg.sample_rate = SAMPLE_RATE
    cfg.num_threads = 1
    # The ring buffer must be able to hold the whole allowed utterance plus its
    # trailing silence; otherwise a long, valid sentence can be clipped first.
    buffer_seconds = max(30.0, max_speech_seconds + silence_seconds + 5.0)
    return sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=buffer_seconds)


async def run_live(ws, silence_seconds: float = 2.5, max_speech_seconds: float = 45.0):
    """/ws/live_audio: raw PCM16 mono @16kHz in; {"type": "speech"|"final"|"error"} out.
    Silero VAD cuts speech segments, each finished segment is transcribed once."""
    await ws.accept()
    if not speech.ready:
        await ws.send_text(json.dumps({"type": "error", "text": speech.error or "Speech engine not ready"}))
        await ws.close(code=1011)
        return
    try:
        vad = make_vad(silence_seconds, max_speech_seconds)
    except Exception as e:
        log.exception("VAD init failed")
        await ws.send_text(json.dumps({"type": "error", "text": f"VAD init failed: {e}"}))
        await ws.close(code=1011)
        return

    pending, speaking, window = np.zeros(0, dtype=np.float32), False, 512
    heard, limit = 0, int(max_speech_seconds * SAMPLE_RATE)  # samples since the current utterance began
    try:
        while True:
            samples = pcm16_to_float(await ws.receive_bytes())
            if samples.size == 0:
                continue
            pending = np.concatenate([pending, samples])
            while pending.size >= window:
                vad.accept_waveform(pending[:window])
                pending = pending[window:]
                heard = heard + window if vad.is_speech_detected() else 0
                if heard >= limit:  # background talk or noise can keep VAD open: send what we have
                    vad.flush()
                    heard = 0
            now = vad.is_speech_detected()
            if now != speaking:
                speaking = now
                await ws.send_text(json.dumps({"type": "speech", "active": speaking}))
            while not vad.empty():
                seg = np.array(vad.front.samples, dtype=np.float32)
                vad.pop()
                # Whisper modes take about as long as the speech itself, so tell the UI we're working
                await ws.send_text(json.dumps({"type": "transcribing", "active": True}))
                started, failure = time.monotonic(), ""
                try:
                    text = await asyncio.to_thread(speech.transcribe, seg)
                except Exception as e:
                    text, failure = "", f"Transcription failed: {type(e).__name__}: {str(e)[:200]}"
                log.info("Live segment %.1fs, transcribed in %.1fs: %r", seg.size / SAMPLE_RATE,
                         time.monotonic() - started, text)
                await ws.send_text(json.dumps({"type": "transcribing", "active": False}))
                if text:
                    await ws.send_text(json.dumps({"type": "final", "text": text}))
                else:
                    await ws.send_text(json.dumps({"type": "notice", "text": failure or "Didn't catch that"}))
    except Exception as e:  # WebSocketDisconnect included
        if type(e).__name__ != "WebSocketDisconnect":
            log.exception("live_audio error")
            try:
                await ws.send_text(json.dumps({"type": "error", 
                                               "text": f"Live speech failed: {type(e).__name__}: {str(e)[:200]}"}))
            except Exception:
                pass


class TTSFilter:
    """Stateful filter for streamed text going to TTS: drops fenced code blocks (any language,
    including ```remember) and XML tool calls (<tool_call>, <function_calls>, <function=...>), handles
    markers split across chunks, strips markdown noise."""
    FENCE = "```"
    PAIRS = {"```": "```", "<tool_call>": "</tool_call>", "<function_calls>": "</function_calls>",
             "<tool_use>": "</tool_use>", "<function=": "</function>"}
    LONGEST = max(map(len, [*PAIRS, *PAIRS.values()]))

    def __init__(self, announce: str = ""):
        self.in_code, self.buf, self.announce = False, "", announce
        self.close = ""  # the marker that ends the current skipped block

    @staticmethod
    def _clean(t: str) -> str:
        return (t.replace("*", "").replace("`", "").replace("#", "")
                 .replace("/", " slash ").replace("\\", " backslash "))

    def _held(self, markers) -> int:
        """Length of a trailing piece that may be the start of a marker: kept for the next chunk."""
        for n in range(min(len(self.buf), self.LONGEST), 0, -1):
            if any(m.startswith(self.buf[-n:]) for m in markers):
                return n
        return 0

    def feed(self, chunk: str) -> str:
        self.buf += chunk
        out = []
        while True:
            if self.in_code:
                i = self.buf.find(self.close)
                if i == -1:
                    break
                self.buf, self.in_code = self.buf[i + len(self.close):], False
                continue
            hits = [(i, m) for m in self.PAIRS if (i := self.buf.find(m)) != -1]
            if not hits:
                break
            i, m = min(hits)
            out.append(self.buf[:i])
            self.buf, self.in_code, self.close = self.buf[i + len(m):], True, self.PAIRS[m]
            if self.announce:
                out.append(f" {self.announce} ")
        keep = self._held([self.close] if self.in_code else self.PAIRS)
        safe, self.buf = (self.buf[:-keep], self.buf[-keep:]) if keep else (self.buf, "")
        if not self.in_code:
            out.append(safe)
        return self._clean("".join(out))

    def flush(self) -> str:
        tail, self.buf = self.buf, ""
        return "" if self.in_code else self._clean(tail)
