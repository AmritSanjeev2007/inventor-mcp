# inventor-mcp

**MCP server for parametric 3D modeling in Autodesk Inventor — drive Inventor with Claude (or any MCP client) in natural language.**

Build real parametric parts — flanges, shafts, nuts, brackets, sheet-metal enclosures — by talking to an AI assistant. The server wraps Inventor's COM API with high-level, millimeter-based tools and ships with battle-tested knowledge of Inventor 2026 API quirks that aren't documented anywhere else.

```
You:    "Build a DIN 934 M16 hex nut with proper conical chamfers"
Claude: creates sketch → hexagon → extrude → tapped M16×2 hole →
        revolve-cut chamfers → done. Fully parametric, dimensioned sketches.
```

## Features

- **Script mode** — the agent sends one Python script with `run_script`; it runs next to Inventor and returns only what the script prints or assigns to `result`. See [Script mode](#script-mode)
- **Millimeter script API (`cad`)** — sketches, extrude/revolve, holes (drilled / tapped / counterbore / countersink), fillets, chamfers, patterns, parameters, and finding faces and edges by type, direction, position or size
- **On-demand docs** — `script_docs` returns a one-line index or the details of the functions asked for, so 10 tool definitions are loaded instead of 38
- **All or nothing** — a script that fails is rolled back and the reply names the failing line; a script that succeeds is a single Undo step
- **Self-checking features** — a cut or hole that removes nothing, or a feature Inventor marks as failed, is an error rather than a silent no-op
- **Full toolset (optional)** — one tool per operation plus the unrestricted `execute_python`, with `INVENTOR_MCP_TOOLS=full`
- **Hot reload** — edit the API modules and reload without restarting the MCP client
- **Parametric discipline** — projected origin points, symmetry constraints, dimensioned sketches that survive parameter changes

## Requirements

- Windows with **Autodesk Inventor** (developed on Inventor 2026, tested on 2027.1; older versions may need enum adjustments — see [docs/inventor-api-notes.md](docs/inventor-api-notes.md))
- **Python 3.12+**
- `pip install "mcp[cli]<2" pywin32` (version 2 of the MCP library is not supported)

## Installation

1. Clone this repository:
   ```
   git clone https://github.com/NeonGlay/inventor-mcp.git
   ```

2. Install dependencies:
   ```
   pip install "mcp[cli]<2" pywin32
   ```

3. Register the server with your MCP client. For Claude Code, add to `.mcp.json` in your project root (see `.mcp.json.example`):
   ```json
   {
     "mcpServers": {
       "inventor": {
         "command": "python",
         "args": ["-m", "src.server"],
         "cwd": "C:/path/to/inventor-mcp"
       }
     }
   }
   ```

4. Start Inventor, then ask your AI assistant to build something.

> **Do NOT use `win32com.client.gencache.EnsureDispatch`** in your own scripts against the same Python install — the generated `gen_py` cache breaks `GetActiveObject`. If it happens: delete `%LOCALAPPDATA%\Temp\gen_py`. See the API notes for the full story.

## Script mode

```python
# run_script
cad.new_part("Plate")
cad.extrude(cad.sketch("XY").rectangle(80, 50), 10)
cad.fillet(cad.edges(parallel="z"), 5)
top = cad.face(normal="+z")
cad.hole(top, [(-28, 0, 10), (28, 0, 10)], thread="M6")
result = {"volume": cad.volume(), "size": cad.bbox()["size"]}
```
```json
{"ok": true, "result": {"volume": 39405.628, "size": [80.0, 50.0, 10.0]}}
```

A failing script returns the line and leaves the model as it was:
```json
{"ok": false,
 "error": {"type": "CadError", "message": "hole position (30, 15, 3) is -7.000 mm off the face plane", "raised_in": "hole", "line": 2, "code": "cad.hole(top, (30, 15, 3), diameter=4)"},
 "model": "rolled back: nothing the script did to the model was kept"}
```

**Limits.** Output is capped (6,000 characters by default) and scripts are stopped after 60 s by default. The time limit is checked between script lines, so it cannot interrupt a single Inventor operation that hangs. Imports are restricted, there is no direct file access, and closing documents or quitting Inventor is blocked.

**These limits prevent accidents. They are not a security boundary.** Scripts run inside the server process with live Inventor objects, so only run scripts from an agent you trust. Files written with `cad.save` or `cad.export` are not removed by a rollback; the reply lists them.

### Choosing the toolset

`run_script` and nine small tools (`script_docs`, `connect`, `status`, `inspect`, `list_faces`, `list_edges`, `save_document`, `export_document`, `reload_api`) are the default. To get the single-operation tools back as well, add this to the server's entry in your MCP configuration:
```json
"env": { "INVENTOR_MCP_TOOLS": "full" }
```
Those operations are also reachable from scripts without the full toolset, as `inv.<name>(...)`.

## Skills (optional, recommended)

The `skills/` directory contains three [Agent Skills](https://code.claude.com/docs/en/skills) that teach Claude the workflow and the Inventor 2026 API quirks:

- **inventor-modeling** — core patterns: units, sketch discipline, hole placement, sheet metal, diagnostic verification, common failure modes
- **inventor-din-parts** — parametric recipes for DIN/ISO standard parts (hex nuts DIN 934, bolts DIN 933, washers DIN 125, flanges DIN 2573) with dimension tables
- **inventor-mcp-usage** — operating manual for the server itself: startup checks, full tool reference, a worked build, drawings via `execute_python`, and Inventor 2027 incompatibilities with workarounds

Install by copying into your skills directory:
```
cp -r skills/inventor-modeling ~/.claude/skills/
cp -r skills/inventor-din-parts ~/.claude/skills/
cp -r skills/inventor-mcp-usage ~/.claude/skills/
```

## Why this exists

Inventor's COM API documentation is wrong or silent about many things in recent versions. This project encodes empirically verified knowledge:

- Correct Inventor 2026 enum values (`kPartDocumentObject = 12290`, dimension orientation `19201/19202/19203`, …)
- `ChamferFeatures.AddUsingDistance(EdgeCollection, d)` — the 2026 replacement for the removed `CreateChamferDefinition`
- Sheet-metal `FlangeDefinition`: the Distance argument is **silently ignored**; the real height is set via `feature.Definition.HeightExtent.Distance.Expression` (and the angle is in radians — pass `90` and you get 5156°)
- `CreateLinearPlacementDefinition` requires a `BiasPoint` argument that dynamic dispatch won't tell you about
- Edge indices renumber after every feature; fillets shift adjacent edges
- …and more in [docs/inventor-api-notes.md](docs/inventor-api-notes.md)

## Architecture

```
src/server.py        FastMCP server — tool definitions (stdio transport)
src/script_engine.py Runs a script: checks, transaction, time and output limits
src/script_api.py    The `cad` API and its on-demand docs
src/inventor_api.py  InventorConnection — COM wrapper, all geometry logic (mm units)
skills/              Agent Skills for Claude
docs/                Hard-won API knowledge
tests/               test_offline.py (no Inventor needed), live_check.py (scratch parts)
```

## Contributing

Contributions welcome! Especially valuable:
- Testing on Inventor 2024/2025 (enum values may differ — please report)
- Assembly (IAM) and drawing (IDW) support
- More DIN/ISO part recipes
- Bug reports with the exact COM error and Inventor version

## License

MIT — see [LICENSE](LICENSE).
