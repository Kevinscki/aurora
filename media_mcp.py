"""Aurora media tools (MCP over stdio): speech-to-text for audio/video, and frame extraction + description for
video or plain images.

  stt_models()                              the speech recognizers, with the exact labels Settings shows
  stt_probe(path)                           a short excerpt from each recognizer, English first: pick by reading them
  transcribe(path, model, start, end)       full transcript with timestamps, saved to a file (not pasted into context)
  media_info(path)                          kind, duration, fps, frame count
  video_frames(path, at, scene, span, ...)  pick frames by percentage / seconds / frame number / scene change
  describe_frames(frames, prompt)           ask a (separate, better) vision model about those frames

It owns its recognizer (it never touches the one the live microphone uses) and its own vision model client.
Config comes from environment variables in mcp.json:
  MEDIA_VLM_URL, MEDIA_VLM_MODEL, MEDIA_VLM_KEY   an OpenAI-compatible server with an image model
  MEDIA_DIR                                        where frames and transcripts are written
  MEDIA_STT_BUDGET                                 seconds one transcribe call may run (default 420)

Run:  python media_mcp.py
"""
import asyncio, base64, hashlib, json, os, re, shutil, subprocess, sys, time
from collections import OrderedDict
from pathlib import Path

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

sys.path.insert(0, str(Path(__file__).resolve().parent))
import voice as vc  # the same recognizers Aurora uses; we create our own engine instances

env = os.getenv
OUT = Path(env("MEDIA_DIR", str(Path.home() / ".cache/aurora-media")))
(OUT / "frames").mkdir(parents=True, exist_ok=True)
(OUT / "transcripts").mkdir(parents=True, exist_ok=True)
VLM_URL, VLM_MODEL, VLM_KEY = env("MEDIA_VLM_URL", "").rstrip("/"), env("MEDIA_VLM_MODEL", ""), env("MEDIA_VLM_KEY", "")
STT_BUDGET = float(env("MEDIA_STT_BUDGET", "420"))
MAX_FRAMES = 24
FRAME_WIDTH = int(env("MEDIA_FRAME_WIDTH", "768"))

mcp = MCPServer("media", instructions=(
    "Transcribe speech from audio or video, and pick and describe frames from video or images. "
    "Start with media_info(path)."))
READ_ONLY = ToolAnnotations(readOnlyHint=True)


class MediaError(Exception):
    pass


# ---------------- shared helpers ----------------
def _check(path: str) -> Path:
    p = Path(str(path or "").strip().strip("'\"")).expanduser()
    if not p.is_file():
        raise MediaError(f"'{path}' is not an existing file.")
    return p


def _run(cmd: list[str], timeout: float = 120) -> subprocess.CompletedProcess:
    if not shutil.which(cmd[0]):
        raise MediaError(f"{cmd[0]} is not installed")
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise MediaError(f"{cmd[0]} took longer than {timeout:.0f}s")


def probe(p: Path) -> dict:
    r = _run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(p)], 60)
    if r.returncode != 0:
        raise MediaError("ffprobe could not read it: " + r.stderr.decode(errors="replace").strip()[-200:])
    d = json.loads(r.stdout or "{}")
    fmt, streams = d.get("format", {}), d.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    name = fmt.get("format_name", "")
    image = bool(v) and not a and ("image2" in name or name.endswith("_pipe"))
    fps = 0.0
    if v and not image:
        try:
            n, dn = (v.get("avg_frame_rate") or "0/1").split("/")
            fps = float(n) / float(dn) if float(dn) else 0.0
        except ValueError:
            pass
    dur = float(fmt.get("duration") or (v or a or {}).get("duration") or 0)
    return {"kind": "image" if image else "video" if v else "audio" if a else "unknown", "duration": dur, "fps": fps,
            "frames": int(round(dur * fps)) if fps else (1 if image else 0), "has_audio": bool(a),
            "size": f"{v.get('width')}x{v.get('height')}" if v else "", "format": name}


