"""A stand-in for Revit with the same HTTP API as the real bridge (revit/ extension).

It holds a small office floor in memory: levels, walls, doors hosted in walls, rooms, with
Revit-like parameters (some read-only), transactions and undo. It also serves a live console at
http://127.0.0.1:48884/ that draws the plan and logs every call the agent makes, so you can
watch an agent work without Revit.

Standard library only. Plan images are written as PNG by hand (zlib), with no imaging library.
"""
from __future__ import annotations

import base64
import copy
import json
import math
import queue
import struct
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[1] / "console" / "index.html"
READ_ONLY = {"Id", "Category", "Length", "Area", "Level", "Host", "Volume"}


def initial_model() -> dict:
    els: dict[int, dict] = {}
    nid = [1000]

    def add(e):
        nid[0] += 1
        e["Id"] = nid[0]
        els[e["Id"]] = e
        return e["Id"]

    def wall(a, b, wtype, fire="EI 60", comments=""):
        return add({"Category": "Walls", "Name": wtype, "Level": "Level 1", "start": a, "end": b,
                    "params": {"Type": wtype, "Fire Rating": fire, "Mark": "", "Comments": comments,
                               "Unconnected Height": 3.0, "Phase Created": "New Construction"}})

    ext = [((0, 0), (24, 0)), ((24, 0), (24, 14)), ((24, 14), (0, 14)), ((0, 14), (0, 0))]
    for a, b in ext:
        wall(a, b, "Exterior - 300 masonry", "REI 90")
    corridor_s = wall((0, 6), (24, 6), "Interior - 150 masonry")
    corridor_n = wall((0, 8), (24, 8), "Interior - 150 masonry")
    parts = [wall((x, 0), (x, 6), "Interior - 100 partition", "EI 30") for x in (8, 16)]
    parts += [wall((12, 8), (12, 14), "Interior - 100 partition", "EI 30")]
    for host, off, num in ((corridor_s, 3.0, "D101"), (corridor_s, 11.0, "D102"), (corridor_s, 19.5, "D103"),
                           (corridor_n, 5.0, "D104"), (corridor_n, 17.0, "D105")):
        add({"Category": "Doors", "Name": "Single 900x2100", "Level": "Level 1", "Host": host, "offset": off,
             "params": {"Type": "Single 900x2100", "Mark": num, "Fire Rating": "", "Comments": ""}})
    rooms = [("101", "Office", [(0, 0), (8, 0), (8, 6), (0, 6)]), ("102", "Office", [(8, 0), (16, 0), (16, 6), (8, 6)]),
             ("103", "Office", [(16, 0), (24, 0), (24, 6), (16, 6)]), ("104", "Corridor", [(0, 6), (24, 6), (24, 8), (0, 8)]),
             ("105", "Meeting", [(0, 8), (12, 8), (12, 14), (0, 14)]), ("106", "Storage", [(12, 8), (24, 8), (24, 14), (12, 14)])]
    for num, name, poly in rooms:
        add({"Category": "Rooms", "Name": f"{num} {name}", "Level": "Level 1", "poly": poly,
             "params": {"Number": num, "Name": name, "Department": "", "Occupancy": "", "Comments": ""}})
    return {"title": "Demo office (mock)", "levels": [{"name": "Level 1", "elevation": 0.0}, {"name": "Level 2", "elevation": 3.5}],
            "active_view": "Level 1 - Floor Plan", "elements": els, "next_id": nid[0] + 1}


def derived(e: dict, model: dict) -> dict:
    """Parameters Revit computes (read-only), merged with the editable ones."""
    p = {"Id": e["Id"], "Category": e["Category"], "Level": e["Level"], **e["params"]}
    if e["Category"] == "Walls":
        p["Length"] = round(math.dist(e["start"], e["end"]), 3)
    if e["Category"] == "Rooms":
        xs, ys = zip(*e["poly"])
        p["Area"] = round(0.5 * abs(sum(xs[i] * ys[i - 1] - xs[i - 1] * ys[i] for i in range(len(xs)))), 2)
    if e["Category"] == "Doors":
        p["Host"] = e["Host"]
    return p


