"""Aurora vision service: one local process with two faces.

  MCP (streamable HTTP at /mcp), for the model:
      use_vision(source, mode, prompt, fps, duration_s)   snapshot now, or start a background watch
      describe_frame(frame_id, prompt, box)                ask again about a stored frame (crop optional)
      ocr(frame_id, box)                                   read text (stage not installed yet)
      get_events(since, limit)                             what the background watch has seen
      stop_watch(source)
  Plain HTTP, for Aurora's camera button:
      POST /watch {"on": bool, "fps": float}   GET /events?since=&limit=   GET /preview.mjpeg   GET /status

Pipeline for each captured frame, cheapest first:
  quality -> motion gate -> [detect -> track -> faces / tags: placeholders] -> describe (small VLM)
The camera loop only grabs; frames are decoded when something needs one. A watch captures, gates and
describes in sequence, so frames never queue up: the newest frame always wins. One VLM call runs at a time.

Run from the repository root:  python -m vision
"""
import asyncio, base64, ctypes, os, shutil, signal, subprocess, threading, time, uuid

import numpy as np
from collections import OrderedDict, deque
from pathlib import Path

import cv2
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

try:
    from . import faces as F
except ImportError:  # run as a plain script
    import faces as F

env = os.getenv
HOST, PORT = env("VISION_HOST", "127.0.0.1"), int(env("VISION_PORT", "8791"))
CAMERA_INDEX = int(env("VISION_CAMERA", "0"))
WIDTH = int(env("VISION_IMAGE_WIDTH", "384"))              # frames are shrunk to this before the VLM
KEEP = int(env("VISION_KEEP", "8"))                         # readings kept: the last n
FRAMES_KEEP = int(env("VISION_FRAMES", "40"))               # frames kept for describe_frame / ocr: the last x
IDLE_SNAPSHOT = env("VISION_IDLE_SNAPSHOT", "0") == "1"     # may a snapshot open the camera when no watch runs?
MAX_MODEL_WATCH = float(env("VISION_MAX_WATCH_SECONDS", "300"))
MOTION_THRESHOLD = float(env("VISION_MOTION", "0.03"))      # share of changed pixels that counts as a change
REFRESH_SECONDS = float(env("VISION_REFRESH_SECONDS", "120"))  # re-describe a still scene this often
PREVIEW_FPS = float(env("VISION_PREVIEW_FPS", "8"))

VLM_URL = env("VLM_URL", "").rstrip("/")   # e.g. the Llama Dash router; empty = run our own llama-server
VLM_MODEL = env("VLM_MODEL", "")           # model id when VLM_URL is a router
MODELS_DIR = Path(env("VISION_MODELS_DIR", str(Path.home() / ".local/share/aurora/models/vision")))

def _default_vlm() -> tuple[str, str]:
    """(model, mmproj) from the VLM_DIR folder, else from the first folder in MODELS_DIR that has both."""
    if env("VLM_DIR"):
        dirs = [Path(env("VLM_DIR"))]
    else:
        dirs = sorted(p for p in MODELS_DIR.iterdir() if p.is_dir()) if MODELS_DIR.is_dir() else []
    for d in dirs:
        ggufs = sorted(d.glob("*.gguf"))
        proj = [g for g in ggufs if g.name.lower().startswith("mmproj")]
        main = [g for g in ggufs if g not in proj]
        if proj and main:
            return str(main[0]), str(proj[0])
    return "", ""

_GGUF, _MMPROJ = _default_vlm()
# Chosen at runtime from Aurora's Settings (POST /config); these are only the defaults.
CONFIG = {"gguf": env("VLM_GGUF", _GGUF),
          "mmproj": env("VLM_MMPROJ", _MMPROJ),
          "faces": env("VISION_FACE_MODEL", "")}  # folder with detection/model.onnx + recognition/model.onnx
LLAMA_SERVER = env("LLAMA_SERVER") or shutil.which("llama-server") or "llama-server"
VLM_PORT, VLM_THREADS = int(env("VLM_PORT", "8790")), env("VLM_THREADS", "4")
VLM_IMAGE_TOKENS = env("VLM_IMAGE_TOKENS", "64")
VLM_IDLE = float(env("VLM_IDLE_SECONDS", "600"))           # stop our llama-server after this long unused

DATA_DIR = Path(env("VISION_DATA", str(Path.home() / ".local/share/aurora")))  # faces.db + faces/ crops
FACE_FRAMES = int(env("VISION_FACE_FRAMES", "5"))  # fresh frames read for identify / person_claim
CAMERA_NAMES = {"cam0", "cam", "camera", "webcam"}
WATCH_PROMPT = ("Describe what this webcam image shows in one short sentence: the person, what they are "
                "doing or holding, and any notable object.")
SNAPSHOT_PROMPT = "Describe this image in one or two sentences."


class VisionError(Exception):
    pass


def die_with_parent():
    """Child processes get SIGTERM when this process dies, even if it is killed."""
    try:
        ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except OSError:
        pass


