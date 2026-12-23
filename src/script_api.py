"""`cad`: the script API that run_script exposes. Millimetres and degrees throughout.

The docstrings here are what the script_docs tool returns, so keep them short and
written for the caller. The first line of each is its index entry.
"""

import inspect
import math
import os
import re

from . import inventor_api as _api

KIND_BY_SURFACE = {
    5890: "plane", 5891: "cylinder", 5892: "elliptical_cylinder", 5893: "cone",
    5894: "elliptical_cone", 5895: "torus", 5896: "sphere", 5897: "spline",
}
KIND_BY_CURVE = {
    5122: "line", 5123: "line", 5124: "circle", 5125: "arc", 5126: "ellipse",
    5127: "elliptical_arc", 5128: "spline", 5129: "polyline",
}
_WORK_AXIS = {"X": 1, "Y": 2, "Z": 3}
_OPERATIONS = {
    "join": _api.kJoinOperation, "cut": _api.kCutOperation,
    "intersect": _api.kIntersectOperation, "new": _api.kNewBodyOperation,
}
_DIRECTIONS = {
    "positive": _api.kPositiveExtentDirection,
    "negative": _api.kNegativeExtentDirection,
    "symmetric": _api.kSymmetricExtentDirection,
}
kUpToDateHealth = 11778
MIN_VOLUME_CHANGE = 1e-3  # mm3


class CadError(Exception):
    """A modelling step failed or a query did not match."""


class StaleReferenceError(CadError):
    """A Face or Edge was used after the model changed."""


def _pt(p) -> tuple:
    return (round(p.X * 10, 4) + 0.0, round(p.Y * 10, 4) + 0.0, round(p.Z * 10, 4) + 0.0)


def _unit(v) -> tuple:
    return (round(v[0], 6) + 0.0, round(v[1], 6) + 0.0, round(v[2], 6) + 0.0)


def _direction(spec) -> tuple[tuple, bool]:
    """'+z' -> ((0,0,1), signed); 'z' -> unsigned; an (x,y,z) vector -> signed."""
    if isinstance(spec, str):
        m = re.fullmatch(r"([+-]?)([xyz])", spec.strip().lower())
        if not m:
            raise ValueError(f"bad direction {spec!r}: use 'z', '+z', '-z' or (x, y, z)")
        s = -1.0 if m[1] == "-" else 1.0
        return tuple(s if a == m[2] else 0.0 for a in "xyz"), bool(m[1])
    n = math.sqrt(sum(c * c for c in spec))
    if len(spec) != 3 or n == 0:
        raise ValueError(f"bad direction {spec!r}: need a non-zero (x, y, z)")
    return tuple(c / n for c in spec), True


def _aligned(vec, spec) -> bool:
    if vec is None:
        return False
    want, signed = _direction(spec)
    dot = sum(a * b for a, b in zip(vec, want))
    return (dot if signed else abs(dot)) > 0.99999


def _choice(value: str, options: dict, what: str):
    key = str(value).lower()
    if key not in options:
        raise ValueError(f"unknown {what} {value!r}: use {', '.join(options)}")
    return options[key]


class _Topology:
    """Shared by Face and Edge: a COM entity that is only valid until the model changes."""

    def __init__(self, cad, com):
        self._cad, self._com, self._cache = cad, com, {}
        self._comp = cad.comp
        self._version = self._comp.ModelGeometryVersion

    @property
    def com(self):
        """The raw COM object (centimetres). Raises if the model has changed since."""
        if self._comp.ModelGeometryVersion != self._version:
            raise StaleReferenceError(
                f"this {type(self).__name__} was found before the model changed. "
                "Query it again after each feature.")
        return self._com

    def _get(self, key, compute):
        if key not in self._cache:
            self._cache[key] = compute(self.com)
        return self._cache[key]