def clock(sec: float) -> str:
    sec = max(0.0, sec)
    h, m, s = int(sec // 3600), int(sec % 3600 // 60), sec % 60
    return f"{h}:{m:02d}:{s:04.1f}" if h else f"{m}:{s:04.1f}"


def excerpt(text: str) -> str:
    """The first sentence, or 20 words, or 500 characters: whichever ends first."""
    out, n = "", 0
    for w in " ".join(text.split()).split(" "):
        if not w:
            continue
        if out and len(out) + 1 + len(w) > 500:
            break
        out, n = (out + " " + w).strip(), n + 1
        if n >= 20 or re.search(r"[.!?][\"')]*$", w):
            break
    return out[:500]


# ---------------- speech to text ----------------
_engine = {"mode": None, "eng": None}  # one recognizer in memory at a time
_stt_lock = asyncio.Lock()             # CPU-bound: one job at a time


def resolve_mode(name: str) -> str | None:
    n = (name or "").strip().casefold()
    if not n:
        return None
    for k, spec in vc.STT_MODES.items():
        if n in (k.casefold(), spec["label"].casefold()):
            return k
    hits = [k for k, spec in vc.STT_MODES.items() if n in spec["label"].casefold() or n in k.casefold()]
    return hits[0] if len(hits) == 1 else None


def get_engine(mode: str):
    if _engine["mode"] != mode:
        _engine.update(mode=None, eng=None)
        eng = vc.SpeechEngine()  # our own instance: Aurora's live recognizer is never touched
        eng.load(mode)
        if not eng.ready:
            raise MediaError(f"Could not load '{vc.STT_MODES[mode]['label']}': {eng.error or 'unknown error'}")
        _engine.update(mode=mode, eng=eng)
    return _engine["eng"]


def decode(p: Path, start: float, seconds: float):
    """Mono 16 kHz float samples of [start, start+seconds) from any audio or video file."""
    cmd = ["ffmpeg", "-nostdin", "-v", "error"] + (["-ss", f"{start:.3f}"] if start > 0 else []) + ["-i", str(p)] \
        + (["-t", f"{seconds:.3f}"] if seconds > 0 else []) + ["-vn", "-f", "s16le", "-ac", "1", "-ar", str(vc.SAMPLE_RATE), "-"]
    r = _run(cmd, 900)
    if r.returncode != 0:
        raise MediaError("ffmpeg could not extract audio: " + r.stderr.decode(errors="replace").strip()[-200:])
    return vc.pcm16_to_float(r.stdout)


def speech_segments(samples):
    """[(start_seconds, samples)] split at pauses; fixed 25 s pieces if the voice detector is unavailable."""
    rate, segs = vc.SAMPLE_RATE, []
    try:
        vad, window = vc.make_vad(0.6, 25.0), 512
        for i in range(0, samples.size - samples.size % window, window):
            vad.accept_waveform(samples[i:i + window])
            while not vad.empty():
                segs.append((vad.front.start / rate, vc.np.array(vad.front.samples, dtype=vc.np.float32))); vad.pop()
        vad.flush()
        while not vad.empty():
            segs.append((vad.front.start / rate, vc.np.array(vad.front.samples, dtype=vc.np.float32))); vad.pop()
    except Exception:
        step = 25 * rate
        segs = [(i / rate, samples[i:i + step]) for i in range(0, samples.size, step)]
    return segs


def run_stt(p: Path, mode: str, start: float, seconds: float, deadline: float):
    """Blocking. Returns ([(t0, t1, text)], stopped_at_seconds or None)."""
    eng = get_engine(mode)
    samples = decode(p, start, seconds)
    out, stopped = [], None
    for t0, seg in speech_segments(samples):
        if time.monotonic() > deadline:
            stopped = start + t0
            break
        try:
            text = eng.transcribe(seg)
        except Exception:
            continue
        if text:
            out.append((start + t0, start + t0 + seg.size / vc.SAMPLE_RATE, text))
    return out, stopped


@mcp.tool(annotations=READ_ONLY, description=(
    "The speech recognizers available for transcribe / stt_probe, with the exact labels shown in Aurora's Settings. "
    "Pass a label or its short key as `model`."))
async def stt_models() -> str:
    rows = [f"- {k}  ({spec['label']})" + ("" if vc.mode_available(k) else "  [files missing]")
            for k, spec in vc.STT_MODES.items()]
    return "Recognizers (key, label):\n" + "\n".join(rows) + (
        "\nEach is tied to a language: parakeet = English only; the Swahili ones = Swahili; whisper-small = many languages "
        "(weaker). If you do not know the language, ask the user; if they will not say, call stt_probe(path).")


@mcp.tool(annotations=READ_ONLY, description=(
    "Language test. Transcribes the first ~30 s of speech of an audio/video file with each recognizer (English first, "
    "then the rest) and returns a short excerpt from each (first sentence, 20 words or 500 characters, whichever ends "
    "first). Read them and choose the recognizer whose text makes sense. `models` narrows it, comma separated. "
    "`start` seconds skips an intro."))
async def stt_probe(path: str, models: str = "", start: float = 0) -> str:
    try:
        p = _check(path)
        wanted = [resolve_mode(m) for m in models.split(",") if m.strip()] or list(vc.STT_MODES)
        if None in wanted:
            return "Error: unknown model in `models`. " + (await stt_models())
        order = [m for m in vc.STT_MODES if m in wanted and vc.mode_available(m)]  # English first, then downwards
        lines = []
        async with _stt_lock:
            for m in order:
                segs, _ = await asyncio.to_thread(run_stt, p, m, float(start), 40.0, time.monotonic() + 90)
                text = excerpt(" ".join(s[2] for s in segs)) if segs else ""
                lines.append(f"- {m} ({vc.STT_MODES[m]['label']}): " + (f"\"{text}\"" if text else "(no speech recognised)"))
        return ("Excerpts, English first. Choose the one that reads as real sentences in one language:\n" + "\n".join(lines)
                + "\nThen call transcribe(path, model=<key>).")
    except MediaError as e:
        return f"Error: {e}"


@mcp.tool(annotations=READ_ONLY, description=(
    "Transcribe speech from an audio or video file (the audio is extracted for you) with the recognizer `model` "
    "(label or key from stt_models). Choose it by language: ask the user, or run stt_probe. start / end in seconds "
    "(0 = whole file). The full transcript with timestamps is saved to a file; you get its path, the length and a short "
    "start, so read parts of the file with sed/grep instead of asking for it all. Long files may stop at a time budget: "
    "the reply says where to continue."))
async def transcribe(path: str, model: str = "", start: float = 0, end: float = 0) -> str:
    try:
        p = _check(path)
        mode = resolve_mode(model)
        if not mode:
            return ("Error: no recognizer chosen. Ask the user which language is spoken. If they cannot or will not say, "
                    "call stt_probe(path).\n" + await stt_models())
        if not vc.mode_available(mode):
            return f"Error: '{vc.STT_MODES[mode]['label']}' is not installed (model files missing)."
        info = await asyncio.to_thread(probe, p)
        if not info["has_audio"] and info["kind"] != "audio":
            return f"Error: {p.name} has no audio track."
        start = max(0.0, float(start or 0))
        seconds = (float(end) - start) if end and float(end) > start else 0.0
        async with _stt_lock:
            t0 = time.monotonic()
            segs, stopped = await asyncio.to_thread(run_stt, p, mode, start, seconds, t0 + STT_BUDGET)
        tag = hashlib.sha1(f"{p}{mode}{start}{end}".encode()).hexdigest()[:6]
        dest = OUT / "transcripts" / f"{p.stem[:40]}-{mode}-{tag}.txt"
        dest.write_text("\n".join(f"[{clock(a)} - {clock(b)}] {t}" for a, b, t in segs) + "\n", encoding="utf-8")
        words = sum(len(t.split()) for _, _, t in segs)
        head = f"{vc.STT_MODES[mode]['label']}: {len(segs)} segments, {words} words, {clock(segs[0][0]) if segs else '-'} to " \
               f"{clock(segs[-1][1]) if segs else '-'}, {time.monotonic() - t0:.0f}s of compute.\nTranscript file: {dest}"
        if stopped is not None:
            head += f"\nStopped at {clock(stopped)} (time budget). Continue with transcribe(path, model, start={stopped:.0f})."
        if not segs:
            return head + "\nNo speech was recognised. Wrong model for the language? Try stt_probe."
        return head + f"\nStart: \"{excerpt(segs[0][2])}\"\nRead more: sed -n '1,40p' '{dest}'  |  grep -i word '{dest}'"
    except MediaError as e:
        return f"Error: {e}"


# ---------------- frames ----------------
FRAMES: OrderedDict[str, dict] = OrderedDict()  # id -> {path, t, pct, frame, src}
_next = [1]


def add_frame(path: Path, **meta) -> str:
    fid = f"m{_next[0]}"
    _next[0] += 1
    FRAMES[fid] = {"path": str(path), **meta}
    while len(FRAMES) > 200:
        FRAMES.popitem(last=False)
    return fid


NUM = r"(\d+(?:\.\d+)?)"
ITEM = re.compile(rf"^(?:(f)?{NUM}(%|s)?)$")


def _val(tok: str, unit_default: str | None = None):
    """'50%' / '12.5s' / 'f1872' / '30' -> (number, unit). A bare number takes `unit_default` (seconds if none)."""
    m = ITEM.match(tok.strip().lower())
    if not m:
        raise MediaError(f"Cannot read '{tok}'. Use 50%, 12.5s, f1872 or a range like 20%:40%:5%.")
    f, num, unit = m.groups()
    return float(num), ("f" if f else unit or unit_default or "s")


def to_seconds(num: float, unit: str, info: dict) -> float:
    dur, fps = info["duration"], info["fps"]
    if unit == "%":
        return dur * num / 100.0
    if unit == "f":
        if not fps:
            raise MediaError("Frame numbers need a video with a known frame rate.")
        return num / fps
    return num


def parse_span(span: str, info: dict) -> tuple[float, float]:
    dur = info["duration"]
    if not span.strip():
        return 0.0, dur
    parts = [x for x in re.split(r"\.\.|\s+to\s+", span.strip().lower()) if x]
    if len(parts) != 2:
        raise MediaError("span is two values joined by '..', like 20%..60% or 30s..90s.")
    (a, ua), (b, ub) = _val(parts[0]), _val(parts[1], _val(parts[0])[1])
    lo, hi = to_seconds(a, ua, info), to_seconds(b, ub, info)
    lo, hi = max(0.0, min(lo, hi)), min(dur, max(lo, hi))
    if hi - lo < 0.1:
        raise MediaError("span is empty.")
    return lo, hi


def parse_at(at: str, info: dict, lo: float, hi: float) -> list[float]:
    """'50%'  '10%,50%,90%'  '20%:40%:5%' (start:stop:step)  '30s'  'f1872'. Times in seconds, inside the span."""
    times = []
    for item in [x for x in re.split(r"[,\s]+", at.strip()) if x]:
        if ":" in item:
            toks = item.split(":")
            if len(toks) not in (2, 3):
                raise MediaError(f"'{item}': a range is start:stop or start:stop:step.")
            (a, ua) = _val(toks[0])
            (b, ub) = _val(toks[1], ua)
            step = _val(toks[2], ub)[0] if len(toks) == 3 else (b - a) / 4 or 1
            su = _val(toks[2], ub)[1] if len(toks) == 3 else ub
            if step <= 0:
                raise MediaError("the step must be above 0.")
            t0, t1 = to_seconds(a, ua, info), to_seconds(b, ub, info)
            # the step is in the unit of the step token: percent steps scale with the duration, seconds do not
            st = to_seconds(step, su, info)
            if st <= 0:
                raise MediaError("the step is 0 seconds.")
            t = min(t0, t1)
            while t <= max(t0, t1) + 1e-6 and len(times) < 400:
                times.append(t)
                t += st
        else:
            times.append(to_seconds(*_val(item), info))
    return [t for t in times if lo - 1e-6 <= t <= hi + 1e-6]


def grab(p: Path, t: float, dest: Path) -> None:
    last = max(0.0, t)
    r = _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{last:.3f}", "-i", str(p), "-frames:v", "1",
              "-vf", f"scale='min({FRAME_WIDTH},iw)':-2", "-q:v", "3", str(dest)], 60)
    if r.returncode != 0 or not dest.is_file():
        raise MediaError(f"could not extract the frame at {clock(t)}: " + r.stderr.decode(errors="replace").strip()[-150:])


