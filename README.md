# revit-mcp-agent

An MCP server that lets AI agents (Claude Code, Claude Desktop, Codex, anything that speaks the
Model Context Protocol) inspect and edit a Revit model. Every change is one undoable Revit
transaction, can be previewed with a dry run, and the agent can capture a view to check its
own work.

I built and use the production version of this with Revit 2025–2027. This repository is a
clean rewrite of its architecture for my portfolio. It comes with a **mock Revit** that speaks
the same bridge API, so the whole thing runs on any machine, Revit or not.

![The mock's live console while an agent works](docs/console.png)

## Run it

```bash
python3 demo.py --script
```

That starts the mock Revit with its live console (http://127.0.0.1:48884) and drives it through
the real MCP server with a scripted session. It inspects the model, previews and applies a fire
rating change, gets refused editing a computed value, adds a wall, gets refused deleting a wall
that hosts doors, captures the plan, and undoes. Python 3.8+, no packages to install.

To let a real agent loose on the mock:

```bash
python3 demo.py                                          # terminal 1: mock + console
claude mcp add revit -- python3 agent/mcp_server.py      # then ask Claude Code about the model
```

## Architecture

```
 agent (Claude Code / Codex)
        │  MCP over stdio (JSON-RPC 2.0)
        ▼
 agent/mcp_server.py          tool schemas, validation, limits, read-only mode
        │  HTTP on localhost
        ▼
 bridge inside Revit           revit/RevitAgent.extension/startup.py (pyRevit Routes)
        │  ExternalEvent → Revit's main thread
        ▼
 Revit API                    transactions, collectors, image export
```

**Why two processes and a bridge.** The Revit API can only be called from Revit's own thread,
inside an API context. An agent's requests arrive whenever the agent sends them. The bridge
queues them and Revit runs them when it can (pyRevit Routes does this with an ExternalEvent).
That keeps the MCP side a plain Python program: easy to test, and it can be restarted without
touching Revit.

**Standard library only.** The MCP server is about 200 lines of plain Python with no SDK. Revit
machines are locked down, with old Pythons and no pip, so "copy the folder and it runs" matters
more than convenience. It runs on 3.8.

## Guardrails

The interesting part of letting a model edit a building isn't the API calls, it's what stops a
bad call from doing damage:

| | |
|---|---|
| **One call, one transaction** | Each editing tool runs in a single named Revit transaction ("Agent: set_parameters"), so the user can undo any agent action with one Ctrl+Z. |
| **Dry run** | Every editing tool takes `dry_run`: it does the work inside a transaction and rolls it back, returning the exact old → new values. The server's instructions tell the agent to use it first. |
| **Limits** | At most 200 elements per call. Bigger edits have to be split on purpose. |
| **Revit's own rules come back as tool errors** | Read-only parameters, missing parameters, and walls that host doors (deleting them needs `include_dependents=true`) are returned as tool results with `isError`, which the model reads and reacts to, not as protocol failures. |
| **Look before and after** | `model_summary` and `query_elements` to orient; `capture_view` returns a PNG so a multimodal model can check its work. |
| **Read-only mode** | `REVIT_AGENT_READONLY=1` removes the editing tools from `tools/list` entirely. |
| **Undo only what the agent did** | `undo` only reverts transactions this agent made, not the user's own edits. |

## Layout

```
agent/mcp_server.py        the MCP server (tools, validation, bridge client)
agent/mock_revit.py        in-memory Revit with the same HTTP API, undo stack, PNG capture
console/index.html         live plan + call log for the mock (server-sent events)
revit/RevitAgent.extension the real bridge as a pyRevit extension (reference; needs Revit)
demo.py                    mock + console, and a scripted MCP session
tests/                     protocol, transactions, dry run, refusals, read-only mode
```

## Tests

```bash
python3 -m unittest discover tests
```

The tests start the mock, spawn the real MCP server as a subprocess and talk to it over stdio,
exactly as an agent host does.

## What the production version adds

Opening and switching documents (`.rvt` in its saved year, `.rfa` in that year or newer),
families from a library folder, model checks, a Windows installer that sets up the Revit
versions and AI apps you choose, and an MCP bundle for the Claude desktop app.

## License

MIT
