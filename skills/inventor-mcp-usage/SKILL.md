---
name: inventor-mcp-usage
description: How to operate the inventor-mcp server end to end against a live Autodesk Inventor (verified on Inventor 2027.1, built for 2026). Use this skill whenever you are about to call any `mcp__inventor__*` tool, start or debug the server (`python -m src.server`), create a part, save or export (STEP/STL/IGES/SAT), make a 2D drawing (.dwg/.idw/PDF) of a part, or when a tool call hangs, returns an AttributeError, picks the wrong template, or says "Translator not found". Covers startup checks, the full tool reference, a worked build, verification, drawings via execute_python, and every Inventor 2027 incompatibility found so far with its workaround. For modelling technique (sketch discipline, hole/chamfer/revolve rules, sheet metal) see the sibling skill `inventor-modeling`; for DIN/ISO part recipes see `inventor-din-parts`.
---

# Using the inventor-mcp server

## 0. Script mode comes first

The server's default toolset is `run_script`, `script_docs` and a few quick checks
(`connect, status, inspect, list_faces, list_edges, save_document, export_document,
reload_api`). Work like this:

1. `script_docs()` for the index, then `script_docs("hole, faces")` for what you will use.
2. Send **one script** that finds the geometry, changes it and checks the outcome.
   Assign what you want back to `result` (or print it). Nothing else is returned.
3. Read `ok`. On failure the reply gives the line and the model is as it was before.

```python
v0 = cad.volume()
top = cad.face(normal="+z", z=10)
cad.hole(top, (30, 15, 10), diameter=5.5, cbore=(10, 5.5))
result = cad.volume() - v0
```

- `cad` is in **mm and degrees**. `app` and `tg` are raw COM, in **cm and radians**.
- Faces and edges go stale after every feature (`StaleReferenceError`): query again.
  Pass all edges of one fillet or chamfer in one call.
- Blind holes and pockets add their own flat faces, so `cad.face(normal="+z")` soon
  matches several. Add `z=`, or take `cad.faces(normal="+z")[0]`, the largest.
- On a face sketch give positions as model `(x, y, z)`: Inventor picks that sketch's axes.
- A successful script is one Undo step. Saves and exports are not undone on failure, so
  do them last. `cad.close()` closes only parts made with `cad.new_part()`.
- Every script runs with Inventor's dialogs suppressed, and variables do not carry over.
- The older operations are all in scripts as `inv.<name>(...)`, for example `inv.flange(...)`.

Below, the single-operation tools and `execute_python` exist only when the server runs
with `INVENTOR_MCP_TOOLS=full`. Snippets marked `execute_python` also run in `run_script`
if you use `cad.doc` and `cad.comp` for `doc` and `comp`, drop any `.Close(...)` call, and
leave out `SilentOperation`, which the script runner sets for you.

This skill is the operating manual: how to get the server running, which tool to
reach for, how to check each step worked, and what is different on Inventor 2027.
The modelling craft (how to sketch, place holes, chamfer, do sheet metal) lives in
`inventor-modeling`. Read that one too before building anything non-trivial.

Everything here was verified by actually building a part and a drawing on
Inventor Professional 2027.1 on 2026-11-17, unless marked otherwise.

## 1. Before the first tool call

Run through this once per session. Each item caused a real failure.

0. **Use the registered MCP tools, not scripts.** The server is registered with the
   MCP client and its tools appear as `mcp__inventor__*` (they may be deferred: load them
   with ToolSearch, e.g. `select:mcp__inventor__connect,mcp__inventor__execute_python`).
   Registration that works on this machine:
   ```json
   {
     "mcpServers": {
       "inventor": {
         "command": "C:/Inventor 27 MCP/.venv/Scripts/python.exe",
         "args": ["-m", "src.server"],
         "cwd": "C:/Inventor 27 MCP"
       }
     }
   }
   ```
   Point `command` at the **venv** Python (it has `mcp<2`); plain `python` may have
   mcp 2.x. `cwd` must be the repo root for `-m src.server` to resolve. The server then
   runs once per session and keeps its COM connection, `execute_python` namespace and
   open transactions between calls. That is much faster than writing and running a
   Python script per step, which pays process start-up, imports, reconnection and a
   shell permission check every time. Only fall back to scripts (section 10) if the
   `mcp__inventor__*` tools are missing; tell the user, since the registration needs a
   new session to take effect.
   Tool results come back wrapped as JSON, e.g. `{"result":"Connected to running Inventor 2027.1"}`.
