"""
Fusion add-in: CAM operation parameter browser (Manufacture UTILITIES ribbon).
"""

import adsk.cam
import adsk.core
import adsk.fusion
import json
import os
import re
import traceback
from datetime import datetime, timezone
from pathlib import Path

CMD_ID = "CamOperationInspectorCommand"
CMD_NAME = "CAM operation parameters"
CMD_DESCRIPTION = (
    "Select a CAM toolpath operation to view its parameters, expressions, and values in a tree."
)

SELECTION_INPUT_ID = "camOpSelection"
BROWSER_INPUT_ID = "camParamBrowser"
SUMMARY_INPUT_ID = "camOpSummary"

CAM_PANEL_ID = "CAMScriptsAddinsPanel"
RESOURCE_FOLDER = os.path.join(os.path.dirname(__file__), "resources")
HTML_PATH = os.path.join(os.path.dirname(__file__), "cam_param_tree.html")

# Limits so huge selections stay responsive in the embedded browser.
_MAX_CAD_OBJECTS = 40
_MAX_CURVE_SELECTIONS = 25
_MAX_ENTITIES_PER_GROUP = 80

# Coordinate accessors (same for all Point3D / Vector3D rows in the UI).
_API_PT_XYZ = "adsk.core.Point3D.x | .y | .z"
_API_VEC_XYZ = "adsk.core.Vector3D.x | .y | .z"

app = adsk.core.Application.cast(None)
ui = adsk.core.UserInterface.cast(None)
handlers = []

# Last payload sent to the embedded browser (used when exporting a parameter from HTML).
_browser_snapshot: dict = {"payload": None}


def _file_url(path: str) -> str:
    return Path(path).resolve().as_uri()


def _get_cam():
    doc = app.activeDocument
    if not doc:
        return None
    return adsk.cam.CAM.cast(doc.products.itemByProductType("CAMProductType"))


def _group_key(internal_name: str) -> str:
    if not internal_name:
        return "_other"
    if "_" in internal_name:
        return internal_name.split("_", 1)[0]
    return "_other"


def _tab_key(group_key: str) -> str:
    key = (group_key or "").lower()
    if key.startswith("tool"):
        return "Tool"
    if key.startswith("geometry") or key.startswith("machiningboundary") or key.startswith("model"):
        return "Geometry"
    if key.startswith("height") or key.startswith("clearance") or key.startswith("retract"):
        return "Heights"
    if key.startswith("pass") or key.startswith("step") or key.startswith("stock") or key.startswith("tolerance"):
        return "Passes"
    if key.startswith("link") or key.startswith("lead") or key.startswith("ramp") or key.startswith("entry"):
        return "Linking"
    return "Misc"


def _fmt_coord(x):
    try:
        return round(float(x), 6)
    except Exception:
        return None


def _n_scalar(label: str, value, api=None) -> dict:
    d = {"kind": "scalar", "label": label, "value": value}
    if api:
        d["api"] = api
    return d


def _n_point(label: str, p, api=None) -> dict:
    if not p:
        t = _n_text(f"{label}: (null)")
        if api:
            t["api"] = api
        return t
    d = {
        "kind": "point",
        "label": label,
        "coordApi": _API_PT_XYZ,
        "x": _fmt_coord(p.x),
        "y": _fmt_coord(p.y),
        "z": _fmt_coord(p.z),
    }
    if api:
        d["api"] = api
    return d


def _n_vector(label: str, v, api=None) -> dict:
    if not v:
        t = _n_text(f"{label}: (null)")
        if api:
            t["api"] = api
        return t
    d = {
        "kind": "vector",
        "label": label,
        "coordApi": _API_VEC_XYZ,
        "x": _fmt_coord(v.x),
        "y": _fmt_coord(v.y),
        "z": _fmt_coord(v.z),
    }
    if api:
        d["api"] = api
    return d


def _n_group(title: str, children: list, api=None) -> dict:
    d = {"kind": "group", "title": title, "children": children}
    if api:
        d["api"] = api
    return d


def _n_text(text: str, api=None) -> dict:
    d = {"kind": "text", "text": text}
    if api:
        d["api"] = api
    return d