# ---------------- camera ----------------
class Camera:
    """Owns the device. The thread only grab()s (cheap, keeps the buffer fresh); a frame is decoded when
    someone asks for one, or at PREVIEW_FPS while a preview is being watched."""

    def __init__(self, index: int):
        self.index, self.cap, self.thread, self.running = index, None, None, False
        self.cond, self.lock, self.want = threading.Condition(), threading.Lock(), threading.Event()
        self.frame, self.seq, self.users, self.viewers = None, 0, 0, 0

    def acquire(self):
        with self.lock:
            if self.users == 0:
                cap = cv2.VideoCapture(self.index, cv2.CAP_V4L2)
                if not cap.isOpened():
                    raise VisionError(f"Could not open camera {self.index} (in use by another app?)")
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                self.cap, self.running = cap, True
                self.thread = threading.Thread(target=self._loop, daemon=True, name="camera")
                self.thread.start()
            self.users += 1

    def release(self):
        with self.lock:
            self.users = max(0, self.users - 1)
            if self.users == 0 and self.running:
                self.running = False
                self.thread.join(2)
                self.cap.release()
                self.cap = self.thread = self.frame = None
                with self.cond:
                    self.cond.notify_all()

    def _loop(self):
        last = 0.0
        while self.running:
            if not self.cap.grab():
                time.sleep(0.05)
                continue
            now = time.monotonic()
            if self.want.is_set() or (self.viewers and now - last >= 1 / PREVIEW_FPS):
                self.want.clear()
                ok, frame = self.cap.retrieve()
                if ok:
                    last = now
                    with self.cond:
                        self.frame, self.seq = frame, self.seq + 1
                        self.cond.notify_all()

    def fresh(self, timeout: float = 3.0):
        """Blocking: a frame decoded after this call, or None."""
        with self.cond:
            seq0 = self.seq
        self.want.set()
        with self.cond:
            self.cond.wait_for(lambda: self.seq > seq0 or not self.running, timeout)
            return self.frame if self.seq > seq0 else None

    def next_frame(self, seq: int, timeout: float = 1.0):
        """Blocking: (seq, frame) newer than seq, for the preview stream."""
        with self.cond:
            self.cond.wait_for(lambda: self.seq > seq or not self.running, timeout)
            return self.seq, self.frame


# ---------------- frame store ----------------
class Frames:
    """Recent frames by id, so the model can refer to "f12" instead of re-sending an image."""

    def __init__(self, keep: int = FRAMES_KEEP):
        self.items: OrderedDict[str, tuple[float, object, str]] = OrderedDict()
        self.keep, self.n = keep, 0

    def add(self, img, source: str) -> str:
        self.n += 1
        fid = f"f{self.n}"
        self.items[fid] = (time.time(), img, source)
        while len(self.items) > self.keep:
            self.items.popitem(last=False)
        return fid

    def get(self, fid: str):
        hit = self.items.get(str(fid).strip())
        if hit is None:
            raise VisionError(f"No stored frame '{fid}' (ids come from use_vision / get_events, and only the last "
                              f"{self.keep} are kept). To look at an image file or a screenshot, call "
                              "use_vision(source=<file path>), which works with the camera off.")
        return hit