1. **Inventor must be running** (the server can start it, but a cold start is slow
   and may show a licence or "What's new" dialog that blocks COM).
2. **The server must import.** It is written for the `mcp` 1.x SDK
   (`from mcp.server.fastmcp import FastMCP`). With `mcp` 2.x installed it dies at
   import with `No module named 'mcp.server.fastmcp' ... This is mcp 2.x`. Fix in the
   venv:
   ```
   .venv\Scripts\python.exe -m pip install "mcp[cli]<2"
   ```
   `pyproject.toml` now pins `<2`, so this only bites a manual `pip install`.
3. **Look at what the user already has open, and do not touch it.** The user often has
   their own coursework parts and drawings open. Never close, save, or modify a
   document you did not create. Check with:
   ```python
   # execute_python
   for i in range(1, app.Documents.Count + 1):
       d = app.Documents.Item(i)
       print(i, d.DisplayName, d.DocumentType, d.FullFileName or "(unsaved)")
   ```
   DocumentType: 12290 part, 12291 assembly, 12292 drawing, 12293 presentation.
4. **Turn on silent mode before creating documents** so Inventor dialogs cannot block
   the COM call forever (see section 6.3):
   ```python
   app.SilentOperation = True
   ```
   Turn it back off (`False`) when you finish, so the user's normal dialogs return.
5. **Never use `win32com.client.gencache.EnsureDispatch`** in the server's Python. It
   writes a `gen_py` cache that breaks `GetActiveObject` afterwards. If it happens,
   delete `%LOCALAPPDATA%\Temp\gen_py`. To read enum values, use the type library
   reader in section 7 instead.

## 2. How the server works

- FastMCP over stdio, started by the MCP client from the registration above
  (venv Python, `-m src.server`, `cwd` = repo root). One module-level `InventorConnection` (`inv`) holds the COM `Application`.
- `src/server.py` = thin MCP tool layer. `src/inventor_api.py` = the real logic.
- **All tool arguments are millimetres and degrees.** COM works in centimetres and
  radians internally; the wrapper converts. Inside `execute_python` you are on raw
  COM, so **divide mm by 10** yourself.
- Most tools act on the **active document**, and most of those require it to be a
  part (`active_part()` raises "Active document is not a part" otherwise).
- Feature tools append an auto-report: `Hole1 | V 37775 (-2011 mm³) | F11 E26`
  (feature name, volume after and change, face and edge counts). Read it every time;
  it is your proof the feature did something.

## 3. Tool reference

### Power tools
| Tool | Use it for |
|---|---|
| `execute_python(code)` | Anything without a dedicated tool (drawings, exports, enum lookups, custom constraints). Pre-bound: `inv, app, doc, comp, body, tg, math`. Namespace persists between calls. **Output is captured stdout: `print()` your results.** Assigning `result = ...` returns nothing (you get `(ok, no output)`). |
| `inspect()` | One-call snapshot: volume, bbox, face/edge count, feature list, sketches. Use after every few steps. |
| `list_edges(min_length, max_count)` / `list_faces(min_area, max_count)` | Compact topology tables with midpoints/centroids, to pick edges and faces. |
| `find_edge(x,y,z,use_x,use_y,use_z,tolerance)` | Edge index by midpoint in mm. Set `use_*` True only for coordinates you want matched. Returns `"Edge N"`, so split the string to get N. |
| `find_face(x,y,z,use_*,min_area,tolerance)` | Planar face index by centroid. Returns `"Face N"`. |
| `transaction("begin"/"commit"/"abort", name)` | Wrap a risky multi-step build; `abort` rolls it all back in one go. |
| `reload_api()` | Reload `inventor_api.py` after editing it; keeps the COM connection and clears the `execute_python` namespace. New *tools* still need a server restart. |

