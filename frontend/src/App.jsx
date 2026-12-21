import { useEffect, useMemo, useRef, useState } from "react";
import { api, useAurora } from "./useAurora";
import { Memory, Skills, Tools, Prompt } from "./panels";
import { useVoiceInput } from "./voice";
import { Markdown } from "./markdown";
import { Controls, useControls } from "./controls";
import { Dropdown } from "./dropdown";
import { autoExpand } from "./prefs";
import { SEGMENT_RE, ToolCallCard, findRun, xmlCalls } from "./toolcall";
import { CopyButton } from "./copy";

/* ---------- small pieces ---------- */
const ICONS = {
  mic: <><rect x="9" y="3" width="6" height="11" rx="3" /><path d="M5 11a7 7 0 0 0 14 0M12 18v3" /></>,
  live: <><circle cx="12" cy="12" r="2" /><path d="M7.8 7.8a6 6 0 0 0 0 8.4M16.2 7.8a6 6 0 0 1 0 8.4M4.9 4.9a10 10 0 0 0 0 14.2M19.1 4.9a10 10 0 0 1 0 14.2" /></>,
  cam: <><path d="M3 7h11a2 2 0 0 1 2 2v6a2 2 0 0 1-2 2H3z" /><path d="M16 11l5-3v8l-5-3" /></>,
  send: <path d="M12 19V5M5 12l7-7 7 7" />,
  stop: <rect x="6" y="6" width="12" height="12" rx="2" />,
  bolt: <path d="M13 2L4 14h7l-1 8 9-12h-7z" />,
  chev: <path d="M6 9l6 6 6-6" />,
  plus: <path d="M12 5v14M5 12h14" />,
  trash: <path d="M5 7h14M10 11v6M14 11v6M7 7l1 12h8l1-12M9 7V4h6v3" />,
  min: <path d="M5 18h14" />,
  attach: <path d="M20.5 11.5l-8.7 8.7a6 6 0 0 1-8.5-8.5l9.2-9.2a4 4 0 0 1 5.7 5.7l-9.3 9.3a2 2 0 0 1-2.8-2.8l8.6-8.6" />,
  image: <><rect x="3" y="4" width="18" height="16" rx="2" /><circle cx="8.5" cy="9" r="1.5" /><path d="M4 17l5-5 4 4 2-2 5 5" /></>,
  audio: <><path d="M9 18V5l10-2v13" /><circle cx="6" cy="18" r="3" /><circle cx="16" cy="16" r="3" /></>,
  text: <><path d="M5 5h14M8 9h8M8 13h8M8 17h5" /></>,
  document: <><path d="M6 2h8l4 4v16H6zM14 2v5h4" /><path d="M9 12h6M9 16h6" /></>,
  file: <><path d="M6 2h8l4 4v16H6zM14 2v5h4" /></>,
  x: <path d="M6 6l12 12M18 6L6 18" />,
};
ICONS.video = ICONS.cam; // camera readings attached to a message
const Icon = ({ n }) => (
  <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.8"
    strokeLinecap="round" strokeLinejoin="round">{ICONS[n]}</svg>
);

const STATUS_COLOR = {
  Idle: "#6b8575", Listening: "#52d688", "Hearing you": "#52d688", Transcribing: "#52d688", Thinking: "#c3e88d",
  Working: "#e5c07b", Speaking: "#7ae8a5", Watching: "#7cc4ff", Error: "#f07178", "Review needed": "#e5c07b",
};
const RUN_LABEL = {
  waiting: "Waiting for review", running: "Running…", rejected: "Rejected", timeout: "Timed out",
  aborted: "Stopped", revise: "Sent back for changes", blocked: "Blocked: never runs",
};
const runLabel = (r) => (r.status === "done" ? `Ran, exit ${r.exit_code}` : RUN_LABEL[r.status] || r.status);

// user messages carry <attachment ...>…</attachment> blocks for the model; show them as collapsed chips
const ATT_RE = /<attachment ((?:\w+="(?:[^"\\]|\\.)*"\s*)+)(?:\/>|>\n?([\s\S]*?)\n?<\/attachment>)/g;
function splitAttachments(text) {
  const out = [];
  let last = 0, m;
  ATT_RE.lastIndex = 0;
  while ((m = ATT_RE.exec(text))) {
    if (m.index > last) out.push({ v: text.slice(last, m.index) });
    const attrs = {};
    for (const [, k, v] of m[1].matchAll(/(\w+)=("(?:[^"\\]|\\.)*")/g)) { try { attrs[k] = JSON.parse(v); } catch { attrs[k] = v; } }
    out.push({ att: true, attrs, body: m[2] });
    last = ATT_RE.lastIndex;
  }
  if (last < text.length) out.push({ v: text.slice(last) });
  return out;
}
// A message as display pieces. User messages are split into attachments first, so a ``` inside an
// attached file cannot be mistaken for a code block.
const pieces = (m) => (m.role === "user" ? splitAttachments(m.content) : [{ v: m.content }]).flatMap((x, j) =>
  x.att ? [{ t: "att", key: `a${j}`, attrs: x.attrs, body: x.body }] : parse(x.v).map((s, k) => ({ ...s, key: `${j}.${k}` })));

function AttachmentView({ attrs, body }) {
  const head = <><Icon n={ICONS[attrs.kind] ? attrs.kind : "file"} /><b>{attrs.name}</b>{attrs.note && <small>{attrs.note}</small>}</>;
  if (!body) return <div className="att-view" title={attrs.path}><div className="att-sum">{head}</div></div>;
  return (
    <details className="att-view" title={attrs.path}>
      <summary className="att-sum">{head}</summary>
      <pre>{body.replace(/<\\\/attachment/g, "</attachment")}</pre>
    </details>
  );
}

function parse(text) {
  const out = [];
  const re = new RegExp(SEGMENT_RE.source, "g");
  let last = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push({ t: "text", v: text.slice(last, m.index) });
    if (m[0].startsWith("```")) out.push({ t: "code", lang: m[1], v: m[2].replace(/\n$/, "") });
    else {  // XML tool call: one card per call inside (an unclosed one is still being written)
      // closed = its end tag, or (when a held call cut the reply) the function inside is complete
      const open = m[4] ? !m[6] && !/<\/(function|invoke)>\s*$/.test(m[5]) : !m[0].endsWith("</function>");
      const calls = xmlCalls(m[4] ? m[5] : m[0]);
      if (!calls.length) out.push({ t: "xml", raw: m[0], open, call: { name: open ? "…" : "unreadable call", args: {}, lang: "tool" } });
      calls.forEach((call) => out.push({ t: "xml", raw: m[0], open, call }));
    }
    last = re.lastIndex;
  }
  if (last < text.length) out.push({ t: "text", v: text.slice(last) });
  return out;
}

