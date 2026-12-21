"""Aurora backend. Run: uvicorn backend:app --host 127.0.0.1 --port 8765
Deps: pip install fastapi uvicorn httpx
"""
import asyncio, ctypes, ipaddress, json, os, random, re, shutil, signal, sqlite3, stat, subprocess, sys, tempfile, time, uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

import voice as vc
from mcp_client import McpError, McpHub
from toolcalls import broken_calls, find_calls
from voice_streaming import PiperEngine, WordStreamingVoice

CFG = {
    "llm_url": os.getenv("LLM_URL") or os.getenv("OLLAMA_URL") or "http://127.0.0.1:8080",  # llama-server default port
    "api_key": "",  # Bearer token in use = the active saved key for llm_url (derived). Never sent to the UI.
    "api_keys": {},        # endpoint -> [{"id", "key", "added"}]: keys remembered per server. Never sent to the UI.
    "api_key_active": {},  # endpoint -> id of the key to use there
    "llm_api": os.getenv("LLM_API", "openai"),  # openai = llama.cpp / any OpenAI-style server, ollama = Ollama
    "model": os.getenv("AURORA_MODEL") or os.getenv("MODEL_NAME") or "",  # optional for llama.cpp
    "max_messages": 20,
    "max_tokens": 1_000_000,
    "think": "auto",  # off | auto | on
    "code_exec": True,
    "auto_exec": True,        # master switch: run commands/tools without a click and feed the output back to the model
    "auto_tools": True,       #   ...for MCP tool calls
    "auto_python": True,      #   ...for ```python blocks
    "auto_bash": True,        #   ...for ```bash / ```sh blocks
    "auto_safe_only": True,   # hold only Bash/Python scripts that match the language-specific risk patterns below
    "temperature": 0.7,       # None = let the server decide
    "top_p": 0.95,            # nucleus sampling cutoff; None = let the server decide
    "max_agent_steps": 6,     # automatic follow-up replies after auto-run results, per message
    "tool_timeout": 1530,     # seconds an MCP tool call may take
    "tts_enabled": True,
    "tts_model": os.getenv("TTS_MODEL_PATH")  # else the first Piper voice (.onnx + .onnx.json) in the models folder
                 or next((str(p) for p in sorted(vc.MODEL_DIR.glob("*.onnx")) if Path(f"{p}.json").is_file()), ""),
    "tts_speed": 0.915,
    "tts_crosslang": "table",    # non-English words with an English voice: table | espeak | off
    "stt_mode": "english",       # speech recognition: english | swahili | swanglish | multilingual
    "stt_silence_seconds": 2.5,  # pause required before live speech is submitted
    "stt_max_speech_seconds": 45.0,
    "learn_skills": True,        # allow validated ```skill records from the model
    "vision_url": os.getenv("AURORA_VISION_URL", "http://127.0.0.1:8791"),  # local vision service (vision/)
    "video_fps": 0.5,            # camera button: frames checked per second (the motion gate skips still ones)
    "vision_model": "",          # image model .gguf for the vision service ("" = its default)
    "face_model": "",            # face model folder (detection/ + recognition/ ONNX), "" = off
    "endpoints": [],             # model servers used before: [{"url", "api"}], offered in Settings
    "timeout": 450,           # seconds a Python/Bash script may run
    "output_cap": 20000,
}

