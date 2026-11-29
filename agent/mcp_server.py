"""MCP server that exposes a Revit model to AI agents (Claude Code, Claude Desktop, Codex...).

    claude mcp add revit -- python3 agent/mcp_server.py

It speaks MCP over stdio (JSON-RPC 2.0, one message per line) and forwards tool calls to a
bridge running inside Revit over HTTP on localhost. Standard library only, so it runs on any
Python 3.8+ without installing anything next to Revit.

Why a separate process and a bridge? Revit's API may only be called from Revit's own thread,
inside a valid API context. The agent's requests arrive whenever the agent likes, so the
bridge queues them and Revit executes them when it's ready (pyRevit routes do this with an
ExternalEvent). The MCP side stays a plain, testable Python program.

Safety rules the tools follow:
* every change runs in one named Revit transaction, so a single Ctrl+Z undoes it
* changes accept dry_run=true, which reports what would change without changing anything
* a call may touch at most MAX_ELEMENTS elements; bigger edits must be split deliberately
* REVIT_AGENT_READONLY=1 removes the editing tools altogether
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

PROTOCOL_VERSION = "2025-06-18"
BRIDGE = os.environ.get("REVIT_AGENT_BRIDGE", "http://127.0.0.1:48884")
READONLY = os.environ.get("REVIT_AGENT_READONLY") == "1"
MAX_ELEMENTS = 200

_ID_LIST = {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": MAX_ELEMENTS}

TOOLS = [
    {
        "name": "model_summary",
        "description": "Name, levels, element counts per category and the active view of the open model. "
                       "Call this first to learn what the model contains.",
        "inputSchema": {"type": "object", "properties": {}},
        "readOnly": True,
    },
    {
        "name": "query_elements",
        "description": "Find elements by category, level and parameter values. Returns ids, names and key "
                       "parameters (at most 'limit' rows; the total is always reported).",
        "inputSchema": {"type": "object", "properties": {
            "category": {"type": "string", "description": "e.g. Walls, Doors, Rooms, Windows"},
            "level": {"type": "string"},
            "where": {"type": "object", "description": "parameter name -> required value"},
            "limit": {"type": "integer", "default": 50, "maximum": 500},
        }},
        "readOnly": True,
    },
    {
        "name": "get_element",
        "description": "All parameters of one element, with which ones are read-only.",
        "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
        "readOnly": True,
    },
    {
        "name": "capture_view",
        "description": "PNG image of a view (default: the active plan), so you can check your work visually.",
        "inputSchema": {"type": "object", "properties": {
            "view": {"type": "string"}, "highlight": {**_ID_LIST, "minItems": 0}}},
        "readOnly": True,
    },
    {
        "name": "set_parameters",
        "description": "Set one parameter on several elements in a single undoable transaction. Use dry_run "
                       "first to see the old and new values.",
        "inputSchema": {"type": "object", "properties": {
            "ids": _ID_LIST, "parameter": {"type": "string"}, "value": {},
            "dry_run": {"type": "boolean", "default": False}}, "required": ["ids", "parameter", "value"]},
    },
    {
        "name": "create_wall",
        "description": "Create a straight wall on a level between two points (metres, project coordinates).",
        "inputSchema": {"type": "object", "properties": {
            "start": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
            "end": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
            "level": {"type": "string"}, "wall_type": {"type": "string"},
            "height": {"type": "number", "default": 3.0}, "dry_run": {"type": "boolean", "default": False}},
            "required": ["start", "end", "level"]},
    },
    {
        "name": "delete_elements",
        "description": "Delete elements in one undoable transaction. Elements that others depend on (a wall "
                       "hosting doors) are refused unless include_dependents is true.",
        "inputSchema": {"type": "object", "properties": {
            "ids": _ID_LIST, "include_dependents": {"type": "boolean", "default": False},
            "dry_run": {"type": "boolean", "default": False}}, "required": ["ids"]},
    },
    {
        "name": "undo",
        "description": "Undo the last transaction made through this agent (not the user's own edits).",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class BridgeError(Exception):
    pass


def bridge(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BRIDGE + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", str(e))
        except Exception:
            msg = str(e)
        raise BridgeError(msg)
    except urllib.error.URLError:
        raise BridgeError(f"Revit is not reachable at {BRIDGE}. Is Revit open with the agent extension loaded "
                          "(or the mock running: python3 demo.py)?")


def call_tool(name: str, args: dict) -> list[dict]:
    """Run one tool; return MCP content blocks."""
    tool = next((t for t in TOOLS if t["name"] == name), None)
    if tool is None or (READONLY and not tool.get("readOnly")):
        raise BridgeError(f"Unknown tool: {name}")
    if name == "model_summary":
        result = bridge("GET", "/model")
    elif name == "query_elements":
        result = bridge("POST", "/query", args)
    elif name == "get_element":
        result = bridge("GET", f"/elements/{int(args['id'])}")
    elif name == "capture_view":
        result = bridge("POST", "/capture", args)
        return [{"type": "image", "data": result["png_base64"], "mimeType": "image/png"},
                {"type": "text", "text": f"View '{result['view']}', {result['width']}x{result['height']} px."}]
    elif name in ("set_parameters", "create_wall", "delete_elements"):
        if name != "create_wall" and len(args.get("ids", [])) > MAX_ELEMENTS:
            raise BridgeError(f"At most {MAX_ELEMENTS} elements per call.")
        result = bridge("POST", f"/transactions/{name}", args)
    elif name == "undo":
        result = bridge("POST", "/undo", {})
    else:  # pragma: no cover
        raise BridgeError(name)
    return [{"type": "text", "text": json.dumps(result, indent=1)}]


def handle(msg: dict) -> dict | None:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:  # notifications (initialized, cancelled...) need no answer
        return None
    try:
        if method == "initialize":
            result = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "revit-agent", "version": "1.0.0"},
                "instructions": "Inspect before editing: model_summary, then query_elements. Use dry_run before "
                                "changes and capture_view to check results. Every change is one undoable step.",
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            tools = [t for t in TOOLS if not READONLY or t.get("readOnly")]
            result = {"tools": [{**{k: v for k, v in t.items() if k in ("name", "description", "inputSchema")},
                                 "annotations": {"readOnlyHint": bool(t.get("readOnly"))}} for t in tools]}
        elif method == "tools/call":
            p = msg.get("params", {})
            try:
                result = {"content": call_tool(p.get("name", ""), p.get("arguments") or {}), "isError": False}
            except BridgeError as e:
                # tool failures go back to the model as results it can read and react to
                result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    except Exception as e:  # never let one bad request kill the session
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            out = handle(msg)
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()