def scene_times(p: Path, lo: float, hi: float, sensitivity: float) -> list[tuple[float, float]]:
    """[(time, score)] of scene changes inside [lo, hi]."""
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{lo:.3f}", "-t", f"{hi - lo:.3f}", "-i", str(p), "-an",
           "-vf", f"scale=320:-2,select='gt(scene,{sensitivity})',metadata=print:file=-", "-f", "null", "-"]
    r = _run(cmd, 600)
    out, t = [], None
    for line in r.stdout.decode(errors="replace").splitlines():
        if "pts_time:" in line:
            m = re.search(r"pts_time:([\d.]+)", line)
            t = float(m.group(1)) + lo if m else None
        elif "scene_score=" in line and t is not None:
            out.append((t, float(line.split("=")[1])))
            t = None
    return out


def spaced(cands: list[tuple[float, float]], min_gap: float, limit: int) -> list[float]:
    """Strongest scene changes first, each at least min_gap seconds from the ones already kept."""
    kept: list[float] = []
    for t, _ in sorted(cands, key=lambda x: -x[1]):
        if all(abs(t - k) >= min_gap for k in kept):
            kept.append(t)
        if len(kept) >= limit:
            break
    return sorted(kept)


@mcp.tool(annotations=READ_ONLY, description=(
    "What a media file is: kind (video / audio / image), duration, fps, frame count, size, whether it has audio. "
    "Call this first."))