def _expand_analytic_geometry(geom) -> list:
    """Point3D / Surface / Curve3D transient geometry → flat detail rows."""
    out: list = []
    if not geom:
        return out
    ct = adsk.core
    ot = geom.objectType

    try:
        if ot == ct.Point3D.classType():
            return [_n_point("position", ct.Point3D.cast(geom), api="adsk.core.Point3D")]
        if ot == ct.Plane.classType():
            pl = ct.Plane.cast(geom)
            out.extend(
                [
                    _n_point("origin", pl.origin, api="adsk.core.Plane.origin"),
                    _n_vector("normal", pl.normal, api="adsk.core.Plane.normal"),
                ]
            )
            try:
                out.extend(
                    [
                        _n_vector("uDirection", pl.uDirection, api="adsk.core.Plane.uDirection"),
                        _n_vector("vDirection", pl.vDirection, api="adsk.core.Plane.vDirection"),
                    ]
                )
            except Exception:
                pass
            return out
        if ot == ct.Line3D.classType():
            ln = ct.Line3D.cast(geom)
            return [
                _n_point("startPoint", ln.startPoint, api="adsk.core.Line3D.startPoint"),
                _n_point("endPoint", ln.endPoint, api="adsk.core.Line3D.endPoint"),
            ]
        if ot == ct.InfiniteLine3D.classType():
            il = ct.InfiniteLine3D.cast(geom)
            return [
                _n_point("origin", il.origin, api="adsk.core.InfiniteLine3D.origin"),
                _n_vector("direction", il.direction, api="adsk.core.InfiniteLine3D.direction"),
            ]
        if ot == ct.Circle3D.classType():
            c = ct.Circle3D.cast(geom)
            return [
                _n_point("center", c.center, api="adsk.core.Circle3D.center"),
                _n_vector("normal", c.normal, api="adsk.core.Circle3D.normal"),
                _n_scalar("radius", _fmt_coord(c.radius), api="adsk.core.Circle3D.radius"),
            ]
        if ot == ct.Arc3D.classType():
            a = ct.Arc3D.cast(geom)
            r = [
                _n_point("center", a.center, api="adsk.core.Arc3D.center"),
                _n_vector("normal", a.normal, api="adsk.core.Arc3D.normal"),
                _n_vector("referenceVector", a.referenceVector, api="adsk.core.Arc3D.referenceVector"),
                _n_scalar("radius", _fmt_coord(a.radius), api="adsk.core.Arc3D.radius"),
                _n_scalar("startAngle_rad", _fmt_coord(a.startAngle), api="adsk.core.Arc3D.startAngle"),
                _n_scalar("endAngle_rad", _fmt_coord(a.endAngle), api="adsk.core.Arc3D.endAngle"),
            ]
            try:
                r.extend(
                    [
                        _n_point("startPoint", a.startPoint, api="adsk.core.Arc3D.startPoint"),
                        _n_point("endPoint", a.endPoint, api="adsk.core.Arc3D.endPoint"),
                    ]
                )
            except Exception:
                pass
            return r
        if ot == ct.Ellipse3D.classType():
            e = ct.Ellipse3D.cast(geom)
            return [
                _n_point("center", e.center, api="adsk.core.Ellipse3D.center"),
                _n_vector("normal", e.normal, api="adsk.core.Ellipse3D.normal"),
                _n_vector("majorAxis", e.majorAxis, api="adsk.core.Ellipse3D.majorAxis"),
                _n_scalar("majorRadius", _fmt_coord(e.majorRadius), api="adsk.core.Ellipse3D.majorRadius"),
                _n_scalar("minorRadius", _fmt_coord(e.minorRadius), api="adsk.core.Ellipse3D.minorRadius"),
            ]
        if ot == ct.EllipticalArc3D.classType():
            e = ct.EllipticalArc3D.cast(geom)
            return [
                _n_point("center", e.center, api="adsk.core.EllipticalArc3D.center"),
                _n_vector("normal", e.normal, api="adsk.core.EllipticalArc3D.normal"),
                _n_vector("majorAxis", e.majorAxis, api="adsk.core.EllipticalArc3D.majorAxis"),
                _n_scalar("majorRadius", _fmt_coord(e.majorRadius), api="adsk.core.EllipticalArc3D.majorRadius"),
                _n_scalar("minorRadius", _fmt_coord(e.minorRadius), api="adsk.core.EllipticalArc3D.minorRadius"),
                _n_scalar("startAngle_rad", _fmt_coord(e.startAngle), api="adsk.core.EllipticalArc3D.startAngle"),
                _n_scalar("endAngle_rad", _fmt_coord(e.endAngle), api="adsk.core.EllipticalArc3D.endAngle"),
            ]
        if ot == ct.Cylinder.classType():
            c = ct.Cylinder.cast(geom)
            return [
                _n_point("origin", c.origin, api="adsk.core.Cylinder.origin"),
                _n_vector("axis", c.axis, api="adsk.core.Cylinder.axis"),
                _n_scalar("radius", _fmt_coord(c.radius), api="adsk.core.Cylinder.radius"),
            ]
        if ot == ct.Sphere.classType():
            s = ct.Sphere.cast(geom)
            return [
                _n_point("origin", s.origin, api="adsk.core.Sphere.origin"),
                _n_scalar("radius", _fmt_coord(s.radius), api="adsk.core.Sphere.radius"),
            ]
        if ot == ct.Cone.classType():
            c = ct.Cone.cast(geom)
            return [
                _n_point("origin", c.origin, api="adsk.core.Cone.origin"),
                _n_vector("axis", c.axis, api="adsk.core.Cone.axis"),
                _n_scalar("radius", _fmt_coord(c.radius), api="adsk.core.Cone.radius"),
                _n_scalar("halfAngle_rad", _fmt_coord(c.halfAngle), api="adsk.core.Cone.halfAngle"),
            ]
        if ot == ct.Torus.classType():
            t = ct.Torus.cast(geom)
            return [
                _n_point("origin", t.origin, api="adsk.core.Torus.origin"),
                _n_vector("axis", t.axis, api="adsk.core.Torus.axis"),
                _n_scalar("majorRadius", _fmt_coord(t.majorRadius), api="adsk.core.Torus.majorRadius"),
                _n_scalar("minorRadius", _fmt_coord(t.minorRadius), api="adsk.core.Torus.minorRadius"),
            ]
        if ot == ct.EllipticalCylinder.classType():
            e = ct.EllipticalCylinder.cast(geom)
            return [
                _n_point("origin", e.origin, api="adsk.core.EllipticalCylinder.origin"),
                _n_vector("axis", e.axis, api="adsk.core.EllipticalCylinder.axis"),
                _n_vector("majorAxis", e.majorAxis, api="adsk.core.EllipticalCylinder.majorAxis"),
                _n_scalar("majorRadius", _fmt_coord(e.majorRadius), api="adsk.core.EllipticalCylinder.majorRadius"),
                _n_scalar("minorRadius", _fmt_coord(e.minorRadius), api="adsk.core.EllipticalCylinder.minorRadius"),
            ]
        if ot == ct.EllipticalCone.classType():
            e = ct.EllipticalCone.cast(geom)
            ax, maj_dir = e.getAxes()
            return [
                _n_point("origin", e.origin, api="adsk.core.EllipticalCone.origin"),
                _n_vector(
                    "axis",
                    ax,
                    api="adsk.core.EllipticalCone.getAxes() — axis",
                ),
                _n_vector(
                    "majorAxisDirection",
                    maj_dir,
                    api="adsk.core.EllipticalCone.getAxes() — majorAxisDirection",
                ),
                _n_scalar("majorRadius", _fmt_coord(e.majorRadius), api="adsk.core.EllipticalCone.majorRadius"),
                _n_scalar("minorRadius", _fmt_coord(e.minorRadius), api="adsk.core.EllipticalCone.minorRadius"),
                _n_scalar("halfAngle_rad", _fmt_coord(e.halfAngle), api="adsk.core.EllipticalCone.halfAngle"),
            ]
    except Exception:
        return [_n_text("(error reading analytic geometry fields)")]

    if ot in (ct.NurbsCurve3D.classType(), ct.NurbsSurface.classType()):
        cls = "adsk.core.NurbsCurve3D" if ot == ct.NurbsCurve3D.classType() else "adsk.core.NurbsSurface"
        return [_n_text("(NURBS: control data omitted)", api=f"{cls} — control points / knots via API")]

    return []


