"""Minimal MCP (Model Context Protocol) client for Aurora. No third-party SDK needed.

Transports
  stdio            {"command": "npx", "args": [...], "env": {...}}
  streamable HTTP  {"url": "https://host/mcp", "headers": {...}}
  legacy SSE       {"url": "http://host/sse"}   (auto-detected from a /sse URL, or "transport": "sse")

Only httpx (already an Aurora dependency) is needed, and only for URL servers.
"""
import asyncio, json, os, re, shutil, signal
from urllib.parse import urljoin

PROTOCOL = "2025-03-26"
CLIENT = {"name": "aurora", "version": "0.2"}


class McpError(Exception):
    pass


IMAGE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "aurora-mcp")

def _save_image(c: dict) -> str:
    """The model cannot see image bytes, so save the image and give it the path: an image tool can read that."""
    import base64, hashlib, time
    mime = c.get("mimeType") or "image/png"
    try:
        raw = base64.b64decode(c.get("data") or "", validate=False)
        if not raw:
            raise ValueError("empty")
        os.makedirs(IMAGE_DIR, exist_ok=True)
        ext = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/webp": "webp", "image/gif": "gif"}.get(mime, "png")
        path = os.path.join(IMAGE_DIR, f"{int(time.time())}-{hashlib.sha1(raw).hexdigest()[:8]}.{ext}")
        with open(path, "wb") as f:
            f.write(raw)
        old = sorted(os.listdir(IMAGE_DIR))[:-60]  # keep the latest 60 images
        for n in old:
            try:
                os.remove(os.path.join(IMAGE_DIR, n))
            except OSError:
                pass
        return (f"[image saved: {path} ({mime}). You cannot see it yourself: to look at it, pass this path as `source` "
                "to an image tool such as vision.use_vision.]")
    except (ValueError, OSError):
        return f"[image: {mime}, could not be saved]"


def _result_text(res: dict) -> tuple[str, bool]:
    """Flatten a tools/call result into (text, is_error)."""
    parts = []
    for c in res.get("content") or []:
        t = c.get("type")
        if t == "text":
            parts.append(c.get("text", ""))
        elif t == "image":
            parts.append(_save_image(c))
        elif t == "resource":
            rs = c.get("resource") or {}
            parts.append(rs.get("text") or f"[resource: {rs.get('uri', '')}]")
        else:
            parts.append(json.dumps(c))
    if not parts and res.get("structuredContent") is not None:
        parts.append(json.dumps(res["structuredContent"], indent=2))
    return "\n".join(parts) or "(no output)", bool(res.get("isError"))