async def media_info(path: str) -> str:
    try:
        p = _check(path)
        i = await asyncio.to_thread(probe, p)
        if i["kind"] == "image":
            return f"{p.name}: image {i['size']}."
        return (f"{p.name}: {i['kind']}, {clock(i['duration'])} ({i['duration']:.1f}s)"
                + (f", {i['fps']:.3g} fps, about {i['frames']} frames, {i['size']}" if i["kind"] == "video" else "")
                + f", audio: {'yes' if i['has_audio'] else 'no'}.")
    except MediaError as e:
        return f"Error: {e}"


@mcp.tool(annotations=READ_ONLY, description=(
    "Pick frames from a video, or take a plain image as one frame. Returns frame ids (m1, m2 …) with their time, "
    "percentage and frame number; describe them with describe_frames. "
    "at = what to take: '50%' (the middle), '10%,50%,90%', a range start:stop:step like '20%:40%:5%' (20,25,30,35,40%), "
    "'30s', 'f1872' (frame number). Units may mix between items. "
    "scene=true picks scene changes instead of `at`: strongest first, at least min_gap seconds apart, at most max; "
    "sensitivity 0.1-0.6 (lower = more frames). span limits the search to part of the video, like '20%..60%' or '30s..90s'. "
    "Nothing given = 5 evenly spaced frames. max defaults to 8 (limit 24)."))