class Face(_Topology):
    """A face of the solid body, from cad.faces() or cad.face().

    Attributes: kind ('plane', 'cylinder', 'cone', 'torus', 'sphere', 'spline'),
    area (mm2), center (x, y, z in mm, the centre of the face's bounding box),
    normal (outward, planes only), radius and axis (cylinders only),
    edges (list of Edge), com (raw COM object).
    """

    @property
    def kind(self):
        return self._get("kind", lambda f: KIND_BY_SURFACE.get(f.SurfaceType, "unknown"))

    @property
    def area(self):
        return self._get("area", lambda f: round(f.Evaluator.Area * 100, 4))

    @property
    def center(self):
        def compute(f):
            box = f.Evaluator.RangeBox
            lo, hi = _pt(box.MinPoint), _pt(box.MaxPoint)
            return tuple(round((a + b) / 2, 4) for a, b in zip(lo, hi))
        return self._get("center", compute)

    @property
    def normal(self):
        def compute(f):
            if self.kind != "plane":
                return None
            p = f.PointOnFace
            return _unit(f.Evaluator.GetNormalAtPoint([p.X, p.Y, p.Z], [])[1])
        return self._get("normal", compute)

    @property
    def radius(self):
        return self._get("radius", lambda f: round(f.Geometry.Radius * 10, 4)
                         if self.kind == "cylinder" else None)

    @property
    def axis(self):
        def compute(f):
            if self.kind != "cylinder":
                return None
            v = f.Geometry.AxisVector
            return _unit((v.X, v.Y, v.Z))
        return self._get("axis", compute)

    @property
    def edges(self):
        found = self.com.Edges
        return [Edge(self._cad, found.Item(i)) for i in range(1, found.Count + 1)]

    def to_dict(self):
        d = {"kind": self.kind, "area": self.area, "center": self.center}
        d.update({k: getattr(self, k) for k in ("normal", "radius", "axis")
                  if getattr(self, k) is not None})
        return d

    def __repr__(self):
        return "Face(" + ", ".join(f"{k}={v}" for k, v in self.to_dict().items()) + ")"


class Edge(_Topology):
    """An edge of the solid body, from cad.edges(), cad.edge() or face.edges.

    Attributes: kind ('line', 'circle', 'arc', 'ellipse', 'spline'), length (mm),
    center (x, y, z in mm: the circle's centre for full circles, otherwise the
    midpoint along the edge), direction (lines only, sign is arbitrary),
    radius and axis (circles and arcs only), com (raw COM object).
    """

    @property
    def kind(self):
        return self._get("kind", lambda e: KIND_BY_CURVE.get(e.GeometryType, "unknown"))

    def _extents(self):
        return self._get("extents", lambda e: e.Evaluator.GetParamExtents(0.0, 0.0))

    @property
    def length(self):
        def compute(e):
            lo, hi = self._extents()
            return round(abs(e.Evaluator.GetLengthAtParam(lo, hi, 0.0)) * 10, 4)
        return self._get("length", compute)

    @property
    def center(self):
        def compute(e):
            if self.kind == "circle":
                return _pt(e.Geometry.Center)
            lo, hi = self._extents()
            out = e.Evaluator.GetPointAtParam([(lo + hi) / 2], [])
            xyz = out[-1] if isinstance(out[-1], (tuple, list)) else out
            return tuple(round(c * 10, 4) + 0.0 for c in xyz)
        return self._get("center", compute)

    @property
    def direction(self):
        def compute(e):
            if self.kind != "line":
                return None
            a, b = _pt(e.StartVertex.Point), _pt(e.StopVertex.Point)
            d = [q - p for p, q in zip(a, b)]
            n = math.sqrt(sum(c * c for c in d))
            return _unit([c / n for c in d]) if n else None
        return self._get("direction", compute)

    @property
    def radius(self):
        return self._get("radius", lambda e: round(e.Geometry.Radius * 10, 4)
                         if self.kind in ("circle", "arc") else None)

    @property
    def axis(self):
        def compute(e):
            if self.kind not in ("circle", "arc"):
                return None
            v = e.Geometry.Normal
            return _unit((v.X, v.Y, v.Z))
        return self._get("axis", compute)

    def to_dict(self):
        d = {"kind": self.kind, "length": self.length, "center": self.center}
        d.update({k: getattr(self, k) for k in ("direction", "radius")
                  if getattr(self, k) is not None})
        return d

    def __repr__(self):
        return "Edge(" + ", ".join(f"{k}={v}" for k, v in self.to_dict().items()) + ")"


class Feature:
    """A feature in the browser tree, from any modelling call or cad.feature(name).

    Attributes: name, volume_change (mm3, None if it came from a query),
    suppressed, com (raw COM object).
    """

    def __init__(self, cad, com, volume_change=None):
        self._cad, self.com, self.volume_change = cad, com, volume_change

    @property
    def name(self):
        return self.com.Name

    @property
    def suppressed(self):
        return bool(self.com.Suppressed)

    def rename(self, name: str):
        """Rename the feature, so later scripts can find it. Returns the feature."""
        self.com.Name = name
        return self

    def suppress(self, on: bool = True):
        """Suppress the feature, or bring it back with suppress(False)."""
        self.com.Suppressed = on
        self._cad.update()

    def delete(self):
        """Delete the feature and the sketches it consumed."""
        self.com.Delete()
        self._cad.update()

    def to_dict(self):
        d = {"name": self.name}
        if self.volume_change is not None:
            d["volume_change"] = self.volume_change
        return d

    def __repr__(self):
        return "Feature(" + ", ".join(f"{k}={v}" for k, v in self.to_dict().items()) + ")"