# ---------------- cheap stages ----------------
def quality(img) -> dict:
    g = cv2.cvtColor(cv2.resize(img, (160, 120), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    b, s = float(g.mean()), float(cv2.Laplacian(g, cv2.CV_64F).var())
    return {"brightness": round(b), "sharpness": round(s), "dark": b < 5}


class Motion:
    """Compares a frame with the last *described* frame, so slow changes add up instead of slipping by."""

    def __init__(self):
        self.ref = None

    @staticmethod
    def _small(img):
        small = cv2.resize(img, (160, 120), interpolation=cv2.INTER_AREA)
        return cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)

    def score(self, img) -> float:
        if self.ref is None:
            return 1.0
        return float((cv2.absdiff(self._small(img), self.ref) > 25).mean())

    def set_reference(self, img):
        self.ref = self._small(img)


# ---------------- stages still to come: each returns its part of an event, empty = not installed ----------------
def detect(img) -> list:                  # phase 3: YOLOX-nano / RF-DETR nano (ONNX): [{label, conf, box}]
    return []

def track(detections: list, ts: float) -> list:   # phase 3: ByteTrack: stable ids across frames
    return []

PRESENCE = {"names": [], "others": 0, "ts": 0.0}  # newest camera evidence of who is here (Aurora gates memories on it)

def set_presence(names: list, others: int):
    PRESENCE.update(names=sorted(set(names)), others=others, ts=time.time())

def owner() -> str | None:
    """Whose memories Aurora holds: VISION_OWNER, else the first person ever remembered."""
    if os.environ.get("VISION_OWNER"):
        return os.environ["VISION_OWNER"]
    row = gallery().db.execute("SELECT name FROM people ORDER BY id LIMIT 1").fetchone()
    return row[0] if row else None

def recognize_faces(img, tracks: list) -> list:   # buffalo_l (vision/faces.py) when a face model is chosen
    model = face_model()
    if model is None:
        return []
    out = []
    for f in model.faces(img):
        m = gallery().match(f["emb"])
        if m and m[0][2] <= F.MATCH:
            out.append(m[0][1])
        elif m and m[0][2] <= F.UNSURE:
            out.append(f"maybe {m[0][1]}")
        else:
            out.append("unknown person")
    return out

def tag(img, tracks: list) -> list:       # phase 4: CLIP ViT-B/32 zero-shot tags on crops
    return []

OCR_LANG = env("VISION_OCR_LANG", "eng")        # tesseract languages, e.g. "eng+swa" (apt install tesseract-ocr-swa)
OCR_MIN_CONF = float(env("VISION_OCR_CONF", "35"))  # words tesseract is less sure of than this (0-100) are dropped

def read_text(img, box=None) -> str | None:
    """Real text from an image with the tesseract command (None when it is not installed). RapidOCR/PP-OCRv5 can replace
    this later. Small images are enlarged and dark ones inverted first: both make tesseract far more accurate."""
    exe = shutil.which("tesseract")
    if not exe:
        return None
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    h, w = g.shape[:2]
    if min(h, w) < 900:  # tesseract likes text about 30 px tall
        f = min(3.0, 900 / max(1, min(h, w)))
        g = cv2.resize(g, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
    if g.mean() < 110:   # light text on a dark background (dark themes)
        g = 255 - g
    ok, png = cv2.imencode(".png", g)
    if not ok:
        return ""
    r = subprocess.run([exe, "stdin", "stdout", "-l", OCR_LANG, "--psm", "3", "tsv"], input=png.tobytes(),
                       capture_output=True, timeout=90)
    if r.returncode != 0:
        raise VisionError("tesseract failed: " + r.stderr.decode(errors="replace").strip()[-200:])
    lines: dict[tuple, list[str]] = {}
    for row in r.stdout.decode(errors="replace").splitlines()[1:]:
        c = row.split("\t")
        if len(c) < 12 or not c[11].strip():
            continue
        try:
            conf = float(c[10])
        except ValueError:
            continue
        if conf >= OCR_MIN_CONF:
            lines.setdefault((c[2], c[3], c[4]), []).append(c[11].strip())  # block, paragraph, line
    return "\n".join(" ".join(ws) for ws in lines.values())

def cheap_stages(img, ts: float) -> dict:
    dets = detect(img)
    tracks = track(dets, ts)
    out = {"detections": dets, "tracks": tracks, "faces": recognize_faces(img, tracks), "tags": tag(img, tracks)}
    return {k: v for k, v in out.items() if v}


# ---------------- small VLM ----------------
class VLM:
    """llama.cpp server with an image model. Started on first use and stopped when idle, unless VLM_URL
    points at a server someone else runs (e.g. the Llama Dash router)."""

    def __init__(self):
        self.proc, self.http, self.reaper = None, None, None
        self.lock = asyncio.Lock()   # one inference at a time: parallel CPU jobs only slow each other down
        self.last = 0.0

    @property
    def url(self) -> str:
        return VLM_URL or f"http://127.0.0.1:{VLM_PORT}"

    @property
    def running(self) -> bool:
        return bool(VLM_URL) or (self.proc is not None and self.proc.poll() is None)

    async def _healthy(self) -> bool:
        try:
            return (await self.http.get(self.url + "/health", timeout=2)).status_code == 200
        except httpx.HTTPError:
            return False

    async def _ensure(self):
        if self.http is None:
            self.http = httpx.AsyncClient(timeout=90)
        if VLM_URL or (self.proc and self.proc.poll() is None) or await self._healthy():
            return
        for f in (CONFIG["gguf"], CONFIG["mmproj"]):
            if not Path(f).is_file():
                raise VisionError(f"Vision model file missing: {f or 'no image model configured (see README)'}")
        self.proc = subprocess.Popen(
            [LLAMA_SERVER, "-m", CONFIG["gguf"], "--mmproj", CONFIG["mmproj"], "--host", "127.0.0.1", "--port", str(VLM_PORT),
             "-t", VLM_THREADS, "-c", "4096", "--no-webui", "--image-max-tokens", VLM_IMAGE_TOKENS],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=die_with_parent)
        for _ in range(120):
            if self.proc.poll() is not None:
                self.proc = None
                raise VisionError("llama-server exited while loading the vision model")
            if await self._healthy():
                break
            await asyncio.sleep(0.25)
        else:
            self.stop()
            raise VisionError("The vision model did not start within 30 s")
        if self.reaper is None:
            self.reaper = asyncio.create_task(self._reap())

    async def _reap(self):
        while True:
            await asyncio.sleep(30)
            if self.proc and not self.lock.locked() and time.time() - self.last > VLM_IDLE:
                self.stop()

    def stop(self):
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()

    async def ask(self, img, prompt: str, max_tokens: int = 96) -> tuple[str, float]:
        h, w = img.shape[:2]
        if w > WIDTH:
            img = cv2.resize(img, (WIDTH, max(1, round(h * WIDTH / w))), interpolation=cv2.INTER_AREA)
        jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes()
        body = {"messages": [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpg).decode()}},
                    {"type": "text", "text": prompt}]}],
                "max_tokens": max_tokens, "temperature": 0.2}
        if VLM_MODEL:
            body["model"] = VLM_MODEL
        async with self.lock:
            await self._ensure()
            t0 = time.time()
            try:
                r = await self.http.post(self.url + "/v1/chat/completions", json=body)
                r.raise_for_status()
                text = r.json()["choices"][0]["message"]["content"]
            except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
                raise VisionError(f"Vision model request failed: {e}")
            finally:
                self.last = time.time()
        return " ".join(str(text).split()), round(self.last - t0, 2)


# ---------------- face model + gallery (loaded on first use) ----------------
_face: dict = {"path": None, "model": None, "gallery": None}

def face_model():
    path = CONFIG["faces"]
    if not path:
        return None
    if _face["path"] != path:
        _face.update(model=F.FaceModel(path), path=path)
    return _face["model"]

def gallery() -> "F.Gallery":
    if _face["gallery"] is None:
        _face["gallery"] = F.Gallery(DATA_DIR)
    return _face["gallery"]


# ---------------- model choices (Aurora's Settings) ----------------
def vlm_choices() -> list[dict]:
    """Image models: a folder holding one model .gguf and its mmproj*.gguf (as Llama Dash expects too)."""
    out = []
    for d in sorted(p for p in MODELS_DIR.iterdir() if p.is_dir()) if MODELS_DIR.is_dir() else []:
        ggufs = sorted(d.glob("*.gguf"))
        proj = [g for g in ggufs if g.name.lower().startswith("mmproj")]
        main = [g for g in ggufs if not g.name.lower().startswith("mmproj")]
        if proj and main:
            out.append({"name": d.name, "gguf": str(main[0]), "mmproj": str(proj[0])})
    return out

def face_choices() -> list[dict]:
    """Face models in Immich's layout: <name>/detection/model.onnx + <name>/recognition/model.onnx."""
    root = MODELS_DIR / "onnx"
    if not root.is_dir():
        return []
    return [{"name": d.name, "path": str(d)} for d in sorted(root.iterdir())
            if (d / "detection/model.onnx").is_file() and (d / "recognition/model.onnx").is_file()]