def _geometry_eval_children(geom) -> list:
    if not geom:
        return [_n_text("(null geometry)")]
    rows = [_n_text(f"type: {geom.objectType}", api="adsk.core.Base.objectType")]
    rows.extend(_expand_analytic_geometry(geom))
    return rows


def _detail_topology_entity(ent, title_prefix: str) -> dict:
    fu = adsk.fusion
    try:
        ot = ent.objectType if ent else "null"
    except Exception:
        ot = "?"

    face = fu.BRepFace.cast(ent)
    if face:
        try:
            g = face.geometry
            gtype = g.objectType if g else "null"
        except Exception as exc:
            return _n_group(
                f"{title_prefix} BRepFace",
                [_n_text(f"(geometry error: {exc})")],
                api="adsk.fusion.BRepFace.geometry",
            )
        return _n_group(
            f"{title_prefix} BRepFace → {gtype}",
            _geometry_eval_children(g),
            api="adsk.fusion.BRepFace.geometry → adsk.core.Surface",
        )

    edge = fu.BRepEdge.cast(ent)
    if edge:
        try:
            g = edge.geometry
            gtype = g.objectType if g else "null"
        except Exception as exc:
            return _n_group(
                f"{title_prefix} BRepEdge",
                [_n_text(f"(geometry error: {exc})")],
                api="adsk.fusion.BRepEdge.geometry",
            )
        return _n_group(
            f"{title_prefix} BRepEdge → {gtype}",
            _geometry_eval_children(g),
            api="adsk.fusion.BRepEdge.geometry → adsk.core.Curve3D",
        )

    vtx = fu.BRepVertex.cast(ent)
    if vtx:
        try:
            g = vtx.geometry
        except Exception as exc:
            return _n_group(
                f"{title_prefix} BRepVertex",
                [_n_text(f"(geometry error: {exc})")],
                api="adsk.fusion.BRepVertex.geometry",
            )
        return _n_group(
            f"{title_prefix} BRepVertex → Point3D",
            _geometry_eval_children(g),
            api="adsk.fusion.BRepVertex.geometry → adsk.core.Point3D",
        )

    sk_pt = fu.SketchPoint.cast(ent)
    if sk_pt:
        kids = []
        try:
            parent = sk_pt.parentSketch
            if parent:
                nm = (parent.name or "").strip() or "(unnamed)"
                kids.append(_n_scalar("parentSketch.name", nm, api="adsk.fusion.Sketch.name"))
        except Exception:
            pass
        try:
            kids.append(
                _n_point(
                    "geometry (sketch space)",
                    sk_pt.geometry,
                    api="adsk.fusion.SketchPoint.geometry",
                )
            )
        except Exception as exc:
            kids.append(
                _n_text(
                    f"geometry (sketch space): (error: {exc})",
                    api="adsk.fusion.SketchPoint.geometry",
                )
            )
        try:
            kids.append(
                _n_point(
                    "worldGeometry",
                    sk_pt.worldGeometry,
                    api="adsk.fusion.SketchPoint.worldGeometry",
                )
            )
        except Exception as exc:
            kids.append(
                _n_text(
                    f"worldGeometry: (error: {exc})",
                    api="adsk.fusion.SketchPoint.worldGeometry",
                )
            )
        try:
            kids.append(
                _n_scalar(
                    "isReference",
                    bool(sk_pt.isReference),
                    api="adsk.fusion.SketchEntity.isReference",
                )
            )
            kids.append(
                _n_scalar(
                    "isFixed",
                    bool(sk_pt.isFixed),
                    api="adsk.fusion.SketchEntity.isFixed",
                )
            )
        except Exception:
            pass

        return _n_group(
            f"{title_prefix} SketchPoint",
            kids,
            api="adsk.fusion.SketchPoint — geometry / worldGeometry / SketchEntity.parentSketch",
        )

    return _n_group(
        f"{title_prefix} {ot}",
        [_n_text("Not a BRepFace / BRepEdge / BRepVertex / SketchPoint (no evaluated geometry here)")],
        api="adsk.fusion.BRepFace | BRepEdge | BRepVertex | SketchPoint.cast(entity)",
    )