### Connection and documents
| Tool | Notes |
|---|---|
| `connect(visible=True)` | Attaches to running Inventor, else starts it. Returns the version, e.g. `Connected to running Inventor 2027.1`. |
| `status()` | JSON info on the active document. Works for parts, assemblies and drawings (`kind` says which). |
| `create_part(name, template)` | `template` = `"metric"`, `"english"`, `"sheet_metal"`, or a full path to an .ipt. Never falls back to a sheet-metal template (section 6.2). |
| `save_document(path)` | With a path: SaveAs (fails if that file is already open under the same name). Empty: Save in place. |
| `export_document(path, format)` | STEP/STL/SAT/IGES. Raises if no file was written. |

### Sketching (latest sketch unless `sketch_index` given)
`create_sketch(plane="XY"|"XZ"|"YZ", face_index=0, offset=0)`,
`draw_rectangle(x, y, width, height)` (centred on x,y),
`draw_circle(x, y, diameter, construction=False)` (adds a diameter dimension),
`draw_line(x1,y1,x2,y2, construction=False)`,
`draw_polygon(x, y, radius, sides)` (radius = circumradius),
`draw_closed_profile(points)` with `points` a JSON string like `"[[0,0],[50,0],[25,40]]"`.

### Features
| Tool | Notes |
|---|---|
| `extrude(distance, direction, operation, sketch_index, extent_type)` | direction `positive/negative/symmetric`; operation `join/cut/intersect/surface/new`; `extent_type="all"` for through-all. **Extrude base bodies `positive`** or `hole()` may not cut. |
| `revolve(angle, axis, sketch_index, operation)` | Axis X/Y/Z work axis; profile must sit on one side of it. |
| `fillet(radius, edge_indices)` / `chamfer(distance, edge_indices)` | `edge_indices` is a comma string `"7,4,10,2"`. Put all edges in one call; indices renumber after every feature. |
| `hole(x, y, diameter, depth=0, tapped=False, pitch=0)` | Native HoleFeature placed on the XY plane at (x,y); depth 0 = through-all. Tapped uses ISO Metric 6H, coarse pitch auto-picked. Creates its own placement sketch each time. |
| `hole_linear(face_axis, face_value, ref1_axis, ref1_value, dist1, ref2_axis, ref2_value, dist2, diameter, depth, tapped, pitch, cbore_diameter, cbore_depth)` | Parametric hole dimensioned from two edges of a face; survives resizing. Preferred for fastener holes on real parts. |
| `circular_pattern(feature_index, count, angle, axis)` | Pattern one feature (e.g. one bolt hole) instead of making N holes. |

### Parameters, query, edit
`get_parameters()`, `set_parameter(name, expression)` (e.g. `"d0", "60 mm"`),
`add_parameter(name, expression, units)`, `list_features()`,
`delete_feature("3,4")`, `suppress_feature("3", suppressed=True)`.

### Sheet metal
`create_part(template=...)` with a sheet-metal template, then
`set_sheet_metal_thickness(mm)`, `sheet_metal_face()`, `flange(edge_indices, distance, angle)`,
`sheet_metal_cut()`. Technique and quirks: `inventor-modeling`.

### Not covered by any tool
Drawings, assemblies, PDF export, dimensions/annotations on drawings, iProperties,
materials, appearance. Do these through `execute_python` (drawings: section 5).

## 4. Worked example: plate with holes (verified on 2027)

80 × 50 × 10 mm plate, Ø16 through-hole in the centre, two M6 tapped holes, R5
vertical corner fillets. Tool calls in order, with the actual returned text:

```
execute_python("app.SilentOperation = True")
create_part("MCP_Test_Plate", "<TemplatesPath>Standard.ipt")
create_sketch("XY")                         -> Sketch created on XY plane (Sketch1)
draw_rectangle(0, 0, 80, 50)                -> Rectangle 80x50mm at (0,0)
extrude(10)                                 -> Extrusion1 | V 40000 mm³ | F6 E12
find_edge(40, 25, 5, True, True, True)      -> Edge 7     (vertical corner edges:
find_edge(-40, 25, 5, True, True, True)     -> Edge 4      midpoint at z = half
find_edge(40, -25, 5, True, True, True)     -> Edge 10     the thickness)
find_edge(-40, -25, 5, True, True, True)    -> Edge 2
fillet(5, "7,4,10,2")                       -> Fillet1 | V 39785 (-215 mm³) | F10 E24
hole(0, 0, 16)                              -> Hole1 | V 37775 (-2011 mm³) | F11 E26
hole(-28, 0, 6, 0, True)                    -> Hole M6 tapped (pitch 1.0mm, 6H) ... Hole2 | V 37585 (-190 mm³)
hole(28, 0, 6, 0, True)                     -> Hole3 | V 37395 (-190 mm³) | F13 E30
inspect()                                   -> bbox x -40..40, y -25..25, z 0..10, 5 features
save_document("C:/Inventor 27 MCP/test_output/MCP_Test_Plate.ipt")
```

Get `<TemplatesPath>` from `print(app.FileLocations.TemplatesPath)`.

Notes from this build:
- Find edges **before** features that change topology, or re-find them afterwards.
  Fillets first, holes after, kept the corner edge lookups simple.
- `hole()` leaves one extra sketch per hole (`inspect()` listed Sketch1 to Sketch6
  for 3 holes). That is expected: placement sketch plus position-dimension sketch.

## 5. Drawings (via execute_python)

The server has no drawing tools, but the COM API works fine on 2027. Enum values
below were read from the 2027 type library.

| Enum | Value |
|---|---|
| kDrawingDocumentObject | 12292 |
| kFrontViewOrientation / kTopViewOrientation / kRightViewOrientation | 10764 / 10754 / 10755 |
| kIsoTopRightViewOrientation | 10759 |
| kHiddenLineDrawingViewStyle / kHiddenLineRemovedDrawingViewStyle | 32257 / 32258 |
| kShadedDrawingViewStyle / kShadedHiddenLineDrawingViewStyle | 32259 / 32261 |
| kFromBaseDrawingViewStyle | 32260 |

Base view + three projected views + PDF:

```python
# execute_python. 'part' must be a saved, open PartDocument.
app.SilentOperation = True
part = next(app.Documents.Item(i) for i in range(1, app.Documents.Count + 1)
            if app.Documents.Item(i).FullFileName.lower().endswith("mcp_test_plate.ipt"))
dwg = app.Documents.Add(12292, app.FileLocations.TemplatesPath + "Standard.dwg", True)
sh = dwg.Sheets.Item(1)
W, H = sh.Width, sh.Height                      # cm; the project template is A2 = 59.4 x 42.0
P = tg.CreatePoint2d
base = sh.DrawingViews.AddBaseView(part, P(W*0.30, H*0.60), 1.0, 10764, 32257)  # scale 1:1
top  = sh.DrawingViews.AddProjectedView(base, P(W*0.30, H*0.30), 32257)  # below base
side = sh.DrawingViews.AddProjectedView(base, P(W*0.55, H*0.60), 32257)  # right of base
iso  = sh.DrawingViews.AddProjectedView(base, P(W*0.75, H*0.35), 32259)  # diagonal = iso, shaded
dwg.SaveAs(r"C:\Inventor 27 MCP\test_output\MCP_Test_Plate.dwg", False)
dwg.SaveAs(r"C:\Inventor 27 MCP\test_output\MCP_Test_Plate.pdf", True)  # True = save a copy
app.SilentOperation = False
print(sh.DrawingViews.Count, "views")
```

Facts:
- `AddProjectedView` picks the projection from where you place it relative to the
  base view: below or above gives an orthographic view, left or right gives a side
  view, diagonal gives an isometric.
- Sheet coordinates are centimetres from the sheet's bottom-left corner.
- `dwg.SaveAs("...pdf", True)` exports a PDF directly; no translator setup needed.
- The project's drawing template is `Standard.dwg` (a University of Bath A2 title
  block). There is no `.idw` template in that folder, so save drawings as `.dwg`.
- Once a drawing is the active document, `comp` and `body` are None and part tools
  refuse to run. Re-activate the part (`part.Activate()`)
  before calling part tools again.
