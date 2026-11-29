"""Run the mock Revit and its console:   python3 demo.py
Also drive it through the real MCP server with a scripted session:   python3 demo.py --script

Connect an actual agent to the mock (in another terminal):
    claude mcp add revit -- python3 agent/mcp_server.py
"""
import argparse
import json
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "agent"))
from mock_revit import serve  # noqa: E402


class McpClient:
    """Minimal MCP client over stdio, the way an agent host talks to the server."""

    def __init__(self):
        self.p = subprocess.Popen([sys.executable, str(ROOT / "agent" / "mcp_server.py")],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.n = 0

    def request(self, method, params=None):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def notify(self, method):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.p.stdin.flush()

    def tool(self, name, **args):
        r = self.request("tools/call", {"name": name, "arguments": args})["result"]
        text = next((c["text"] for c in r["content"] if c["type"] == "text"), "")
        return r["isError"], text

    def close(self):
        self.p.stdin.close()
        self.p.wait()


def scripted_session(pause: float):
    """What an agent typically does for 'fire-rate the corridor walls and number the doors'."""
    c = McpClient()
    say = lambda s: print(f"\n\033[1m{s}\033[0m")  # noqa: E731
    init = c.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "demo", "version": "1"}})
    c.notify("notifications/initialized")
    say(f"Connected to {init['result']['serverInfo']['name']}; tools:")
    print("  " + ", ".join(t["name"] for t in c.request("tools/list")["result"]["tools"]))
    steps = [
        ("Look at the model first", "model_summary", {}),
        ("Find the corridor walls", "query_elements", {"category": "Walls", "where": {"Type": "Interior - 150 masonry"}}),
        ("Preview the change before making it", "set_parameters", {"ids": [1005, 1006], "parameter": "Fire Rating", "value": "EI 90", "dry_run": True}),
        ("Apply it as one undoable transaction", "set_parameters", {"ids": [1005, 1006], "parameter": "Fire Rating", "value": "EI 90"}),
        ("Try to edit a computed value (refused)", "set_parameters", {"ids": [1005], "parameter": "Length", "value": 30}),
        ("Split the storage room with a new partition", "create_wall", {"start": [18, 8], "end": [18, 14], "level": "Level 1", "wall_type": "Interior - 100 partition"}),
        ("Delete a wall that hosts doors (refused without consent)", "delete_elements", {"ids": [1005]}),
        ("Check the result visually", "capture_view", {"highlight": [1005, 1006]}),
        ("Changed my mind about the partition", "undo", {}),
    ]
    for title, tool, args in steps:
        time.sleep(pause)
        say(title)
        print(f"  → {tool} {json.dumps(args)}")
        err, text = c.tool(tool, **args)
        lines = text.splitlines()
        print("  " + ("✗ " if err else "✓ ") + "\n    ".join(lines[:8]) + ("\n    …" if len(lines) > 8 else ""))
    c.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--script", action="store_true", help="run a scripted agent session against the mock")
    ap.add_argument("--port", type=int, default=48884)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    _, httpd = serve(a.port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{a.port}/"
    print(f"Mock Revit + console on {url}")
    if not a.no_browser:
        webbrowser.open(url)
    if a.script:
        time.sleep(1.5)
        scripted_session(pause=1.2)
        print("\nDone. The console shows every call; Ctrl+C to stop.")
    else:
        print("Connect an agent:  claude mcp add revit -- python3 agent/mcp_server.py   (Ctrl+C to stop)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