def _detail_entity_rows(entities, title: str) -> list:
    rows: list = []
    if entities is None:
        entities = []
    try:
        n = len(entities)
    except Exception:
        return [_n_text(f"{title}: (unreadable list)")]

    if n == 0:
        return [_n_text(f"{title}: (empty)")]

    limit = min(n, _MAX_ENTITIES_PER_GROUP)
    for i in range(limit):
        rows.append(_detail_topology_entity(entities[i], f"{title}[{i}]"))
    if n > limit:
        rows.append(_n_text(f"... {n - limit} more in {title}"))
    return rows


def _detail_cad_objects(val):
    try:
        lst = val.value or []
    except Exception:
        return None
    if not lst:
        return None
    kids = []
    n = len(lst)
    cap = min(n, _MAX_CAD_OBJECTS)
    for i in range(cap):
        kids.append(_detail_topology_entity(lst[i], f"[{i}]"))
    if n > cap:
        kids.append(_n_text(f"... {n - cap} more CAD objects"))
    return [_n_group(f"CAD geometry selection ({n} items)", kids, api="adsk.cam.CadObjectParameterValue.value")]


def _curve_selection_count(cs) -> int:
    if cs is None:
        return 0
    try:
        return int(cs.count)
    except Exception:
        pass
    try:
        return len(cs)
    except Exception:
        return 0


def _detail_contours2d(val):
    try:
        cs = val.getCurveSelections()
    except Exception:
        return None
    n = _curve_selection_count(cs)
    if n <= 0:
        return None

    kids = []
    cap = min(n, _MAX_CURVE_SELECTIONS)
    for i in range(cap):
        try:
            sel = cs.item(i)
        except Exception:
            continue
        if not sel:
            continue
        try:
            sel_type = sel.objectType
        except Exception:
            sel_type = "CurveSelection"

        sub = [
            _n_group(
                "inputGeometry",
                _detail_entity_rows(sel.inputGeometry, "in"),
                api="adsk.cam.CurveSelection.inputGeometry",
            ),
        ]
        try:
            evaluated = sel.value
        except Exception as exc:
            sub.append(
                _n_group(
                    "evaluated value",
                    [_n_text(f"(error: {exc})")],
                    api="adsk.cam.GeometrySelection.value",
                )
            )
        else:
            sub.append(
                _n_group(
                    "evaluated value",
                    _detail_entity_rows(evaluated, "out"),
                    api="adsk.cam.GeometrySelection.value",
                ),
            )

        kids.append(
            _n_group(
                f"Contour [{i}] — {sel_type}",
                sub,
                api=f"adsk.cam.CurveSelections.item({i})",
            )
        )

    if n > cap:
        kids.append(_n_text(f"... {n - cap} more contours"))

    return [
        _n_group(
            f"2D contours ({n} selection(s))",
            kids,
            api="adsk.cam.CadContours2dParameterValue.getCurveSelections() → CurveSelections",
        )
    ]


