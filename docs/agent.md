# Chat and agent loop

- **Endpoint**: any OpenAI-compatible server or Ollama, streamed (`llm_stream`, `backend.py`).
- **Context**: system prompt + memory + skills + MCP tool list, then the last N messages within the token budget (`context()`).
- **Act**: the model writes a fenced `bash`, `python` or `tool` block; Aurora runs it.
- **Call formats** (`toolcalls.py`): besides fences, Qwen/Hermes `<tool_call>` (XML or JSON), `<function_calls><invoke>`, bare `<function=...>`, ```` ```json ```` / `tool_call` / `tool_code` fences holding a call, `{"name", "arguments"}`. Shell/Python "tools" (`execute_bash`, `run_python`, ...) become bash/python runs, so review rules still apply. A server name used as the function (`<function=computer_use_linux><parameter=action>list_apps`) becomes that server's tool (`server_as_tool`).
- **XML card**: the UI shows an XML call as a blue-edged card (name, arguments, run status, "as written"); voice skips it.
- **Loop**: output goes back as the next message; the model continues up to *Automatic follow-up steps* (`agent_loop`).
- **Held command**: the reply stops right after a block that needs review; approving it runs it and resumes the loop.
- **Interrupt**: a new message or Stop cancels the reply and kills a running script.
- **Merge**: neighbouring same-role messages are joined (strict chat templates reject two user turns in a row).
- **Camera readings**: attached to user messages only; older messages drop them (`VIDEO_BLOCK` in `context()`).
- **Thinking**: Off / Auto (coding words) / Always; sent as `enable_thinking` (llama.cpp) or `think` (Ollama).
