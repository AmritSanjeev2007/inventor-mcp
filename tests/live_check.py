"""End-to-end check against a running Inventor: python -X utf8 -m tests.live_check

Works only on new scratch parts, and closes them. Documents that are already
open are compared before and after, never edited.
"""

import json
import math
import os
import tempfile
import time

from src import server

failures = 0
start = time.time()


def check(name, ok, detail=""):
    global failures
    failures += not ok
    print(f"{time.time() - start:5.1f}s", "PASS" if ok else "FAIL", name,
          "" if ok else detail, flush=True)


def run(code, **kw):
    return json.loads(server.run_script(code, **kw))


def near(a, b, tol=0.5):
    return isinstance(a, (int, float)) and abs(a - b) <= tol


PLATE = """
cad.new_part("MCP_LIVE")
cad.extrude(cad.sketch("XY").rectangle(80, 50), 10).rename("Base")
"""

server.connect()
app = server.inv.app


def open_docs():
    docs = [app.Documents.Item(i) for i in range(1, app.Documents.Count + 1)]
    return [(d.DisplayName, d.FullFileName, d.Dirty) for d in docs]


before = open_docs()
silent = app.SilentOperation
tmp = tempfile.mkdtemp(prefix="inventor_mcp_")

# ----- a bystander: scripts that build new parts must leave the open one alone -----
run(PLATE + f"cad.save({os.path.join(tmp, 'bystander.ipt')!r})")
bystander = app.ActiveDocument
run("cad.new_part('MCP_SCRATCH')\ncad.extrude(cad.sketch('XY').circle(5), 5)\ncad.close()")
run("cad.new_part('MCP_SCRATCH')\n1 / 0")
run("result = [app.ActiveDocument.DisplayName, cad.volume()]")
check("open document is not marked as changed", not bystander.Dirty)
bystander.Activate()

# ----- build, query and measure in one go -----
r = run(PLATE + """
vertical = cad.edges(parallel="z")
cad.fillet(vertical, 5)
top = cad.face(normal="+z")
cad.hole(top, [(-28, 0, 10), (28, 0, 10)], thread="M6").rename("Taps")
bore = cad.hole(cad.face(normal="+z"), (0, 0, 10), diameter=16)
result = {"n": len(vertical), "bore": bore, "size": cad.bbox()["size"],
          "bores": cad.faces(kind="cylinder", radius=8),
          "rims": cad.edges(kind="circle", radius=8),
          "names": [f.name for f in cad.features()]}
""")
v = r.get("result", {})
check("build plate", r["ok"], r)
check("filters", v.get("n") == 4 and len(v.get("bores", [])) == 1 and len(v.get("rims", [])) == 2, v)
check("bore volume", near(v.get("bore", {}).get("volume_change"), -math.pi * 64 * 10), v)
check("bbox and names", v.get("size") == [80, 50, 10] and "Taps" in v.get("names", []), v)
check("silent mode restored", app.SilentOperation == silent)

# ----- granular edits on the existing part -----
r = run("""
v0 = cad.volume()
side = cad.face(normal="+x")
cad.extrude(cad.sketch(side).circle(4, at=(40, 0, 5)), 6, "cut")
cut = cad.volume() - v0
boss = cad.extrude(cad.sketch(cad.face(normal="-z")).rectangle(6, 6, at=(0, 18, 0)), 3)
cb = cad.hole(cad.face(normal="+z"), (0, 18, 10), diameter=3, depth=5, cbore=(5, 2))
cs = cad.hole(cad.face(normal="+z", z=10), (0, -18, 10), diameter=3, csink=(6, 90))
ch = cad.chamfer(cad.edges(kind="circle", radius=8, z=10), 1)
result = [cut, boss.volume_change, cb.volume_change, cs.volume_change, ch.volume_change]
""")
v = r.get("result") or [0] * 5
check("side cut, boss, cbore, csink, chamfer", r["ok"], r)
check("side cut volume", near(v[0], -math.pi * 4 * 6), v)
check("boss volume", near(v[1], 108), v)
check("hole and chamfer remove material", all(x < 0 for x in v[2:]), v)

# ----- parameters -----
r = run("""
p = [k for k, v in cad.params().items() if v["value"] == 10 and v["units"] == "mm"][0]
cad.set_param(p, 12)
cad.add_param("gap", 2.5)
result = [cad.bbox()["z"], cad.params()["gap"]["value"]]
""")
check("parameters in mm", r.get("result") == [[-3, 12], 2.5], r)

# ----- rollback -----
STATE = "result = [cad.volume(), len(cad.features()), len(cad.params())]"
state = run(STATE)["result"]
r = run("""cad.extrude(cad.sketch("XY").circle(4), "all", "cut", "positive") if False else None
cad.hole(cad.face(normal="+z", z=12), (30, 15, 12), diameter=4)
cad.set_param("gap", 9)
cad.fillet(cad.edges(parallel="x"), 500)""")
check("impossible fillet names its line", not r["ok"] and r["error"].get("line") == 4, r)
check("everything rolled back", run(STATE)["result"] == state, r)
r = run("cad.new_part('MCP_GONE')\ncad.extrude(cad.sketch('XY').circle(5), 5)\n1 / 0")
names = [d[0] for d in open_docs()]
check("failed script leaves no new part", not r["ok"] and not any("GONE" in n for n in names), names)
r = run("cad.hole(cad.face(normal='+z', z=12), (30, 15, 12), diameter=4)\nwhile True: pass", timeout_s=3)
check("timeout rolls back", r["error"]["type"] == "Timeout" and run(STATE)["result"] == state, r)
r = run("""for i in range(3):
    cad.hole(cad.face(normal='+z', z=12), (30, 15 - 5 * i, 12), diameter=2)""")