def _parameter_value_api_paths(value_obj):
    """Map ParameterValue runtime type → Fusion scripting reference paths."""
    if not value_obj:
        return {"valueClass": None, "valueMember": None}
    ot = value_obj.objectType
    cam = adsk.cam
    mapping = [
        (cam.BooleanParameterValue.classType(), "adsk.cam.BooleanParameterValue", "BooleanParameterValue.value"),
        (cam.FloatParameterValue.classType(), "adsk.cam.FloatParameterValue", "FloatParameterValue.value"),
        (cam.IntegerParameterValue.classType(), "adsk.cam.IntegerParameterValue", "IntegerParameterValue.value"),
        (cam.StringParameterValue.classType(), "adsk.cam.StringParameterValue", "StringParameterValue.value"),
        (cam.ChoiceParameterValue.classType(), "adsk.cam.ChoiceParameterValue", "ChoiceParameterValue.value"),
        (cam.CadContours2dParameterValue.classType(), "adsk.cam.CadContours2dParameterValue", "CadContours2dParameterValue.getCurveSelections()"),
        (
            cam.CadMachineAvoidGroupsParameterValue.classType(),
            "adsk.cam.CadMachineAvoidGroupsParameterValue",
            "CadMachineAvoidGroupsParameterValue.getMachineAvoidGroups()",
        ),
        (cam.CadObjectParameterValue.classType(), "adsk.cam.CadObjectParameterValue", "CadObjectParameterValue.value"),
        (cam.CAMArrangeParameterValue.classType(), "adsk.cam.CAMArrangeParameterValue", "CAMArrangeParameterValue (see API reference)"),
    ]
    for ct, cls, member in mapping:
        if ot == ct:
            return {"valueClass": cls, "valueMember": member}
    return {"valueClass": str(ot), "valueMember": "ParameterValue subclass — match ObjectType to adsk.cam.*ParameterValue"}


def _cam_parameter_api(index: int, value_obj) -> dict:
    pv = _parameter_value_api_paths(value_obj)
    return {
        "walk": [
            "adsk.cam.Operation.parameters → adsk.cam.CAMParameters",
            f"CAMParameters.item({index}) → adsk.cam.CAMParameter",
        ],
        "CAMParameter": {
            "name": "adsk.cam.CAMParameter.name",
            "title": "adsk.cam.CAMParameter.title",
            "expression": "adsk.cam.CAMParameter.expression",
            "value": "adsk.cam.CAMParameter.value → adsk.cam.ParameterValue",
            "isEnabled": "adsk.cam.CAMParameter.isEnabled",
            "isEditable": "adsk.cam.CAMParameter.isEditable",
            "isDeprecated": "adsk.cam.CAMParameter.isDeprecated",
            "error": "adsk.cam.CAMParameter.error",
            "warning": "adsk.cam.CAMParameter.warning",
        },
        "parameterValueType": pv["valueClass"],
        "parameterValueMember": pv["valueMember"],
    }


def _geometry_detail_for_value(value_obj):
    if not value_obj:
        return None
    ot = value_obj.objectType
    try:
        if ot == adsk.cam.CadObjectParameterValue.classType():
            return _detail_cad_objects(adsk.cam.CadObjectParameterValue.cast(value_obj))
        if ot == adsk.cam.CadContours2dParameterValue.classType():
            return _detail_contours2d(adsk.cam.CadContours2dParameterValue.cast(value_obj))
    except Exception as exc:
        return [
            _n_group(
                "Geometry detail",
                [_n_text(f"(detail error: {exc})")],
                api="adsk.cam.CAMParameter.value",
            )
        ]
    return None


def _parameter_value_text(value_obj) -> str:
    """Best-effort string for a CAM ParameterValue subclass."""
    if not value_obj:
        return ""
    ot = value_obj.objectType
    try:
        if ot == adsk.cam.BooleanParameterValue.classType():
            v = adsk.cam.BooleanParameterValue.cast(value_obj)
            return str(v.value)
        if ot == adsk.cam.FloatParameterValue.classType():
            v = adsk.cam.FloatParameterValue.cast(value_obj)
            return str(v.value)
        if ot == adsk.cam.IntegerParameterValue.classType():
            v = adsk.cam.IntegerParameterValue.cast(value_obj)
            return str(v.value)
        if ot == adsk.cam.StringParameterValue.classType():
            v = adsk.cam.StringParameterValue.cast(value_obj)
            return str(v.value)
        if ot == adsk.cam.ChoiceParameterValue.classType():
            v = adsk.cam.ChoiceParameterValue.cast(value_obj)
            return str(v.value)
        if ot == adsk.cam.CadContours2dParameterValue.classType():
            return "<CadContours2d>"
        if ot == adsk.cam.CadMachineAvoidGroupsParameterValue.classType():
            return "<MachineAvoidGroups>"
        if ot == adsk.cam.CadObjectParameterValue.classType():
            v = adsk.cam.CadObjectParameterValue.cast(value_obj)
            try:
                lst = v.value
                return f"<geometry: {len(lst)} item(s)>"
            except Exception:
                return "<CadObject>"
        if ot == adsk.cam.CAMArrangeParameterValue.classType():
            return "<Arrange>"
    except Exception:
        pass
    return f"<{ot}>"