class Sketch:
    """A 2D sketch, from cad.sketch(). Every draw method returns the sketch, so calls chain.

    `at` is (x, y) in the sketch's own axes, or (x, y, z) in model coordinates.
    Use the 3-value form on faces: Inventor chooses a face sketch's origin and axes.
    """

    def __init__(self, cad, com, on_face: bool):
        self._cad, self.com, self.on_face = cad, com, on_face

    def _point(self, at):
        at = tuple(at)
        tg = self._cad.app.TransientGeometry
        if len(at) == 3:
            return self.com.ModelToSketchSpace(tg.CreatePoint(*(c / 10 for c in at)))
        if len(at) != 2:
            raise ValueError(f"at={at!r}: need (x, y) or (x, y, z)")
        return tg.CreatePoint2d(at[0] / 10, at[1] / 10)

    def _xy(self, at):
        p = self._point(at)
        return p.X * 10, p.Y * 10

    def circle(self, diameter: float, at=(0, 0), construction: bool = False):
        """Circle with a driving diameter dimension."""
        self._cad.positive(diameter=diameter)
        p = self._point(at)
        c = self.com.SketchCircles.AddByCenterRadius(p, diameter / 20)
        c.Construction = construction
        text = self._cad.app.TransientGeometry.CreatePoint2d(
            p.X + diameter / 25, p.Y + diameter / 33)
        self.com.DimensionConstraints.AddDiameter(c, text)
        return self

    def rectangle(self, width: float, height: float, at=(0, 0)):
        """Rectangle centred on `at`, along the sketch axes."""
        self._cad.positive(width=width, height=height)
        x, y = self._xy(at)
        w, h = width / 2, height / 2
        return self.profile([(x - w, y - h), (x + w, y - h), (x + w, y + h), (x - w, y + h)])

    def polygon(self, sides: int, across_flats: float = 0, radius: float = 0, at=(0, 0)):
        """Regular polygon. Give across_flats, or radius to the corners."""
        if sides < 3:
            raise ValueError("a polygon needs at least 3 sides")
        if (across_flats > 0) == (radius > 0):
            raise ValueError("give exactly one of across_flats or radius")
        if across_flats and sides % 2:
            raise ValueError("across_flats needs an even number of sides; use radius")
        r = radius or across_flats / 2 / math.cos(math.pi / sides)
        x, y = self._xy(at)
        step = 2 * math.pi / sides
        return self.profile([(x + r * math.cos(i * step - math.pi / 2),
                              y + r * math.sin(i * step - math.pi / 2))
                             for i in range(sides)])

    def profile(self, points):
        """Closed outline through a list of points, each (x, y) or (x, y, z)."""
        pts = [self._point(p) for p in points]
        if len(pts) < 3:
            raise ValueError("a closed profile needs at least 3 points")
        lines = self.com.SketchLines
        first = prev = lines.AddByTwoPoints(pts[0], pts[1])
        for p in pts[2:]:
            prev = lines.AddByTwoPoints(prev.EndSketchPoint, p)
        lines.AddByTwoPoints(prev.EndSketchPoint, first.StartSketchPoint)
        return self

    def line(self, start, end, construction: bool = False):
        """Single line from start to end."""
        ln = self.com.SketchLines.AddByTwoPoints(self._point(start), self._point(end))
        ln.Construction = construction
        return self