const Dot = ({ status }) => (
  <span className={`dot ${status === "Idle" ? "" : "live"}`} style={{ "--c": STATUS_COLOR[status] }} />
);

const ATTACH_TYPES = [
  { kind: "image", label: "Image", accept: "image/*" },
  { kind: "audio", label: "Audio", accept: "audio/*" },
  { kind: "text", label: "Text", accept: "text/*,.md,.json,.jsonl,.csv,.tsv,.log,.yaml,.yml,.xml,.toml" },
  { kind: "document", label: "Document", accept: ".pdf,.doc,.docx,.odt,.rtf,.xls,.xlsx,.ods,.ppt,.pptx,.odp" },
  { kind: "file", label: "Any file", accept: "" },
];
const DOC_EXT = /\.(pdf|docx?|odt|rtf|xlsx?|ods|pptx?|odp)$/i;
const TEXT_EXT = /\.(txt|md|jsonl?|csv|tsv|log|ya?ml|xml|toml)$/i;
const fileKind = (file) => file.type.startsWith("image/") ? "image"
  : file.type.startsWith("audio/") ? "audio"
    : file.type.startsWith("text/") || TEXT_EXT.test(file.name) ? "text"
      : DOC_EXT.test(file.name) ? "document" : "file";
const endpointId = (url) => String(url || "").trim().replace(/\/+$/, "").toLowerCase(); // matches backend.endpoint_id
// The backend runs on this machine, so it can read the user's own file by its path.
const LOCAL_BACKEND = ["127.0.0.1", "localhost", "::1", "[::1]"].includes(location.hostname);
const fileSize = (n) => n < 1024 ? `${n} B` : n < 1024 ** 2 ? `${(n / 1024).toFixed(1)} KiB` : `${(n / 1024 ** 2).toFixed(1)} MiB`;

/* ---------- conversation ---------- */
function CodeBlock({ lang, code, run }) {
  return (
    <div className="code">
      <div className="code-head">
        <span>{lang || "text"}</span>
        <CopyButton text={code} className="" />
      </div>
      <pre>{code}</pre>
      {run && <div className={`code-status s-${run.status}`}>{runLabel(run)}</div>}
    </div>
  );
}