- Hidden-line style on a 1:1 A2 sheet makes a small part look tiny. Use scale 2.0 for
  parts under about 100 mm.

## 6. Inventor 2027 differences and the lessons behind them

**6.2 to 6.5 are fixed in the server since version 0.2.0.** The notes stay for anyone
on an older copy or calling COM directly.

### 6.1 Enums: unchanged
Every constant hard-coded in `inventor_api.py` matches the 2027 type library:
extent direction 20993/20994/20995, operations 20481 to 20485, kPartDocumentObject
12290, dimension orientation 19201/19202/19203. No enum fixes are needed for 2027.

### 6.2 `create_part("metric")` can create a sheet-metal part
The template search looks for `TemplatesPath\Metric\Standard (mm).ipt`, then
`Metric\Standard.ipt`, then `**\Standard (mm).ipt`, then falls back to **the first
.ipt it finds**. The user's active Inventor project sets `TemplatesPath` to
`...\Iterative_design_26\Templates\Metric\` (already inside `Metric`, and the files are
named `Standard.ipt` and `Sheet Metal.ipt`). None of the patterns match, so the fallback picks
`Sheet Metal.ipt` (first alphabetically) and you silently get a sheet-metal part
(`doc.SubType == "{9C464203-9BAE-11D3-8BAD-0060B0CE6BB4}"`).
**Workaround:** always pass the template path explicitly:
`create_part(name, app.FileLocations.TemplatesPath + "Standard.ipt")`.
Check `TemplatesPath` first; it changes with the active Inventor project.

### 6.3 Modal dialogs hang COM calls with no error
When the template's styles differ from the style library, Inventor shows a **"Style
Conflict"** dialog. `Documents.Add` then never returns. The document half-exists:
it appears in `app.Documents`, but `ActiveDocument` stays on the old document and
calls made from other COM clients see it in an odd state. The MCP tool just times out.
**Lessons:**
- Set `app.SilentOperation = True` before `create_part` or any `Documents.Add`/`Open`.
- If a call hangs for more than about 30 s, assume a dialog. Bring Inventor to the
  front and look (the dialog may be on another monitor), or enumerate Inventor's windows
  with UI Automation. Do not kill Inventor; the user may have unsaved work.
- Close any half-created document you made (`doc.Close(True)` = without saving)
  before retrying, so you do not leave "Part2" behind.

### 6.4 `export_document` says "Translator not found"
2027 renamed the translator add-ins and loads them on demand:

| Format | 2027 DisplayName | ClassId |
|---|---|---|
| STEP | `Translator: STEP` | `{90AF7F40-0C01-11D5-8E83-0010B541CD80}` |
| IGES | `Translator: IGES` | `{90AF7F44-0C01-11D5-8E83-0010B541CD80}` |
| SAT | `Translator: SAT` | `{89162634-02B6-11D5-8E80-0010B541CD80}` |
| STL | `Translator: STL Export` | `{533E9A98-FC3B-11D4-8E7E-0010B541CD80}` |
| PDF | `Translator: PDF` | `{0AC6FD96-2F4D-42CE-8BE0-8AEA580399E4}` |
| DWG | `Translator: DWG` | `{C24E3AC2-122E-11D5-8E91-0010B541CD80}` |

The wrapper searches for names like `"Autodesk Inventor STEP Translator"`, which no longer
exist. Look translators up by ClassId instead (stable across versions) and activate them:

```python
# execute_python, with the part active
tr = app.ApplicationAddIns.ItemById("{90AF7F40-0C01-11D5-8E83-0010B541CD80}")  # STEP
if not tr.Activated:
    tr.Activate()