# ---------------- events ----------------
class Events:
    """The n latest readings. A still scene extends the last event's time range instead of adding lines."""

    def __init__(self):
        self.items: deque[dict] = deque(maxlen=KEEP)

    def add(self, ev: dict):
        self.items.append(ev)

    def touch(self, ts: float):
        if self.items:
            self.items[-1]["until"] = ts

    def since(self, ts: float, limit: int) -> list[dict]:
        return [e for e in self.items if e["until"] > ts][-max(1, limit):]


def clock(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))

def fmt_event(e: dict) -> str:
    a, b = clock(e["ts"]), clock(e["until"])
    line = f"[{a if a == b else a + '–' + b}] {e['caption']}"
    if e.get("frame_id"):
        line += f" ({e['frame_id']})"
    for key in ("detections", "faces", "tags"):
        if v := e.get(key):
            line += f" | {key}: " + (", ".join(v) if all(isinstance(x, str) for x in v) else str(v))
    return line


# ---------------- watch sessions ----------------
cam, frames, vlm, events = Camera(CAMERA_INDEX), Frames(), VLM(), Events()
WATCHES: dict[str, "Watch"] = {}


class Watch:
    def __init__(self, fps: float, duration: float | None, owner: str):
        self.id, self.owners, self.started = uuid.uuid4().hex[:8], {owner}, time.time()
        self.fps = min(5.0, max(0.05, float(fps)))
        self.ends = self.started + duration if duration else None
        self.motion, self.described_at, self.error, self.task = Motion(), 0.0, None, None

    def info(self) -> dict:
        return {"id": self.id, "source": "cam0", "fps": self.fps, "owners": sorted(self.owners),
                "ends": self.ends, "error": self.error}

    async def run(self):
        """The camera was acquired by start_watch(); this loop owns releasing it."""
        try:
            await asyncio.sleep(0.8)  # let auto-exposure settle
            while self.ends is None or time.time() < self.ends:
                t0 = time.monotonic()
                try:
                    await self.tick()
                    self.error = None
                except VisionError as e:
                    self.error = str(e)
                await asyncio.sleep(max(0.05, 1 / self.fps - (time.monotonic() - t0)))
        finally:
            await asyncio.to_thread(cam.release)
            if WATCHES.get("cam0") is self:
                del WATCHES["cam0"]

    async def tick(self):
        img = await asyncio.to_thread(cam.fresh)
        if img is None:
            return
        now, q = time.time(), quality(img)
        if q["dark"]:
            set_presence([], 0)  # can't see anyone: no one is confirmed
            if events.items and events.items[-1].get("dark"):
                events.touch(now)
            else:
                events.add({"ts": now, "until": now, "dark": True, "frame_id": None,
                            "caption": "The camera image is black: covered, or the room is too dark."})
                self.motion.ref = None
            return
        moved = self.motion.score(img)
        if moved < MOTION_THRESHOLD and now - self.described_at < REFRESH_SECONDS:
            events.touch(now)  # nothing changed: no model call
            return
        fid = frames.add(img, "cam0")
        async with vlm.lock:  # one CPU-heavy job at a time
            stages = await asyncio.to_thread(cheap_stages, img, now)
            if face_model() is not None:
                fs = stages.get("faces") or []
                sure = [f for f in fs if not f.startswith("maybe ") and f != "unknown person"]
                set_presence(sure, len(fs) - len(sure))
        caption, secs = await vlm.ask(img, WATCH_PROMPT, max_tokens=60)
        self.motion.set_reference(img)
        self.described_at = now
        events.add({"ts": now, "until": now, "frame_id": fid, "caption": caption, "motion": round(moved, 3),
                    "brightness": q["brightness"], "vlm_seconds": secs, **stages})


async def start_watch(fps: float, duration: float | None, owner: str) -> Watch:
    w = WATCHES.get("cam0")
    if w and not w.task.done():
        w.owners.add(owner)
        if owner == "aurora":   # the user's button: runs until they turn it off, at their fps
            w.ends, w.fps = None, min(5.0, max(0.05, float(fps)))
        return w
    await asyncio.to_thread(cam.acquire)  # raises here, so the caller sees "camera busy" right away
    set_presence([], 0)  # a new watch starts with no one confirmed: old sightings don't carry over
    w = Watch(fps, duration, owner)
    WATCHES["cam0"] = w
    w.task = asyncio.create_task(w.run())
    return w


async def _stop_watch(owner: str) -> str:
    w = WATCHES.get("cam0")
    if not w:
        return "No watch is running."
    if owner == "model" and "aurora" in w.owners:
        return "The user's camera button keeps this watch running; only the user can turn it off."
    w.task.cancel()
    await asyncio.gather(w.task, return_exceptions=True)
    return "Watch stopped and camera released."


async def camera_frame():
    if WATCHES.get("cam0") and cam.running:
        img = await asyncio.to_thread(cam.fresh)
    elif not IDLE_SNAPSHOT:
        raise VisionError(
            "The camera is off. Images do not need it: pass a file path, URL or data: URI as `source` (for a "
            "screenshot, the path of the saved image). Use the camera only if the user asked you to look through "
            "it: then start it with use_vision(source='cam0', mode='watch'), or ask them to press the camera button.")
    else:
        await asyncio.to_thread(cam.acquire)
        try:
            await asyncio.sleep(0.8)
            img = await asyncio.to_thread(cam.fresh)
        finally:
            await asyncio.to_thread(cam.release)
    if img is None:
        raise VisionError("The camera did not deliver a frame.")
    return img


