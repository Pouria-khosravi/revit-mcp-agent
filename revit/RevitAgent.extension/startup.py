# -*- coding: utf-8 -*-
"""The bridge inside Revit (reference implementation, pyRevit).

pyRevit's Routes server (http://127.0.0.1:48884/<api>/...) receives the HTTP requests from
agent/mcp_server.py and runs each handler in a valid Revit API context: pyRevit queues the
request and executes it through an ExternalEvent on Revit's main thread. That is the whole
reason for the bridge: the Revit API cannot be called from any other thread.

Point the MCP server at it with REVIT_AGENT_BRIDGE=http://127.0.0.1:48884/revit-agent.

This file needs Revit + pyRevit to run, so it is not exercised by this repository's tests; the
mock (agent/mock_revit.py) implements the same routes and is what the tests run against.
"""
import base64
import os
import tempfile

from pyrevit import routes
from Autodesk.Revit.DB import (BuiltInCategory, BuiltInParameter, ElementId, ElementTypeGroup, ExportRange,
                               FilteredElementCollector, FitDirectionType, ImageExportOptions, ImageFileType,
                               ImageResolution, Level, Line, StorageType, Transaction, Wall, WallType, XYZ,
                               ZoomFitType)

api = routes.API("revit-agent")
FT = 0.3048  # Revit's internal unit is the foot
MAX_ELEMENTS = 200
CATEGORIES = {"Walls": BuiltInCategory.OST_Walls, "Doors": BuiltInCategory.OST_Doors,
              "Windows": BuiltInCategory.OST_Windows, "Rooms": BuiltInCategory.OST_Rooms,
              "Floors": BuiltInCategory.OST_Floors}
AGENT_TRANSACTIONS = []  # names of the transactions this agent committed, newest last


def _params(el):
    out = {"Id": el.Id.IntegerValue, "Category": el.Category.Name if el.Category else ""}
    for p in el.Parameters:
        name = p.Definition.Name
        if p.StorageType == StorageType.String:
            out[name] = p.AsString() or ""
        elif p.StorageType == StorageType.Double:
            out[name] = p.AsValueString() or p.AsDouble()
        elif p.StorageType == StorageType.Integer:
            out[name] = p.AsInteger()
        elif p.StorageType == StorageType.ElementId:
            out[name] = p.AsValueString() or p.AsElementId().IntegerValue
    return out


def _error(msg, status=400):
    return routes.make_response(data={"error": msg}, status=status)


@api.route("/model", methods=["GET"])
def model(doc, uidoc):
    counts = {}
    for name, bic in CATEGORIES.items():
        counts[name] = FilteredElementCollector(doc).OfCategory(bic).WhereElementIsNotElementType().GetElementCount()
    levels = [{"name": lv.Name, "elevation": round(lv.Elevation * FT, 3)}
              for lv in FilteredElementCollector(doc).OfClass(Level)]
    return {"title": doc.Title, "levels": levels, "active_view": uidoc.ActiveView.Name, "counts": counts,
            "undo_available": len(AGENT_TRANSACTIONS)}


@api.route("/query", methods=["POST"])
def query(doc, request):
    a = request.data or {}
    bic = CATEGORIES.get(a.get("category", ""))
    if a.get("category") and bic is None:
        return _error("Unknown category %s; use one of %s" % (a["category"], ", ".join(CATEGORIES)))
    col = FilteredElementCollector(doc).WhereElementIsNotElementType()
    if bic is not None:
        col = col.OfCategory(bic)
    rows = []
    for el in col:
        p = _params(el)
        if a.get("level") and p.get("Level", p.get("Base Constraint")) != a["level"]:
            continue
        if any(str(p.get(k, "")) != str(v) for k, v in (a.get("where") or {}).items()):
            continue
        rows.append(p)
    limit = max(1, min(int(a.get("limit", 50)), 500))
    return {"total": len(rows), "elements": rows[:limit]}


@api.route("/elements/<int:eid>", methods=["GET"])
def element(doc, eid):
    el = doc.GetElement(ElementId(eid))
    if el is None:
        return _error("No element %d." % eid, 404)
    p = _params(el)
    ro = [prm.Definition.Name for prm in el.Parameters if prm.IsReadOnly]
    return {"parameters": p, "read_only": sorted(ro)}


def _transaction(doc, name, dry_run, body):
    """Run body() in one named transaction; roll it back for a dry run."""
    t = Transaction(doc, "Agent: " + name)
    t.Start()
    try:
        result = body()
    except Exception as e:
        t.RollBack()
        return _error(str(e))
    if dry_run:
        t.RollBack()
        result["dry_run"] = True
    else:
        t.Commit()
        AGENT_TRANSACTIONS.append("Agent: " + name)
        result["transaction"] = "Agent: " + name
    return result