def _serialize_operation(operation: adsk.cam.Operation) -> dict:
    buckets: dict[str, list] = {}
    params = operation.parameters
    for i in range(params.count):
        p = params.item(i)
        if not p:
            continue
        try:
            item = {
                "parameterIndex": i,
                "name": p.name or "",
                "title": p.title or p.name or "",
                "expression": p.expression or "",
                "valueText": _parameter_value_text(p.value),
                "isEnabled": bool(p.isEnabled),
                "isEditable": bool(p.isEditable),
                "deprecated": bool(p.isDeprecated),
                "error": (p.error or "").strip(),
                "warning": (p.warning or "").strip(),
                "api": _cam_parameter_api(i, p.value),
            }
            gd = _geometry_detail_for_value(p.value)
            if gd:
                item["geometryDetail"] = gd
        except Exception:
            item = {
                "parameterIndex": i,
                "name": getattr(p, "name", "") or "",
                "title": "(read error)",
                "expression": "",
                "valueText": "",
                "isEnabled": True,
                "isEditable": False,
                "deprecated": False,
                "error": "Failed to read parameter",
                "warning": "",
                "api": {
                    "walk": [
                        "adsk.cam.Operation.parameters → CAMParameters",
                        f"CAMParameters.item({i}) → CAMParameter",
                    ],
                    "note": "adsk.cam.CAMParameter (failed to read this entry)",
                },
            }
        key = _group_key(item["name"])
        buckets.setdefault(key, []).append(item)

    groups = [{"id": k, "items": v} for k, v in buckets.items()]
    tab_buckets: dict[str, dict[str, list]] = {}
    for g in groups:
        tab_name = _tab_key(g["id"])
        tab_buckets.setdefault(tab_name, {})
        tab_buckets[tab_name][g["id"]] = g["items"]

    tabs = []
    for tab_name, grouped in tab_buckets.items():
        tabs.append(
            {
                "id": tab_name,
                "groups": [{"id": group_id, "items": items} for group_id, items in grouped.items()],
            }
        )

    try:
        op_id = int(operation.operationId)
    except Exception:
        op_id = None

    return {
        "operationName": operation.name,
        "strategy": operation.strategy,
        "operationId": op_id,
        "tabs": tabs,
        "groups": groups,
        "apiContext": {
            "operationClass": "adsk.cam.Operation",
            "operationName": "adsk.cam.OperationBase.name",
            "operationStrategy": "adsk.cam.OperationBase.strategy",
            "parametersCollection": "adsk.cam.OperationBase.parameters → adsk.cam.CAMParameters",
            "parameterAccess": "CAMParameters.item(index) / CAMParameters.itemByName(internalName)",
        },
    }


def _safe_filename_segment(name: str) -> str:
    s = (name or "").strip()
    s = re.sub(r'[\\/:*?"<>|]+', "_", s)
    s = re.sub(r"\s+", "_", s).strip("._")
    return (s[:96] if s else "") or "cam_parameter"


def _find_parameter_item_by_index(payload: dict, parameter_index: int):
    if not payload:
        return None
    try:
        idx = int(parameter_index)
    except Exception:
        return None
    for grp in payload.get("groups") or []:
        for it in grp.get("items") or []:
            try:
                if int(it.get("parameterIndex", -1)) == idx:
                    return it
            except Exception:
                continue
    return None


def _build_llm_parameter_export(payload: dict, parameter_item: dict) -> dict:
    """Single-parameter JSON bundle for external tools (e.g. LLM) with API traces."""
    doc = app.activeDocument if app else None
    doc_name = None
    try:
        doc_name = doc.name if doc else None
    except Exception:
        doc_name = None

    param_copy = json.loads(json.dumps(parameter_item))

    return {
        "schema": "fusion.cam.cam_operation_inspector.parameter_export.v1",
        "exportedAtUtc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "purpose": (
            "Fusion CAM parameter snapshot with evaluated value, geometryDetail subtree, "
            "and Fusion scripting API paths (adsk.cam / adsk.fusion / adsk.core)."
        ),
        "document": {"name": doc_name},
        "operation": {
            "operationId": payload.get("operationId"),
            "name": payload.get("operationName"),
            "strategy": payload.get("strategy"),
        },
        "apiContext": payload.get("apiContext"),
        "parameter": param_copy,
    }