ctx = app.TransientObjects.CreateTranslationContext(); ctx.Type = 13059  # kFileBrowseIOMechanism
opts = app.TransientObjects.CreateNameValueMap()
dm = app.TransientObjects.CreateDataMedium(); dm.FileName = r"C:\path\part.step"
tr.SaveCopyAs(app.ActiveDocument, ctx, opts, dm)
print("exported")
```

### 6.5 `status()` and drawings
See section 5: `status()` assumes a part. Use `execute_python` for anything with a
drawing or assembly active.

## 7. Reading enum values without gencache

When you need a constant the wrapper does not define, read it from the live type library.
This is safe (no `gen_py` cache is written):

```python
# execute_python
tl, _ = app._oleobj_.GetTypeInfo().GetContainingTypeLib()
want = {"ViewOrientationTypeEnum", "DrawingViewStyleEnum"}
for i in range(tl.GetTypeInfoCount()):
    if tl.GetDocumentation(i)[0] in want:
        ti = tl.GetTypeInfo(i); at = ti.GetTypeAttr()
        print(tl.GetDocumentation(i)[0],
              {ti.GetNames(ti.GetVarDesc(j).memid)[0]: ti.GetVarDesc(j).value
               for j in range(at.cVars)})
```

To check a whole set of constants against the running version, collect all enums
(`at.typekind == 0`) into one dict and compare. That check took one call on 2027 and
confirmed section 6.1.

## 8. Verify every step

- Read the auto-report after every feature. Sanity-check the volume change by hand:
  a Ø16 through-hole in 10 mm plate should remove π·8²·10 ≈ 2011 mm³, and it did.
  A feature reported as created with **zero** volume change did not do anything.
- Use `inspect()` after a batch: bbox, face and edge count, and feature list should match
  your intent.
- For drawings, export the PDF and look at it. That is the cheapest visual check.
- Before saying a file was saved, list the folder.

## 9. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| No `mcp__inventor__*` tools in the session | Server not registered, or registered after the session started | Add the registration from section 1 and start a new session |
| Server dies at import: `No module named 'mcp.server.fastmcp'` | `mcp` 2.x installed, or registration uses system `python` | `pip install "mcp[cli]<2"` in the venv and point `command` at the venv Python |
| Tool call hangs, no error | Modal Inventor dialog (Style Conflict, licence, file resolve) | `app.SilentOperation = True`; find and close the dialog; close half-made doc |
| New "metric" part has sheet-metal tools / Flat Pattern | Template fallback picked `Sheet Metal.ipt` | Pass `TemplatesPath + "Standard.ipt"` |
| `Translator not found: Autodesk Inventor STEP Translator` | 2027 renamed translators | `ApplicationAddIns.ItemById(<ClassId>)` + `Activate()` |
| `AttributeError: <unknown>.ComponentDefinition` | Active document is a drawing/assembly | Activate the part, or use `execute_python` |
| `Active document is not a part` | Same | Same |
| `execute_python` returns `(ok, no output)` | You assigned a variable but never printed | `print(...)` what you want back |
| `ActiveDocument` is None right after `doc.Activate()` | Inventor is stuck on a dialog | See "Tool call hangs" |
| Hole created but volume unchanged | Base body extruded `negative` | Re-extrude `positive` (see `inventor-modeling`) |
| SaveAs fails `E_INVALIDARG` | File already open under that name | `save_document()` with no path, or a new filename |
| `GetActiveObject` fails with `KeyError: '_dispobj_'` | `gen_py` cache from gencache | Delete `%LOCALAPPDATA%\Temp\gen_py` |
| COM call fails with `Call was rejected by callee` | Inventor busy (rebuilding, dialog, user editing) | Wait and retry; ask the user to leave Inventor idle |

## 10. Conventions for this workspace

- Workspace: `C:\Inventor 27 MCP`. Put test output in `test_output\`; `*.ipt`,
  `*.iam`, `*.idw` are gitignored, but `.dwg`, `.pdf`, `.step` are not, so do not commit them.
- Normal path: call the `mcp__inventor__*` tools directly (section 1, item 0).
- Fallback only when the tools are not registered in the session: run scripts with the
  venv, `.venv\Scripts\python.exe -u script.py`, importing `from src import server as s`
  and calling the tool functions (`s.extrude(10)`). Same code path as the tools, but
  every step is a new process, so it is slow. Use `python -u` (or `flush=True`) and a
  `timeout` so a hung dialog does not leave you waiting blind.
- Leave `SilentOperation` off when you finish, and leave the user's own documents
  exactly as you found them.