async def load_image(source: str):
    """One source argument, resolved in a fixed order: camera name, data: URI, http(s) URL, local file."""
    s = (source or "cam0").strip()
    if s.lower() in CAMERA_NAMES:
        return await camera_frame(), "cam0"
    if s.startswith("data:image"):
        raw = base64.b64decode(s.split(",", 1)[-1], validate=False)
    elif s.startswith(("http://", "https://")):
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
            r = await c.get(s)
        if r.status_code >= 400:
            raise VisionError(f"Fetching the image failed: HTTP {r.status_code}")
        raw = r.content
    else:
        p = Path(s).expanduser()
        if not p.is_file():
            raise VisionError(f"'{s}' is not a camera name (cam0), data: URI, URL or existing file.")
        raw = p.read_bytes()
    if len(raw) > 30 * 1024 * 1024:
        raise VisionError("Image is larger than 30 MiB.")
    img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise VisionError("Could not decode the image.")
    return img, ("data-uri" if s.startswith("data:") else s)


def crop(img, box):
    if not box:
        return img
    try:
        x1, y1, x2, y2 = (int(v) for v in box)
    except (TypeError, ValueError):
        raise VisionError("box must be [x1, y1, x2, y2] in pixels of the 640x480 frame.")
    h, w = img.shape[:2]
    x1, x2, y1, y2 = max(0, min(x1, x2)), min(w, max(x1, x2)), max(0, min(y1, y2)), min(h, max(y1, y2))
    if x2 - x1 < 8 or y2 - y1 < 8:
        raise VisionError("box is too small.")
    return img[y1:y2, x1:x2]


# ---------------- MCP tools (for the model) ----------------
mcp = MCPServer("vision", instructions="Local camera and image understanding. Refer to frames by id (f12).")
READ_ONLY = ToolAnnotations(readOnlyHint=True)


@mcp.tool(annotations=READ_ONLY, description=(
    "Look at an image and describe it, answering `prompt` if given (e.g. 'what text is on screen?'). "
    "source = an image FILE PATH, an http(s) URL or a data: URI: this works any time, the camera is not needed. "
    "A screenshot or tool result saved as an image has a path in its output: pass that path here. "
    "source='cam0' is the user's webcam and is for when the user asks you to use the camera: mode='snapshot' takes "
    "one frame, mode='watch' starts watching at fps for duration_s seconds (read it with get_events). Do not turn the "
    "camera on unless asked. If a camera frame shows something private, explicit or that you should not see, call "
    "camera_off at once and do not describe it. Returns a frame id for describe_frame / ocr."))
async def use_vision(source: str = "", mode: str = "snapshot", prompt: str = "", fps: float = 0.5,
                     duration_s: float = 120) -> str:
    if not (source or "").strip():
        if WATCHES.get("cam0") and cam.running:
            source = "cam0"
        else:
            return ("Error: no image given. Pass `source`: a file path, URL or data: URI (the camera is not needed). "
                    "Use source='cam0' only if the user asked you to look through the camera.")
    try:
        if mode == "watch":
            if (source or "cam0").strip().lower() not in CAMERA_NAMES:
                return "Watch mode works with the camera (cam0) only."
            w = await start_watch(fps, min(MAX_MODEL_WATCH, max(5.0, float(duration_s))), "model")
            until = "until the user turns the camera off" if w.ends is None else f"until {clock(w.ends)}"
            return f"Watching cam0 at {w.fps:g} fps {until}. Call get_events to read what it sees."
        img, src = await load_image(source)
        fid = frames.add(img, src)
        q = quality(img)
        if q["dark"]:
            return f"{fid} ({src}): the image is black: the camera is covered or the room is too dark."
        caption, secs = await vlm.ask(img, prompt.strip() or SNAPSHOT_PROMPT)
        h, w = img.shape[:2]
        caption = caption if caption.endswith((".", "!", "?")) else caption + "."
        light = " The image is dark, so details may be wrong." if q["brightness"] < 40 else ""
        return (f"{fid} ({src}, {w}x{h}, {clock(time.time())}, {secs}s): {caption}{light}\n"
                f"Ask about a region with describe_frame('{fid}', prompt, box=[x1,y1,x2,y2]) or read text with ocr('{fid}').")
    except VisionError as e:
        return f"Error: {e}"


@mcp.tool(annotations=READ_ONLY, description=(
    "Ask the vision model about a stored frame (from use_vision or get_events), optionally cropped to "
    "box=[x1,y1,x2,y2] pixels. Use it to look closer at something without taking a new picture."))
async def describe_frame(frame_id: str, prompt: str = "", box: list[int] | None = None) -> str:
    try:
        _, img, src = frames.get(frame_id)
        caption, secs = await vlm.ask(crop(img, box), prompt.strip() or SNAPSHOT_PROMPT)
        return f"{frame_id}{' crop ' + str(box) if box else ''} ({secs}s): {caption}"
    except VisionError as e:
        return f"Error: {e}"


@mcp.tool(annotations=READ_ONLY, description=(
    "Read text in a stored frame, optionally only inside box=[x1,y1,x2,y2] (faster and more accurate)."))
async def ocr(frame_id: str, box: list[int] | None = None) -> str:
    try:
        _, img, _ = frames.get(frame_id)
        text = await asyncio.to_thread(read_text, crop(img, box))
    except VisionError as e:
        return f"Error: {e}"
    if text is None:
        return ("The OCR stage is not installed yet. As a fallback, call describe_frame on the same frame and "
                "box with a prompt asking it to read the text exactly.")
    return text or "(no text found)"


@mcp.tool(annotations=READ_ONLY, description=(
    "What the background camera watch has seen: one line per change, with time ranges for still scenes. "
    "since = Unix time to read only newer events."))
async def get_events(since: float = 0, limit: int = KEEP) -> str:
    w = WATCHES.get("cam0")
    lines = [fmt_event(e) for e in events.since(float(since or 0), int(limit or KEEP))]
    head = f"Watch running at {w.fps:g} fps." if w else "No watch is running."
    if w and w.error:
        head += f" Last error: {w.error}"
    return head + ("\n" + "\n".join(lines) if lines else "\nNo events yet.")


