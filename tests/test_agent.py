"""python3 -m unittest discover tests   (no dependencies; runs the real MCP server against the mock)"""
import base64
import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
from mock_revit import serve  # noqa: E402


class AgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rv, cls.httpd = serve(port=0)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.env = {**os.environ, "REVIT_AGENT_BRIDGE": f"http://127.0.0.1:{cls.httpd.server_address[1]}"}

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def setUp(self):
        self.p = subprocess.Popen([sys.executable, str(ROOT / "agent" / "mcp_server.py")], env=self.env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.n = 0
        r = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        self.assertEqual(r["result"]["serverInfo"]["name"], "revit-agent")
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")

    def tearDown(self):
        self.p.stdin.close()
        self.p.wait()
        from mock_revit import initial_model
        self.rv.model, self.rv.undo_stack = initial_model(), []

    def rpc(self, method, params=None):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def tool(self, name, **args):
        r = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        return r["isError"], r["content"]

    def test_tools_are_listed_with_schemas(self):
        tools = self.rpc("tools/list")["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertTrue({"model_summary", "query_elements", "set_parameters", "undo"} <= names)
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object")

    def test_dry_run_changes_nothing(self):
        err, c = self.tool("set_parameters", ids=[1005], parameter="Comments", value="checked", dry_run=True)
        self.assertFalse(err)
        self.assertTrue(json.loads(c[0]["text"])["dry_run"])
        self.assertEqual(self.rv.model["elements"][1005]["params"]["Comments"], "")

    def test_one_call_is_one_undoable_transaction(self):
        self.tool("set_parameters", ids=[1005, 1006], parameter="Fire Rating", value="EI 120")
        self.assertEqual(len(self.rv.undo_stack), 1)
        self.tool("undo")
        self.assertEqual(self.rv.model["elements"][1006]["params"]["Fire Rating"], "EI 60")

    def test_read_only_and_dependents_are_refused_as_tool_errors(self):
        err, c = self.tool("set_parameters", ids=[1005], parameter="Length", value=3)
        self.assertTrue(err)
        self.assertIn("read-only", c[0]["text"])
        err, c = self.tool("delete_elements", ids=[1005])
        self.assertTrue(err)
        self.assertIn("include_dependents", c[0]["text"])
        self.assertIn(1005, self.rv.model["elements"])

    def test_capture_returns_a_png(self):
        err, c = self.tool("capture_view", highlight=[1005])
        self.assertFalse(err)
        img = next(x for x in c if x["type"] == "image")
        self.assertTrue(base64.b64decode(img["data"]).startswith(b"\x89PNG"))

    def test_unknown_method_is_a_protocol_error(self):
        r = self.rpc("resources/list")
        self.assertEqual(r["error"]["code"], -32601)

    def test_readonly_mode_hides_editing_tools(self):
        p = subprocess.Popen([sys.executable, str(ROOT / "agent" / "mcp_server.py")],
                             env={**self.env, "REVIT_AGENT_READONLY": "1"}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n")
        p.stdin.flush()
        names = {t["name"] for t in json.loads(p.stdout.readline())["result"]["tools"]}
        p.stdin.close()
        p.wait()
        self.assertNotIn("set_parameters", names)
        self.assertIn("query_elements", names)


if __name__ == "__main__":
    unittest.main()