def _export_parameter_json_file(parameter_index) -> dict:
    """Prompt for save path and write LLM-oriented JSON; returns a small status dict for JS."""
    try:
        idx = int(parameter_index)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Missing or invalid parameterIndex."}

    payload = _browser_snapshot.get("payload")
    if not payload:
        return {"ok": False, "error": "No parameter data loaded. Select a CAM operation first."}

    item = _find_parameter_item_by_index(payload, idx)
    if not item:
        return {"ok": False, "error": f"No parameter with CAMParameters.item({idx}) in the current snapshot."}

    export_obj = _build_llm_parameter_export(payload, item)

    if not ui:
        return {"ok": False, "error": "User interface is not available."}

    try:
        dlg = ui.createFileDialog()
        dlg.title = "Export CAM parameter as JSON"
        dlg.filter = "JSON (*.json);;All files (*.*)"
        dlg.filterIndex = 0
        internal = _safe_filename_segment(item.get("name") or "parameter")
        dlg.initialFilename = f"{internal}_cam_parameter.json"
        if dlg.showSave() != adsk.core.DialogResults.DialogOK:
            return {"ok": False, "cancelled": True}
        path = (dlg.filename or "").strip()
        if not path:
            return {"ok": False, "error": "No file path returned from the save dialog."}
        if not path.lower().endswith(".json"):
            path += ".json"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(export_obj, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        return {"ok": True, "path": path}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _panel_cam_scripts():
    panel = ui.allToolbarPanels.itemById(CAM_PANEL_ID)
    if panel:
        return panel
    ws = ui.workspaces.itemById("CAMEnvironment")
    if not ws:
        return None
    for tab in ws.toolbarTabs:
        if not tab.isValid:
            continue
        panels = tab.toolbarPanels
        for j in range(panels.count):
            p = panels.item(j)
            if p and p.id == CAM_PANEL_ID:
                return p
    return None


def _refresh_param_browser(inputs: adsk.core.CommandInputs):
    browser = adsk.core.BrowserCommandInput.cast(inputs.itemById(BROWSER_INPUT_ID))
    sel_in = adsk.core.SelectionCommandInput.cast(inputs.itemById(SELECTION_INPUT_ID))
    summary = adsk.core.StringValueCommandInput.cast(inputs.itemById(SUMMARY_INPUT_ID))
    if not browser or not sel_in:
        return
    if sel_in.selectionCount == 0:
        _browser_snapshot["payload"] = None
        if summary:
            summary.value = ""
        browser.sendInfoToHTML("clear", "{}")
        return
    try:
        ent = sel_in.selection(0).entity
    except Exception:
        _browser_snapshot["payload"] = None
        if summary:
            summary.value = ""
        browser.sendInfoToHTML("clear", "{}")
        return
    op = adsk.cam.Operation.cast(ent)
    if not op:
        _browser_snapshot["payload"] = None
        if summary:
            summary.value = "Not a toolpath operation (select an operation, not a setup or folder)."
        browser.sendInfoToHTML("clear", "{}")
        return
    if summary:
        summary.value = f"{op.name}  |  {op.strategy}"
    payload = _serialize_operation(op)
    _browser_snapshot["payload"] = payload
    browser.sendInfoToHTML("parameters", json.dumps(payload))


class PreSelectHandler(adsk.core.SelectionEventHandler):
    def notify(self, args):
        try:
            e = adsk.core.SelectionEventArgs.cast(args)
            active = e.activeInput
            if not active or active.id != SELECTION_INPUT_ID:
                return
            sel = e.selection
            if not sel:
                e.isSelectable = False
                return
            ent = sel.entity
            op = adsk.cam.Operation.cast(ent)
            e.isSelectable = op is not None and op.isValid
        except Exception:
            try:
                adsk.core.SelectionEventArgs.cast(args).isSelectable = False
            except Exception:
                pass


class CommandActivateHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            cargs = adsk.core.CommandEventArgs.cast(args)
            cmd = cargs.command
            inputs = cmd.commandInputs
            _refresh_param_browser(inputs)
        except Exception:
            pass


class CommandInputChangedHandler(adsk.core.InputChangedEventHandler):
    def notify(self, args):
        try:
            e = adsk.core.InputChangedEventArgs.cast(args)
            inp = e.input
            if inp.id not in (SELECTION_INPUT_ID,):
                return
            _refresh_param_browser(e.inputs)
        except Exception:
            pass


class CommandDestroyHandler(adsk.core.CommandEventHandler):
    """Detaches per-command handlers so they are not leaked across dialog sessions."""

    def __init__(self, command: adsk.core.Command, sub_pairs):
        super().__init__()
        self.command = command
        self.sub_pairs = sub_pairs

    def notify(self, args):
        for ev, h in self.sub_pairs:
            try:
                ev.remove(h)
            except Exception:
                pass
        try:
            self.command.destroy.remove(self)
        except Exception:
            pass
        try:
            handlers.remove(self)
        except ValueError:
            pass


class HTMLEventHandler(adsk.core.HTMLEventHandler):
    def notify(self, args):
        try:
            html_args = adsk.core.HTMLEventArgs.cast(args)
            if not html_args.browserCommandInput or html_args.browserCommandInput.id != BROWSER_INPUT_ID:
                return

            act = (html_args.action or "").strip()
            if act == "exportParameter":
                try:
                    body = json.loads(html_args.data or "{}")
                    status = _export_parameter_json_file(body.get("parameterIndex"))
                except Exception as exc:
                    status = {"ok": False, "error": str(exc)}
                html_args.returnData = json.dumps(status)
                return

            html_args.returnData = "OK"
        except Exception:
            pass


class CommandExecuteHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        return


class CommandCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            event_args = adsk.core.CommandCreatedEventArgs.cast(args)
            cmd = event_args.command

            on_activate = CommandActivateHandler()
            on_pre = PreSelectHandler()
            on_changed = CommandInputChangedHandler()
            on_html = HTMLEventHandler()
            on_exec = CommandExecuteHandler()

            sub_pairs = [
                (cmd.activate, on_activate),
                (cmd.preSelect, on_pre),
                (cmd.inputChanged, on_changed),
                (cmd.incomingFromHTML, on_html),
                (cmd.execute, on_exec),
            ]
            on_destroy = CommandDestroyHandler(cmd, sub_pairs)
            for ev, h in sub_pairs:
                ev.add(h)
            cmd.destroy.add(on_destroy)
            handlers.append(on_destroy)

            inputs = cmd.commandInputs

            cam = _get_cam()
            if not cam:
                inputs.addTextBoxCommandInput(
                    "noCam",
                    "",
                    "No CAM data in the active document. Switch to a design with Manufacture data.",
                    2,
                    True,
                )

            sel_in = inputs.addSelectionInput(
                SELECTION_INPUT_ID,
                "CAM operation",
                "Select a toolpath operation in the browser or graphics.",
            )
            sel_in.setSelectionLimits(1, 1)
            sel_in.clearSelectionFilter()

            summ = inputs.addStringValueInput(SUMMARY_INPUT_ID, "Selected", "")
            summ.isReadOnly = True
            summ.isVisible = True

            html_url = _file_url(HTML_PATH)
            browser = inputs.addBrowserCommandInput(
                BROWSER_INPUT_ID,
                "Parameters",
                html_url,
                280,
                520,
            )
            browser.isFullWidth = True
            # Ensure the browser region has adequate horizontal room.
            cmd.setDialogSize(600, 0)

            if not cam:
                sel_in.isEnabled = False
                browser.isEnabled = False
        except Exception:
            if ui:
                ui.messageBox(
                    f"Command init failed:\n{traceback.format_exc()}",
                    CMD_NAME,
                )


def _ensure_command_definition():
    cmd_def = ui.commandDefinitions.itemById(CMD_ID)
    if not cmd_def:
        cmd_def = ui.commandDefinitions.addButtonDefinition(
            CMD_ID,
            CMD_NAME,
            CMD_DESCRIPTION,
            RESOURCE_FOLDER,
        )
        on_created = CommandCreatedHandler()
        cmd_def.commandCreated.add(on_created)
        handlers.append(on_created)
    return cmd_def


def _add_ui(cmd_def):
    panel = _panel_cam_scripts()
    if not panel:
        return False
    if not panel.controls.itemById(CMD_ID):
        c = panel.controls.addCommand(cmd_def)
        c.isPromotedByDefault = True
        c.isPromoted = True
    return True


def _remove_ui():
    panel = _panel_cam_scripts()
    if panel:
        c = panel.controls.itemById(CMD_ID)
        if c:
            c.deleteMe()


def run(context):
    global app, ui
    try:
        app = adsk.core.Application.get()
        ui = app.userInterface
        cmd_def = _ensure_command_definition()
        if not _add_ui(cmd_def):
            ui.messageBox(
                "Could not find the CAM Scripts & Add-Ins toolbar panel (CAMScriptsAddinsPanel).\n"
                "Switch to the Manufacture workspace, then reload the add-in.",
                CMD_NAME,
            )
    except Exception:
        if ui:
            ui.messageBox(f"Add-in start failed:\n{traceback.format_exc()}", CMD_NAME)


def stop(context):
    global handlers
    try:
        app_local = adsk.core.Application.get()
        ui_local = app_local.userInterface
        _remove_ui()
        cmd_def = ui_local.commandDefinitions.itemById(CMD_ID)
        if cmd_def:
            cmd_def.deleteMe()
        handlers.clear()
    except Exception:
        pass
