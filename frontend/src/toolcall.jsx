// Tool calls written in XML (Qwen/Hermes <tool_call>, <function_calls><invoke>, bare <function=...>).
// Mirrors toolcalls.py: same formats, same shell/python mapping, so a card finds the run the backend made.
const FUNC = /<function=([^>\s]+)>([\s\S]*?)(?:<\/function>|$)/g;
const INVOKE = /<invoke\s+name="([^"]+)"\s*>([\s\S]*?)(?:<\/invoke>|$)/g;
const PARAM = /<parameter(?:=([^>\s]+)|\s+name="([^"]+)")\s*>([\s\S]*?)(?:<\/parameter>|$)/g;
const SHELL = new Set(["bash", "sh", "shell", "execute_bash", "run_bash", "run_command", "execute_command",
  "run_shell_command", "terminal", "exec", "cmd", "command"]);
const PYTHON = new Set(["python", "run_python", "execute_python", "python_exec", "ipython", "run_code", "code_interpreter"]);
const CODE_KEYS = ["command", "cmd", "code", "script", "source", "input"];
const TOOL_KEYS = ["action", "tool", "name", "method", "function", "command"]; // backend.TOOL_KEYS

// fences, <tool_call>/<function_calls>/<tool_use> blocks and bare <function=...>; unclosed ones run to the end (streaming)
export const SEGMENT_RE = /```[ \t]*([\w.+-]*)[ \t]*\r?\n([\s\S]*?)(```|$)|<(tool_call|function_calls|tool_use)>([\s\S]*?)(<\/\4>|$)|<function=[^>\s]+>[\s\S]*?(?:<\/function>|$)/g;

const value = (v) => {
  v = v.replace(/^\n+|\n+$/g, "");
  const s = v.trim();
  if (/^[{["]/.test(s) || ["true", "false", "null"].includes(s) || /^-?\d+(\.\d+)?$/.test(s)) {
    try { return JSON.parse(s); } catch { /* plain text */ }
  }
  return v;
};
const params = (body) => Object.fromEntries([...body.matchAll(PARAM)].map((m) => [m[1] || m[2], value(m[3])]));

function make(name, args, server = "") {
  const n = name.trim().split(".").pop().toLowerCase();
  if (!server && (SHELL.has(n) || PYTHON.has(n))) {
    const k = CODE_KEYS.find((x) => typeof args[x] === "string");
    if (k) return { name, args, lang: SHELL.has(n) ? "bash" : "python", code: args[k] };
  }
  return { name: server ? `${server}.${name}` : name, args, lang: "tool" };
}

function fromJson(body) {
  let o;
  try { o = JSON.parse(body.trim()); } catch { return []; }
  return (Array.isArray(o) ? o : [o]).flatMap((x) => {
    if (x?.function && typeof x.function === "object") x = x.function;
    const name = x?.tool || x?.name;
    if (!name) return [];
    let a = x.arguments ?? x.parameters ?? x.args ?? {};
    if (typeof a === "string") { try { a = JSON.parse(a || "{}"); } catch { /* keep */ } }
    return [make(String(name), a && typeof a === "object" ? a : {}, x.server || "")];
  });
}

// one <tool_call>… body → calls
export function xmlCalls(body) {
  const calls = [...body.matchAll(FUNC)].map((m) => make(m[1], params(m[2])))
    .concat([...body.matchAll(INVOKE)].map((m) => make(m[1], params(m[2]))));
  return calls.length ? calls : fromJson(body);
}

// the backend's run for this call: same tool and arguments (tool), or the same source (bash/python)
export function findRun(call, runs) {
  const short = call.name.split(".").pop().toLowerCase().replace(/-/g, "_");
  const args = JSON.stringify(call.args);
  return runs.findLast?.((r) => {
    if (call.lang !== "tool") return r.lang === call.lang && (r.orig || r.code).trim() === call.code.trim();
    if (r.lang !== "tool") return false;
    try {
      const j = JSON.parse(r.code);
      if (j.tool.toLowerCase().replace(/-/g, "_") === short && JSON.stringify(j.arguments) === args) return true;
      // server name as the function, tool in a parameter (<function=computer_use_linux><parameter=action>list_apps)
      if (j.server !== call.name) return false;
      const k = TOOL_KEYS.find((x) => call.args[x] === j.tool);
      if (!k) return false;
      let rest = Object.fromEntries(Object.entries(call.args).filter(([a]) => a !== k));
      if (Object.keys(rest).length === 1 && rest.arguments && typeof rest.arguments === "object") rest = rest.arguments;
      return JSON.stringify(j.arguments) === JSON.stringify(rest);
    } catch { return false; }
  });
}

import { CopyButton } from "./copy";

const show = (v) => (typeof v === "string" ? v : JSON.stringify(v));

export function ToolCallCard({ call, raw, open, run, runLabel }) {
  const entries = call.lang === "tool" ? Object.entries(call.args) : [];
  const state = run ? run.status : open ? "writing" : "pending";
  return (
    <div className={`xcall x-${state}`}>
      <div className="xcall-head">
        <span className="xcall-badge">XML</span>
        <b>{call.lang === "tool" ? call.name : call.lang}</b>
        {call.lang !== "tool" && <small>via {call.name}</small>}
        <CopyButton text={() => call.lang === "tool" ? JSON.stringify({ tool: call.name, arguments: call.args }, null, 2) : call.code} />
        <span className={`xcall-status s-${run?.status || ""}`}>
          {run ? runLabel(run) : open ? "Writing call…" : "Not run"}
        </span>
      </div>
      {call.lang !== "tool" ? <pre>{call.code}</pre>
        : entries.length > 0 && (
          <div className="xcall-args">
            {entries.map(([k, v]) => <div key={k}><i>{k}</i><code>{show(v)}</code></div>)}
          </div>
        )}
      {run?.output != null && (
        <details className="xcall-raw xcall-out"><summary>result <CopyButton text={run.output || ""} /></summary><pre>{run.output || "(empty)"}{run.truncated ? "\n[… truncated]" : ""}</pre></details>
      )}
      <details className="xcall-raw"><summary>as written <CopyButton text={raw.trim()} /></summary><pre>{raw.trim()}</pre></details>
    </div>
  );
}
