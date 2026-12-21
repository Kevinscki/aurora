"""Find the calls in a model reply, whatever format the model was trained on.

Canonical: ```tool {"server", "tool", "arguments"}```, ```bash```, ```python```, ```remember``` ...
Also accepted (normalized to the canonical form):
- Qwen / Hermes XML:   <tool_call><function=NAME><parameter=K>V</parameter></function></tool_call>
- Hermes JSON:         <tool_call>{"name": NAME, "arguments": {...}}</tool_call>
- invoke style:        <function_calls><invoke name="NAME"><parameter name="K">V</parameter></invoke></function_calls>
- bare:                <function=NAME>...</function>
- fences named tool_call / tool_code / function_call / mcp, or ```json holding a call
- {"name": ..., "arguments"/"parameters": ...} and "server.tool" names
Shell and Python "tools" (bash, execute_bash, run_python, ...) become ```bash / ```python blocks, so the
usual review rules apply to them.
"""
import json
import re
from dataclasses import dataclass

FENCE = re.compile(r"```[ \t]*([\w.+-]*)[ \t]*\r?\n(.*?)```", re.S)
TAGGED = re.compile(r"<(tool_call|function_calls|tool_use)>(.*?)</\1>", re.S)
FUNC = re.compile(r"<function=([^>\s]+)>(.*?)</function>", re.S)
INVOKE = re.compile(r"<invoke\s+name=\"([^\"]+)\"\s*>(.*?)</invoke>", re.S)
PARAM = re.compile(r"<parameter(?:=([^>\s]+)|\s+name=\"([^\"]+)\")\s*>(.*?)</parameter>", re.S)

TOOL_FENCES = {"tool", "tool_call", "tool_code", "tool_use", "function_call", "function", "mcp", "call"}
LANG_ALIAS = {"py": "python", "python3": "python", "shell": "bash", "zsh": "bash"}
SHELL = {"bash", "sh", "shell", "execute_bash", "run_bash", "run_command", "execute_command", "run_shell_command",
         "terminal", "exec", "cmd", "command"}
PYTHON = {"python", "run_python", "execute_python", "python_exec", "ipython", "run_code", "code_interpreter"}
CODE_KEYS = ("command", "cmd", "code", "script", "source", "input")


@dataclass
class Call:
    lang: str       # tool | bash | python | remember | skill | ... (lower case)
    code: str       # canonical body: JSON for tool, source for code
    start: int
    end: int
    form: str       # fence | xml | json (how the model wrote it)


def _value(v: str):
    v = v.strip("\n")
    s = v.strip()
    if s[:1] in "{[\"" or s in ("true", "false", "null") or re.fullmatch(r"-?\d+(\.\d+)?", s):
        try:
            return json.loads(s)
        except ValueError:
            pass
    return v


def _params(body: str) -> dict:
    return {(a or b): _value(v) for a, b, v in PARAM.findall(body)}


def _make(name: str, args: dict, server: str = "") -> tuple[str, str]:
    """(lang, code) for one call; shell / python tools become code blocks."""
    n = name.strip().split(".")[-1].lower()
    if n in SHELL | PYTHON and not server:
        code = next((args[k] for k in CODE_KEYS if isinstance(args.get(k), str)), None)
        if code is not None:
            return ("bash" if n in SHELL else "python"), code
    return "tool", json.dumps({"server": server, "tool": name.strip(), "arguments": args}, ensure_ascii=False)


def _from_json(obj) -> list[tuple[str, str]]:
    out = []
    for o in obj if isinstance(obj, list) else [obj]:
        if not isinstance(o, dict):
            continue
        if "function" in o and isinstance(o["function"], dict):  # OpenAI {"type":"function","function":{...}}
            o = o["function"]
        name = o.get("tool") or o.get("name")
        if not name:
            continue
        args = o.get("arguments", o.get("parameters", o.get("args", {})))
        if isinstance(args, str):  # OpenAI sends arguments as a JSON string
            try:
                args = json.loads(args or "{}")
            except ValueError:
                pass
        out.append(_make(str(name), args if isinstance(args, dict) else {}, str(o.get("server") or "")))
    return out


def parse_body(body: str) -> list[tuple[str, str]]:
    """Calls inside one <tool_call> / tool fence body: XML functions, invokes, or JSON."""
    calls = [_make(n, _params(b)) for n, b in FUNC.findall(body)]
    calls += [_make(n, _params(b)) for n, b in INVOKE.findall(body)]
    if calls:
        return calls
    try:
        return _from_json(json.loads(body.strip()))
    except ValueError:
        return []


OPEN_TAG = re.compile(r"<(tool_call|function_calls|tool_use)>|<function=")


def broken_calls(text: str) -> list[str]:
    """Call tags in a finished reply that produced no call (cut off, or garbled by the server): as written.
    The model is told, instead of the reply just stopping."""
    good = [(c.start, c.end) for c in find_calls(text)]
    fences = [m.span() for m in FENCE.finditer(text)]
    out = []
    for m in OPEN_TAG.finditer(text):
        if not any(a <= m.start() < b for a, b in good + fences):
            close = TAGGED.match(text, m.start())
            out.append(text[m.start(): close.end() if close else len(text)].strip()[:300])
            if not close:
                break  # unclosed: it runs to the end
    return out


def find_calls(text: str, pos: int = 0) -> list[Call]:
    """Every complete call starting at or after pos, in order. Tags inside a fence are not calls (an example)."""
    out, taken = [], []
    for m in FENCE.finditer(text, pos):
        taken.append((m.start(), m.end()))
        lang, body = LANG_ALIAS.get(m.group(1).lower(), m.group(1).lower()), m.group(2)
        if lang in TOOL_FENCES or (lang == "json" and _from_json(_try_json(body))):
            parsed = parse_body(body)
            if parsed:
                out += [Call(l, c, m.start(), m.end(), "json" if lang == "json" else "fence") for l, c in parsed]
            elif lang == "tool":  # keep it: the backend tells the model what is wrong with it
                out.append(Call("tool", body, m.start(), m.end(), "fence"))
        elif lang:
            out.append(Call(lang, body, m.start(), m.end(), "fence"))
    inside = lambda s: any(a <= s < b for a, b in taken)
    for m in TAGGED.finditer(text, pos):
        if not inside(m.start()):
            taken.append((m.start(), m.end()))
            out += [Call(l, c, m.start(), m.end(), "xml") for l, c in parse_body(m.group(2))]
    for m in FUNC.finditer(text, pos):
        if not inside(m.start()):
            out += [Call(l, c, m.start(), m.end(), "xml") for l, c in [_make(m.group(1), _params(m.group(2)))]]
    return sorted(out, key=lambda c: c.start)


def _try_json(s: str):
    try:
        return json.loads(s.strip())
    except ValueError:
        return None