class ScriptAPI:
    """Bound to `cad` in scripts."""

    def __init__(self, inv):
        self._inv = inv
        self.files_written: list[str] = []
        self._txn = None
        self._created: list = []
        self._to_close: list = []

    # ----- used by script_engine, not by scripts -----

    def begin(self):
        # One transaction covers every document touched, including ones created
        # during it, but Inventor needs an open document to start one on.
        doc = self.app.ActiveDocument
        if doc is not None and self._txn is None:
            self._txn = self.app.TransactionManager.StartTransaction(doc, "MCP script")

    def commit(self) -> list[str]:
        if self._txn is not None:
            if self._txn.ChildTransactions.Count:
                self._txn.End()
            else:
                self._txn.Abort()  # nothing changed: leave no empty Undo step
            self._txn = None
        self._inv.created_docs.extend(self._created)
        notes = []
        for doc in self._to_close:
            name = doc.DisplayName
            doc.Close(True)
            self._inv.created_docs = [d for d in self._inv.created_docs if d != doc]
            notes.append(f"closed {name}")
        return notes

    def rollback(self) -> str:
        problems = []
        if self._txn is not None:
            try:
                self._txn.Abort()
            except Exception as e:
                problems.append(f"undo failed ({e})")
            self._txn = None
        # A part created while nothing was open predates the transaction.
        for doc in self._created:
            try:
                doc.Close(True)
            except Exception:
                pass  # already gone: the abort removed it
        if problems:
            return "ROLLBACK FAILED, inspect the model: " + "; ".join(problems)
        return "rolled back: nothing the script did to the model was kept"

    def positive(self, **values):
        for name, v in values.items():
            if not v > 0:
                raise ValueError(f"{name} must be greater than 0, got {v}")

    def update(self):
        self.doc.Update()

    def _body(self, index: int = 1):
        bodies = self.comp.SurfaceBodies
        if bodies.Count < index:
            raise CadError("the part has no solid body yet" if bodies.Count == 0
                           else f"no body {index}: the part has {bodies.Count}")
        return bodies.Item(index)

    def _volume(self) -> float:
        if self.comp.SurfaceBodies.Count == 0:
            return 0.0
        return self.comp.MassProperties.Volume * 1000

    def _feature(self, build, what: str, expect: int = 0) -> Feature:
        """Run build() -> COM feature and check it really did something.

        expect: +1 must add material, -1 must remove it, 0 either.
        """
        before = self._volume()
        com = build()
        change = self._volume() - before
        health = com.HealthStatus
        if health != kUpToDateHealth:
            raise CadError(f"{what} was created but Inventor reports it as failed "
                           f"(health {health})")
        if expect and change * expect < MIN_VOLUME_CHANGE:
            raise CadError(f"{what} {'added' if expect > 0 else 'removed'} no material "
                           f"(volume change {change:+.3f} mm3)")
        return Feature(self, com, round(change, 3))

    def _either_way(self, build, what: str, first: int) -> Feature:
        """Cut in direction `first`; if that removes nothing, try the opposite one."""
        errors = []
        other = (_api.kNegativeExtentDirection if first == _api.kPositiveExtentDirection
                 else _api.kPositiveExtentDirection)
        for direction in (first, other):
            made = []

            def attempt():
                made.append(build(direction))
                return made[0]
            try:
                return self._feature(attempt, what, expect=-1)
            except Exception as e:
                errors.append(str(e))
                if made:
                    made[0].Delete(True)  # True keeps the sketch for the second try
        raise CadError(f"{what} failed in both directions: {errors[0]} / {errors[1]}")

    def _edge_collection(self, edges):
        edges = [edges] if isinstance(edges, Edge) else list(edges)
        if not edges:
            raise CadError("no edges given")
        col = self.app.TransientObjects.CreateEdgeCollection()
        for e in edges:
            if not isinstance(e, Edge):
                raise TypeError(f"expected Edge objects from cad.edges(), got {type(e).__name__}")
            col.Add(e.com)
        return col

    # ----- documents -----

    @property
    def app(self):
        """Raw Inventor.Application COM object (centimetres and radians)."""
        return self._inv.app

    @property
    def doc(self):
        """Raw COM object of the active document, looked up on each use."""
        return self._inv.active_document()

    @property
    def comp(self):
        """Raw ComponentDefinition of the active part, looked up on each use."""
        return self._inv.active_part()

    def new_part(self, name: str = "", template: str = "metric") -> str:
        """Create an empty part and make it active. Returns its display name.

        template: 'metric', 'english', 'sheet_metal' or a full path to an .ipt.
        """
        self._inv.create_part(name or None, template)
        doc = self.app.ActiveDocument
        self._created.append(doc)
        self.begin()
        return doc.DisplayName

    def documents(self) -> list[dict]:
        """List open documents: name, path, type, whether active, whether unsaved."""
        docs, active = self.app.Documents, self.app.ActiveDocument
        out = []
        for i in range(1, docs.Count + 1):
            d = docs.Item(i)
            out.append({"name": d.DisplayName, "path": d.FullFileName,
                        "type": _api.DOCUMENT_TYPES.get(d.DocumentType, str(d.DocumentType)),
                        "active": d == active, "unsaved_changes": bool(d.Dirty)})
        return out

    def save(self, path: str = "") -> str:
        """Save the active document, or save it as a new .ipt path. Returns the path.

        Files stay on disk even if the script fails later, so save last.
        """
        self._inv.save_document(path or None)
        saved = self.doc.FullFileName
        self.files_written.append(saved)
        return saved

    def export(self, path: str, format: str = "") -> str:
        """Export the active document. Format from the extension: step, stl, sat, iges."""
        fmt = format or os.path.splitext(path)[1].lstrip(".")
        fmt = {"stp": "step", "igs": "iges"}.get(fmt.lower(), fmt)
        self._inv.export_document(path, fmt)
        full = os.path.abspath(path)
        self.files_written.append(full)
        return full

    def close(self):
        """Close the active document without saving, once the script has succeeded.

        Only works for parts made with cad.new_part(), so it cannot close the user's files.
        """
        doc = self.doc
        if not any(doc == d for d in self._created + self._inv.created_docs):
            raise CadError(f"'{doc.DisplayName}' was not created by cad.new_part(); "
                           "ask the user to close it")
        self._to_close.append(doc)

    # ----- finding geometry -----

    def faces(self, kind: str = "", normal=None, x=None, y=None, z=None,
              radius=None, min_area: float = 0, tol: float = 0.01) -> list[Face]:
        """Faces matching every filter given, largest first.

        kind: 'plane', 'cylinder', 'cone', ... normal: '+z' (faces up), 'z' (either
        way) or a vector; planes only. x, y, z: coordinate of the face centre in mm,
        within tol. radius: cylinders only.
        Example: cad.faces(kind='cylinder', radius=4)
        """
        found = self._body().Faces
        out = []
        for i in range(1, found.Count + 1):
            f = Face(self, found.Item(i))
            if kind and f.kind != kind:
                continue
            if normal is not None and not _aligned(f.normal, normal):
                continue
            if radius is not None and (f.radius is None or abs(f.radius - radius) > tol):
                continue
            if any(w is not None and abs(c - w) > tol for c, w in zip(f.center, (x, y, z))):
                continue
            if f.area >= min_area:
                out.append(f)
        return sorted(out, key=lambda f: -f.area)

    def edges(self, kind: str = "", parallel=None, x=None, y=None, z=None,
              radius=None, length=None, min_length: float = 0,
              tol: float = 0.01) -> list[Edge]:
        """Edges matching every filter given, longest first.

        kind: 'line', 'circle', 'arc', ... parallel: 'z' or a vector; lines only.
        x, y, z: coordinate of the edge centre in mm, within tol. radius: circles
        and arcs only. For the edges around one face use face.edges.
        Example: cad.edges(parallel='z')  # vertical edges
        """
        found = self._body().Edges
        out = []
        for i in range(1, found.Count + 1):
            e = Edge(self, found.Item(i))
            if kind and e.kind != kind:
                continue
            if parallel is not None:
                want = parallel.lstrip("+-") if isinstance(parallel, str) else parallel
                back = None if isinstance(want, str) else tuple(-c for c in want)
                if not (_aligned(e.direction, want)
                        or (back is not None and _aligned(e.direction, back))):
                    continue
            if radius is not None and (e.radius is None or abs(e.radius - radius) > tol):
                continue
            if length is not None and abs(e.length - length) > tol:
                continue
            if any(w is not None and abs(c - w) > tol for c, w in zip(e.center, (x, y, z))):
                continue
            if e.length >= min_length:
                out.append(e)
        return sorted(out, key=lambda e: -e.length)

    @staticmethod
    def _only(found, what):
        if len(found) != 1:
            shown = "; ".join(map(repr, found[:5]))
            raise CadError(f"expected exactly one {what}, found {len(found)}"
                           + (f": {shown}. Add filters, or use cad.{what}s()[0]"
                              if found else ""))
        return found[0]

    def face(self, **filters) -> Face:
        """The single face matching the cad.faces() filters. Raises if none or several."""
        return self._only(self.faces(**filters), "face")

    def edge(self, **filters) -> Edge:
        """The single edge matching the cad.edges() filters. Raises if none or several."""
        return self._only(self.edges(**filters), "edge")

    # ----- measuring -----

    def volume(self) -> float:
        """Volume of the part in mm3."""
        return round(self._volume(), 3)

    def bbox(self) -> dict:
        """Bounding box in mm: {'x': (min, max), 'y': ..., 'z': ..., 'size': (dx, dy, dz)}."""
        box = self._body().RangeBox
        lo, hi = _pt(box.MinPoint), _pt(box.MaxPoint)
        out = dict(zip("xyz", zip(lo, hi)))
        out["size"] = tuple(round(b - a, 4) for a, b in zip(lo, hi))
        return out

    def summary(self) -> dict:
        """Snapshot of the part: volume, bounding box, counts, features and sketches."""
        return self._inv.inspect()

    # ----- building -----

    def sketch(self, on="XY", offset: float = 0) -> Sketch:
        """New sketch on 'XY', 'XZ', 'YZ' or a planar Face. See Sketch for drawing methods.

        offset: mm from the plane, along its normal (planes only).
        On 'XZ', check positions: the sketch axes may not run the way you expect.
        Example: cad.sketch('XY').rectangle(80, 50).circle(10)
        """
        comp = self.comp
        if isinstance(on, Face):
            if offset:
                raise ValueError("offset only works with 'XY', 'XZ' or 'YZ'")
            if on.kind != "plane":
                raise CadError(f"cannot sketch on a {on.kind} face, only on a plane")
            return Sketch(self, comp.Sketches.Add(on.com), True)
        self._inv.create_sketch(on, None, offset)
        return Sketch(self, comp.Sketches.Item(comp.Sketches.Count), False)

    def extrude(self, sketch: Sketch, distance="all", operation: str = "join",
                direction: str = "auto") -> Feature:
        """Extrude every closed profile in a sketch. distance in mm, or 'all' for through-all.

        operation: 'join', 'cut', 'intersect', 'new'. direction: 'positive',
        'negative', 'symmetric' or 'auto' (join goes along the sketch normal, cut
        goes whichever way removes material). A cut that removes nothing raises.
        Example: cad.extrude(cad.sketch(top).circle(8, at=(0, 0, 10)), 4, 'cut')
        """
        op = _choice(operation, _OPERATIONS, "operation")
        if distance != "all":
            self.positive(distance=distance)
        elif op == _api.kJoinOperation:
            raise ValueError("a join needs a distance in mm")
        features = self.comp.Features.ExtrudeFeatures
        profile = sketch.com.Profiles.AddForSolid()

        def build(d):
            if distance == "all":
                return features.AddByThroughAllExtent(profile, d, op)
            return features.AddByDistanceExtent(profile, distance / 10, d, op)

        expect = {"join": 1, "new": 1, "cut": -1}.get(operation.lower(), 0)
        if direction == "auto":
            if expect == -1:
                return self._either_way(
                    build, "extrude cut", _api.kNegativeExtentDirection if sketch.on_face
                    else _api.kPositiveExtentDirection)
            direction = "positive"
        d = _choice(direction, _DIRECTIONS, "direction")
        return self._feature(lambda: build(d), f"extrude {operation}", expect)

    def revolve(self, sketch: Sketch, axis: str = "Y", angle: float = 360,
                operation: str = "join") -> Feature:
        """Revolve a sketch's profile around the X, Y or Z origin axis. Angle in degrees.

        The profile must lie on one side of the axis. operation as in cad.extrude().
        """
        op = _choice(operation, _OPERATIONS, "operation")
        ax = self.comp.WorkAxes.Item(
            _choice(axis, {k.lower(): v for k, v in _WORK_AXIS.items()}, "axis"))
        self.positive(angle=angle)
        features = self.comp.Features.RevolveFeatures
        profile = sketch.com.Profiles.AddForSolid()

        def build():
            if angle >= 360:
                return features.AddFull(profile, ax, op)
            return features.AddByAngle(profile, ax, math.radians(angle),
                                       _api.kPositiveExtentDirection, op)
        expect = {"join": 1, "new": 1, "cut": -1}.get(operation.lower(), 0)
        return self._feature(build, f"revolve {operation}", expect)

    def hole(self, face: Face, at, diameter: float = 0, depth: float = 0,
             thread: str = "", cbore=None, csink=None) -> Feature:
        """Drill one or more holes into a planar face, always into the material.

        at: (x, y, z) in model mm, or a list of them for several identical holes.
        diameter: mm, not needed with thread. depth: mm, 0 = through-all.
        thread: 'M6' (coarse) or 'M6x0.75', ISO metric 6H.
        cbore: (diameter, depth) in mm. csink: (diameter, angle in degrees).
        Example: cad.hole(top, [(-28, 0, 10), (28, 0, 10)], thread='M6')
        """
        points = [at] if isinstance(at[0], (int, float)) else list(at)
        if face.kind != "plane":
            raise CadError(f"cannot drill into a {face.kind} face, only into a plane")
        if cbore and csink:
            raise ValueError("give cbore or csink, not both")
        n, c = face.normal, face.center
        for p in points:
            if len(p) != 3:
                raise ValueError(f"hole position {p!r}: need (x, y, z) in model mm")
            off = sum((a - b) * k for a, b, k in zip(p, c, n))
            if abs(off) > 0.01:
                raise CadError(f"hole position {tuple(p)} is {off:+.3f} mm off the face plane")

        features = self.comp.Features.HoleFeatures
        if thread:
            size = self._tap(features, thread)
        else:
            self.positive(diameter=diameter)
            size = diameter / 10
        tg = self.app.TransientGeometry
        sk = self.comp.Sketches.Add(face.com)
        centers = self.app.TransientObjects.CreateObjectCollection()
        for p in points:
            q = sk.ModelToSketchSpace(tg.CreatePoint(*(v / 10 for v in p)))
            centers.Add(sk.SketchPoints.Add(q))

        def build(d):
            place = features.CreateSketchPlacementDefinition(centers)
            extent = (depth / 10,) if depth > 0 else ()
            kind = "Distance" if depth > 0 else "ThroughAll"
            if cbore:
                tail = (d, cbore[0] / 10, cbore[1] / 10)
                style = "CBore"
            elif csink:
                tail = (d, csink[0] / 10, math.radians(csink[1]))
                style = "CSink"
            else:
                tail, style = (d,), "Drilled"
            return getattr(features, f"Add{style}By{kind}Extent")(place, size, *extent, *tail)

        return self._either_way(build, "hole", _api.kPositiveExtentDirection)

    def _tap(self, features, thread: str):
        m = re.fullmatch(r"M(\d+(?:\.\d+)?)(?:x(\d+(?:\.\d+)?))?", thread.strip(), re.I)
        if not m:
            raise ValueError(f"thread {thread!r}: use e.g. 'M6' or 'M6x0.75'")
        size = float(m[1])
        pitch = float(m[2]) if m[2] else self._inv._METRIC_COARSE_PITCH.get(size)
        if pitch is None:
            raise ValueError(f"no standard coarse pitch for {thread}: give it, e.g. 'M7x1'")
        return features.CreateTapInfo(
            True, "ISO Metric profile", f"M{size:g}x{pitch:g}", "6H", True)

    def fillet(self, edges, radius: float) -> Feature:
        """Round one edge or a list of edges. Pass all edges of one radius together."""
        self.positive(radius=radius)
        col = self._edge_collection(edges)
        features = self.comp.Features.FilletFeatures

        def build():
            definition = features.CreateFilletDefinition()
            definition.AddConstantRadiusEdgeSet(col, radius / 10)
            return features.Add(definition)
        return self._feature(build, "fillet")

    def chamfer(self, edges, distance: float) -> Feature:
        """Equal-distance (45 degree) chamfer on one edge or a list of edges."""
        self.positive(distance=distance)
        col = self._edge_collection(edges)
        features = self.comp.Features.ChamferFeatures
        return self._feature(lambda: features.AddUsingDistance(col, distance / 10), "chamfer")

    def circular_pattern(self, features, count: int, axis: str = "Z",
                         angle: float = 360) -> Feature:
        """Repeat a Feature (or list) around the X, Y or Z axis. count includes the original."""
        col = self.app.TransientObjects.CreateObjectCollection()
        for f in [features] if isinstance(features, Feature) else features:
            col.Add(f.com)
        ax = self.comp.WorkAxes.Item(
            _choice(axis, {k.lower(): v for k, v in _WORK_AXIS.items()}, "axis"))
        patterns = self.comp.Features.CircularPatternFeatures
        return self._feature(
            lambda: patterns.Add(col, ax, True, count, math.radians(angle), True,
                                 _api.kIdenticalCompute),
            "circular pattern")

    # ----- editing -----

    def features(self) -> list[Feature]:
        """Every feature of the part, in tree order."""
        found = self.comp.Features
        return [Feature(self, found.Item(i)) for i in range(1, found.Count + 1)]

    def feature(self, name: str) -> Feature:
        """One feature by name, e.g. 'Hole1'. It has .rename(), .suppress() and .delete()."""
        found = self.features()
        for f in found:
            if f.name.lower() == name.lower():
                return f
        raise CadError(f"no feature '{name}'. Features: " + ", ".join(f.name for f in found))

    def _parameter(self, name: str):
        params = self.comp.Parameters
        for i in range(1, params.Count + 1):
            p = params.Item(i)
            if p.Name.lower() == name.lower():
                return p
        raise CadError(f"no parameter '{name}'. See cad.params()")

    @staticmethod
    def _scale(units: str) -> float:
        """Factor from the database value to what scripts see."""
        units = (units or "").strip().lower()
        if units in ("mm", "cm", "m", "in", "ft", "micron"):
            return 10.0
        return 180 / math.pi if units in ("deg", "rad", "grad") else 1.0

    def params(self) -> dict:
        """All parameters: {name: {'value', 'expression', 'units'}}, lengths in mm, angles in deg."""
        found = self.comp.Parameters
        out = {}
        for i in range(1, found.Count + 1):
            p = found.Item(i)
            value = p.Value
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                value = round(value * self._scale(p.Units), 6)
            out[p.Name] = {"value": value, "expression": p.Expression, "units": p.Units}
        return out

    def set_param(self, name: str, value) -> float:
        """Change a parameter and rebuild. A number is mm or degrees; a string is an expression.

        Example: cad.set_param('d0', 60) or cad.set_param('d1', 'd0 / 2')
        """
        p = self._parameter(name)
        if isinstance(value, str):
            p.Expression = value
        else:
            p.Value = value / self._scale(p.Units)
        self.update()
        return round(p.Value * self._scale(p.Units), 6)

    def add_param(self, name: str, value, units: str = "mm"):
        """Add a user parameter. value is a number in `units`, or an expression."""
        self._inv.add_parameter(name, value if isinstance(value, str) else f"{value} {units}",
                                units)