# Auto-run is intentionally permissive for MCP tools. Only literal Bash/Python
# source is screened, line by line, for operations that can delete data,
# rewrite disks, elevate privileges, stop the machine, or kill processes.
BASH_RISK = [
    r"\brm\b[^\n]*(?:-[a-zA-Z]*r[a-zA-Z]*|--recursive)\b",
    r"\bsudo\b",
    r"\b(?:mkfs(?:\.[a-z0-9]+)?|wipefs|fdisk|sfdisk|parted|cryptsetup)\b",
    r"\bdd\b[^\n]*(?:\bif=|\bof=)",
    r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:ba)?sh\b",
    r"\bchmod\b[^\n]*-R[^\n]*(?:777|a\+rwx)",
    r"\bchown\b[^\n]*-R[^\n]+\s/(?:\s|$)",
    r":\(\)\s*\{",
    r">\s*/dev/(?:sd[a-z]|nvme\d+n\d+|vd[a-z])",
    r"\b(?:shutdown|reboot|poweroff|halt)\b",
    r"\b(?:pkill|killall)\b",
    r"\bkill\b[^\n]*(?:-9|-KILL)\b",
    r"\bsystemctl\b[^\n]*\b(?:disable|mask|stop)\b",
    r"\b(?:iptables|nft)\b[^\n]*\b(?:-F|flush)\b",
    r"\bgit\s+(?:reset\s+--hard|clean\s+-[a-zA-Z]*f[a-zA-Z]*)",
    # critical: things that can damage the system, its files or its access
    r"\bfind\b[^\n]*\s-(?:delete|exec(?:dir)?\s+(?:sudo\s+)?(?:rm|shred|mv))\b",
    r"\b(?:ssh|scp|sftp|ssh-copy-id)\b",
    r"\.ssh/",
    r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:sudo\s+)?(?:(?:ba|z|da|k|fi)?sh|python3?|perl|ruby|node)\b",
    r"\b(?:(?:ba|z|da|k)?sh|source|eval|\.)\s+[^\n]*(?:<\(|\$\(|`)\s*(?:curl|wget)\b",
    r"\b(?:shred|truncate|wipe|srm)\b",
    r"(?:>|\btee\b[^\n]*)\s*/(?:etc|boot|usr|bin|sbin|lib|lib64|var/lib)/",
    r">\s*(?:~|\$HOME|\"\$HOME\")/\.(?:bashrc|bash_profile|profile|zshrc|zprofile|xinitrc|config/autostart)",
    r"/proc/sysrq-trigger",
    r"\bcrontab\b[^\n]*\s-r\b",
    r"\b(?:userdel|usermod|passwd|chpasswd|visudo)\b",
    r"\bmv\b[^\n]*\s/dev/null\b",
    r"\b(?:apt(?:-get)?|dnf|yum|zypper)\b[^\n]*\b(?:remove|purge|autoremove|erase)\b",
    r"\b(?:pacman\s+-R|dpkg\s+(?:-r|-P|--remove|--purge))",
    r"\bchmod\b[^\n]*\b(?:000|0000)\b",
    r"\b(?:swapoff|umount|insmod|rmmod|modprobe\s+-r)\b",
]
PYTHON_RISK = BASH_RISK + [
    r"\bshutil\.rmtree\s*\(",
    r"\bos\.(?:remove|unlink|rmdir|removedirs|kill|killpg|chown)\s*\(",
    r"(?:\.|\bPath\([^\n]*\)\.)\s*(?:unlink|rmdir)\s*\(",
    # open() in any write mode ('w', 'a', 'x', '+'), positional or mode=, and pathlib's writers
    r"\bopen\s*\([^\n]*,\s*['\"][rbt]*[wax+][rbtwax+]*['\"]",
    r"\bopen\s*\([^\n]*\bmode\s*=\s*['\"][^'\"]*[wax+]",
    r"\.write_(?:text|bytes)\s*\(",
    r"\bexec\s*\([^\n]*(?:urlopen|requests\.get|httpx\.get)",
]
# Never run, not even with approval: the result sent back to the model is one of the lines below.
CATASTROPHIC = [
    r"--no-preserve-root",
    r"\brm\b[^\n]*\s(?:-[a-zA-Z]*[rR][a-zA-Z]*|--recursive)\b[^\n]*\s[\"']?(?:/\*?|~/?\*?|\$HOME/?\*?)[\"']?(?:\s|$|;|&|\|)",
    r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
    r"\bmkfs(?:\.[a-z0-9]+)?\b[^\n]*/dev/",
    r"\bdd\b[^\n]*\bof=/dev/(?:sd[a-z]|nvme\d|vd[a-z]|hd[a-z]|mmcblk\d)",
    r">\s*/dev/(?:sd[a-z]|nvme\d+n\d+|vd[a-z]|mmcblk\d)",
    r"\bchmod\b[^\n]*-R[^\n]*\s/(?:\s|$)",
    r"\bshutil\.rmtree\s*\(\s*(?:['\"](?:/|~)['\"]|Path\.home\(\)|os\.path\.expanduser\(\s*['\"]~['\"]\s*\))\s*\)",
]
WITTY = [
    "Nice try. The root directory has filed a restraining order against you.",
    "Request denied. This machine would like to keep existing, thanks.",
    "That command was intercepted and replaced with a nice cup of tea. ☕",
    "Self-destruct sequence cancelled. Please try again never.",
    "I'm afraid I can't do that, Dave. The filesystem and I have a good thing going.",
    "Blocked. --no-preserve-root? More like --no-preserve-career.",
    "Your disk asked me to tell you it's not you, it's this command.",
]
DATA = Path.home() / ".local/share/aurora"
DATA.mkdir(parents=True, exist_ok=True)
ATTACHMENTS = Path(os.getenv("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "aurora/attachments"
ATTACHMENTS.mkdir(parents=True, exist_ok=True, mode=0o700)
ATTACHMENT_MAX_BYTES = 100 * 1024 * 1024
db = sqlite3.connect(DATA / "history.db", check_same_thread=False)
db.executescript("""
CREATE TABLE IF NOT EXISTS conversations(id TEXT PRIMARY KEY, created REAL, title TEXT);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, conv_id TEXT, role TEXT, content TEXT, ts REAL);
""")
app = FastAPI(title="Aurora")

# ---------- config files, system prompt, memory ----------
CONF = Path.home() / ".config/aurora"
CONF.mkdir(parents=True, exist_ok=True)
SETTINGS, SKILLS, MCP = CONF / "settings.json", CONF / "skills.json", CONF / "mcp.json"
hub = McpHub()  # MCP servers from mcp.json
SYSTEM = ("You are Aurora, a desktop assistant. To act, reply with a fenced ```bash or ```python block; "
          "it runs automatically unless it contains a dangerous Bash or Python operation.")

def jload(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default

def _default_prompt():
    f = os.getenv("AURORA_PROMPT_FILE", "")
    try:
        return Path(f).read_text(encoding="utf-8").strip() or SYSTEM
    except Exception:
        return SYSTEM

DEFAULT_PROMPT = _default_prompt()
CFG["system_prompt"] = DEFAULT_PROMPT
ENV_KEY = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY") or ""
_saved = jload(SETTINGS, {})
CFG.update({k: v for k, v in _saved.items() if k in CFG})
if "exec_mode" in _saved and "auto_exec" not in _saved:  # settings written by the previous version
    CFG.update(auto_exec=_saved["exec_mode"] in ("auto_safe", "auto"), auto_safe_only=_saved["exec_mode"] != "auto")

def clean_key(k) -> str:
    return re.sub(r"\s+", "", str(k or "")).strip("\"'")

def endpoint_id(url) -> str:
    """The form a server address is remembered under: "HTTPS://api.x.com/v1/" and "https://api.x.com/v1" match."""
    return str(url or "").strip().rstrip("/").lower()

def endpoint_keys(url) -> list:
    return CFG["api_keys"].get(endpoint_id(url), [])

def key_for(url, key_id=None) -> str:
    """The key to send to a server: the chosen saved key, else its active one, else the environment's key."""
    keys = endpoint_keys(url)
    want = key_id or CFG["api_key_active"].get(endpoint_id(url))
    hit = next((k for k in keys if k["id"] == want), None) or (keys[0] if keys else None)
    return hit["key"] if hit else ENV_KEY

def remember_key(url, key: str) -> None:
    """Save a key for a server (once) and make it the one used there."""
    ep, key = endpoint_id(url), clean_key(key)
    if not ep or not key or key == ENV_KEY:
        return
    keys = CFG["api_keys"].setdefault(ep, [])
    hit = next((k for k in keys if k["key"] == key), None)
    if not hit:
        hit = {"id": uuid.uuid4().hex[:10], "key": key, "added": time.time()}
        keys.append(hit)
    CFG["api_key_active"][ep] = hit["id"]

def mask_key(key: str) -> str:
    return f"{key[:5]}…{key[-4:]}" if len(key) >= 14 else f"…{key[-2:]}" if len(key) > 4 else "…"

MAX_CONTEXT_TOKENS = 1_000_000

def clamp_context(v) -> int:
    try:
        return min(MAX_CONTEXT_TOKENS, max(1000, int(v)))
    except (TypeError, ValueError):
        return MAX_CONTEXT_TOKENS

CFG["max_tokens"] = clamp_context(CFG["max_tokens"])
if not isinstance(CFG["api_keys"], dict):
    CFG["api_keys"] = {}
if not isinstance(CFG["api_key_active"], dict):
    CFG["api_key_active"] = {}
if CFG["api_key"] and not CFG["api_keys"]:  # settings from before keys were remembered per server
    remember_key(CFG["llm_url"], CFG["api_key"])
CFG["api_key"] = key_for(CFG["llm_url"])

def remember_endpoint(url, api) -> None:
    """Keep a model server in the Settings list (once, newest first)."""
    url = str(url or "").strip()
    if not url:
        return
    rest = [e for e in CFG["endpoints"] if isinstance(e, dict) and endpoint_id(e.get("url")) != endpoint_id(url)]
    CFG["endpoints"] = [{"url": url, "api": api if api in ("openai", "ollama") else "openai"}] + rest[:29]

if not isinstance(CFG["endpoints"], list):
    CFG["endpoints"] = []
for _ep in list(CFG["api_keys"]):  # every server a key was saved for counts as used
    if not any(endpoint_id(e.get("url")) == _ep for e in CFG["endpoints"]):
        CFG["endpoints"].append({"url": _ep, "api": "openai"})
remember_endpoint(CFG["llm_url"], CFG["llm_api"])
if CFG["system_prompt"] == SYSTEM:  # never customised: follow the prompt file
    CFG["system_prompt"] = DEFAULT_PROMPT
db.execute("CREATE TABLE IF NOT EXISTS memories(id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, ts REAL)")
if "category" not in {r[1] for r in db.execute("PRAGMA table_info(memories)")}:  # memories saved before categories
    db.execute("ALTER TABLE memories ADD COLUMN category TEXT NOT NULL DEFAULT 'general'")

# Memory categories, in the order the prompt lists them. Older memories are "general".
MEMORY_CATEGORIES = {"identity": "Identity", "preference": "Preferences", "goal": "Goals", "idea": "Ideas",
                     "general": "General"}
CATEGORY_LINE = re.compile(r"^(identity|preference|goal|idea|general)s?\s*:\s*(.+)$", re.I)

def memory_category(c) -> str:
    c = str(c or "").strip().lower().rstrip("s")
    return c if c in MEMORY_CATEGORIES else "general"
db.commit()

AUTOMEM = ("If the user tells you something lasting about themselves, or asks you to remember something, "
           "save it by adding a fenced ```remember block with one short fact per line, each starting with its "
           "category: identity (who they are), preference (how they like things), goal (what they work toward), "
           "idea (plans, ideas), or general. Example line: \"goal: finish Aurora's memory layers\". "
           "It is saved silently.")
AUTOSKILL = ("When you learn a durable, reusable procedure that would improve future requests and no existing "
             "skill already covers it, you may add it with one fenced ```skill block containing JSON with "
             'a short "title", a one-line "when" (when to use it) and a concrete "description" (the steps). Do not create skills for one-off facts, '
             "preferences, guesses, or capabilities you do not actually have. Create at most one per reply.")
ATTACHMENT_GUIDANCE = ("Attached files arrive as <attachment kind=... name=... path=...> blocks. Text files are "
                       "included in full when they fit; documents as text converted with pandoc; audio as a "
                       "transcript. The original file is always at the absolute local path, and those files are "
                       "available to you. Inspect them with Bash, Python, or another suitable tool before "
                       "answering; do not claim that you cannot access the attachment.")

RUN_UNKNOWN_RULE = (
    "IMPORTANT, before running any program or script you did not write yourself (downloaded, attached, found "
    "on disk, a custom tool, in any language): if it is UTF-8 source code, read the whole file first and check "
    "what it does. Each run shows you only about 3000 characters of output, so read long files in parts "
    "(sed -n '1,150p' file, then '151,300p', ...). If it is a binary, never cat it: run it with --help or -h "
    "(or read its man page) and use only the arguments it documents. Unsure which it is: run `file <path>` first.")

MEMGATE = {"locked": False, "why": "", "owner": None}  # set by refresh_gate() before every model round

async def refresh_gate():
    """With the camera on, the owner's memories go into the prompt only when the face check confirms the owner
    alone. Rules can't stop a model from using what it already has, so the memories are simply left out."""
    MEMGATE.update(locked=False, why="", owner=None)
    if not VIDEO["on"]:
        return  # camera off: Aurora is on the owner's desktop, nothing to check
    try:
        async with httpx.AsyncClient(timeout=1.5) as c:
            p = (await c.get(vision_base() + "/presence")).json()
    except (httpx.HTTPError, ValueError):
        MEMGATE.update(locked=True, why="the camera service cannot be reached")
        return
    who = p.get("owner")
    if not p.get("faces") or not who:
        return  # no face model or no one enrolled: nothing to gate on
    names, others = p.get("names") or [], int(p.get("others") or 0)
    if names == [who] and not others:
        return
    seen = ", ".join(names + ([f"{others} unconfirmed"] if others else [])) or "no confirmed face"
    MEMGATE.update(locked=True, owner=who, why=f"the camera has not confirmed {who} alone (it sees: {seen})")

def skill_when(x: dict) -> str:
    """The one-line "when to use this": the saved `when`, else the first sentence of the instructions."""
    w = " ".join(str(x.get("when") or "").split())
    if not w:
        d = " ".join(str(x.get("description") or "").split())
        w = re.split(r"(?<=[a-z)\]][.!?])\s+(?=[A-Z])", d, 1)[0]
    return w[:160]

def find_skill(name: str):
    name = " ".join(name.split()).casefold().strip("`'\" ")
    items = [x for x in jload(SKILLS, []) if isinstance(x, dict) and x.get("title", "").strip()]
    return (next((x for x in items if x["title"].strip().casefold() == name), None)
            or next((x for x in items if name and (name in x["title"].casefold() or x["title"].casefold() in name)), None))

def system_text():
    base = CFG["system_prompt"] or DEFAULT_PROMPT
    locked = MEMGATE["locked"]
    parts = [base] + ([] if locked else [AUTOMEM]) + [ATTACHMENT_GUIDANCE]
    if CFG["code_exec"]:
        parts.append(RUN_UNKNOWN_RULE)
    if CFG["learn_skills"]:
        parts.append(AUTOSKILL)
    grouped: dict[str, list[str]] = {}
    for text, cat in db.execute("SELECT text, category FROM memories ORDER BY id"):
        grouped.setdefault(memory_category(cat), []).append(text)
    if locked and grouped:
        n = sum(map(len, grouped.values()))
        who = MEMGATE["owner"] or "the owner"
        parts.append(f"[hidden: {n} memories about {who}, because {MEMGATE['why']}. You don't know who this is: "
                     f"don't guess a name or anything about them. vision.identify (or person_claim when they say "
                     f"who they are) unlocks the memories once it confirms {who} alone. Nothing new is remembered "
                     "until then.]")
    elif grouped:
        parts.append("Things you remember about the user:\n" + "\n".join(
            f"{label}:\n- " + "\n- ".join(grouped[c]) for c, label in MEMORY_CATEGORIES.items() if c in grouped))
    if tools := hub.prompt_block():
        parts.append(tools)
    skills = [x for x in jload(SKILLS, []) if x.get("title", "").strip()]
    if skills:  # name + when to use only; the instructions are loaded when the model asks (use_skill)
        parts.append("Your skills. Before acting on a request that matches one, load its instructions by replying with "
                     "a fenced block whose language is use_skill and whose content is the skill name, then stop:\n"
                     "```use_skill\nSkill name\n```\n" + "\n".join(f"- {x['title'].strip()}: {skill_when(x)}" for x in skills))
    return "\n\n".join(parts)

# ---------- history ----------
def new_conv(first: str) -> str:
    cid = uuid.uuid4().hex[:12]
    db.execute("INSERT INTO conversations VALUES(?,?,?)", (cid, time.time(), first[:80]))
    db.commit()
    return cid

def add_msg(cid, role, content):
    db.execute("INSERT INTO messages(conv_id,role,content,ts) VALUES(?,?,?,?)", (cid, role, content, time.time()))
    db.commit()

VIDEO_BLOCK = re.compile(r'\n*<attachment kind="video"[^>]*>.*?</attachment>', re.S)

def context(cid):
    """Last N messages, then trimmed to the token budget (~4 chars/token). Whichever is smaller wins.
    Camera readings are kept on the newest user message only: older ones are stale and cost tokens."""
    rows = db.execute("SELECT role,content FROM messages WHERE conv_id=? ORDER BY id DESC LIMIT ?",
                      (cid, CFG["max_messages"])).fetchall()
    out, used, newest_user = [], 0, True
    for role, content in rows:
        if role == "user":
            if not newest_user:
                content = VIDEO_BLOCK.sub("", content)
            newest_user = False
        t = len(content) // 4 + 4
        if used + t > CFG["max_tokens"] and out:
            break
        out.append({"role": "user" if role == "code" else role, "content": content}); used += t
    return out[::-1]

def merge_roles(msgs):
    """Join neighbouring messages from the same role. Many chat templates reject two user turns in a row,
    which happens after command output (sent as a user turn) is followed by another message."""
    out = []
    for m in msgs:
        if out and out[-1]["role"] == m["role"]:
            out[-1] = {"role": m["role"], "content": out[-1]["content"] + "\n\n" + m["content"]}
        else:
            out.append(dict(m))
    return out

@app.get("/history")
def history(q: str = ""):
    if q:
        rows = db.execute("""SELECT DISTINCT c.id,c.created,c.title FROM conversations c
            LEFT JOIN messages m ON m.conv_id=c.id WHERE c.title LIKE ? OR m.content LIKE ?
            ORDER BY c.created DESC""", (f"%{q}%", f"%{q}%")).fetchall()
    else:
        rows = db.execute("SELECT id,created,title FROM conversations ORDER BY created DESC").fetchall()
    return [{"id": r[0], "created": r[1], "title": r[2]} for r in rows]

@app.get("/history/{cid}")
def history_get(cid: str):
    rows = db.execute("SELECT role,content,ts FROM messages WHERE conv_id=? ORDER BY id", (cid,)).fetchall()
    cut = max(0, len(rows) - len(context(cid)))
    ctx_start = sum(1 for r in rows[:cut] if r[0] != "code")  # index among the visible messages
    return {"id": cid, "messages": [{"role": r, "content": c, "ts": t} for r, c, t in rows if r != "code"],
            "context_starts_at": ctx_start}  # UI draws the "outside context" marker here

@app.delete("/history/{cid}")
def history_del(cid: str):
    db.execute("DELETE FROM messages WHERE conv_id=?", (cid,))
    db.execute("DELETE FROM conversations WHERE id=?", (cid,))
    db.commit()
    return {"ok": True}

# ---------- attachments ----------
@app.post("/attachments")
async def attachment_upload(request: Request, filename: str, kind: str = "file"):
    """Stream one local attachment into Aurora's private cache and return its absolute path.

    The model is deliberately given a filesystem path rather than file contents: it can then use
    the same reviewed/automatic Bash and Python workflow it uses for every other local file.
    """
    allowed = {"image", "audio", "text", "document", "file"}
    if kind not in allowed:
        raise HTTPException(400, "Unknown attachment type")
    try:
        announced = int(request.headers.get("content-length", "0"))
    except ValueError:
        announced = 0
    if announced > ATTACHMENT_MAX_BYTES:
        raise HTTPException(413, "Attachments are limited to 100 MiB each")

    # Browsers normally send only File.name, but strip both POSIX and Windows path components and
    # keep the cached name pleasant to use from a shell. A random parent makes collisions harmless.
    leaf = Path(filename.replace("\\", "/")).name
    safe = re.sub(r"[^\w .()+,@-]", "_", leaf, flags=re.UNICODE).strip(" .") or "attachment"
    attachment_id = uuid.uuid4().hex
    folder = ATTACHMENTS / attachment_id
    folder.mkdir(mode=0o700)
    target = folder / safe
    size = 0
    try:
        with target.open("xb") as output:
            async for chunk in request.stream():
                size += len(chunk)
                if size > ATTACHMENT_MAX_BYTES:
                    raise HTTPException(413, "Attachments are limited to 100 MiB each")
                output.write(chunk)
        target.chmod(0o600)
    except Exception:
        target.unlink(missing_ok=True)
        try:
            folder.rmdir()
        except OSError:
            pass
        raise

    path = target.resolve()
    try:
        info = await asyncio.to_thread(prepare_attachment, path, kind, safe)
    except Exception as e:  # never lose the upload over a conversion problem: fall back to the path alone
        info = {"kind": kind, "note": f"Could not read it ({str(e)[:120]})",
                "prompt": attachment_block(kind, safe, path, None, note="Aurora could not read this file itself.")}
    return {"id": attachment_id, "name": safe, "path": str(path), "size": size,
            "mime": request.headers.get("content-type", "application/octet-stream")[:200], "kind": kind, **info}

# ---------- what the model is told about each attachment ----------
DOC_EXT = re.compile(r"\.(pdf|docx?|odt|rtf|xlsx?|ods|pptx?|odp|epub|html?)$", re.I)
AUDIO_MAX_SECONDS = 30 * 60  # longer recordings are transcribed up to this point

def inline_limit() -> int:
    """Characters of file text put straight into the message: about half the context budget (~4 chars/token),
    so one big file does not push the whole conversation out of the model's context."""
    return min(200_000, max(4000, int(CFG["max_tokens"]) * 2))

def attachment_block(kind, name, path, body, **attrs) -> str:
    head = " ".join(f"{k}={json.dumps(str(v))}" for k, v in {"kind": kind, "name": name, "path": path, **attrs}.items()
                    if v is not None)
    if body is None:
        return f"<attachment {head} />"
    body = body.replace("</attachment", "<\\/attachment")
    return f"<attachment {head}>\n{body}\n</attachment>"

def clip(text: str, full_path) -> str:
    n = inline_limit()
    if len(text) <= n:
        return text
    return text[:n] + f"\n[... cut off after {n:,} of {len(text):,} characters. The full text is in {full_path}]"

def file_type(path):
    """`file` says what the bytes are: ("text/plain", "utf-8"), ("application/pdf", "binary"), ..."""
    if not shutil.which("file"):
        return "", ""
    r = subprocess.run(["file", "-b", "--mime-type", "--mime-encoding", str(path)], capture_output=True, text=True, timeout=20)
    mime, _, rest = r.stdout.strip().partition(";")
    return mime.strip(), rest.split("charset=")[-1].strip().lower()

def prepare_attachment(path: Path, kind: str, name: str) -> dict:
    """Blocking. Returns {"kind", "note" (shown on the chip), "prompt" (the block sent to the model)}."""
    mime, charset = file_type(path)
    if kind == "file":  # "Any file": work out what it really is
        kind = ("audio" if mime.startswith(("audio/", "video/")) else "image" if mime.startswith("image/")
                else "document" if DOC_EXT.search(name) else "text" if charset in ("utf-8", "us-ascii") else "file")

    if kind == "text":
        if charset not in ("utf-8", "us-ascii"):
            why = f"`file` reports {mime or 'unknown type'}, charset {charset or 'unknown'}"
            return {"kind": kind, "note": f"Not UTF-8 ({charset or '?'}): path only",
                    "prompt": attachment_block(kind, name, path, None, note=f"{why}: not UTF-8, so it was not "
                                               "included. Read it from the path, converting the encoding if needed.")}
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        return {"kind": kind, "note": "Included as text" + (" (cut)" if len(text) > inline_limit() else ""),
                "prompt": attachment_block(kind, name, path, clip(text, path), encoding=charset)}

    if kind == "document":
        out = path.with_name(path.name + ".txt")
        if path.suffix.lower() == ".pdf":  # pandoc writes PDFs but cannot read them
            tool, cmd = "pdftotext", ["pdftotext", "-layout", str(path), str(out)]
        else:
            tool, cmd = "pandoc", ["pandoc", str(path), "-t", "plain", "--wrap=none", "-o", str(out)]
        skills = ("Use your document-related skills and tools on the original file for anything the "
                  "text does not show (layout, images, formulas, editing).")
        if not shutil.which(cmd[0]):
            err = f"{tool} is not installed"
        else:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            err = "" if r.returncode == 0 and out.is_file() else (r.stderr.strip()[-160:] or f"{tool} failed")
        text = out.read_text(encoding="utf-8", errors="replace").strip() if not err else ""
        if err or not text:
            why = err or "no text found (it may be scanned images and need OCR)"
            return {"kind": kind, "note": f"Not converted: {why[:80]}",
                    "prompt": attachment_block(kind, name, path, None, note=f"Could not convert to text with {tool}: "
                                               f"{why}. {skills}")}
        return {"kind": kind, "note": f"Converted to text with {tool}" + (" (cut)" if len(text) > inline_limit() else ""),
                "prompt": attachment_block(kind, name, path, clip(text, out), converted_text=out,
                                           note=f"Plain text converted with {tool}: formatting, images and some "
                                                f"table layout are lost. {skills}")}

    if kind == "audio":
        if not vc.speech.ready:
            why = "still loading" if vc.speech.loading else (vc.speech.error or "not available")
            return {"kind": kind, "note": "Not transcribed: speech recognition " + ("is still loading" if vc.speech.loading else "unavailable"),
                    "prompt": attachment_block(kind, name, path, None, note=f"Not transcribed: Aurora's speech recognition is {why}.")}
        try:
            samples, cut = vc.decode_audio_file(path, AUDIO_MAX_SECONDS)
        except Exception as e:
            return {"kind": kind, "note": "Not transcribed: could not decode",
                    "prompt": attachment_block(kind, name, path, None, note=f"Not transcribed: {str(e)[:200]}")}
        text = vc.transcribe_samples(samples)
        if not text:
            return {"kind": kind, "note": "No speech detected",
                    "prompt": attachment_block(kind, name, path, None, note="No speech detected by Aurora's speech recognition.")}
        out = path.with_name(path.name + ".transcript.txt")
        out.write_text(text, encoding="utf-8")
        cut_note = f" Only the first {AUDIO_MAX_SECONDS // 60} minutes were transcribed." if cut else ""
        return {"kind": kind, "note": "Transcribed" + (" (first 30 min)" if cut else ""),
                "prompt": attachment_block(kind, name, path, clip(text, out), transcript=out,
                                           note=f"Transcript by Aurora's English speech recognition; it may contain "
                                                f"recognition errors.{cut_note}")}

    return {"kind": kind, "note": "", "prompt": attachment_block(kind, name, path, None)}

@app.delete("/attachments/{attachment_id}")
def attachment_delete(attachment_id: str):
    """Remove an attachment that was dismissed before it was sent."""
    if not re.fullmatch(r"[0-9a-f]{32}", attachment_id):
        raise HTTPException(404, "Attachment not found")
    folder = ATTACHMENTS / attachment_id
    if not folder.is_dir():
        raise HTTPException(404, "Attachment not found")
    for item in folder.iterdir():
        if item.is_file() or item.is_symlink():
            item.unlink()
    try:
        folder.rmdir()
    except OSError:
        raise HTTPException(409, "Attachment cache entry is not empty")
    return {"ok": True}

# ---------- runner ----------
RUNS: dict[str, dict] = {}
INTERP = {"bash": ["bash"], "sh": ["bash"], "python": ["python3"], "py": ["python3"]}

def risk_check(code: str, lang: str):
    """Return source line numbers that require review. MCP tool calls are always trusted for auto-run."""
    lang = lang.lower()
    if lang == "tool":
        return []
    patterns = PYTHON_RISK if lang in ("python", "py") else BASH_RISK
    hits = []
    for i, line in enumerate(code.splitlines(), 1):
        if any(re.search(p, line, re.I) for p in patterns):
            hits.append(i)
    return hits

def catastrophic(code: str, lang: str) -> bool:
    """Commands that are never run, approved or not (rm -rf /, fork bombs, formatting disks...)."""
    return lang.lower() != "tool" and any(re.search(p, line, re.I) for line in code.splitlines() for p in CATASTROPHIC)

def needs_review(lang: str, code: str) -> bool:
    """Would this block wait for the user (or be blocked) instead of running on its own?"""
    l = lang.lower()
    if l == "tool":
        return not (CFG["auto_exec"] and CFG["auto_tools"])
    if l not in INTERP or not CFG["code_exec"]:
        return False
    if catastrophic(code, l):
        return True
    kind = "python" if l in ("python", "py") else "bash"
    if not CFG["auto_exec"] or not CFG[AUTO_KEY[kind]]:
        return True
    return bool(CFG["auto_safe_only"] and risk_check(code, l))

def register_run(lang: str, code: str, conv_id: str | None = None) -> dict:
    return public(_register(lang, code, conv_id))

def _register(lang: str, code: str, conv_id: str | None = None, readonly: bool = False, destructive: bool = False) -> dict:
    lang = lang.lower()
    path = None
    if lang != "tool":
        if lang not in INTERP:
            raise HTTPException(400, f"Unsupported language: {lang}")
        fd, path = tempfile.mkstemp(prefix="aurora_", suffix=".sh" if "sh" in lang else ".py")
        with os.fdopen(fd, "w") as f:
            f.write(code)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)  # private
    rid = uuid.uuid4().hex[:10]
    RUNS[rid] = {"id": rid, "lang": lang, "path": path, "code": code, "status": "waiting",
                 "risky_lines": risk_check(code, lang), "proc": None, "task": None, "orig": code,
                 "conv_id": conv_id, "readonly": readonly, "destructive": destructive}
    if catastrophic(code, lang):
        RUNS[rid].update(status="blocked", exit_code=126, duration=0, output=random.choice(WITTY), truncated=False)
        cleanup(RUNS[rid])
    return RUNS[rid]

TOOL_KEYS = ("action", "tool", "name", "method", "function", "command")

def server_as_tool(call: dict, args: dict) -> tuple[dict, dict]:
    """<function=computer_use_linux><parameter=action>list_apps: the server's name used as the tool, the real
    tool in a parameter. Becomes server=computer_use_linux, tool=list_apps, the other parameters as arguments."""
    name = str(call.get("tool", "")).strip()
    tools = hub.tools()
    if not any(t["server"] == name for t in tools) or any(t["name"] == name for t in tools):
        return call, args
    own = {t["name"] for t in tools if t["server"] == name}
    for k in TOOL_KEYS:
        if isinstance(args.get(k), str) and args[k].strip() in own:
            rest = {a: v for a, v in args.items() if a != k}
            if isinstance(rest.get("arguments"), dict) and len(rest) == 1:  # {"action": X, "arguments": {...}}
                rest = rest["arguments"]
            return {"server": name, "tool": args[k].strip()}, rest
    raise McpError(f'"{name}" is a server, not a tool. Its tools: {", ".join(sorted(own))}. '
                   f'Call one as {{"server": "{name}", "tool": "<tool>", "arguments": {{...}}}}.')

def register_tool_run(code: str, conv_id: str | None) -> dict:
    """Validate a ```tool block from the model and register it. Raises ValueError / McpError with a message
    the model can act on."""
    try:
        call = json.loads(code)
    except ValueError as e:
        raise ValueError(f'The tool block is not valid JSON ({e}). Use {{"server": ..., "tool": ..., "arguments": {{...}}}}.')
    if not isinstance(call, dict):
        raise ValueError("The tool block must be a JSON object.")
    if str(call.get("tool", "")).strip().lower() in ("list_tools", "mcp.list", "list-tools"):
        # answered here, not sent to a server: shown to the model through the same channel as a tool error
        raise McpError(hub.listing(str(call.get("server", "")).strip(), str((call.get("arguments") or {}).get("prefix", ""))))
    args = call.get("arguments", call.get("args", {})) or {}
    if not isinstance(args, dict):
        raise ValueError('"arguments" must be a JSON object.')
    call, args = server_as_tool(call, args)
    t = hub.resolve(call.get("server"), call.get("tool"))
    missing = [k for k in (t["schema"].get("required") or []) if k not in args]
    if missing:  # tell the model the real structure instead of running a call that must fail
        raise McpError(f"{t['server']}.{t['name']} is missing required parameter(s): {', '.join(missing)}. "
                       f"Structure (* = required):\n{hub.signature(t, 300)}")
    pretty = json.dumps({"server": t["server"], "tool": t["name"], "arguments": args}, indent=2, ensure_ascii=False)
    return _register("tool", pretty, conv_id, readonly=t["readonly"], destructive=t["destructive"])

def public(r):
    return {k: v for k, v in r.items() if k not in ("proc", "task", "path", "conv_id", "resume")}

@app.get("/runs")
def runs_list():
    """Every run this backend still knows, so the Console survives a new chat or a page reload."""
    return {"runs": [public(r) for r in RUNS.values()]}

def format_run_result(r):
    out = r.get("output") or "(empty)"
    if len(out) > 3000:
        out = out[:1000] + "\n[... truncated ...]\n" + out[-2000:]
    limit = CFG["tool_timeout"] if r["lang"] == "tool" else CFG["timeout"]
    if r["status"] == "blocked":
        return (f"[Automated message — not typed by the user. Aurora refused to run your {r['lang']} script because "
                f"it would destroy the system. It was not run and cannot be approved.]\n{r['output']}")
    status = {"timeout": f"TIMED OUT after {limit}s", "aborted": "stopped by the user"}.get(
        r["status"], f"exit code {r.get('exit_code')}")
    what, noun = ("tool output", "tool call") if r["lang"] == "tool" else ("code execution output", "script")
    how = "was run automatically" if r.get("auto") else "was approved and run"
    head = (f"[Automated {what} — not typed by the user. The {noun} you proposed {how}"
            + ("" if r["lang"] == "tool" else " on the user's machine")
            + (" after they edited it" if r.get("edited") else "") + ". Use this in your next reply.]")
    code = f"\n{noun.capitalize()} that ran:\n{r['code']}\n" if r.get("edited") else ""
    return f"{head}{code}\n--- {r['lang']} - {status} ---\n{out}"

class ReviewIn(BaseModel):
    lang: str
    code: str

class ActionIn(BaseModel):
    action: str  # y n c r ab
    comment: str = ""

class EditIn(BaseModel):
    code: str

@app.post("/run/review")
def run_review(b: ReviewIn):
    if not CFG["code_exec"]:
        raise HTTPException(403, "Code execution is off")
    return register_run(b.lang, b.code)

async def execute(r):
    r["status"] = "running"; t0 = time.time()
    if r["lang"] == "tool":
        return await execute_tool(r, t0)
    proc = await asyncio.create_subprocess_exec(
        *INTERP[r["lang"]], r["path"], stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL, start_new_session=True)
    r["proc"] = proc
    buf = b""
    async def read():
        nonlocal buf
        while chunk := await proc.stdout.read(4096):
            if len(buf) < CFG["output_cap"]:
                buf += chunk
    try:
        await asyncio.wait_for(asyncio.gather(read(), proc.wait()), CFG["timeout"])
        r["status"] = "done"
    except asyncio.TimeoutError:
        kill(proc); r["status"] = "timeout"
    except asyncio.CancelledError:  # the chat turn was interrupted: don't leave the script running
        kill(proc); r["status"] = "aborted"; cleanup(r)
        raise
    if r.get("aborted"):
        r["status"] = "aborted"
    r.update(exit_code=proc.returncode, duration=round(time.time() - t0, 2),
             output=buf[:CFG["output_cap"]].decode(errors="replace"),
             truncated=len(buf) >= CFG["output_cap"])
    cleanup(r)

async def execute_tool(r, t0):
    """Run one MCP tool call. It runs as its own task so the Stop button can cancel just this call."""
    call = json.loads(r["code"])  # validated when it was registered; re-read because the user may have edited it
    task = asyncio.ensure_future(hub.call(call.get("server"), call.get("tool"), call.get("arguments") or {},
                                          CFG["tool_timeout"]))
    r["task"] = task
    try:
        await asyncio.wait({task})
    except asyncio.CancelledError:
        task.cancel(); r["status"] = "aborted"
        raise
    status, code = "done", 0
    if task.cancelled():
        text, status, code = "Stopped by the user", "aborted", 1
    elif exc := task.exception():
        text, code = (str(exc) or type(exc).__name__), 1
        if isinstance(exc, asyncio.TimeoutError):
            status = "timeout"
    else:
        text, is_err = task.result()
        code = 1 if is_err else 0
    if code and status == "done":  # the tool refused the call: show the structure so the model can fix it
        try:
            text += "\nStructure (* = required):\n" + hub.signature(hub.resolve(call.get("server"), call.get("tool")), 300)
        except McpError:
            pass
    if code and call.get("server") == "vision" and "nobody is identified" not in text:
        text += "\n" + FACE_FAIL  # a failed look must not leave room to guess who is there
    r.update(status=status, exit_code=code, duration=round(time.time() - t0, 2),
             output=text[:CFG["output_cap"]], truncated=len(text) > CFG["output_cap"])

def cleanup(r):
    if r.get("path") and os.path.exists(r["path"]):
        os.unlink(r["path"])

def kill(proc):
    try:
        os.killpg(proc.pid, 9)
    except ProcessLookupError:
        pass

def abort(r):
    """Stop a running script or tool call."""
    r["aborted"] = True
    if r.get("task"):
        r["task"].cancel()
    elif r.get("proc"):
        kill(r["proc"])

@app.post("/run/{rid}/edit")
def run_edit(rid: str, b: EditIn):
    r = RUNS.get(rid)
    if not r or r["status"] != "waiting":
        raise HTTPException(409, "This script can no longer be edited")
    if r["lang"] == "tool":
        try:
            call = json.loads(b.code)
            assert isinstance(call, dict) and isinstance(call.get("arguments", {}), dict)
        except Exception:
            raise HTTPException(400, "A tool call must be a JSON object with server, tool and arguments")
    else:
        Path(r["path"]).write_text(b.code)
    r.update(code=b.code, risky_lines=risk_check(b.code, r["lang"]), edited=True)
    return public(r)

@app.post("/run/{rid}/action")
async def run_action(rid: str, b: ActionIn):
    r = RUNS.get(rid)
    if not r:
        raise HTTPException(404, "Unknown run")
    a = b.action
    if a == "y" and r["status"] == "waiting":
        try:
            await execute(r)
        except Exception as e:  # e.g. interpreter missing
            r.update(status="done", exit_code=1, duration=0, output=f"Could not run: {e}", truncated=False)
        if r.get("conv_id"):
            add_msg(r["conv_id"], "code", format_run_result(r))
            if resume_after_approval(r):
                return {**public(r), "resumed": True}
    elif a == "n":
        r["status"] = "rejected"
    elif a == "ab" and r["status"] == "running":
        abort(r)
    elif a == "c":   # assumption: c = copy; UI puts r["code"] on the clipboard
        return {"code": r["code"]}
    elif a == "r":   # assumption: r = send back to the model for revision (UI handles it)
        r["status"] = "revise"; r["comment"] = b.comment
    elif a == "t":
        raise HTTPException(501, "Interactive PTY is milestone 10")
    return public(r)

def resume_after_approval(r) -> bool:
    """Once the last held command of a reply has run, let the model carry on with its output.
    Returns True when a new model turn was started."""
    cid, ctx = r.get("conv_id"), r.pop("resume", None)
    if not ctx or any(x.get("conv_id") == cid and x["status"] == "waiting" for x in RUNS.values()):
        return False
    ws, slot, text = ctx
    if (t := slot.get("task")) and not t.done():  # the user already started something else
        return False
    slot["task"] = asyncio.create_task(agent_loop(ws, text, cid, slot))
    return True

AUTO_KEY = {"tool": "auto_tools", "python": "auto_python", "bash": "auto_bash"}

def run_kind(r) -> str:
    if r["lang"] == "tool":
        return "tool"
    return "python" if INTERP[r["lang"]][0].startswith("python") else "bash"

def should_auto(r) -> bool:
    """Does this run start without waiting for the user's click? MCP annotations are hints, not a gate:
    the review gate applies to source code matched by the Bash/Python rules."""
    return not needs_review(r["lang"], r["code"])

# ---------- chat ----------
# replies are parsed by toolcalls.find_calls (fences + XML/JSON tool-call formats)
CODEY = re.compile(r"\b(code|script|bug|function|python|bash|refactor|error|compile)\b", re.I)

def want_think(text: str):
    m = CFG["think"]
    return True if m == "on" else (bool(CODEY.search(text)) if m == "auto" else False)

def save_memories(block: str) -> list[str]:
    """One fact per line, optionally "category: fact". Returns the saved lines as "category: fact"."""
    have = {r[0].lower() for r in db.execute("SELECT text FROM memories")}
    saved = []
    for line in block.splitlines()[:5]:
        t = line.strip().lstrip("-• ").strip()
        cat = "general"
        if m := CATEGORY_LINE.match(t):
            cat, t = memory_category(m.group(1)), m.group(2).strip()
        t = t[:200]
        if t and t.lower() not in have:
            db.execute("INSERT INTO memories(text,ts,category) VALUES(?,?,?)", (t, time.time(), cat))
            have.add(t.lower()); saved.append(f"{cat}: {t}")
    db.commit()
    return saved

def save_skill(block: str) -> dict | None:
    """Validate and persist one model-authored prompt skill when it is genuinely new."""
    try:
        item = json.loads(block)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(item, dict):
        return None
    title = " ".join(str(item.get("title", "")).split())[:80]
    description = str(item.get("description", "")).strip()[:6000]
    when = " ".join(str(item.get("when", "")).split())[:160]
    if not title or not description:
        return None
    items = jload(SKILLS, [])
    if not isinstance(items, list):
        items = []
    key = title.casefold()
    if any(str(existing.get("title", "")).strip().casefold() == key for existing in items
           if isinstance(existing, dict)):
        return None
    learned = {"id": uuid.uuid4().hex[:8], "title": title, "when": when, "description": description}
    items.append(learned)
    SKILLS.write_text(json.dumps(items[-100:], indent=2))
    return learned

_tts = {"path": None, "engine": None}

async def get_tts():
    """The loaded Piper voice, or None if speech is off or the model file is missing."""
    path = CFG["tts_model"]
    if not CFG["tts_enabled"] or not Path(path).is_file():
        return None
    if _tts["engine"] is None or _tts["path"] != path:
        try:
            _tts["engine"] = await asyncio.to_thread(PiperEngine, path, CFG["tts_speed"])
            _tts["path"] = path
        except Exception:
            _tts["engine"] = None
            return None
    _tts["engine"].length_scale = float(CFG["tts_speed"])
    _tts["engine"].crosslang = CFG["tts_crosslang"]
    return _tts["engine"]

def is_local(url: str) -> bool:
    """True for localhost / LAN servers (llama.cpp, Ollama). Hosted APIs reject llama.cpp-only request fields."""
    host = (urlparse(url if "://" in url else "http://" + url).hostname or "").lower()
    if host in ("localhost", "") or host.endswith(".local") or host.endswith(".lan"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return False

def openai_url(base: str, tail: str) -> str:
    """Build .../chat/completions or .../models from whatever the user typed:
    http://127.0.0.1:8080 | https://api.openai.com/v1 | https://openrouter.ai/api/v1 |
    https://generativelanguage.googleapis.com/v1beta/openai | a full .../chat/completions URL."""
    base = base.strip().rstrip("/")
    u = urlparse(base if "://" in base else "https://" + base)
    if u.hostname == "api.groq.com" and u.path in ("", "/"):  # Groq's OpenAI API lives under /openai/v1
        base = f"{u.scheme}://{u.netloc}/openai/v1"
    if base.endswith("/chat/completions"):
        return base if tail == "chat/completions" else base[: -len("chat/completions")] + tail
    if re.search(r"/v\d+[a-z0-9]*(/openai)?$", base) or base.endswith("/openai"):
        return f"{base}/{tail}"
    return f"{base}/v1/{tail}"

def auth_headers(key: str | None = None) -> dict:
    key = clean_key(CFG["api_key"] if key is None else key)
    return {"Authorization": f"Bearer {key}"} if key else {}

def api_message(resp) -> str:
    """The server's own error text (Groq/OpenAI/OpenRouter send {"error": {"message": ...}}), if it can be read."""
    try:
        d = resp.json()
        e = d.get("error", d) if isinstance(d, dict) else d
        m = e.get("message") if isinstance(e, dict) else e
        return str(m or "")[:300]
    except Exception:
        try:
            return resp.text.strip()[:200]
        except Exception:
            return ""

def explain(resp) -> str:
    """Status + hint + what the server said + the exact URL that was called."""
    code = resp.status_code
    msg = api_message(resp)
    return f"{code}{http_hint(code)}" + (f". Server says: {msg}" if msg else "") + f". Called: {resp.request.url}"

def http_hint(code: int) -> str:
    return {401: " (the API key was rejected: check it in Settings)", 403: " (access denied for this API key)",
            404: " (wrong server address or model name)", 429: " (rate limited or out of credit)"}.get(code, "")

def sampling() -> dict:
    """Temperature / top_p when set; left out entirely when None so the server uses its own defaults."""
    vals = {k: CFG[k] for k in ("temperature", "top_p") if CFG[k] is not None}
    return vals

async def llm_stream(messages, think: bool):
    """Yields ("thinking" | "content", text) from llama.cpp / OpenAI-style servers or Ollama."""
    base = CFG["llm_url"].rstrip("/")
    async with httpx.AsyncClient(timeout=None, headers=auth_headers()) as c:
        if CFG["llm_api"] == "ollama":
            body = {"model": CFG["model"], "stream": True, "think": think, "messages": messages}
            if opts := sampling():
                body["options"] = opts
            async with c.stream("POST", f"{base}/api/chat", json=body) as resp:
                if resp.is_error:
                    await resp.aread()
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    obj = json.loads(line)
                    if obj.get("done_reason"):
                        yield "finish", obj["done_reason"]
                    m = obj.get("message", {})
                    if m.get("thinking"):
                        yield "thinking", m["thinking"]
                    if m.get("content"):
                        yield "content", m["content"]
            return
        body = {"stream": True, "messages": messages, **sampling()}
        if is_local(base):  # llama.cpp understands this; OpenAI & co. answer 400 to unknown fields
            body["chat_template_kwargs"] = {"enable_thinking": think}
        if CFG["model"]:
            body["model"] = CFG["model"]
        async with c.stream("POST", openai_url(base, "chat/completions"), json=body) as resp:
            if resp.is_error:
                await resp.aread()
            resp.raise_for_status()
            ended = False  # saw finish_reason or [DONE]: otherwise the connection just died
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    ended = True
                    break
                try:
                    obj = json.loads(data)
                    if isinstance(obj, dict) and obj.get("error"):  # llama.cpp can send an error chunk mid-stream
                        e = obj["error"]
                        yield "finish", "server error: " + str(e.get("message", e) if isinstance(e, dict) else e)[:200]
                        ended = True
                        break
                    ch = obj["choices"][0]
                    d = ch.get("delta", {})
                except (ValueError, KeyError, IndexError):
                    continue
                if ch.get("finish_reason"):
                    ended = True
                    yield "finish", ch["finish_reason"]  # "stop" = the model ended; "length" = the server cut it off
                if t := (d.get("reasoning_content") or d.get("reasoning")):
                    yield "thinking", t
                if d.get("content"):
                    yield "content", d["content"]
            if not ended:
                yield "finish", "connection closed before the end of the reply"

@app.post("/llm/test")
async def llm_test(b: dict | None = None):
    """Check a server address + key (the values currently typed in Settings, saved or not) and list its models."""
    b = b or {}
    base = (b.get("llm_url") or CFG["llm_url"]).rstrip("/")
    api = b.get("llm_api") or CFG["llm_api"]
    key = clean_key(b.get("api_key")) or key_for(base, b.get("api_key_id"))
    url = f"{base}/api/tags" if api == "ollama" else openai_url(base, "models")
    try:
        async with httpx.AsyncClient(timeout=10, headers=auth_headers(key), follow_redirects=True) as c:
            r = await c.get(url)
            r.raise_for_status()
            data = r.json()
    except httpx.HTTPStatusError as e:
        return {"ok": False, "error": f"Server answered {explain(e.response)}"}
    except (httpx.HTTPError, ValueError):
        return {"ok": False, "error": "Could not reach that address"}
    items = data.get("models") if api == "ollama" else data.get("data")
    names = [(m.get("name") or m.get("id") or "") for m in (items or []) if isinstance(m, dict)]
    return {"ok": True, "models": sorted(n for n in names if n)[:300]}

REVIEW_NOTICE = "A review is waiting for you now. Open the Aurora console to continue."

def waits_for_user(lang: str, code: str) -> bool:
    """A block that will sit in the Console until approved (blocked ones never wait)."""
    return needs_review(lang, code) and not catastrophic(code, lang)

async def model_round(ws: WebSocket, text: str, cid: str, slot: dict) -> str:
    """One model reply. Returns "continue" when automatic results were produced and the model should answer
    them, "error" if the model failed, else "stop"."""
    await ws.send_json({"type": "start", "conv_id": cid, "status": "Thinking"})

    prev = slot.get("voice")  # a follow-up reply must not talk over the previous one
    if prev and prev.thread and prev.thread.is_alive():
        await asyncio.to_thread(prev.thread.join, 30)
    voice = None
    eng = await get_tts()
    if eng:
        async def send_audio(b: bytes):
            await ws.send_bytes(b)
        await ws.send_json({"type": "audio_format", "sample_rate": eng.sample_rate})
        voice = slot["voice"] = WordStreamingVoice(eng, send_audio, asyncio.get_running_loop())
        voice.start()
    speak = vc.TTSFilter()

    await refresh_gate()
    msgs = [{"role": "system", "content": system_text()}] + merge_roles(context(cid))
    finish = None
    answer, scan = "", 0  # scan: where to look for the next completed code block
    stream = llm_stream(msgs, want_think(text))
    try:
        try:
            async for kind, piece in stream:
                if kind == "finish":
                    finish = piece
                    continue
                if kind == "thinking":
                    await ws.send_json({"type": "thinking", "text": piece})  # never spoken
                    continue
                full, cut = answer + piece, None
                for c in find_calls(full, scan):
                    scan = c.end
                    if needs_review(c.lang, c.code):
                        cut = c.end  # a command waits for the user: stop typing right after it
                        break
                if cut is not None:
                    piece = full[len(answer):cut] if cut > len(answer) else ""
                    for tag in ("tool_call", "function_calls", "tool_use"):  # cut before its end tag: close it
                        if (answer + piece).count(f"<{tag}>") > (answer + piece).count(f"</{tag}>"):
                            piece += f"\n</{tag}>"
                answer += piece
                if piece:
                    await ws.send_json({"type": "delta", "text": piece})
                    if voice and (spoken := speak.feed(piece)):
                        voice.add_words(spoken)
                if cut is not None:
                    break
        finally:
            await stream.aclose()  # closes the HTTP stream, so the server stops generating too
        if voice:
            if tail := speak.flush():
                voice.add_words(tail)
            if any(waits_for_user(c.lang, c.code) for c in find_calls(answer)):
                voice.say(REVIEW_NOTICE)
            voice.close()
    except httpx.HTTPStatusError as e:
        if voice: voice.cancel()
        code = e.response.status_code
        await ws.send_json({"type": "error", "message": f"Model error {explain(e.response)}"})
        return "error"
    except httpx.HTTPError:
        if voice: voice.cancel()
        await ws.send_json({"type": "error", "message": "Model is offline"})
        return "error"
    except asyncio.CancelledError:
        if voice: voice.cancel()
        add_msg(cid, "assistant", answer + " [stopped]")
        try:
            await ws.send_json({"type": "done", "conv_id": cid, "stopped": True})
        except Exception:
            pass
        raise
    if answer:
        add_msg(cid, "assistant", answer)
    if finish and finish not in ("stop", "tool_calls"):  # cut off by the model server, not by Aurora
        print(f"[aurora] model reply ended early: finish_reason={finish} chars={len(answer)} msgs={len(msgs)}", flush=True)
        await ws.send_json({"type": "notice", "message": f"The model server stopped this reply early ({finish}). "
                            "'length' = its token limit or context window ran out (raise -n / --ctx-size on the server)."})

    produced = hold = False  # produced: results the model should see now | hold: something waits for the user
    for bad in broken_calls(answer):  # an unreadable call would otherwise end the reply in silence
        add_msg(cid, "code", "[Automated tool output — not typed by the user. Your tool call could not be read, so "
                f"nothing ran. As written:]\n{bad}\n[Write it again, complete: <tool_call><function=NAME>"
                "<parameter=KEY>VALUE</parameter></function></tool_call>, or a ```tool block with "
                '{"server": ..., "tool": ..., "arguments": {...}}.]')
        produced = True
    for call in find_calls(answer):  # fences, plus XML / JSON tool-call formats (toolcalls.py)
        lang, code = call.lang, call.code
        l = lang
        if l == "remember":
            if MEMGATE["locked"]:
                continue  # not confirmed as the owner: a visitor's facts must not become the owner's memories
            if saved := save_memories(code):
                await ws.send_json({"type": "remembered", "items": saved})
            continue
        if l == "use_skill":
            sk = find_skill(code)
            titles = [x["title"] for x in jload(SKILLS, []) if isinstance(x, dict) and x.get("title")]
            add_msg(cid, "code", (f"[Automated message — not typed by the user. Instructions of the skill '{sk['title']}'. "
                                  f"Follow them for the current request.]\n{sk.get('description', '')}") if sk else
                    f"[Automated message — not typed by the user. No skill named '{code.strip()}'. Skills: {'; '.join(titles)}]")
            produced = True
            continue
        if l == "skill" and CFG["learn_skills"]:
            if learned := save_skill(code):
                await ws.send_json({"type": "learned_skill", "skill": learned})
            continue
        if l == "tool":
            try:
                r = register_tool_run(code, cid)
            except (ValueError, McpError) as e:  # bad call: tell the model so it can fix it
                add_msg(cid, "code", f"[Automated tool output — not typed by the user. The tool call was not run.]\n{e}")
                produced = True
                continue
        elif l in INTERP and CFG["code_exec"]:
            r = _register(lang, code, cid)
        else:
            continue
        if r["status"] == "blocked":  # never run: the model gets the refusal and answers it
            await ws.send_json({"type": "review", "run": public(r), "auto": True})
            add_msg(cid, "code", format_run_result(r))
            produced = True
            continue
        # once one command waits for the user, later ones wait too (they may depend on it)
        if hold or not should_auto(r):
            hold = True
            r["resume"] = (ws, slot, text)  # approving it picks the conversation up again
            await ws.send_json({"type": "review", "run": public(r)})
            continue
        r["auto"] = True
        r["status"] = "running"
        await ws.send_json({"type": "review", "run": public(r), "auto": True})
        try:
            await execute(r)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # e.g. interpreter missing
            r.update(status="done", exit_code=1, duration=0, output=f"Could not run: {e}", truncated=False)
        add_msg(cid, "code", format_run_result(r))
        await ws.send_json({"type": "run_result", "run": public(r)})
        produced = True
    return "continue" if produced and not hold else "stop"

async def chat_turn(ws: WebSocket, text: str, cid: str | None, slot: dict):
    cid = cid or new_conv(text)
    saved = text
    if block := await video_block():  # user prompts only: automatic follow-up rounds never get camera readings
        saved += "\n\n" + block
        await ws.send_json({"type": "video_attached", "text": "\n\n" + block})
    add_msg(cid, "user", saved)
    await agent_loop(ws, text, cid, slot)

async def agent_loop(ws: WebSocket, text: str, cid: str, slot: dict):
    """Model replies until nothing new ran, something waits for the user, or the step limit is hit."""
    steps = 0
    while True:
        outcome = await model_round(ws, text, cid, slot)
        if outcome == "error":
            return
        if outcome != "continue":
            break
        steps += 1
        if steps > CFG["max_agent_steps"]:
            await ws.send_json({"type": "notice", "message":
                                f"Paused after {steps - 1} automatic steps. Send a message to keep going."})
            break
    await ws.send_json({"type": "done", "conv_id": cid})

async def interrupt(ws: WebSocket, slot: dict):
    """Cancel generation and speech. Running commands are only killed by an explicit stop."""
    t = slot.get("task")
    if t and not t.done():
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
    if v := slot.get("voice"):
        v.cancel(); slot["voice"] = None
    try:
        await ws.send_json({"type": "audio_stop"})
    except Exception:
        pass

@app.websocket("/ws/aurora")
async def ws_aurora(ws: WebSocket):
    await ws.accept()
    slot = {"task": None, "voice": None}
    try:
        while True:
            msg = await ws.receive_json()
            if msg.get("type") == "chat" and msg.get("text", "").strip():
                await interrupt(ws, slot)
                slot["task"] = asyncio.create_task(chat_turn(ws, msg["text"], msg.get("conv_id"), slot))
            elif msg.get("type") == "stop":
                await interrupt(ws, slot)
                for r in RUNS.values():
                    if r["status"] == "running":
                        abort(r)
    except WebSocketDisconnect:
        if (t := slot.get("task")) and not t.done(): t.cancel()
        if v := slot.get("voice"): v.cancel()

# ---------- camera (the vision service in vision/ does the work; Aurora only switches it and reads it) ----------
VIDEO = {"on": False, "seen": 0.0}  # seen: service clock at the last reading attached to a message
_vision = {"proc": None}

def vision_base() -> str:
    return str(CFG["vision_url"]).rstrip("/")

def _die_with_parent():
    try:
        ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG: never leave the service behind
    except OSError:
        pass

async def vision_up(timeout: float = 1.5) -> bool:
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            return (await c.get(vision_base() + "/status")).status_code == 200
    except httpx.HTTPError:
        return False

@app.on_event("startup")
async def _start_vision():
    """Start the vision service unless one already answers. It is light until used: the camera opens only for
    a watch or snapshot, and its llama-server starts on the first image and stops after 10 idle minutes."""
    if not is_local(vision_base()):
        return
    if await vision_up():
        await push_vision_config()
        return
    here = Path(__file__).resolve().parent
    log = open(DATA / "vision.log", "ab")
    _vision["proc"] = subprocess.Popen([sys.executable, "-m", "vision"], cwd=here, stdout=log, stderr=log,
                                       stdin=subprocess.DEVNULL, preexec_fn=_die_with_parent)
    async def connect_when_ready():
        for _ in range(40):
            if await vision_up(0.5):
                await push_vision_config()
                mcp_resync()  # its tools appear for the model as soon as it answers
                return
            await asyncio.sleep(0.5)
    t = asyncio.create_task(connect_when_ready())
    _bg.add(t)
    t.add_done_callback(_bg.discard)

@app.on_event("shutdown")
async def _stop_vision():
    if (p := _vision["proc"]) and p.poll() is None:
        p.terminate()

async def push_vision_config() -> str:
    """Send the chosen image and face models to the vision service. Returns an error message or ""."""
    body = {"faces": CFG["face_model"] or ""}
    if CFG["vision_model"]:
        body["gguf"] = CFG["vision_model"]
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            d = (await c.post(vision_base() + "/config", json=body)).json()
    except (httpx.HTTPError, ValueError):
        return "the vision service is not running"
    return "" if d.get("ok") else d.get("error", "the vision service refused the models")

@app.get("/vision/options")
async def vision_options():
    """Image and face models the vision service can use, for the Settings dropdowns."""
    try:
        async with httpx.AsyncClient(timeout=3) as c:
            return (await c.get(vision_base() + "/config")).json()
    except (httpx.HTTPError, ValueError):
        return {"ok": False, "error": "The vision service is not running", "vlm_choices": [], "face_choices": []}

FACE_FAIL = ("No face check happened, so nobody is identified: use no remembered name and none of anyone's "
             "personal memories; tell the user the face check failed.")

async def video_block() -> str:
    """The camera readings since the last message, as an attachment block (empty when the camera is off)."""
    if not VIDEO["on"]:
        return ""
    try:
        async with httpx.AsyncClient(timeout=1.5) as c:
            d = (await c.get(vision_base() + "/events", params={"since": VIDEO["seen"]})).json()
    except (httpx.HTTPError, ValueError):
        return ""
    if not d.get("watching"):
        VIDEO["on"] = False
        return ""
    VIDEO["seen"] = d.get("now", time.time())
    body = d.get("text") or "No readings yet: the camera has just started."
    faces = (d.get("events") or [{}])[-1].get("faces") or []
    if any(f.startswith("maybe ") or f == "unknown person" for f in faces):
        # Not a clear match: check now (it looks twice at a maybe) instead of trusting the model to ask for it.
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                check = (await c.post(vision_base() + "/identify")).json().get("text", "")
            body += "\n\nFresh face check, done before your reply:\n" + check
        except (httpx.HTTPError, ValueError):
            body += "\n\nFresh face check failed. " + FACE_FAIL
    return attachment_block("video", "Camera", None, body, note=(
        "Automatic readings from the user's webcam by a small local vision model, oldest first. A time range "
        "means nothing changed in that span. Use them only if they matter for this message; for a fresh or "
        "closer look call the vision tools. People: only the newest \"faces:\" names say who is here now, never "
        "memories, earlier messages or looks. A name is that person. \"maybe X\", \"unknown person\", a person "
        "with no faces, or \"who is this?\": call vision.identify first (it looks twice at a maybe): "
        "{\"server\": \"vision\", \"tool\": \"identify\", \"arguments\": {}}. Until it says match, give them no "
        "remembered name and none of anyone's personal memories."))

class VideoIn(BaseModel):
    on: bool

@app.get("/video")
async def video_get():
    if VIDEO["on"]:
        try:
            async with httpx.AsyncClient(timeout=1.5) as c:
                VIDEO["on"] = bool((await c.get(vision_base() + "/status")).json().get("watch"))
        except (httpx.HTTPError, ValueError):
            VIDEO["on"] = False
    return {"on": VIDEO["on"], "preview": vision_base() + "/preview.mjpeg"}

@app.post("/video")
async def video_set(b: VideoIn):
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(vision_base() + "/watch", json={"on": b.on, "fps": CFG["video_fps"]})
        d = r.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "The vision service is not running (see ~/.local/share/aurora/vision.log)")
    if not d.get("ok"):
        raise HTTPException(409, d.get("error") or "Could not start the camera")
    VIDEO.update(on=b.on, seen=time.time() if b.on else 0.0)
    return {"on": b.on, "preview": vision_base() + "/preview.mjpeg"}

# ---------- voice (speech-to-text, voices) ----------
@app.on_event("startup")
async def _load_stt():
    asyncio.get_running_loop().run_in_executor(None, vc.speech.load, CFG["stt_mode"])

@app.get("/voice/status")
def voice_status():
    return {"stt": vc.speech.ready, "stt_loading": vc.speech.loading, "stt_error": vc.speech.error,
            "stt_mode": vc.speech.mode,
            "tts": Path(CFG["tts_model"]).is_file(), "tts_enabled": CFG["tts_enabled"]}

@app.get("/voice/stt_modes")
def voice_stt_modes():
    return [{"value": k, "label": v["label"], "available": vc.mode_available(k)} for k, v in vc.STT_MODES.items()]

@app.get("/voice/voices")
def voice_voices():
    out = []
    for p in sorted(vc.MODEL_DIR.glob("*.onnx")):
        if Path(str(p) + ".json").exists():  # Piper voices ship a matching .onnx.json
            out.append({"name": p.stem, "path": str(p)})
    return out

@app.post("/speech/transcribe")
async def speech_transcribe(request: Request):
    if not vc.speech.ready:
        detail = "Speech engine is still loading" if vc.speech.loading else (vc.speech.error or "Speech engine is not ready")
        raise HTTPException(503, detail)
    try:
        upload = (await request.form()).get("file")
        if upload is None or not hasattr(upload, "read"):
            raise ValueError("Missing audio file")
        samples = vc.decode_audio_upload(await upload.read())
        if not len(samples):
            raise ValueError("Empty audio")
    except Exception as e:
        raise HTTPException(400, f"Could not read the audio: {e}")
    try:
        text = await asyncio.to_thread(vc.speech.transcribe, samples)
    except Exception as e:
        raise HTTPException(500, f"Transcription failed: {type(e).__name__}: {str(e)[:200]}")
    return {"status": "success", "text": text}

@app.websocket("/ws/live_audio")
async def ws_live_audio(ws: WebSocket):
    await vc.run_live(ws, CFG["stt_silence_seconds"], CFG["stt_max_speech_seconds"])

def public_settings():
    """Settings for the UI. Keys never leave the backend: only a masked form and an id per saved key."""
    keys = {ep: [{"id": k["id"], "mask": mask_key(k["key"]), "added": k.get("added")} for k in ks]
            for ep, ks in CFG["api_keys"].items() if ks}
    return {**CFG, "api_key": "", "api_key_set": bool(CFG["api_key"]), "api_keys": keys,
            "env_key_set": bool(ENV_KEY)}

def save_settings_file():
    saved = {**CFG, "api_key": ""}  # derived from api_keys on load; an environment key stays out of the file
    SETTINGS.write_text(json.dumps(saved, indent=2))
    os.chmod(SETTINGS, stat.S_IRUSR | stat.S_IWUSR)  # the file holds API keys

@app.delete("/llm/keys/{key_id}")
def forget_key(key_id: str):
    for ep, keys in list(CFG["api_keys"].items()):
        CFG["api_keys"][ep] = [k for k in keys if k["id"] != key_id]
        if not CFG["api_keys"][ep]:
            del CFG["api_keys"][ep]
        if CFG["api_key_active"].get(ep) == key_id:
            del CFG["api_key_active"][ep]
    CFG["api_key"] = key_for(CFG["llm_url"])
    save_settings_file()
    return public_settings()

@app.get("/settings")
def get_settings():
    return public_settings()

@app.post("/settings")
async def set_settings(patch: dict):
    new_key = patch.pop("api_key", None)   # a newly typed key: remembered for this server and used there
    key_id = patch.pop("api_key_id", None)  # or: which saved key of this server to use
    patch.pop("api_keys", None); patch.pop("api_key_active", None)  # only changed through the routes above
    patch.pop("endpoints", None)  # grows by itself from the servers that get saved
    vision_before = (CFG["vision_model"], CFG["face_model"])
    for k in ("llm_url", "model"):
        if isinstance(patch.get(k), str):
            patch[k] = patch[k].strip()
    CFG.update({k: v for k, v in patch.items() if k in CFG})
    if isinstance(new_key, str) and clean_key(new_key):
        remember_key(CFG["llm_url"], new_key)
    elif isinstance(key_id, str) and any(k["id"] == key_id for k in endpoint_keys(CFG["llm_url"])):
        CFG["api_key_active"][endpoint_id(CFG["llm_url"])] = key_id
    CFG["api_key"] = key_for(CFG["llm_url"])
    for k in ("auto_exec", "auto_tools", "auto_python", "auto_bash", "auto_safe_only", "learn_skills"):
        CFG[k] = bool(CFG[k])
    CFG["max_tokens"] = clamp_context(CFG["max_tokens"])
    try:
        CFG["max_agent_steps"] = min(30, max(1, int(CFG["max_agent_steps"])))
    except (TypeError, ValueError):
        CFG["max_agent_steps"] = 6
    for k, lo, hi in (("temperature", 0.0, 2.0), ("top_p", 0.01, 1.0)):
        if CFG[k] is not None:  # None = server default
            try:
                CFG[k] = round(min(hi, max(lo, float(CFG[k]))), 3)
            except (TypeError, ValueError):
                CFG[k] = None
    try:
        CFG["video_fps"] = round(min(5.0, max(0.05, float(CFG["video_fps"]))), 2)
    except (TypeError, ValueError):
        CFG["video_fps"] = 0.5
    for k, lo, hi, fallback in (("stt_silence_seconds", 0.5, 10.0, 2.5),
                                ("stt_max_speech_seconds", 10.0, 120.0, 45.0)):
        try:
            CFG[k] = round(min(hi, max(lo, float(CFG[k]))), 2)
        except (TypeError, ValueError):
            CFG[k] = fallback
    if CFG["stt_mode"] not in vc.STT_MODES:
        CFG["stt_mode"] = "english"
    if CFG["tts_crosslang"] not in ("table", "espeak", "off"):
        CFG["tts_crosslang"] = "table"
    if "stt_mode" in patch:  # a no-op when that mode is already loaded
        asyncio.get_running_loop().run_in_executor(None, vc.speech.load, CFG["stt_mode"])
    if not str(CFG["system_prompt"]).strip():
        CFG["system_prompt"] = DEFAULT_PROMPT  # empty = reset to default
    for k in ("vision_model", "face_model"):
        CFG[k] = str(CFG[k] or "").strip()
    remember_endpoint(CFG["llm_url"], CFG["llm_api"])
    save_settings_file()
    out = public_settings()
    if (CFG["vision_model"], CFG["face_model"]) != vision_before and (err := await push_vision_config()):
        out["vision_error"] = err
    return out

# ---------- memory ----------
@app.get("/memory")
def memory_list():
    return [{"id": r[0], "text": r[1], "ts": r[2], "category": memory_category(r[3])}
            for r in db.execute("SELECT id,text,ts,category FROM memories ORDER BY id DESC")]

@app.get("/memory/categories")
def memory_categories():
    return [{"value": k, "label": v} for k, v in MEMORY_CATEGORIES.items()]

@app.post("/memory")
def memory_add(b: dict):
    text = str(b.get("text", "")).strip()
    if not text:
        raise HTTPException(400, "Nothing to remember")
    db.execute("INSERT INTO memories(text,ts,category) VALUES(?,?,?)",
               (text, time.time(), memory_category(b.get("category")))); db.commit()
    return {"ok": True}

@app.patch("/memory/{mid}")
def memory_edit(mid: int, b: dict):
    """Recategorize and/or reword one memory."""
    if "category" in b:
        cat = str(b["category"] or "").strip().lower().rstrip("s")
        if cat not in MEMORY_CATEGORIES:
            raise HTTPException(400, f"Category must be one of: {', '.join(MEMORY_CATEGORIES)}")
        db.execute("UPDATE memories SET category=? WHERE id=?", (cat, mid))
    if text := str(b.get("text") or "").strip():
        db.execute("UPDATE memories SET text=? WHERE id=?", (text, mid))
    db.commit()
    return {"ok": True}

@app.delete("/memory/{mid}")
def memory_del(mid: int):
    db.execute("DELETE FROM memories WHERE id=?", (mid,)); db.commit()
    return {"ok": True}

# ---------- skills (persistent prompt procedures, manual or model-authored) ----------
@app.get("/skills")
def skills_get():
    return jload(SKILLS, [])

@app.put("/skills")
def skills_put(items: list[dict]):
    clean = [{"id": str(i.get("id") or uuid.uuid4().hex[:8]),
              "title": " ".join(str(i.get("title", "")).split())[:80],
              "when": " ".join(str(i.get("when", "")).split())[:160],
              "description": str(i.get("description", "")).strip()[:6000]} for i in items[:100]]
    SKILLS.write_text(json.dumps(clean, indent=2))
    return clean

# ---------- MCP servers (standard {"mcpServers": {...}} format, see mcp_client.py) ----------
def mcp_config():
    return jload(MCP, {"mcpServers": {}})

_bg: set = set()

def mcp_resync():
    """Connect in the background: the first run of an npx server can take a while. Call from async code."""
    t = asyncio.create_task(hub.sync(mcp_config()))
    _bg.add(t)
    t.add_done_callback(_bg.discard)

@app.on_event("startup")
async def _start_mcp():
    mcp_resync()

@app.on_event("shutdown")
async def _stop_mcp():
    await hub.close()

@app.get("/mcp")
def mcp_get():
    return {"path": str(MCP), "config": mcp_config()}

@app.put("/mcp")
async def mcp_put(cfg: dict):
    servers = cfg.get("mcpServers")
    if not isinstance(servers, dict):
        raise HTTPException(400, "mcpServers must be an object")
    for name, v in servers.items():
        if not isinstance(v, dict) or not (v.get("command") or v.get("url")):
            raise HTTPException(400, f"{name} needs a command or a url")
    MCP.write_text(json.dumps(cfg, indent=2))
    mcp_resync()
    return {"path": str(MCP), "config": cfg}

@app.get("/mcp/status")
def mcp_status():
    cfg = mcp_config()
    return {"servers": hub.status(cfg), "tool_count": len(hub.tools())}

@app.post("/mcp/reload")
async def mcp_reload():
    mcp_resync()  # also retries servers that failed
    return {"ok": True}

# ---------- serve the built React UI (looked up per request, so building later just works) ----------
from fastapi.responses import FileResponse, HTMLResponse

def ui_dirs():
    here = Path(__file__).resolve().parent
    return [Path(p) for p in filter(None, [os.getenv("AURORA_UI")])] + [
        here / "frontend" / "dist", here / "dist", here / "static"]

def find_ui():
    return next((d for d in ui_dirs() if (d / "index.html").is_file()), None)

@app.get("/{path:path}")
def serve_ui(path: str):
    d = find_ui()
    if d is None:
        looked = "".join(f"<li><code>{x}</code></li>" for x in ui_dirs())
        return HTMLResponse(f"""<body style="font:16px system-ui;max-width:640px;margin:60px auto;line-height:1.6">
<h2>Aurora is running, but the interface isn't built yet</h2>
<p>In a terminal:</p><pre>cd {Path(__file__).resolve().parent}/frontend
npm install
npm run build</pre><p>Then refresh this page. No restart needed.</p>
<p>Looked for <code>index.html</code> in:</p><ul>{looked}</ul></body>""")
    f = (d / path).resolve()
    if path and f.is_file() and (d.resolve() in f.parents) and f.name != "index.html":
        # Vite puts a content hash in every asset name, so an asset never changes once served
        hashed = path.startswith("assets/")
        return FileResponse(f, headers={"Cache-Control": "public, max-age=31536000, immutable" if hashed else "no-cache"})
    # index.html names the current build's assets: always revalidate it, or Electron keeps showing an old
    # build from its HTTP cache after a rebuild (it guesses freshness when no Cache-Control is sent)
    return FileResponse(d / "index.html", headers={"Cache-Control": "no-cache"})
