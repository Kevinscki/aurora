import { useState } from "react";

// Electron: the main process writes the clipboard. Browser: navigator.clipboard, else the old execCommand.
export async function copyText(text) {
  text = String(text ?? "");
  try {
    if (window.aurora?.copy) return await window.aurora.copy(text);
    if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); return true; }
  } catch { /* fall through */ }
  const t = Object.assign(document.createElement("textarea"), { value: text });
  t.style.cssText = "position:fixed;opacity:0";
  document.body.appendChild(t);
  t.select();
  const ok = document.execCommand("copy");
  t.remove();
  return ok;
}

// A small "Copy" button; text may be a function so big strings are built only on click.
export function CopyButton({ text, label = "Copy", className = "copy-btn" }) {
  const [state, setState] = useState("");
  const click = async (e) => {
    e.stopPropagation(); e.preventDefault();
    const ok = await copyText(typeof text === "function" ? text() : text).catch(() => false);
    setState(ok === false ? "Failed" : "Copied");
    setTimeout(() => setState(""), 1200);
  };
  return <button type="button" className={className} onClick={click} title="Copy to clipboard">{state || label}</button>;
}