CAMERA_OFF_REPLY = "I saw what I'm not supposed to see, you can manually turn the camera on yourself."

@mcp.tool(description=(
    "Turn the camera off immediately, even if the user's camera button started it, and forget what it captured. Call "
    "this when a camera frame or description is private, explicit or otherwise something you should not see. Then reply "
    "to the user with exactly the sentence it returns and nothing else: do not describe or hint at what you saw."))
async def camera_off(reason: str = "") -> str:
    w = WATCHES.get("cam0")
    if w:
        w.task.cancel()
        await asyncio.gather(w.task, return_exceptions=True)
    for fid in [k for k, v in frames.items.items() if v[2] == "cam0"]:
        frames.items.pop(fid, None)  # the frames the camera took are dropped, not kept for later questions
    events.items.clear()
    print(f"[vision] camera_off by the model ({(reason or '')[:80]})", flush=True)  # the reason stays in the log only
    return f'The camera is off and its images are deleted. Reply to the user with exactly: "{CAMERA_OFF_REPLY}"'


@mcp.tool(description="Stop a camera watch you started with use_vision(mode='watch') and release the camera.")
async def stop_watch(source: str = "cam0") -> str:
    return await _stop_watch("model")


# ---------------- identity tools: the service judges, the result says what to do next ----------------
CLAIMS: dict[str, dict] = {}  # claim_id -> pending introduction (kept 30 minutes)

async def face_frames(frame_ids: list[str] | None) -> tuple[list, bool]:
    """Images to read faces from, and whether they are fresh camera frames. Expired ids fall back to fresh
    frames: an old id means an old moment, and the person may have changed since."""
    if frame_ids and all(str(f).strip() in frames.items for f in frame_ids):
        return [frames.get(f)[1] for f in frame_ids], False
    if not (WATCHES.get("cam0") and cam.running):
        raise VisionError("The camera is off. Ask the user to turn on the camera button, or pass frame ids.")
    imgs = []
    for _ in range(FACE_FRAMES):  # spread over ~1.5 s: varied frames say more than repeats
        if (img := await asyncio.to_thread(cam.fresh)) is not None:
            imgs.append(img)
        await asyncio.sleep(0.3)
    return imgs, True

async def read_faces(frame_ids):
    model = face_model()
    if model is None:
        raise VisionError("Face recognition is off: the user can choose a face model in Aurora's Settings.")
    imgs, fresh = await face_frames(frame_ids)
    async with vlm.lock:
        groups, seen = await asyncio.to_thread(F.group_faces, model, imgs)
    for g in groups:
        g["match"] = gallery().match(g["centroid"])
    return groups, seen, len(imgs), fresh

def describe_match(m: list) -> str:
    """One face's evidence and its memory scope. A far match says "not X": naming X as "closest" invites the
    model to call a stranger X."""
    if not m:
        return "UNKNOWN PERSON: no one is remembered yet. Memory scope: none."
    pid, name, d = m[0]
    tie = len(m) > 1 and m[1][2] - d < F.MARGIN and m[1][2] <= F.UNSURE
    if d <= F.MATCH and not tie:
        return f"{name}: match (distance {d}). Memory scope: {name}'s memories apply."
    if d <= F.UNSURE or tie:
        other = f" or {m[1][1]}" if tie else ""
        return (f"maybe {name}{other}: unsure (distance {d}). Memory scope: none until confirmed: "
                f"ask \"Is that you, {name}?\" (then vision.person_claim).")
    return (f"UNKNOWN PERSON: not {name} and not anyone remembered (distance {d} = a different person). "
            "Memory scope: none: do not use a remembered name or anyone's personal memories; ask who they are "
            "(then vision.person_claim with their name).")

def is_maybe(m: list) -> bool:
    if not m:
        return False
    tie = len(m) > 1 and m[1][2] - m[0][2] < F.MARGIN and m[1][2] <= F.UNSURE
    return F.MATCH < m[0][2] <= F.UNSURE or (tie and m[0][2] <= F.UNSURE)

def double_check(m1: list, m2: list | None) -> str:
    """A "maybe" never stands alone: a second look over fresh frames confirms it, keeps it unsure, or drops it."""
    name, d1 = m1[0][1], m1[0][2]
    ask = f"Memory scope: none until confirmed: ask \"Is that you, {name}?\" (then vision.person_claim)."
    if not m2:
        return f"maybe {name}: unsure (distance {d1}); the second look found no usable face. {ask}"
    n2, d2 = m2[0][1], m2[0][2]
    if n2 == name and d2 <= F.MATCH and not is_maybe(m2):
        return f"{name}: match on the second look (distance {d1}, then {d2}). Memory scope: {name}'s memories apply."
    if n2 == name and d2 <= F.UNSURE:
        return f"maybe {name} on both looks (distance {d1}, then {d2}): still unsure. {ask}"
    return (f"UNKNOWN PERSON: a first look was unsure ({d1}) and a second look did not confirm it. "
            "Memory scope: none: no remembered name, no personal memories; ask who they are.")

FACE_FAIL = ("No face check happened, so nobody is identified: use no remembered name and none of anyone's "
             "personal memories; tell the user the face check failed.")

PEOPLE_RULE = ("Rules: only a \"match\" names someone. Say who is here from these results only, never from "
               "memories, earlier messages or looks: people change between messages.")