class MockRevit:
    def __init__(self):
        self.model = initial_model()
        self.undo_stack: list[tuple[str, dict]] = []
        self.lock = threading.Lock()  # Revit is single-threaded; so is this
        self.listeners: list[queue.Queue] = []

    # ------------------------------------------------------------------ console events

    def emit(self, kind: str, data: dict):
        msg = json.dumps({"kind": kind, "time": time.strftime("%H:%M:%S"), **data})
        for q in list(self.listeners):
            q.put(msg)

    # ------------------------------------------------------------------ reads

    def summary(self):
        counts: dict[str, int] = {}
        for e in self.model["elements"].values():
            counts[e["Category"]] = counts.get(e["Category"], 0) + 1
        return {"title": self.model["title"], "levels": self.model["levels"], "active_view": self.model["active_view"],
                "counts": counts, "undo_available": len(self.undo_stack)}

    def query(self, category=None, level=None, where=None, limit=50):
        rows = []
        for e in self.model["elements"].values():
            if category and e["Category"].lower() != str(category).lower():
                continue
            if level and e["Level"] != level:
                continue
            p = derived(e, self.model)
            if where and any(str(p.get(k, "")) != str(v) for k, v in where.items()):
                continue
            rows.append(p)
        return {"total": len(rows), "elements": rows[: max(1, min(int(limit), 500))]}

    def element(self, eid: int):
        e = self.model["elements"].get(eid)
        if not e:
            raise KeyError(f"No element {eid}.")
        p = derived(e, self.model)
        return {"parameters": p, "read_only": sorted(k for k in p if k in READ_ONLY)}

    # ------------------------------------------------------------------ transactions

    def transact(self, name: str, args: dict):
        dry = bool(args.get("dry_run"))
        with self.lock:
            before = copy.deepcopy(self.model)
            try:
                result = getattr(self, f"_tx_{name}")(args)
            except Exception:
                self.model = before
                raise
            if dry:
                self.model = before
                result["dry_run"] = True
            else:
                self.undo_stack.append((f"Agent: {name}", before))
                result["transaction"] = f"Agent: {name}"
                self.emit("model", {})
        return result

    def _tx_set_parameters(self, a):
        ids, pname, value = a["ids"], a["parameter"], a["value"]
        if pname in READ_ONLY:
            raise ValueError(f"'{pname}' is read-only in Revit.")
        changes = []
        for i in ids:
            e = self.model["elements"].get(int(i))
            if not e:
                raise KeyError(f"No element {i}.")
            if pname not in e["params"]:
                raise ValueError(f"Element {i} ({e['Category']}) has no parameter '{pname}'.")
            old = e["params"][pname]
            if isinstance(old, (int, float)) and not isinstance(old, bool):
                value_cast = float(value)
            else:
                value_cast = str(value)
            e["params"][pname] = value_cast
            changes.append({"id": int(i), "old": old, "new": value_cast})
        return {"changed": len(changes), "changes": changes}

    def _tx_create_wall(self, a):
        if a["level"] not in [lv["name"] for lv in self.model["levels"]]:
            raise ValueError(f"No level '{a['level']}'.")
        start, end = tuple(a["start"]), tuple(a["end"])
        if math.dist(start, end) < 0.1:
            raise ValueError("A wall needs to be at least 10 cm long.")
        wtype = a.get("wall_type") or "Interior - 100 partition"
        eid = self.model["next_id"]
        self.model["next_id"] += 1
        self.model["elements"][eid] = {
            "Id": eid, "Category": "Walls", "Name": wtype, "Level": a["level"], "start": start, "end": end,
            "params": {"Type": wtype, "Fire Rating": "", "Mark": "", "Comments": "",
                       "Unconnected Height": float(a.get("height", 3.0)), "Phase Created": "New Construction"}}
        return {"created": eid, "length": round(math.dist(start, end), 3)}

    def _tx_delete_elements(self, a):
        ids = {int(i) for i in a["ids"]}
        els = self.model["elements"]
        missing = [i for i in ids if i not in els]
        if missing:
            raise KeyError(f"No elements {missing}.")
        dependents = [e["Id"] for e in els.values() if e.get("Host") in ids and e["Id"] not in ids]
        if dependents and not a.get("include_dependents"):
            raise ValueError(f"Hosted elements depend on these: {dependents}. Pass include_dependents=true to delete them too.")
        gone = sorted(ids | set(dependents))
        for i in gone:
            del els[i]
        return {"deleted": gone}

    def undo(self):
        with self.lock:
            if not self.undo_stack:
                raise ValueError("Nothing to undo.")
            name, snapshot = self.undo_stack.pop()
            self.model = snapshot
        self.emit("model", {})
        return {"undone": name}

    # ------------------------------------------------------------------ plan geometry and image

    def plan(self, highlight=()):
        hl = set(int(h) for h in highlight)
        out = {"walls": [], "doors": [], "rooms": []}
        els = self.model["elements"]
        for e in els.values():
            if e["Category"] == "Walls" and e["Level"] == "Level 1":
                t = 0.3 if e["params"]["Type"].startswith("Exterior") else 0.15 if "150" in e["params"]["Type"] else 0.1
                out["walls"].append({"id": e["Id"], "a": e["start"], "b": e["end"], "t": t, "hl": e["Id"] in hl,
                                     "fire": e["params"]["Fire Rating"]})
            elif e["Category"] == "Doors" and e["Host"] in els:
                h = els[e["Host"]]
                (ax, ay), (bx, by) = h["start"], h["end"]
                L = math.dist(h["start"], h["end"])
                ux, uy = (bx - ax) / L, (by - ay) / L
                c = (ax + ux * e["offset"], ay + uy * e["offset"])
                out["doors"].append({"id": e["Id"], "c": c, "u": (ux, uy), "mark": e["params"]["Mark"], "hl": e["Id"] in hl})
            elif e["Category"] == "Rooms":
                out["rooms"].append({"id": e["Id"], "poly": e["poly"], "label": f"{e['params']['Number']} {e['params']['Name']}",
                                     "hl": e["Id"] in hl, "dept": e["params"]["Department"]})
        return out

    def capture(self, view=None, highlight=()):
        """Rasterise the plan to a PNG (walls, door gaps, highlighted elements in orange)."""
        W, H, s, m = 800, 480, 30.0, 40
        img = bytearray([255] * (W * H * 3))

        def px(x, y):
            return m + x * s, H - m - y * s

        def disc(cx, cy, r, col):
            for yy in range(int(cy - r), int(cy + r) + 1):
                for xx in range(int(cx - r), int(cx + r) + 1):
                    if 0 <= xx < W and 0 <= yy < H and (xx - cx) ** 2 + (yy - cy) ** 2 <= r * r:
                        i = (yy * W + xx) * 3
                        img[i:i + 3] = bytes(col)

        def line(a, b, width, col):
            (x0, y0), (x1, y1) = px(*a), px(*b)
            n = int(max(abs(x1 - x0), abs(y1 - y0))) + 1
            for k in range(n + 1):
                disc(x0 + (x1 - x0) * k / n, y0 + (y1 - y0) * k / n, width / 2, col)

        p = self.plan(highlight)
        for r in p["rooms"]:
            if r["hl"]:
                xs, ys = zip(*r["poly"])
                (x0, y1), (x1, y0) = px(min(xs), min(ys)), px(max(xs), max(ys))
                for yy in range(int(y0), int(y1)):
                    for xx in range(int(x0), int(x1)):
                        i = (yy * W + xx) * 3
                        img[i:i + 3] = bytes((255, 237, 213))
        for w in p["walls"]:
            line(w["a"], w["b"], max(3, w["t"] * s), (234, 88, 12) if w["hl"] else (30, 41, 59))
        for d in p["doors"]:
            ux, uy = d["u"]
            a = (d["c"][0] - ux * 0.45, d["c"][1] - uy * 0.45)
            b = (d["c"][0] + ux * 0.45, d["c"][1] + uy * 0.45)
            line(a, b, 7, (234, 88, 12) if d["hl"] else (255, 255, 255))
        raw = b"".join(b"\x00" + bytes(img[y * W * 3:(y + 1) * W * 3]) for y in range(H))

        def chunk(tag, data):
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0)) + \
            chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")
        return {"view": view or self.model["active_view"], "width": W, "height": H,
                "png_base64": base64.b64encode(png).decode()}


