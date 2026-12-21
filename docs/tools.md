# Tools (MCP)

- **Client**: `mcp_client.py`, no SDK; stdio, streamable HTTP and legacy SSE.
- **Config**: `~/.config/aurora/mcp.json`, standard `{"mcpServers": {...}}`; edited in the Tools tab.
- **Prompt**: tools are listed as `server.tool(params) - description`; descriptions shrink (300/120/60 chars) when the list is long.
- **Call**: the model writes a fenced `tool` block with `{"server", "tool", "arguments"}`.
- **Errors**: bad JSON or an unknown tool goes back to the model with the valid names.
- **Reconnect**: a dead server is retried once per call; *Reconnect* in the Tools tab retries all.
- **Expired session**: HTTP 404 on a session → new session + retry once (the vision server is stateless, so it never expires).
- **Mini-prompts**: put rules in tool *results*, not descriptions: results are never trimmed and appear only when needed.