@api.route("/transactions/set_parameters", methods=["POST"])
def set_parameters(doc, request):
    a = request.data
    if len(a["ids"]) > MAX_ELEMENTS:
        return _error("At most %d elements per call." % MAX_ELEMENTS)

    def body():
        changes = []
        for i in a["ids"]:
            el = doc.GetElement(ElementId(int(i)))
            prm = el.LookupParameter(a["parameter"]) if el else None
            if prm is None:
                raise Exception("Element %s has no parameter '%s'." % (i, a["parameter"]))
            if prm.IsReadOnly:
                raise Exception("'%s' is read-only in Revit." % a["parameter"])
            old = prm.AsValueString() or prm.AsString()
            if prm.StorageType == StorageType.Double:
                prm.SetValueString(str(a["value"]))  # respects the project's units
            elif prm.StorageType == StorageType.Integer:
                prm.Set(int(a["value"]))
            else:
                prm.Set(str(a["value"]))
            changes.append({"id": int(i), "old": old, "new": prm.AsValueString() or prm.AsString()})
        return {"changed": len(changes), "changes": changes}
    return _transaction(doc, "set_parameters", a.get("dry_run"), body)


@api.route("/transactions/create_wall", methods=["POST"])
def create_wall(doc, request):
    a = request.data

    def body():
        level = next((lv for lv in FilteredElementCollector(doc).OfClass(Level) if lv.Name == a["level"]), None)
        if level is None:
            raise Exception("No level '%s'." % a["level"])
        wtype = next((w for w in FilteredElementCollector(doc).OfClass(WallType)
                      if w.get_Parameter(BuiltInParameter.ALL_MODEL_TYPE_NAME).AsString() == a.get("wall_type")), None)
        type_id = wtype.Id if wtype else doc.GetDefaultElementTypeId(ElementTypeGroup.WallType)
        line = Line.CreateBound(XYZ(a["start"][0] / FT, a["start"][1] / FT, 0), XYZ(a["end"][0] / FT, a["end"][1] / FT, 0))
        height = float(a.get("height", 3.0)) / FT
        wall = Wall.Create(doc, line, type_id, level.Id, height, 0.0, False, False)
        return {"created": wall.Id.IntegerValue, "length": round(line.Length * FT, 3)}
    return _transaction(doc, "create_wall", a.get("dry_run"), body)


@api.route("/transactions/delete_elements", methods=["POST"])
def delete_elements(doc, request):
    a = request.data

    def body():
        ids = [ElementId(int(i)) for i in a["ids"]]
        hosted = []
        for i in ids:
            el = doc.GetElement(i)
            if isinstance(el, Wall):
                hosted += [d.IntegerValue for d in el.FindInserts(True, False, False, False)]
        hosted = [h for h in hosted if h not in a["ids"]]
        if hosted and not a.get("include_dependents"):
            raise Exception("Hosted elements depend on these: %s. Pass include_dependents=true to delete them too." % hosted)
        from System.Collections.Generic import List
        deleted = doc.Delete(List[ElementId](ids))
        return {"deleted": sorted(d.IntegerValue for d in deleted)}
    return _transaction(doc, "delete_elements", a.get("dry_run"), body)


@api.route("/undo", methods=["POST"])
def undo(uiapp):
    # The API cannot undo directly; posting Revit's own Undo command does exactly what Ctrl+Z
    # does. It is only offered when the last transaction in the document is ours.
    if not AGENT_TRANSACTIONS:
        return _error("Nothing to undo.")
    from Autodesk.Revit.UI import PostableCommand, RevitCommandId
    uiapp.PostCommand(RevitCommandId.LookupPostableCommandId(PostableCommand.Undo))
    return {"undone": AGENT_TRANSACTIONS.pop()}


@api.route("/capture", methods=["POST"])
def capture(doc, uidoc, request):
    view = uidoc.ActiveView
    path = os.path.join(tempfile.gettempdir(), "revit-agent-capture")
    opts = ImageExportOptions()
    opts.ExportRange = ExportRange.CurrentView
    opts.FilePath = path
    opts.HLRandWFViewsFileType = ImageFileType.PNG
    opts.ImageResolution = ImageResolution.DPI_150
    opts.ZoomType = ZoomFitType.FitToPage
    opts.FitDirection = FitDirectionType.Horizontal
    opts.PixelSize = 1600
    doc.ExportImage(opts)
    png = path + ".png"
    with open(png, "rb") as f:
        data = f.read()
    return {"view": view.Name, "width": 1600, "height": 0, "png_base64": base64.b64encode(data).decode("ascii")}