def make_handler(rv: MockRevit):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def send(self, obj, status=200, ctype="application/json"):
            data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def run(self, label, fn, args=None):
            t0 = time.perf_counter()
            try:
                res = fn()
                rv.emit("call", {"call": label, "args": args or {}, "ok": True, "ms": round((time.perf_counter() - t0) * 1000, 1),
                                 "summary": summarise(res)})
                self.send(res)
            except (KeyError, ValueError) as e:
                msg = str(e.args[0]) if e.args else str(e)  # str(KeyError) would add quotes
                rv.emit("call", {"call": label, "args": args or {}, "ok": False, "summary": msg})
                self.send({"error": msg}, 400)

        def do_GET(self):
            if self.path == "/":
                return self.send(CONSOLE.read_bytes(), ctype="text/html; charset=utf-8")
            if self.path == "/plan":
                return self.send(rv.plan())
            if self.path == "/events":
                q: queue.Queue = queue.Queue()
                rv.listeners.append(q)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                try:
                    while True:
                        try:
                            msg = q.get(timeout=15)
                            self.wfile.write(f"data: {msg}\n\n".encode())
                        except queue.Empty:
                            self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    rv.listeners.remove(q)
                return
            if self.path == "/model":
                return self.run("model_summary", rv.summary)
            if self.path.startswith("/elements/"):
                eid = int(self.path.rsplit("/", 1)[1])
                return self.run("get_element", lambda: rv.element(eid), {"id": eid})
            self.send({"error": "not found"}, 404)

        def do_POST(self):
            a = self.body()
            if self.path == "/query":
                return self.run("query_elements", lambda: rv.query(**a), a)
            if self.path == "/capture":
                return self.run("capture_view", lambda: rv.capture(a.get("view"), a.get("highlight") or []), a)
            if self.path.startswith("/transactions/"):
                name = self.path.rsplit("/", 1)[1]
                if name not in ("set_parameters", "create_wall", "delete_elements"):
                    return self.send({"error": "unknown transaction"}, 404)
                return self.run(name, lambda: rv.transact(name, a), a)
            if self.path == "/undo":
                return self.run("undo", rv.undo)
            if self.path == "/reset":
                rv.model, rv.undo_stack = initial_model(), []
                rv.emit("model", {})
                return self.send({"ok": True})
            self.send({"error": "not found"}, 404)
    return H


def summarise(res: dict) -> str:
    if "png_base64" in res:
        return f"image {res['width']}x{res['height']}"
    if "total" in res:
        return f"{res['total']} elements"
    if "changes" in res:
        return f"{res['changed']} changed" + (" (dry run)" if res.get("dry_run") else "")
    if "created" in res:
        return f"created {res['created']}" + (" (dry run)" if res.get("dry_run") else "")
    if "deleted" in res:
        return f"deleted {res['deleted']}" + (" (dry run)" if res.get("dry_run") else "")
    if "undone" in res:
        return f"undid '{res['undone']}'"
    if "counts" in res:
        return ", ".join(f"{v} {k.lower()}" for k, v in res["counts"].items())
    if "parameters" in res:
        return f"{len(res['parameters'])} parameters"
    return "ok"


def serve(port=48884, host="127.0.0.1"):
    rv = MockRevit()
    httpd = ThreadingHTTPServer((host, port), make_handler(rv))
    httpd.daemon_threads = True
    return rv, httpd