class McpServer:
    def __init__(self, name: str, cfg: dict):
        self.name, self.cfg = name, cfg
        self.tools: list[dict] = []
        self.summary = ""
        self.ready = False
        self._next = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._proc = None
        self._tasks: list[asyncio.Task] = []
        self._http = None
        self._session = None      # streamable-HTTP session id
        self._proto = PROTOCOL
        self._post_url = None     # legacy SSE: where to POST
        self._endpoint_evt = None
        self.stderr_tail = ""
        url = cfg.get("url")
        self.kind = ("sse" if (cfg.get("transport") == "sse" or (url and url.rstrip("/").endswith("/sse")))
                     else "http") if url else "stdio"

    # ---------------- lifecycle ----------------
    async def connect(self):
        if self.kind == "stdio":
            await self._start_stdio()
        elif self.kind == "sse":
            await self._start_sse()
        timeout = float(self.cfg.get("startup_timeout", 90))  # first npx run may download packages
        res = await self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                                "clientInfo": CLIENT}, timeout=timeout)
        self._proto = res.get("protocolVersion") or PROTOCOL
        info = res.get("serverInfo") or {}
        self.summary = (self.cfg.get("description") or (res.get("instructions") or "").strip()
                        or info.get("title") or "").strip()
        await self.notify("notifications/initialized")
        self.tools = await self._list_tools()
        self.ready = True

    async def close(self):
        self.ready = False
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(McpError("server closed"))
        self._pending.clear()
        p, self._proc = self._proc, None
        if p and p.returncode is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    p.terminate()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(p.wait(), 3)
            except asyncio.TimeoutError:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        if self._http:
            try:
                await self._http.aclose()
            except Exception:
                pass
            self._http = None

    # ---------------- stdio ----------------
    async def _start_stdio(self):
        cmd = self.cfg["command"]
        env = {**os.environ, **{k: str(v) for k, v in (self.cfg.get("env") or {}).items()}}
        try:
            self._proc = await asyncio.create_subprocess_exec(
                shutil.which(cmd, path=env.get("PATH")) or cmd, *[str(a) for a in self.cfg.get("args") or []],
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=env, cwd=self.cfg.get("cwd") or None, start_new_session=True,
                limit=32 * 1024 * 1024)  # tool results can be one very long JSON line
        except (FileNotFoundError, PermissionError) as e:
            raise McpError(f"Could not start '{cmd}': {e.strerror or e}")
        self._tasks.append(asyncio.create_task(self._stdio_reader()))
        self._tasks.append(asyncio.create_task(self._stderr_reader()))

    async def _stdio_reader(self):
        try:
            while line := await self._proc.stdout.readline():
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue  # stray log line on stdout
                await self._on_message(msg)
        except Exception:
            pass
        finally:
            self._dead("server process exited" + (f": {self.stderr_tail.strip()[-300:]}" if self.stderr_tail.strip() else ""))

    async def _stderr_reader(self):
        try:
            while chunk := await self._proc.stderr.read(4096):
                self.stderr_tail = (self.stderr_tail + chunk.decode(errors="replace"))[-2000:]
        except Exception:
            pass

    def _dead(self, why: str):
        self.ready = False
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(McpError(why))
        self._pending.clear()

    # ---------------- legacy SSE ----------------
    async def _start_sse(self):
        import httpx
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=15), follow_redirects=True)
        self._endpoint_evt = asyncio.Event()
        self._tasks.append(asyncio.create_task(self._sse_reader()))
        try:
            await asyncio.wait_for(self._endpoint_evt.wait(), 20)
        except asyncio.TimeoutError:
            raise McpError("SSE server did not announce a message endpoint")

    async def _sse_reader(self):
        headers = {"Accept": "text/event-stream", **(self.cfg.get("headers") or {})}
        try:
            async with self._http.stream("GET", self.cfg["url"], headers=headers) as r:
                if r.status_code >= 400:
                    raise McpError(f"HTTP {r.status_code} from {self.cfg['url']}")
                async for event, data in _sse_events(r):
                    if event == "endpoint":
                        self._post_url = urljoin(self.cfg["url"], data.strip())
                        self._endpoint_evt.set()
                    elif event in ("message", ""):
                        try:
                            await self._on_message(json.loads(data))
                        except ValueError:
                            pass
        except Exception as e:
            self._dead(f"SSE connection lost: {e}")
        else:
            self._dead("SSE connection closed")

    # ---------------- JSON-RPC plumbing ----------------
    async def _on_message(self, msg: dict):
        if "id" in msg and ("result" in msg or "error" in msg):
            fut = self._pending.pop(msg["id"], None)
            if fut and not fut.done():
                if "error" in msg:
                    fut.set_exception(McpError((msg["error"] or {}).get("message", "MCP error")))
                else:
                    fut.set_result(msg.get("result") or {})
        elif "method" in msg and "id" in msg:  # request from the server
            if msg["method"] == "ping":
                await self._write({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
            else:
                await self._write({"jsonrpc": "2.0", "id": msg["id"],
                                   "error": {"code": -32601, "message": "Not supported by Aurora"}})

    async def _write(self, obj: dict):
        if self.kind == "stdio":
            if not self._proc or self._proc.returncode is not None:
                raise McpError("server is not running")
            try:
                self._proc.stdin.write((json.dumps(obj) + "\n").encode())
                await self._proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                raise McpError("server closed its input")
        elif self.kind == "sse":
            r = await self._http.post(self._post_url, json=obj, headers=self.cfg.get("headers") or {})
            if r.status_code >= 400:
                raise McpError(f"HTTP {r.status_code} from message endpoint")

    async def notify(self, method: str, params: dict | None = None):
        msg = {"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})}
        if self.kind == "http":
            await self._http_post(msg, None, 30)
        else:
            await self._write(msg)

    async def request(self, method: str, params: dict | None = None, timeout: float = 60):
        rid = self._next
        self._next += 1
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        if self.kind == "http":
            try:
                reply = await self._http_post(msg, rid, timeout)
            except McpError as e:
                # 404 on a session = server restarted or expired it; per spec, start a new session once
                if not (self._session and method != "initialize" and str(e).startswith("HTTP 404")):
                    raise
                self._session = None
                await self.connect()
                reply = await self._http_post(msg, rid, timeout)
            if "error" in reply:
                raise McpError((reply["error"] or {}).get("message", "MCP error"))
            return reply.get("result") or {}
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._write(msg)
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise McpError(f"{method} timed out after {timeout:g}s")
        finally:
            self._pending.pop(rid, None)

    # ---------------- streamable HTTP ----------------
    async def _http_post(self, payload: dict, want_id, timeout: float) -> dict:
        import httpx
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=15), follow_redirects=True)
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   **(self.cfg.get("headers") or {})}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
            headers["MCP-Protocol-Version"] = self._proto

        async def go():
            async with self._http.stream("POST", self.cfg["url"], json=payload, headers=headers) as r:
                if sid := r.headers.get("mcp-session-id"):
                    self._session = sid
                if r.status_code >= 400:
                    body = (await r.aread()).decode(errors="replace")[:200]
                    raise McpError(f"HTTP {r.status_code} {body}".strip())
                if want_id is None:  # notification: 202 Accepted, nothing to read
                    return {}
                if "text/event-stream" in r.headers.get("content-type", ""):
                    async for _event, data in _sse_events(r):
                        try:
                            m = json.loads(data)
                        except ValueError:
                            continue
                        for x in (m if isinstance(m, list) else [m]):
                            if x.get("id") == want_id and ("result" in x or "error" in x):
                                return x
                    raise McpError("stream ended without a reply")
                m = json.loads(await r.aread())
                for x in (m if isinstance(m, list) else [m]):
                    if x.get("id") == want_id:
                        return x
                raise McpError("reply did not match the request")

        try:
            return await asyncio.wait_for(go(), timeout)
        except asyncio.TimeoutError:
            raise McpError(f"{payload.get('method')} timed out after {timeout:g}s")
        except httpx.HTTPError as e:
            raise McpError(f"connection failed: {e}")

    # ---------------- MCP calls ----------------
    async def _list_tools(self) -> list[dict]:
        out, cursor = [], None
        for _ in range(20):
            res = await self.request("tools/list", {"cursor": cursor} if cursor else {}, timeout=30)
            out += res.get("tools") or []
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return out

    async def call_tool(self, tool: str, args: dict, timeout: float = 540) -> tuple[str, bool]:
        res = await self.request("tools/call", {"name": tool, "arguments": args or {}}, timeout=timeout)
        return _result_text(res)