@mcp.tool(annotations=READ_ONLY, description="Who is on camera: groups faces across fresh frames (or the given frame ids) and matches them to remembered people.")
async def identify(frame_ids: list[str] | None = None) -> str:
    try:
        groups, seen, n, fresh = await read_faces(frame_ids)
    except VisionError as e:
        return f"Error: {e} {FACE_FAIL}"
    if not groups:
        return f"No usable face in {n} frames (too dark, too small, or turned away)."
    second = None  # a "maybe" gets a second look at fresh frames: double evidence before any name is used
    if fresh and any(is_maybe(g["match"]) for g in groups):
        try:
            second = (await read_faces(None))[0]
        except VisionError:
            second = []
    lines, sure = [], []
    for g in groups:
        text = describe_match(g["match"])
        if second is not None and is_maybe(g["match"]):
            near = min(second, key=lambda h: 1 - float(h["centroid"] @ g["centroid"]), default=None)
            same = near is not None and 1 - float(near["centroid"] @ g["centroid"]) <= 0.5
            text = double_check(g["match"], near["match"] if same else None)
        if g["match"] and text.startswith(f"{g['match'][0][1]}: match"):
            sure.append(g["match"][0][1])
        lines.append(f"- in {len(g['frames'])}/{n} frames: {text}")
    if fresh:
        set_presence(sure, len(groups) - len(sure))
    return f"{len(groups)} person(s) in {seen}/{n} frames:\n" + "\n".join(lines) + "\n" + PEOPLE_RULE

@mcp.tool(description="Someone said who they are (\"I'm Sam\"). Checks their face against that name and returns a verdict with the next step. Never enrolls by itself.")
async def person_claim(name: str, frame_ids: list[str] | None = None) -> str:
    try:
        groups, seen, n, fresh = await read_faces(frame_ids)
    except VisionError as e:
        return f"Error: {e} {FACE_FAIL}"
    g = F.dominant(groups, n)
    if g is None:
        what = "no usable face" if not groups else f"{len(groups)} different people"
        return (f"verdict: unclear. I see {what} across {n} frames, so I cannot tell who is speaking. "
                "Ask the person to face the camera alone for a moment, or to say what they are wearing, then call person_claim again.")
    claimed = gallery().find(name)
    m = g["match"]
    best = m[0] if m else None
    d_claim = next((d for pid, _, d in m if claimed and pid == claimed[0]), None)
    cid = uuid.uuid4().hex[:8]
    for k in [k for k, c in CLAIMS.items() if time.time() - c["ts"] > 1800]:
        del CLAIMS[k]
    CLAIMS[cid] = {"name": name.strip(), "person": claimed, "faces": F.best_faces(g), "ts": time.time(),
                   "fresh": fresh, "others": len(groups) - 1}
    if claimed and d_claim is not None and d_claim <= F.MATCH and best[0] == claimed[0]:
        fresh = [f for f in F.best_faces(g, 2) if (gallery().match(f["emb"]) or [(0, "", 1.0)])[0][2] > 0.05]
        added = gallery().add_faces(claimed[0], fresh)  # only new looks (light, glasses...), not near-duplicates
        del CLAIMS[cid]
        if fresh:
            set_presence([claimed[1]], len(groups) - 1)
        return f"verdict: verified. This is {claimed[1]} (distance {d_claim}). Added {added} fresh face(s). Treat them as {claimed[1]}."
    if best and best[2] <= F.MATCH and (not claimed or best[0] != claimed[0]):
        return (f"verdict: disputed (alias?). The face matches {best[1]} (distance {best[2]}), but they said '{name}'. "
                f"Ask whether '{name}' is another name they go by: if yes call person_alias_add('{best[1]}', '{name}'). "
                f"If they insist they are not {best[1]}, an earlier enrollment may be wrong: ask, then person_confirm('{cid}', ok=true, as_new=true). claim_id={cid}")
    if claimed and d_claim is not None and d_claim <= F.UNSURE:
        return (f"verdict: claimed (unsure). The face is close to {claimed[1]} but not certain (distance {d_claim}; light or angle?). "
                f"Ask one question only {claimed[1]} could answer from memory, without revealing the answer. "
                f"If right: person_confirm('{cid}', ok=true). If wrong: person_confirm('{cid}', ok=false). claim_id={cid}")
    if claimed:
        dist = f"distance {d_claim}" if d_claim is not None else "no match"
        return (f"verdict: disputed (mismatch). The face does not match {claimed[1]} ({dist}, {len(g['frames'])} good frames). "
                f"Do not treat them as {claimed[1]} and share nothing private. Ask one question only {claimed[1]} could answer "
                f"from memory, without revealing it. Right: person_confirm('{cid}', ok=true). Wrong or unsure: offer to remember "
                f"them as someone new with person_confirm('{cid}', ok=true, as_new=true) or person_confirm('{cid}', ok=false). claim_id={cid}")
    return (f"verdict: new. No one called '{name}' is remembered and the face is unknown. Ask whether they want you to "
            f"remember their face. Yes: person_confirm('{cid}', ok=true). No: person_confirm('{cid}', ok=false). claim_id={cid}")

@mcp.tool(description="Finish a person_claim: ok=true stores the faces (as a new person when as_new or the name is new), ok=false discards them.")
async def person_confirm(claim_id: str, ok: bool = True, as_new: bool = False) -> str:
    c = CLAIMS.pop(claim_id, None)
    if c is None:
        return "Error: unknown or expired claim_id. Call person_claim again."
    if not ok:
        return "Discarded: nothing was stored."
    if c["person"] and not as_new:
        pid, name = c["person"]
    else:
        name = c["name"]
        pid = gallery().create(name)
    n = gallery().add_faces(pid, c["faces"])
    if c.get("fresh"):
        set_presence([name], c.get("others", 0))
    return f"Remembered {name}: {n} face(s) stored. Treat them as {name} now."

@mcp.tool(description="Add another name a remembered person goes by.")
async def person_alias_add(name: str, alias: str) -> str:
    p = gallery().find(name)
    if not p:
        return f"Error: no one called '{name}' is remembered."
    gallery().add_alias(p[0], alias)
    return f"{p[1]} is now also known as {alias}."