# ---------- on-demand documentation ----------

_NOT_FOR_SCRIPTS = {
    "begin", "commit", "rollback", "positive", "update",  # ScriptAPI plumbing
    "app", "connect", "is_connected", "quiet", "transaction", "active_document",
    "active_part", "get_document_info",  # InventorConnection plumbing
}
_INTRO = (
    "Scripts are Python run by run_script. Units: mm and degrees. Bound names:\n"
    "  cad  - the API listed here\n"
    "  inv  - the older index-based wrapper (sheet metal, hole_linear, list_edges)\n"
    "  app, tg - raw Inventor COM objects, in cm and radians, for anything else\n"
    "  math\n"
    "Nothing is returned unless you print() it or assign it to `result`.\n"
    "Call script_docs('name, name') for full details, script_docs('all') for everything.\n"
)


def _members(cls, prefix):
    for name, obj in vars(cls).items():
        if name.startswith("_") or name in _NOT_FOR_SCRIPTS or name == "to_dict":
            continue
        if isinstance(obj, property) and not inspect.getdoc(obj):
            continue  # plain attributes are described in the class docstring
        target = obj.fget if isinstance(obj, property) else obj
        if not callable(target):
            continue
        if isinstance(obj, property):
            sig = ""
        else:
            params = list(inspect.signature(target).parameters.values())[1:]
            sig = str(inspect.Signature(
                [p.replace(annotation=inspect.Parameter.empty) for p in params]))
        yield f"{prefix}.{name}", sig, inspect.getdoc(target) or "(no description)"