async def video_frames(path: str, at: str = "", scene: bool = False, span: str = "", min_gap: float = 2.0,
                       sensitivity: float = 0.3, max: int = 8) -> str:
    try:
        p = _check(path)
        info = await asyncio.to_thread(probe, p)
        limit = min(MAX_FRAMES, builtins_max(1, int(max or 8)))
        tag = hashlib.sha1(str(p).encode()).hexdigest()[:6]
        if info["kind"] == "image":
            dest = OUT / "frames" / f"{p.stem[:30]}-{tag}.jpg"
            await asyncio.to_thread(grab, p, 0.0, dest)
            fid = add_frame(dest, t=0.0, pct=None, frame=None, src=str(p))
            return f"{fid}: the image itself ({info['size']}) -> {dest}\nDescribe it with describe_frames('{fid}', prompt)."
        if info["kind"] != "video" or info["duration"] <= 0:
            return f"Error: {p.name} is {info['kind']}, there are no frames to take."
        lo, hi = parse_span(span, info)
        note = ""
        if scene:
            cands = await asyncio.to_thread(scene_times, p, lo, hi, float(sensitivity))
            times = spaced(cands, float(min_gap), limit)
            if not times:
                note = f"\nNo scene change above sensitivity {sensitivity} in the span; showing evenly spaced frames instead."
        else:
            times = parse_at(at, info, lo, hi) if at.strip() else []
        if not times:  # default / fallback: evenly spaced inside the span
            n = min(limit, 5)
            times = [lo + (hi - lo) * (i + 0.5) / n for i in range(n)]
        dropped = len(times) - limit
        if dropped > 0:  # too many asked for: thin them evenly so the whole span stays covered
            times = [times[round(i * (len(times) - 1) / (limit - 1))] if limit > 1 else times[0] for i in range(limit)]
        lines = []
        for t in times:
            t = min(builtins_max(t, 0.0), builtins_max(0.0, info["duration"] - 0.05))
            dest = OUT / "frames" / f"{p.stem[:30]}-{tag}-{t:09.3f}.jpg"
            await asyncio.to_thread(grab, p, t, dest)
            pct, fr = 100 * t / info["duration"], int(round(t * info["fps"])) if info["fps"] else None
            fid = add_frame(dest, t=t, pct=pct, frame=fr, src=str(p))
            lines.append(f"{fid}  {pct:5.1f}%  t={clock(t)}" + (f"  frame~{fr}" if fr is not None else "") + f"  {dest}")
        return ("\n".join(lines) + (f"\n({dropped + limit} matched; thinned evenly to max={limit}.)" if dropped > 0 else "") + note
                + "\nDescribe with describe_frames('m1,m2', prompt).")
    except MediaError as e:
        return f"Error: {e}"