function Conversation({ a }) {
  const end = useRef(null);
  const runList = Object.values(a.runs);
  useEffect(() => { end.current?.scrollIntoView({ block: "end" }); }, [a.messages]);
  if (!a.messages.length)
    return <div className="empty">Ask Aurora to look something up, write a script, or work on your files.</div>;
  return (
    <div className="chat">
      {a.messages.map((m, i) => (
        <div key={i}>
          {a.ctxStart === i && a.ctxStart > 0 && <div className="ctx-marker">Earlier messages are outside the model's context</div>}
          <div className={`msg ${m.role}`}>
            {m.content && <CopyButton text={m.content} className="copy-btn msg-copy" />}
            {m.thinking && (
              <details className="thinking">
                <summary>Thinking… <CopyButton text={m.thinking} /></summary>
                <div>{m.thinking}</div>
              </details>
            )}
            {pieces(m).map((s) =>
              s.t === "att" ? <AttachmentView key={s.key} {...s} />
                : s.t === "text"
                  ? (m.role === "assistant" ? <Markdown key={s.key} text={s.v} /> : s.v.trim() && <p key={s.key}>{s.v.trim()}</p>)
                  : s.t === "xml"
                    ? <ToolCallCard key={s.key} call={s.call} raw={s.raw} open={s.open} run={!s.open && findRun(s.call, runList)} runLabel={runLabel} />
                  : s.lang === "remember"
                    ? <div key={s.key} className="remembered">Remembered: {s.v.split("\n").map((x) => x.replace(/^[-•\s]+/, "")).filter(Boolean).join(" · ")}</div>
                    : <CodeBlock key={s.key} lang={s.lang} code={s.v} run={runList.find((r) => (r.orig || r.code).trim() === s.v.trim())} />
            )}
          </div>
        </div>
      ))}
      <div ref={end} />
    </div>
  );
}

/* ---------- console ---------- */
function RunCard({ run, a, onReturned }) {
  const waiting = run.status === "waiting";
  const [mode, setMode] = useState(null); // null | "edit" | "comment"
  const [text, setText] = useState("");
  const lines = run.code.replace(/\n$/, "").split("\n");
  const open = (m, v) => { setText(v); setMode(m); };
  const saveEdit = async () => { try { await a.editRun(run.id, text); setMode(null); } catch { a.setError("Could not save your edit"); } };
  const sendBack = async () => {
    const note = text.trim();
    await a.runAction(run.id, "r", note);
    a.send(`I didn't run the ${run.lang} script. ${note ? "My note: " + note : "Please revise it."}`);
    setMode(null); onReturned();
  };
  return (
    <div className="run">
      <div className="run-head">
        <b>{run.lang}{run.edited ? " (edited)" : ""}</b>
        <span className="run-head-r"><CopyButton text={run.code} label="Copy code" /><span className={`s-${run.status}`}>{runLabel(run)}</span></span>
      </div>
      {mode === "edit" ? (
        <textarea className="mono edit" rows={Math.min(16, lines.length + 2)} value={text} spellCheck={false}
          onChange={(e) => setText(e.target.value)} />
      ) : (
        <div className="lines">
          {lines.map((l, i) => (
            <div key={i} className={`ln ${run.risky_lines?.includes(i + 1) ? "risky" : ""}`}>
              <i>{i + 1}</i><code>{l || " "}</code>
            </div>
          ))}
        </div>
      )}
      {run.risky_lines?.length > 0 && waiting && mode !== "edit" && (
        <div className="warn">Lines {run.risky_lines.join(", ")} look risky. Check them before running.</div>
      )}
      {mode === "comment" && (
        <div className="pad">
          <textarea rows={3} autoFocus placeholder="Tell Aurora what to change (optional)" value={text}
            onChange={(e) => setText(e.target.value)} />
        </div>
      )}
      {waiting && mode === "edit" && (
        <div className="actions">
          <button className="primary" onClick={saveEdit}>Save changes</button>
          <button onClick={() => setMode(null)}>Cancel</button>
        </div>
      )}
      {waiting && mode === "comment" && (
        <div className="actions">
          <button className="primary" onClick={sendBack}>Send back</button>
          <button onClick={() => setMode(null)}>Cancel</button>
        </div>
      )}
      {waiting && !mode && (
        <div className="actions">
          <button className="primary" onClick={() => a.runAction(run.id, "y")}>Run</button>
          <button onClick={() => a.runAction(run.id, "n")}>Reject</button>
          <button onClick={() => a.runAction(run.id, "c")}>Copy</button>
          <button onClick={() => open("edit", run.code)}>Edit</button>
          <button onClick={() => open("comment", "")}>Return with comment</button>
          <button disabled title="Coming in a later milestone">Terminal</button>
        </div>
      )}
      {run.status === "running" && (
        <div className="actions"><button onClick={() => a.runAction(run.id, "ab")}>Stop</button></div>
      )}
      {run.output !== undefined && (
        <>
          <pre className="out">{run.output || "(no output)"}{run.truncated ? "\n… output cut off" : ""}</pre>
          <div className="meta">Exit {run.exit_code} · {run.duration}s <CopyButton text={run.output || ""} label="Copy output" /></div>
        </>
      )}
    </div>
  );
}

function Console({ a, onReturned }) {
  const list = Object.values(a.runs).reverse();
  if (!list.length) return <div className="empty">Scripts Aurora wants to run will show up here for your review.</div>;
  return <div className="runs">{list.map((r) => <RunCard key={r.id} run={r} a={a} onReturned={onReturned} />)}</div>;
}

/* ---------- history ---------- */
function History({ a, onOpen }) {
  const [q, setQ] = useState("");
  const [items, setItems] = useState(null);
  const load = () => a.history(q).then(setItems).catch(() => a.setError("Could not reach Aurora backend"));
  useEffect(() => { const t = setTimeout(load, 200); return () => clearTimeout(t); }, [q]);
  return (
    <div className="hist">
      <div className="hist-bar">
        <input placeholder="Search conversations" value={q} onChange={(e) => setQ(e.target.value)} />
        <button onClick={() => { a.newChat(); onOpen(); }}><Icon n="plus" /> New chat</button>
      </div>
      {items?.length === 0 && <div className="empty">No conversations yet.</div>}
      {items?.map((c) => (
        <div key={c.id} className="hist-item">
          <button className="hist-open" onClick={async () => { await a.openConv(c.id); onOpen(); }}>
            <span>{c.title}</span>
            <small>{new Date(c.created * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}</small>
          </button>
          <button className="icon" title="Delete" onClick={async () => { await a.deleteConv(c.id); load(); }}><Icon n="trash" /></button>
        </div>
      ))}
    </div>
  );
}

/* ---------- settings ---------- */
function Settings({ a }) {
  const [s, setS] = useState(null);
  const [voices, setVoices] = useState([]);
  const [sttModes, setSttModes] = useState([]);
  const [saved, setSaved] = useState(false);
  const [keyDraft, setKeyDraft] = useState("");
  const [keyPick, setKeyPick] = useState(null); // {ep, id}: saved key chosen in the form, per server address
  const [forget, setForget] = useState(null);   // id of the key whose "Forget" was clicked once
  const [test, setTest] = useState(null); // {ok, models?, error?} | "busy"
  const [vopts, setVopts] = useState(null); // vision service: {gguf, faces, vlm_choices, face_choices} | {error}
  useEffect(() => {
    a.getSettings().then(setS).catch(() => a.setError("Could not reach Aurora backend"));
    api.get("/vision/options").then(setVopts).catch(() => setVopts({ error: "Could not reach Aurora backend" }));
    fetch("/voice/voices").then((r) => r.json()).then(setVoices).catch(() => {});
    api.get("/voice/stt_modes").then(setSttModes).catch(() => {});
  }, []);
  if (!s) return <div className="empty">Loading settings…</div>;
  const set = (k, v) => { setS({ ...s, [k]: v }); setSaved(false); };
  const num = (k) => (e) => set(k, Number(e.target.value));
  const known = voices.some((v) => v.path === s.tts_model);
  // keys are remembered per server address; switching the address switches to that server's keys
  const ep = endpointId(s.llm_url);
  const savedKeys = s.api_keys?.[ep] || [];
  const keyId = (keyPick?.ep === ep && savedKeys.some((k) => k.id === keyPick.id) && keyPick.id)
    || (savedKeys.some((k) => k.id === s.api_key_active?.[ep]) && s.api_key_active[ep]) || savedKeys[0]?.id || null;
  const keyLabel = (k) => `${k.mask}${k.added ? ` · added ${new Date(k.added * 1000).toLocaleDateString([], { dateStyle: "medium" })}` : ""}`;
  const runTest = async () => {
    setTest("busy");
    try {
      setTest(await api.post("/llm/test", { llm_url: s.llm_url, llm_api: s.llm_api, api_key: keyDraft, api_key_id: keyId }));
    } catch { setTest({ ok: false, error: "Could not reach Aurora backend" }); }
  };
  const forgetKey = async (id) => {
    if (forget !== id) { setForget(id); return; }
    try {
      const fresh = await api.del(`/llm/keys/${id}`);
      setS({ ...s, api_keys: fresh.api_keys, api_key_active: fresh.api_key_active, api_key_set: fresh.api_key_set });
      setForget(null); setTest(null);
    } catch { a.setError("Could not remove the key"); }
  };
  const save = async () => {
    const { model, llm_url, llm_api, max_messages, max_tokens, think, code_exec, tts_enabled, tts_model, tts_speed, tts_crosslang,
      stt_mode, stt_silence_seconds, stt_max_speech_seconds, learn_skills, video_fps, vision_model, face_model } = s;
    const patch = { model, llm_url, llm_api, max_messages, max_tokens, think, code_exec, tts_enabled, tts_model, tts_speed, tts_crosslang,
      stt_mode, stt_silence_seconds, stt_max_speech_seconds, learn_skills, video_fps, vision_model, face_model };
    if (keyDraft.trim()) patch.api_key = keyDraft;  // a new key: saved for this server and used there
    else if (keyId) patch.api_key_id = keyId;      // else: which of this server's saved keys to use
    try {
      const fresh = await a.saveSettings(patch);
      setS(fresh);
      setKeyDraft(""); setKeyPick(null); setSaved(true);
      if (fresh.vision_error) a.setError(`Vision models not applied: ${fresh.vision_error}`);
    } catch { a.setError("Could not save settings"); }
  };
  return (
    <div className="settings">
      <div className="field-group">Model server address
        <Dropdown editable value={s.llm_url} placeholder="http://127.0.0.1:8080 or https://api.openai.com/v1"
          note="Servers you save are listed here"
          options={(s.endpoints || []).map((e) => ({ value: e.url, label: `${e.url} · ${e.api === "ollama" ? "Ollama" : "OpenAI-compatible"}` }))}
          onChange={(v) => {
            const known = (s.endpoints || []).find((e) => e.url === v);
            setS({ ...s, llm_url: v, ...(known ? { llm_api: known.api } : {}) });
            setSaved(false); setTest(null); setForget(null);
          }} />
      </div>
      <div className="field-group">Server type
        <Dropdown value={s.llm_api} onChange={(v) => set("llm_api", v)} options={[
          { value: "openai", label: "llama.cpp / OpenAI-compatible (OpenAI, OpenRouter, Groq, LM Studio, ...)" },
          { value: "ollama", label: "Ollama" },
        ]} />
      </div>
      {savedKeys.length > 0 && (
        <div className="field-group">API key for this server
          <div className="key-row">
            <Dropdown value={keyId} onChange={(id) => { setKeyPick({ ep, id }); setKeyDraft(""); setForget(null); setSaved(false); setTest(null); }}
              options={savedKeys.map((k) => ({ value: k.id, label: keyLabel(k) }))} />
            <button type="button" className={`btn forget ${forget === keyId ? "sure" : ""}`} disabled={!keyId}
              onClick={() => forgetKey(keyId)} onBlur={() => setForget(null)}
              title="Remove this key from Aurora">{forget === keyId ? "Click to confirm" : "Forget"}</button>
          </div>
        </div>
      )}
      <label>{savedKeys.length ? "Add another key" : "API key (only for hosted servers)"}
        <input type="password" autoComplete="off" spellCheck={false} value={keyDraft}
          placeholder={savedKeys.length ? "Paste a new key: it is used here once saved" : s.env_key_set ? "Using the key from the environment" : "sk-..."}
          onChange={(e) => { setKeyDraft(e.target.value); setSaved(false); setTest(null); }} />
      </label>
      <div className="field-group">Model name (optional for llama.cpp)
        <Dropdown editable value={s.model} placeholder="Pick a model or type its name"
          onChange={(v) => set("model", v)}
          options={(test?.models || []).map((m) => ({ value: m, label: m }))}
          onOpen={() => { if (test !== "busy" && !test?.ok) runTest(); }}
          note={test === "busy" ? "Loading models…" : test && !test.ok ? `${test.error}. Check the address and key above.` : "No models reported by the server. Type the name instead."} />
      </div>
      <div className="actions">
        <button onClick={runTest} disabled={test === "busy"}>{test === "busy" ? "Testing…" : "Test connection"}</button>
        {test && test !== "busy" && (test.ok
          ? <span className="meta ok">Connected · {test.models.length} model{test.models.length === 1 ? "" : "s"} found{test.models.length ? " (pick one in Model name)" : ""}</span>
          : <span className="meta bad">{test.error}</span>)}
      </div>
      <label>Messages sent to the model<input type="number" value={s.max_messages} onChange={num("max_messages")} /></label>
      <label>Token limit for context<input type="number" min={1000} max={1000000} step={1000} value={s.max_tokens} onChange={num("max_tokens")} /></label>
      <div className="field-group">Thinking
        <Dropdown value={s.think} onChange={(v) => set("think", v)} options={[
          { value: "off", label: "Off" }, { value: "auto", label: "Auto (coding tasks)" }, { value: "on", label: "Always" },
        ]} />
      </div>
      <label className="check"><input type="checkbox" checked={s.code_exec} onChange={(e) => set("code_exec", e.target.checked)} />Let Aurora propose and run scripts</label>
      <label className="check"><input type="checkbox" checked={s.learn_skills} onChange={(e) => set("learn_skills", e.target.checked)} />Let Aurora save new reusable skills it learns</label>
      <div className="meta">Auto-run, temperature and top-p are in the Controls tab.</div>
      <div className="field-group">Voice
        <Dropdown value={s.tts_model} onChange={(v) => set("tts_model", v)} note="No voices found" options={[
          ...(!known ? [{ value: s.tts_model, label: s.tts_model.split("/").pop() }] : []),
          ...voices.map((v) => ({ value: v.path, label: v.name })),
        ]} />
      </div>
      <div className="field-group">Cross-language conversion (Swahili words in an English voice)
        <Dropdown value={s.tts_crosslang || "table"} onChange={(v) => set("tts_crosslang", v)} options={[
          { value: "table", label: "Sound table" },
          { value: "espeak", label: "espeak-ng phonemes" },
          { value: "off", label: "Off" },
        ]} />
        <span className="meta">Only affects English voices.</span>
      </div>
      <div className="field-group">Speech recognition language
        <Dropdown value={s.stt_mode} onChange={(v) => set("stt_mode", v)} note="Could not load the list"
          options={sttModes.map((m) => ({ value: m.value, label: m.available ? m.label : `${m.label} (model not installed)` }))} />
        <span className="meta">Applies a few seconds after saving. Modes other than English are slower.</span>
      </div>
      <div className="field-group">Vision model (GGUF image model with its mmproj)
        <Dropdown value={s.vision_model || vopts?.gguf || ""} onChange={(v) => set("vision_model", v)}
          note={vopts?.error || "No image models found in the vision models folder (see README)"}
          options={(vopts?.vlm_choices || []).map((c) => ({ value: c.gguf, label: c.name }))} />
      </div>
      <div className="field-group">Face recognition model (ONNX, Immich layout)
        <Dropdown value={s.face_model || ""} onChange={(v) => set("face_model", v)}
          options={[{ value: "", label: "Off" }, ...(vopts?.face_choices || []).map((c) => ({ value: c.path, label: c.name }))]} />
        <span className="meta">The face stage is still a placeholder: the choice is stored and used once it is built.</span>
      </div>
      <label>Camera checks per second ({Number(s.video_fps ?? 0.5).toFixed(2)}; unchanged frames skip the vision model)
        <input type="range" min="0.1" max="2" step="0.05" value={s.video_fps ?? 0.5} onChange={num("video_fps")} />
      </label>
      <label>Live listening pause before send ({s.stt_silence_seconds.toFixed(1)} seconds)
        <input type="range" min="0.5" max="10" step="0.5" value={s.stt_silence_seconds} onChange={num("stt_silence_seconds")} />
      </label>
      <label>Maximum continuous live utterance ({s.stt_max_speech_seconds} seconds)
        <input type="number" min="10" max="120" step="5" value={s.stt_max_speech_seconds} onChange={num("stt_max_speech_seconds")} />
      </label>
      <label>Speaking speed ({s.tts_speed < 1 ? "faster" : "slower"})
        <input type="range" min="0.7" max="1.3" step="0.025" value={s.tts_speed} onChange={num("tts_speed")} />
      </label>
      <label className="check"><input type="checkbox" checked={s.tts_enabled} onChange={(e) => set("tts_enabled", e.target.checked)} />Speak replies out loud</label>
      <div className="actions">
        <button className="primary" onClick={save}>Save settings</button>
        {saved && <span className="meta">Saved</span>}
      </div>
    </div>
  );
}

/* ---------- island ---------- */
// Window layout. The Electron window is always island size + this margin (room for the shadow), so the
// island never depends on the window's own size (the old 100vh/96vw CSS did, and shrank itself).
// Keep PAD in sync with .stage padding in styles.css and PAD in electron/main.js.
const PAD = { x: 20, top: 10, bottom: 32 };
const RETRACTED = { w: 190, h: 38 };
const ACTIVE = { w: 640, h: 56 };
const DEFAULT_EXPANDED = { w: 760, h: 600 };
const MIN_EXPANDED = { w: 460, h: 260 };
const SIZE_KEY = "aurora.expanded";
const SETTLE_MS = 650;                   // just beyond the slowest transition in styles.css
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

const loadSize = () => {
  try {
    const v = JSON.parse(localStorage.getItem(SIZE_KEY));
    if (v && v.w > 0 && v.h > 0) return v;
  } catch {}
  return DEFAULT_EXPANDED;
};

// Space the island may use: the screen's work area inside the Electron shell, the tab in a browser.
function useRoom() {
  const [room, setRoom] = useState({ w: window.innerWidth, h: window.innerHeight });
  useEffect(() => {
    if (window.aurora?.workArea) {
      let live = true;
      const ask = () => window.aurora.workArea().then((wa) => live && wa && setRoom({ w: wa.width, h: wa.height })).catch(() => {});
      ask();
      const t = setInterval(ask, 5000);
      return () => { live = false; clearInterval(t); };
    }
    const on = () => setRoom({ w: window.innerWidth, h: window.innerHeight });
    window.addEventListener("resize", on);
    return () => window.removeEventListener("resize", on);
  }, []);
  return room;
}

const TABS = ["Conversation", "Console", "Controls", "History", "Memory", "Skills", "Tools", "Prompt", "Settings"];

export default function App() {
  const a = useAurora();
  const [mode, setMode] = useState("retracted"); // retracted | active | expanded
  const room = useRoom();
  const [want, setWant] = useState(loadSize); // the expanded size the user prefers (drag the corner grip)
  const [dragging, setDragging] = useState(false);
  const maxW = Math.max(200, room.w - 2 * PAD.x);
  const maxH = Math.max(120, room.h - PAD.top - PAD.bottom);
  const expanded = {
    w: clamp(want.w, Math.min(MIN_EXPANDED.w, maxW), maxW),
    h: clamp(want.h, Math.min(MIN_EXPANDED.h, maxH), maxH),
  };
  const size = mode === "retracted" ? RETRACTED : mode === "active" ? { w: Math.min(ACTIVE.w, maxW), h: ACTIVE.h } : expanded;
  const islandRef = useRef(null);

  // KWin's blur must follow the island, not the transparent shell padding.
  // ResizeObserver reports the intermediate CSS-transition sizes too; reporting
  // only once on a mode change left a small stale blur rectangle behind the
  // growing island until the animation finished.
  useEffect(() => {
    if (!window.aurora?.blurRegion || !islandRef.current) return;
    let frame = 0;
    const sendRegion = () => {
      frame = 0;
      const r = islandRef.current?.getBoundingClientRect();
      if (r) window.aurora.blurRegion(r.left, r.top, r.width, r.height);
    };
    const schedule = () => {
      if (!frame) frame = requestAnimationFrame(sendRegion);
    };
    const observer = new ResizeObserver(schedule);
    observer.observe(islandRef.current);
    window.addEventListener("resize", schedule);
    schedule();
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", schedule);
      if (frame) cancelAnimationFrame(frame);
    };
  }, []);
  const expandedRef = useRef(expanded);
  expandedRef.current = expanded;

  // Tell Electron how big the window must be. Grow at once (so the island animates inside a big enough
  // window); shrink only after the CSS transition has finished (so it is not cropped mid-animation).
  // Keeping the grow bounds at the exact target avoids exposing an oversized transparent native shell.
  const winSent = useRef({ w: 0, h: 0 });
  useEffect(() => {
    if (!window.aurora?.resize) return;
    const send = (w, h) => { winSent.current = { w, h }; window.aurora.resize(w + 2 * PAD.x, h + PAD.top + PAD.bottom); };
    const prev = winSent.current;
    const big = { w: Math.max(size.w, prev.w), h: Math.max(size.h, prev.h) };
    if (big.w !== prev.w || big.h !== prev.h) send(big.w, big.h);
    const t = setTimeout(() => send(size.w, size.h), SETTLE_MS);
    return () => clearTimeout(t);
  }, [size.w, size.h]);

  // Track which way each dimension is moving for transition-specific styling.
  const last = useRef(size);
  const dir = useRef({ w: "g", h: "g" });
  if (size.w !== last.current.w) dir.current.w = size.w > last.current.w ? "g" : "s";
  if (size.h !== last.current.h) dir.current.h = size.h > last.current.h ? "g" : "s";
  last.current = size;
  const [moving, setMoving] = useState(false);
  useEffect(() => {
    setMoving(true);
    const t = setTimeout(() => setMoving(false), SETTLE_MS);
    return () => clearTimeout(t);
  }, [size.w, size.h]);

  // corner grip: the island is centred, so the width changes by twice the pointer's travel
  const drag = useRef(null);
  const gripDown = (e) => {
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    drag.current = { x: e.screenX, y: e.screenY, ...expandedRef.current };
    setDragging(true);
  };
  const gripMove = (e) => {
    const d = drag.current;
    if (d) setWant({ w: d.w + 2 * (e.screenX - d.x), h: d.h + (e.screenY - d.y) });
  };
  const gripUp = () => {
    if (!drag.current) return;
    drag.current = null;
    setDragging(false);
    const v = expandedRef.current;
    setWant(v);
    try { localStorage.setItem(SIZE_KEY, JSON.stringify(v)); } catch {}
  };
  const gripReset = () => {
    setWant(DEFAULT_EXPANDED);
    try { localStorage.removeItem(SIZE_KEY); } catch {}
  };
  const [tab, setTab] = useState("Conversation");
  const [draft, setDraft] = useState("");
  const [attachments, setAttachments] = useState([]);
  const attachmentsRef = useRef(attachments);
  attachmentsRef.current = attachments;
  const [uploading, setUploading] = useState(0);
  const [attachOpen, setAttachOpen] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const input = useRef(null);
  const picker = useRef(null);
  const pickerKind = useRef("file");
  const attachRoot = useRef(null);
  const dragDepth = useRef(0);
  const [ctl, setCtl] = useControls(a.connected);
  const [cam, setCam] = useState({ on: false, preview: "", busy: false, since: 0 });
  useEffect(() => {
    if (a.connected) api.get("/video").then((d) => setCam((c) => ({ ...c, ...d, since: d.on ? c.since || Date.now() : 0 }))).catch(() => {});
  }, [a.connected]);
  const toggleCam = async () => {
    setCam((c) => ({ ...c, busy: true }));
    try {
      const d = await api.post("/video", { on: !cam.on });
      setCam({ ...d, busy: false, since: d.on ? Date.now() : 0 });
    } catch (e) {
      let msg = "Could not switch the camera";
      try { msg = (await e.json()).detail || msg; } catch {}
      a.setError(msg);
      setCam((c) => ({ ...c, busy: false }));
    }
  };
  const busy = a.status === "Thinking" || a.status === "Working";
  const sendTurn = (text, fromVoice = false) => {
    if (uploading) { a.setError("Wait for the attachments to finish uploading"); return false; }
    const pending = attachmentsRef.current;
    // the backend has already turned each file into a block for the model (text inlined, document
    // converted, audio transcribed, or just the path), see prepare_attachment in backend.py
    const note = pending.map((x) => x.prompt || `<attachment kind=${JSON.stringify(x.kind)} name=${JSON.stringify(x.name)} path=${JSON.stringify(x.path)} />`).join("\n\n");
    const message = [text.trim(), note].filter(Boolean).join("\n\n");
    if (!a.send(message)) return false;
    // Consume the pending files immediately so even two rapid voice events cannot attach them twice.
    attachmentsRef.current = [];
    setAttachments([]);
    // A typed message is the user looking at Aurora; a voice one may come while they work elsewhere.
    if (mode !== "expanded" && (!fromVoice || autoExpand())) setMode("expanded");
    setTab("Conversation");
    return true;
  };
  const v = useVoiceInput({ send: (t) => sendTurn(t, true), gate: busy || a.speaking, setDraft, onError: a.setError, unlock: a.unlock });
  const reviewWaiting = Object.values(a.runs).some((r) => r.status === "waiting");
  const shown = !a.connected ? "Error" : reviewWaiting && mode !== "expanded" ? "Review needed" : a.speaking ? "Speaking" : v.transcribing ? "Transcribing"
    : (v.live || v.recording) && !busy ? (v.hearing ? "Hearing you" : "Listening") : a.status;
  const label = !a.connected ? "Backend offline" : shown;

  useEffect(() => { if (mode !== "retracted") input.current?.focus(); }, [mode]);
  // Something ran or waits for review: open the Console, but only grow the island if the user allows it.
  useEffect(() => {
    if (!a.reviewTick) return;
    if (mode === "expanded") setTab("Console");
    else if (autoExpand()) { setMode("expanded"); setTab("Console"); }
  }, [a.reviewTick]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!attachOpen) return;
    const away = (e) => { if (!attachRoot.current?.contains(e.target)) setAttachOpen(false); };
    document.addEventListener("pointerdown", away, true);
    return () => document.removeEventListener("pointerdown", away, true);
  }, [attachOpen]);

  const addFiles = async (files, forcedKind = null) => {
    const list = [...files].slice(0, 20);
    if (!list.length) return;
    setMode("expanded");
    setTab("Conversation");
    setAttachOpen(false);
    setUploading((n) => n + list.length);
    await Promise.all(list.map(async (file) => {
      const kind = forcedKind || fileKind(file);
      let saved;
      try {
        saved = await api.uploadAttachment(file, kind);
      } catch (e) {
        // The upload failed completely (too large, a folder, unreadable...). A local backend can still use
        // the original by its path; otherwise the user can send it as one archive.
        const why = e.message || "upload failed";
        const path = LOCAL_BACKEND ? window.aurora?.filePath?.(file) : "";
        if (!path) {
          a.setError(`Could not attach ${file.name} (${why}). Compress it into a .zip or .tar archive and attach that instead.`);
          return;
        }
        const note = `Upload failed (${why}), so this is the user's original file or folder, not a copy. Read it from this path; do not modify it unless asked.`;
        saved = { id: `local-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, local: true, name: file.name, path,
          size: file.size, kind, note: "Attached by path (upload failed)",
          prompt: `<attachment kind=${JSON.stringify(kind)} name=${JSON.stringify(file.name)} path=${JSON.stringify(path)} note=${JSON.stringify(note)} />` };
      } finally {
        setUploading((n) => Math.max(0, n - 1));
      }
      setAttachments((items) => {
        const next = [...items, saved];
        attachmentsRef.current = next;
        return next;
      });
    }));
  };

  const chooseFiles = (kind, accept) => {
    pickerKind.current = kind;
    picker.current.accept = accept;
    picker.current.value = "";
    picker.current.click();
    setAttachOpen(false);
  };

  const removeAttachment = (item) => {
    setAttachments((items) => {
      const next = items.filter((x) => x.id !== item.id);
      attachmentsRef.current = next;
      return next;
    });
    if (!item.local) api.del(`/attachments/${item.id}`).catch(() => {}); // a by-path file is the user's own: never delete it
  };

  const fileDrag = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
  const dragEnter = (e) => {
    if (!fileDrag(e)) return;
    e.preventDefault();
    dragDepth.current += 1;
    setDragOver(true);
  };
  const dragLeave = (e) => {
    if (!fileDrag(e)) return;
    dragDepth.current = Math.max(0, dragDepth.current - 1);
    if (!dragDepth.current) setDragOver(false);
  };
  const dropFiles = (e) => {
    if (!fileDrag(e)) return;
    e.preventDefault();
    dragDepth.current = 0;
    setDragOver(false);
    addFiles(e.dataTransfer.files);
  };

  // Esc tucks the island away one step (expanded -> bar -> pill -> system tray). It never stops a
  // running reply, speech or script: use the Stop button in the bar for that.
  useEffect(() => {
    const onKey = (e) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      if (attachOpen) setAttachOpen(false);
      else if (mode === "expanded") setMode("active");
      else if (mode === "active") setMode("retracted");
      else if (window.aurora?.minimize) window.aurora.minimize();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [mode, attachOpen]);

  // Minimize: hide the window to the system tray (Electron). In a browser tab, fall back to the pill.
  const minimize = () => (window.aurora?.minimize ? window.aurora.minimize() : setMode("retracted"));
  // Coming back from the tray: put the cursor in the box.
  useEffect(() => window.aurora?.onShown?.(() => input.current?.focus()), []);

  const submit = () => {
    if (sendTurn(draft)) setDraft("");
  };
  const tabBody = useMemo(() => ({
    Conversation: <Conversation a={a} />,
    Console: <Console a={a} onReturned={() => setTab("Conversation")} />,
    Controls: <Controls c={ctl} set={setCtl} />,
    History: <History a={a} onOpen={() => setTab("Conversation")} />,
    Memory: <Memory onError={a.setError} />,
    Skills: <Skills onError={a.setError} />,
    Tools: <Tools onError={a.setError} />,
    Prompt: <Prompt onError={a.setError} />,
    Settings: <Settings a={a} />,
  }), [a, ctl]);

  return (
    <div className="stage">
      <div
        className={`island ${mode} w${dir.current.w} h${dir.current.h}${moving ? " moving" : ""}${dragging ? " dragging" : ""}`}
        ref={islandRef}
        style={{ width: size.w, height: size.h }}
        role="application"
        aria-label="Aurora"
        onDragEnter={dragEnter}
        onDragOver={(e) => { if (fileDrag(e)) { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; } }}
        onDragLeave={dragLeave}
        onDrop={dropFiles}
      >

        {dragOver && <div className="drop-zone"><Icon n="attach" /><b>Drop files to attach</b><span>They will be saved in Aurora's private cache</span></div>}

        {mode === "retracted" ? (
          <button className="pill" onClick={() => setMode("active")} aria-label="Open Aurora">
            <Dot status={shown} /><span>{label}</span>
          </button>
        ) : (
          <>
            <div className="bar">
              <button className="icon min" onClick={minimize} title="Minimize to system tray"
                aria-label="Minimize to system tray"><Icon n="min" /></button>
              <div className="status"><Dot status={shown} /><span>{label}</span></div>
              <div className="composer">
                <button className="icon new-chat" type="button" onClick={() => { a.newChat(); setTab("Conversation"); input.current?.focus(); }}
                  disabled={busy || !a.messages.length} title={busy ? "Wait for the reply to finish" : "New chat"}
                  aria-label="New chat"><Icon n="plus" /></button>
                <div className="attach" ref={attachRoot}>
                  <button className={`icon attach-button ${attachments.length ? "has-files" : ""}`} type="button"
                    onClick={() => { setMode("expanded"); setAttachOpen((open) => !open); }}
                    title="Attach files" aria-label="Attach files" aria-expanded={attachOpen}>
                    <Icon n="attach" />
                    {!!attachments.length && <b>{attachments.length}</b>}
                  </button>
                  {attachOpen && mode === "expanded" && (
                    <div className="attach-menu">
                      {ATTACH_TYPES.map((type) => (
                        <button type="button" key={type.kind} onClick={() => chooseFiles(type.kind, type.accept)}>
                          <Icon n={type.kind} /><span>{type.label}</span>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
                <input ref={input} className="field" placeholder={uploading ? `Uploading ${uploading}…` : "Ask anything…"} value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  onKeyDown={(e) => e.key === "Enter" && submit()} />
                <input ref={picker} className="file-picker" type="file" multiple
                  onChange={(e) => addFiles(e.target.files, pickerKind.current)} />
              </div>
              <button className={`icon ${v.live ? "on" : ""}`} onClick={v.toggleLive} disabled={!a.voice.stt}
                title={a.voice.stt ? "Live: hands-free conversation" : (a.voice.stt_error || (a.voice.stt_loading ? "Speech recognition is loading…" : "Speech recognition is unavailable"))}><Icon n="live" /></button>
              <button className={`icon ${v.recording ? "rec" : ""}`} onClick={v.toggleRecord} disabled={!a.voice.stt || v.live}
                title={v.recording ? "Stop recording" : "Record a message"}><Icon n="mic" /></button>
              {cam.on && cam.preview && (
                <img className="cam-thumb" src={`${cam.preview}?t=${cam.since}`} alt="Camera preview"
                  title="Camera on: readings go with your next message" onError={() => setCam((c) => ({ ...c, preview: "" }))} />
              )}
              <button className={`icon ${cam.on ? "on" : ""}`} onClick={toggleCam} disabled={cam.busy || !a.connected}
                title={cam.on ? "Camera on: what it sees goes with your next message (click to turn off)" : "Turn the camera on"}
                aria-pressed={cam.on}><Icon n="cam" /></button>
              {(busy || a.speaking)
                ? <button className="icon stop" onClick={a.stop} title="Stop"><Icon n="stop" /></button>
                : <button className="icon send" onClick={submit}
                  disabled={(!draft.trim() && !attachments.length) || uploading > 0 || !a.connected}
                  title={uploading ? "Uploading attachments" : "Send"}><Icon n="send" /></button>}
              <button className={`icon auto ${ctl?.auto_exec ? "on" : ""}`} disabled={!ctl}
                onClick={() => setCtl({ auto_exec: !ctl.auto_exec })}
                title={ctl?.auto_exec ? "Auto-run is ON: commands and tools run by themselves (click to turn off)" : "Auto-run is off: you review every command (click to turn on)"}
                aria-pressed={!!ctl?.auto_exec}><Icon n="bolt" /></button>
              <button className={`icon chev ${mode === "expanded" ? "up" : ""}`}
                onClick={() => setMode(mode === "expanded" ? "active" : "expanded")}
                title={mode === "expanded" ? "Collapse" : "Expand"}><Icon n="chev" /></button>
            </div>
            {mode === "expanded" && (attachments.length > 0 || uploading > 0) && (
              <div className="attachment-tray">
                {attachments.map((item) => (
                  <div className="attachment-chip" key={item.id} title={`${item.path}${item.note ? `\n${item.note}` : ""}`}>
                    <Icon n={item.kind} />
                    <span><b>{item.name}</b><small>{fileSize(item.size)}{item.note ? ` · ${item.note}` : ""}</small></span>
                    <button type="button" onClick={() => removeAttachment(item)} title={`Remove ${item.name}`}><Icon n="x" /></button>
                  </div>
                ))}
                {uploading > 0 && <div className="attachment-chip uploading"><span>Uploading {uploading} file{uploading === 1 ? "" : "s"}…</span></div>}
              </div>
            )}
            {mode === "expanded" && (
              <div className="panel">
                <nav className="tabs">
                  {TABS.map((t) => (
                    <button key={t} className={t === tab ? "on" : ""} onClick={() => setTab(t)}>
                      {t}{t === "Console" && Object.values(a.runs).some((r) => r.status === "waiting") && <b className="badge" />}
                    </button>
                  ))}
                </nav>
                {a.error && (
                  <div className="error">{a.error}
                    <button onClick={() => a.setError(null)}>Dismiss</button>
                  </div>
                )}
                <div className="body">{tabBody[tab]}</div>
              </div>
            )}
          </>
        )}
        {mode === "expanded" && (
          <div className="grip" title="Drag to resize · double-click to reset" onPointerDown={gripDown}
            onPointerMove={gripMove} onPointerUp={gripUp} onPointerCancel={gripUp} onDoubleClick={gripReset} />
        )}
      </div>
    </div>
  );
}