app.TransactionManager.UndoTransaction()
check("whole script is one Undo step", r["ok"] and run(STATE)["result"] == state, r)

undo_steps = app.TransactionManager.CommittedTransactions.Count
run(STATE)
check("read-only script leaves no Undo step",
      app.TransactionManager.CommittedTransactions.Count == undo_steps)

# ----- guard rails -----
r = run("e = cad.edges(parallel='z')\ncad.hole(cad.face(normal='+z', z=12), (30, 15, 12), diameter=4)\ncad.fillet(e[0], 1)")
check("stale edge is refused", r["error"]["type"] == "StaleReferenceError", r)
r = run("cad.hole(cad.face(normal='+z', z=12), (0, 0, 3), diameter=4)")
check("hole off its face is refused", "off the face" in r["error"]["message"], r)
r = run("cad.extrude(cad.sketch('XY', offset=100).circle(5), 5, 'cut')")
check("cut in thin air is refused", not r["ok"], r)
r = run("cad.face(kind='plane')")
check("ambiguous face is refused", "exactly one" in r["error"]["message"], r)
check("model unchanged by refusals", run(STATE)["result"] == state)

# ----- revolve and pattern -----
r = run("""
cad.new_part("MCP_LIVE_2")
cad.revolve(cad.sketch("XY").profile([(5, 0), (30, 0), (30, 8), (5, 8)]), "Y")
v = cad.volume()
cad.new_part("MCP_LIVE_3")
cad.extrude(cad.sketch("XY").circle(100), 10)
h = cad.hole(cad.face(normal="+z"), (40, 0, 10), diameter=9)
p = cad.circular_pattern(h, 6)
hexa = cad.extrude(cad.sketch("XY").polygon(6, across_flats=20), "all", "cut")
result = [v, p.volume_change, hexa.volume_change, len(cad.faces(kind="cylinder", radius=4.5))]
""")
v = r.get("result") or [0] * 4
check("revolve", near(v[0], math.pi * (900 - 25) * 8), r)
check("pattern", near(v[1], -5 * math.pi * 4.5 ** 2 * 10) and v[3] == 6, r)
check("hexagon across flats", near(v[2], -(math.sqrt(3) / 2 * 400) * 10), r)

r = run("""
sk = cad.sketch("XZ").profile([(10, 0, 10), (30, 0, 10), (10, 0, 25)])
rib = cad.extrude(sk, 4, direction="symmetric")
result = [rib.volume_change, cad.circular_pattern(rib, 4).volume_change]
""")
v = r.get("result") or [1, 0]
check("pattern of a joined rib", near(v[1], 3 * v[0], 1), r)

# ----- files, and the 2027 fixes -----
for ext in ("step", "stl", "sat", "iges"):
    path = os.path.join(tmp, "part." + ext)
    r = run(f"cad.export({path!r})")
    check("export " + ext, r["ok"] and os.path.getsize(path) > 0, r)
path = os.path.join(tmp, "part.ipt")
r = run(f"cad.save({path!r})\n1 / 0")
check("failed script admits it left a file", r.get("files_written") == [path] and "files_note" in r, r)
doc = run("cad.new_part('MCP_LIVE_4')\nresult = cad.doc.SubType")["result"]
check("metric template is a standard part", doc == "{4D29B490-49B2-11D0-93C3-7E0706000000}", doc)
with server.inv.quiet():
    drawing = app.Documents.Add(12292, "", True)
try:
    info = json.loads(server.status())
    check("status on a drawing", info["kind"] == "drawing" and info["sheets"], info)
    r = run("result = 1 + 1")
    check("script with a drawing active", r.get("result") == 2, r)
finally:
    drawing.Close(True)

# ----- the older wrapper from inside a script -----
r = run("""
cad.new_part("MCP_LIVE_5", "sheet_metal")
inv.set_sheet_metal_thickness(1)
cad.sketch("XY").rectangle(100, 60)
inv.sheet_metal_face()
inv.flange([inv.find_edge(x=50, y=0)], 20)
result = cad.summary()
""")
check("sheet metal through inv", r["ok"] and len(r["result"]["features"]) == 2, r)

# ----- clean up: only what this check created -----
for _ in range(10):
    doc = app.ActiveDocument
    if doc is None or doc not in server.inv.created_docs:
        break
    r = run("cad.close()")
    if not r["ok"]:
        print(r)
        break
check("only scratch parts were closed, others untouched", open_docs() == before,
      (before, open_docs()))
print(f"{failures} failure(s), {time.time() - start:.0f} s")
raise SystemExit(bool(failures))