builtins_max = max  # `max` is also a tool parameter name


# ---------------- describing ----------------
def _vlm_endpoint() -> str:
    return VLM_URL + ("/chat/completions" if VLM_URL.endswith("/v1") else "/v1/chat/completions")


def _frame_path(ref: str) -> tuple[str, str]:
    ref = ref.strip()
    if ref in FRAMES:
        return ref, FRAMES[ref]["path"]
    p = Path(ref).expanduser()
    if p.is_file():
        return p.name, str(p)
    raise MediaError(f"'{ref}' is not a frame id from video_frames or an image file.")


async def ask_vlm(client: httpx.AsyncClient, path: str, prompt: str) -> str:
    if path.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
        raw, mime = Path(path).read_bytes(), "image/" + ("jpeg" if path.lower().endswith((".jpg", ".jpeg")) else path.rsplit(".", 1)[1].lower())
    else:  # any other image type: convert
        r = await asyncio.to_thread(_run, ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-frames:v", "1", "-f", "image2pipe",
                                           "-vcodec", "mjpeg", "-"], 60)
        raw, mime = r.stdout, "image/jpeg"
    body = {"model": VLM_MODEL or "default", "max_tokens": 500, "temperature": 0.2, "messages": [{"role": "user", "content": [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(raw).decode()}"}}]}]}
    headers = {"Authorization": f"Bearer {VLM_KEY}"} if VLM_KEY else {}
    resp = await client.post(_vlm_endpoint(), json=body, headers=headers)
    resp.raise_for_status()
    return (resp.json()["choices"][0]["message"].get("content") or "").strip()


@mcp.tool(annotations=READ_ONLY, description=(
    "Ask the image model about frames: ids from video_frames (comma separated, e.g. 'm1,m3') or image file paths. "
    "prompt says what to look for (default: describe what is happening and any visible text). Uses its own, separately "
    "configured vision model."))
async def describe_frames(frames: str, prompt: str = "") -> str:
    try:
        refs = [r for r in re.split(r"[,\n]+", frames) if r.strip()]
        if not refs:
            return "Error: give frame ids like 'm1,m2' or image file paths."
        items = [_frame_path(r) for r in refs[:MAX_FRAMES]]
        if not VLM_URL:
            return ("The media vision model is not configured (set MEDIA_VLM_URL / MEDIA_VLM_MODEL in this server's mcp.json "
                    "env). The frames are saved; you can describe one at a time with vision.use_vision(source=<path>, "
                    "prompt=...):\n" + "\n".join(f"{n}: {pth}" for n, pth in items))
        q = prompt.strip() or "Describe what is happening in this image, and quote any text you can read."
        out = []
        async with httpx.AsyncClient(timeout=180) as client:
            for name, pth in items:
                meta = FRAMES.get(name)
                where = f" ({meta['pct']:.0f}%, t={clock(meta['t'])})" if meta and meta.get("pct") is not None else ""
                try:
                    out.append(f"{name}{where}: {(await ask_vlm(client, pth, q))[:900]}")
                except (httpx.HTTPError, KeyError, ValueError) as e:
                    out.append(f"{name}{where}: vision model error: {str(e)[:150]}")
        return "\n\n".join(out)
    except MediaError as e:
        return f"Error: {e}"


if __name__ == "__main__":
    mcp.run("stdio")