@mcp.tool(description="Rename a remembered person (keeps their faces and aliases).")
async def person_rename(name: str, new_name: str) -> str:
    p = gallery().find(name)
    if not p:
        return f"Error: no one called '{name}' is remembered."
    gallery().rename(p[0], new_name)
    return f"Renamed {p[1]} to {new_name}."

@mcp.tool(annotations=READ_ONLY, description="Everyone remembered: name, aliases, number of stored faces.")
async def people_list() -> str:
    rows = gallery().people()
    return "\n".join(f"- {r['name']}{' (aka ' + r['aliases'] + ')' if r['aliases'] else ''}: {r['faces']} face(s)"
                     for r in rows) or "No one is remembered yet."

@mcp.tool(description="'That wasn't me': delete faces added to a person in the last N minutes, without touching older ones.")
async def faces_forget_recent(name: str, minutes: float = 30) -> str:
    p = gallery().find(name)
    if not p:
        return f"Error: no one called '{name}' is remembered."
    return f"Deleted {gallery().forget_recent(p[0], minutes)} face(s) added to {p[1]} in the last {minutes:g} minutes."

@mcp.tool(annotations=ToolAnnotations(destructiveHint=True),
          description="Forget a person completely: all their faces and aliases. Only when the user clearly asks.")
async def person_forget(name: str) -> str:
    p = gallery().find(name)
    if not p:
        return f"Error: no one called '{name}' is remembered."
    return f"Forgot {p[1]}: {gallery().forget_person(p[0])} face(s) deleted."


# ---------------- HTTP routes (for Aurora) ----------------
@mcp.custom_route("/watch", methods=["POST"])
async def http_watch(request: Request) -> Response:
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not body.get("on", True):
        return JSONResponse({"ok": True, "message": await _stop_watch("aurora")})
    try:
        w = await start_watch(float(body.get("fps", 0.5)), None, "aurora")
    except (VisionError, ValueError) as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=409)
    return JSONResponse({"ok": True, **w.info()})


@mcp.custom_route("/identify", methods=["POST"])
async def http_identify(request: Request) -> Response:
    """Aurora asks this before the model answers when the newest reading is not a clear match."""
    return JSONResponse({"text": await identify()})


@mcp.custom_route("/presence", methods=["GET"])
async def http_presence(request: Request) -> Response:
    """Who the camera last confirmed. Aurora shows the owner's memories only when the owner is here alone."""
    on = face_model() is not None
    return JSONResponse({"faces": on, "owner": owner() if on else None, **PRESENCE})


@mcp.custom_route("/events", methods=["GET"])
async def http_events(request: Request) -> Response:
    since = float(request.query_params.get("since") or 0)
    limit = int(request.query_params.get("limit") or KEEP)
    items = events.since(since, limit)
    w = WATCHES.get("cam0")
    return JSONResponse({"watching": bool(w), "error": w.error if w else None, "now": time.time(),
                         "events": items, "text": "\n".join(fmt_event(e) for e in items)})


@mcp.custom_route("/config", methods=["GET", "POST"])
async def http_config(request: Request) -> Response:
    """GET: current models and the choices. POST {"gguf": path, "faces": path|""}: switch. A new image model
    is loaded on its next use; the running one is stopped first (never two on the CPU at once)."""
    if request.method == "POST":
        try:
            body = await request.json()
        except ValueError:
            body = {}
        gguf, faces = body.get("gguf"), body.get("faces")
        if gguf and gguf != CONFIG["gguf"]:
            hit = next((c for c in vlm_choices() if c["gguf"] == gguf), None)
            if not hit:
                return JSONResponse({"ok": False, "error": f"Not an image model with an mmproj: {gguf}"}, status_code=400)
            async with vlm.lock:
                vlm.stop()
                CONFIG.update(gguf=hit["gguf"], mmproj=hit["mmproj"])
        if faces is not None and faces != CONFIG["faces"]:
            if faces and not any(c["path"] == faces for c in face_choices()):
                return JSONResponse({"ok": False, "error": f"Not a face model folder: {faces}"}, status_code=400)
            CONFIG["faces"] = faces  # used once recognize_faces() is implemented
    return JSONResponse({"ok": True, "gguf": CONFIG["gguf"], "mmproj": CONFIG["mmproj"], "faces": CONFIG["faces"],
                         "vlm_choices": vlm_choices(), "face_choices": face_choices(),
                         "external_vlm": bool(VLM_URL)})


@mcp.custom_route("/status", methods=["GET"])
async def http_status(request: Request) -> Response:
    w = WATCHES.get("cam0")
    return JSONResponse({"camera_open": cam.running, "watch": w.info() if w else None,
                         "vlm": {"url": vlm.url, "running": vlm.running, "busy": vlm.lock.locked()},
                         "model": Path(CONFIG["gguf"]).name, "face_model": CONFIG["faces"] or None,
                         "stages": {"quality": True, "motion": True, "describe": True, "detect": False,
                                    "track": False, "faces": bool(CONFIG["faces"]), "tags": False, "ocr": False}})


@mcp.custom_route("/preview.mjpeg", methods=["GET"])
async def http_preview(request: Request) -> Response:
    if not cam.running:
        return Response("camera is off", status_code=409)

    async def stream():
        cam.viewers += 1
        seq = 0
        try:
            while cam.running:
                seq, frame = await asyncio.to_thread(cam.next_frame, seq, 1.0)
                if frame is None:
                    continue
                jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])[1].tobytes()
                yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpg)).encode()
                       + b"\r\n\r\n" + jpg + b"\r\n")
        finally:
            cam.viewers -= 1

    return StreamingResponse(stream(), media_type="multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store"})


def main():
    import uvicorn
    app = mcp.streamable_http_app(json_response=True, stateless_http=True, host=HOST)
    try:
        uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
    finally:
        vlm.stop()


if __name__ == "__main__":
    main()