def _entries():
    entries = list(_members(ScriptAPI, "cad"))
    for cls, prefix in ((Sketch, "sketch"), (Feature, "feature"), (Face, "face"), (Edge, "edge")):
        entries.append((cls.__name__, "", inspect.getdoc(cls)))
        entries += _members(cls, prefix)
    return entries


def docs(query: str = "") -> str:
    """Index with no query, full text for named functions, or a keyword search."""
    entries = _entries()
    legacy = [e for e in _members(_api.InventorConnection, "inv")]
    query = query.strip()
    if not query:
        lines = [f"{n}{s}\n    {d.splitlines()[0]}" for n, s, d in entries]
        return (_INTRO + "\n" + "\n".join(lines)
                + "\n\ninv methods: " + ", ".join(n[4:] for n, _, _ in legacy))
    if query.lower() == "all":
        picked = entries
    else:
        picked = []
        for term in filter(None, (t.strip().lower() for t in query.split(","))):
            term = term.removesuffix("()")
            hits = [e for e in entries + legacy
                    if term in (e[0].lower(), e[0].lower().split(".")[-1])]
            if not hits:
                hits = [e for e in entries + legacy
                        if term in e[0].lower() or term in e[2].lower()]
            if not hits:
                return f"nothing matches '{term}'. Call script_docs() for the index."
            picked += [h for h in hits if h not in picked]
    return "\n\n".join(f"{n}{s}\n    " + d.replace("\n", "\n    ") for n, s, d in picked)