async def _sse_events(resp):
    """Yield (event, data) from a Server-Sent-Events response."""
    event, data = "", []
    async for line in resp.aiter_lines():
        if line == "":
            if data:
                yield event, "\n".join(data)
            event, data = "", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
    if data:
        yield event, "\n".join(data)


def _type(v: dict) -> str:
    if not isinstance(v, dict):
        return "any"
    if v.get("enum"):
        return "|".join(json.dumps(x) if not isinstance(x, str) else x for x in v["enum"][:8])
    t = v.get("type")
    return "/".join(t) if isinstance(t, list) else (t or "any")


class McpHub:
    """All connected servers. Aurora's backend talks only to this."""

    def __init__(self):
        self.servers: dict[str, McpServer] = {}
        self.errors: dict[str, str] = {}
        self.connecting: set[str] = set()
        self.cfg: dict = {}
        self._lock = asyncio.Lock()

    async def sync(self, cfg: dict):
        """Make running servers match the config. Failed servers are retried on every call."""
        self.cfg = cfg
        async with self._lock:
            want = {n: c for n, c in (cfg.get("mcpServers") or {}).items()
                    if isinstance(c, dict) and not c.get("disabled")}
            for n in list(self.servers):
                s = self.servers[n]
                if n not in want or s.cfg != want[n] or not s.ready:
                    await self.servers.pop(n).close()
            for n in list(self.errors):
                if n not in want:
                    del self.errors[n]
            todo = [n for n in want if n not in self.servers]
            self.connecting |= set(todo)

            async def one(n):
                s = McpServer(n, want[n])
                try:
                    await s.connect()
                    self.servers[n] = s
                    self.errors.pop(n, None)
                except Exception as e:
                    self.errors[n] = str(e) or type(e).__name__
                    await s.close()
                finally:
                    self.connecting.discard(n)

            await asyncio.gather(*(one(n) for n in todo))

    async def close(self):
        for s in list(self.servers.values()):
            await s.close()
        self.servers.clear()

    def tools(self) -> list[dict]:
        out = []
        for s in self.servers.values():
            if not s.ready:
                continue
            for t in s.tools:
                out.append({"server": s.name, "name": t.get("name", ""), "description": t.get("description", ""),
                            "schema": t.get("inputSchema") or {},
                            "readonly": bool((t.get("annotations") or {}).get("readOnlyHint")),
                            "destructive": (t.get("annotations") or {}).get("destructiveHint") is True})
        return out

    def status(self, cfg: dict) -> list[dict]:
        rows = []
        for n, c in (cfg.get("mcpServers") or {}).items():
            s = self.servers.get(n)
            if isinstance(c, dict) and c.get("disabled"):
                state = "off"
            elif s and s.ready:
                state = "connected"
            elif n in self.connecting:
                state = "connecting"
            else:
                state = "error" if n in self.errors else "connecting"
            rows.append({"name": n, "state": state, "error": self.errors.get(n),
                         "tools": [t.get("name") for t in (s.tools if s and s.ready else [])]})
        return rows

    @staticmethod
    def _norm(x: str) -> str:
        return (x or "").strip().lower().replace("-", "_")

    def signature(self, t: dict, desc: int = 160) -> str:
        props = t["schema"].get("properties") or {}
        req = set(t["schema"].get("required") or [])
        sig = ", ".join(f"{k}{'*' if k in req else ''}: {_type(v)}" for k, v in list(props.items())[:16])
        d = " ".join((t["description"] or "").split())[:desc]
        return f"- {t['server']}.{t['name']}({sig})" + (f" - {d}" if d else "")

    def structure(self, tools: list[dict]) -> str:
        """Full signatures, shown only after a failed call."""
        return "\n".join(self.signature(t) for t in tools)

    def resolve(self, server: str | None, tool: str | None) -> dict:
        """Find the tool the model meant. Forgiving about the usual mistakes (made-up server name such as "main",
        "server.tool" in the tool field, - versus _). On failure the error carries the real structure."""
        tools = self.tools()
        if not tools:
            raise McpError("No tools are connected right now.")
        names = {t["server"] for t in tools}
        tool, server = (tool or "").strip(), (server or "").strip()
        if server not in names:
            server = ""  # an invented server name: find the tool by itself
        while "." in tool:  # "server.tool", "main.server.tool"
            head, rest = tool.split(".", 1)
            if head in names and not server:
                server, tool = head, rest
            elif head == server or head not in names and not any(t["name"] == tool for t in tools):
                tool = rest
            else:
                break
        pool = [t for t in tools if t["name"] == tool and (not server or t["server"] == server)]
        if not pool:  # case and - / _ differences
            pool = [t for t in tools if self._norm(t["name"]) == self._norm(tool) and (not server or t["server"] == server)]
        if len(pool) == 1:
            return pool[0]
        if len(pool) > 1:
            raise McpError(f"Tool '{tool}' exists on several servers; set \"server\" to one of: "
                           + ", ".join(sorted(t["server"] for t in pool)) + ".\n" + self.structure(pool))
        if server:
            raise McpError(f"Server '{server}' has no tool '{tool}'. Its tools:\n"
                           + self.structure([t for t in tools if t["server"] == server]))
        import difflib
        close = difflib.get_close_matches(self._norm(tool), [self._norm(t["name"]) for t in tools], n=4, cutoff=0.5)
        hits = [t for t in tools if self._norm(t["name"]) in close]
        raise McpError(f"No tool named '{tool}'. Servers: {', '.join(sorted(names))}."
                       + (f"\nClosest tools:\n{self.structure(hits)}" if hits else
                          "\nUse the exact server and tool names from the list you were given."))

    async def call(self, server: str, tool: str, args: dict, timeout: float = 540) -> tuple[str, bool]:
        s = self.servers.get(server)
        if not s or not s.ready:  # server died: try one reconnect
            await self.sync(self.cfg)
            s = self.servers.get(server)
        if not s or not s.ready:
            raise McpError(f"Server '{server}' is not connected: {self.errors.get(server, 'unknown reason')}")
        return await s.call_tool(tool, args, timeout)

    COLLAPSE_OVER = 15  # a server with more tools than this is shown as key tools + prefix groups
    KEY_TOOLS = 6

    @staticmethod
    def _prefix(name: str) -> str:
        m = re.match(r"[A-Za-z0-9]+[-_]", name)  # groups-list, get_verse: the word and its separator
        return m.group(0) if m else ""

    def _server_line(self, s) -> str:
        names = [t.get("name", "") for t in s.tools]
        desc = " ".join((s.summary or "").split())[:100]
        head = f"- {s.name}" + (f" ({desc})" if desc else "")
        want = [n for n in (s.cfg.get("featured") or []) if n in names]  # "featured" in mcp.json wins
        key = want or names[:self.KEY_TOOLS]
        rest = [n for n in names if n not in key]
        counts: dict[str, int] = {}
        for n in rest:
            counts[self._prefix(n)] = counts.get(self._prefix(n), 0) + 1
        shown = sorted(((k, c) for k, c in counts.items() if k and c >= 3), key=lambda x: -x[1])
        grouped = sum(c for _, c in shown)
        if len(names) <= self.COLLAPSE_OVER or grouped < 0.6 * len(rest) or len(shown) < 2:
            return head + ": " + ", ".join(names)  # small, or names do not split into prefix groups: list them all
        other = len(rest) - grouped
        parts = [f"{k}* ({c})" for k, c in shown] + ([f"other ({other})"] if other else [])
        return (f"{head}, {len(names)} tools: " + ", ".join(key)
                + f"\n  more, by prefix: " + ", ".join(parts)
                + f'\n  see a group: {{"server": "{s.name}", "tool": "list_tools", "arguments": {{"prefix": "{shown[0][0].rstrip("-_")}"}}}}')

    def listing(self, server: str, prefix: str = "") -> str:
        """Answer to a list_tools request: names + parameters of one prefix group (or the 'other' tools)."""
        s = self.servers.get(server)
        if not s or not s.ready:
            raise McpError(f"Unknown server '{server}'. Servers: {', '.join(n for n, x in self.servers.items() if x.ready)}")
        pre = prefix.strip().rstrip("*-_. ").lower()
        pool = [t for t in self.tools() if t["server"] == server
                and (not pre or t["name"].lower().startswith(pre) or self._norm(t["name"]).startswith(self._norm(pre)))]
        if not pool:
            raise McpError(f"No tools on '{server}' start with '{prefix}'.")
        more = f"\n(+{len(pool) - 40} more: use a longer prefix)" if len(pool) > 40 else ""
        return (f"Tools on {server} starting with '{pre}' (* = required parameter):\n"
                + "\n".join(self.signature(t, 100) for t in pool[:40]) + more)

    def prompt_block(self) -> str:
        """Compact index: server, what it is for, tool names (big servers: key tools + prefix groups). Parameters are
        NOT listed: they are returned in the error when a call is wrong (see resolve / structure)."""
        tools = self.tools()
        if not tools:
            return ""
        lines = [self._server_line(s) for s in self.servers.values() if s.ready and s.tools]
        return ("You can use external tools. To call one, reply with a fenced block whose language is tool "
                "and whose content is JSON:\n"
                "```tool\n{\"server\": \"SERVER\", \"tool\": \"TOOL\", \"arguments\": {...}}\n```\n"
                "SERVER and TOOL must be copied from the list below. 'groups-* (36)' means 36 tools whose names start "
                "with 'groups-' (likewise 'get_*'): list them with the list_tools line shown under that server. If you do not know a "
                "tool's parameters, the error lists them. One call per reply, then stop; the result comes back "
                "automatically.\nServers and their tools:\n" + "\n".join(lines))
