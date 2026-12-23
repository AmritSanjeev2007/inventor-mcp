"""Checks that need no Inventor: python -m unittest tests.test_offline"""

import contextlib
import os
import subprocess
import sys
import tempfile
import types
import unittest

from src import inventor_api, script_api, script_engine


class FakeCad:
    def __init__(self, inv):
        self.log, self.files_written = inv.log, []

    def begin(self):
        self.log.append("begin")

    def commit(self):
        self.log.append("commit")
        return []

    def rollback(self):
        self.log.append("rollback")
        return "rolled back"

    def boom(self):
        raise RuntimeError("no such edge")


class FakeInventor:
    app = types.SimpleNamespace(TransientGeometry=None)

    def __init__(self):
        self.log = []

    @contextlib.contextmanager
    def quiet(self):
        yield


def run(code, **kw):
    inv = FakeInventor()
    return script_engine.run(inv, FakeCad, code, **kw), inv.log


class Results(unittest.TestCase):
    def test_returns_only_what_is_asked_for(self):
        self.assertEqual(run("x = 5"), ({"ok": True}, ["begin", "commit"]))
        reply, _ = run("print('a', 1)\nresult = {'v': (1, 2.0), 3: None}")
        self.assertEqual(reply, {"ok": True, "result": {"v": [1, 2.0], "3": None},
                                 "printed": "a 1"})

    def test_falsy_results_are_returned(self):
        for value in (0, False, [], ""):
            self.assertEqual(run(f"result = {value!r}")[0]["result"], value)

    def test_output_is_capped(self):
        reply, log = run("for i in range(1000): print('x' * 100)", max_output=500)
        self.assertEqual(len(reply["printed"].replace("\n", "")) // 100, 4)
        self.assertIn("dropped", reply["printed_truncated"])
        reply, log = run("result = 'y' * 5000", max_output=500)
        self.assertEqual(len(reply["result"]), 500)
        self.assertIn("kept", reply["result_truncated"])
        self.assertEqual(log[-1], "commit")

    def test_unserialisable_result_still_works(self):
        self.assertTrue(run("result = [object(), {1, 2}, float('nan')]")[0]["ok"])


class Failures(unittest.TestCase):
    def test_reports_line_and_rolls_back(self):
        reply, log = run("def f():\n    cad.boom()\n\nprint('before')\nf()")
        self.assertEqual(log, ["begin", "rollback"])
        self.assertEqual(reply["printed"], "before")
        self.assertEqual(reply["error"], {
            "type": "RuntimeError", "message": "no such edge", "raised_in": "boom",
            "line": 2, "code": "cad.boom()"})

    def test_syntax_error_never_starts(self):
        reply, log = run("x = 1\ny = (")
        self.assertEqual((reply["ok"], reply["error"]["line"], log), (False, 2, []))

    def test_result_that_cannot_be_encoded_rolls_back(self):
        reply, log = run("a = []\na.append(a)\nresult = a")
        self.assertEqual((reply["ok"], log[-1]), (False, "rollback"))

    def test_timeouts(self):
        for body in ("while True: pass", "while True:\n    x = 1",
                     "[i for i in range(10**12)]", "sum(i for i in range(10**12))",
                     "while True:\n    try:\n        x = 1\n    except Exception:\n        pass"):
            with self.subTest(body):
                reply, log = run(body, timeout_s=1)
                self.assertEqual((reply["error"]["type"], log[-1]), ("Timeout", "rollback"))
                self.assertIn("line", reply["error"])
        self.assertIsNone(sys.gettrace())


class Restrictions(unittest.TestCase):
    def test_rejected_before_running(self):
        for code in ("import os", "from subprocess import run", "open('x')", "eval('1')",
                     "().__class__", "doc.Close(True)", "app.Quit()", "__import__('os')",
                     "from . import x", "try:\n    pass\nexcept:\n    pass",
                     "try:\n    pass\nexcept (ValueError, BaseException):\n    pass"):
            with self.subTest(code):
                reply, log = run(code)
                self.assertEqual((reply["error"]["type"], log), ("Rejected", []))
                self.assertIn("line", reply["error"])

    def test_allowed_imports_and_language(self):
        code = ("import math, json\nfrom itertools import product\n"
                "class P:\n    def __init__(self): self.v = 2\n"
                "result = [P().v, math.pi > 3, len(list(product('ab', 'cd')))]")
        self.assertEqual(run(code)[0]["result"], [2, True, 4])


class Docs(unittest.TestCase):
    def test_lookup(self):
        index = script_api.docs()
        for name in ("cad.hole(", "sketch.circle(", "inv methods", "flange", "extrude"):
            self.assertIn(name, index)
        self.assertNotIn("cad.commit", index)
        self.assertIn("cbore", script_api.docs("hole"))
        self.assertIn("inv.flange", script_api.docs("flange"))
        self.assertIn("nothing matches", script_api.docs("zzz"))

    def test_every_script_function_is_documented(self):
        self.assertNotIn("(no description)", script_api.docs("all"))


class Templates(unittest.TestCase):
    def find(self, files, kind, sub=""):
        with tempfile.TemporaryDirectory() as root:
            for f in files:
                path = os.path.join(root, f)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").close()
            found = inventor_api.find_template(os.path.join(root, sub), kind)
            return os.path.relpath(found, root).replace("\\", "/")

    def test_project_folder_with_plain_names(self):
        files = ["Metric/Sheet Metal.ipt", "Metric/Standard.ipt"]
        for sub in ("Metric", "Metric/", ""):
            self.assertEqual(self.find(files, "metric", sub), "Metric/Standard.ipt")
            self.assertEqual(self.find(files, "sheet_metal", sub), "Metric/Sheet Metal.ipt")
        with self.assertRaises(RuntimeError):
            self.find(files, "english", "Metric")

    def test_stock_folder(self):
        files = ["Standard.ipt", "Sheet Metal.ipt", "English/Standard (in).ipt",
                 "Metric/Standard (mm).ipt", "Metric/Sheet Metal (mm).ipt"]
        self.assertEqual(self.find(files, "metric"), "Metric/Standard (mm).ipt")
        self.assertEqual(self.find(files, "english"), "English/Standard (in).ipt")

    def test_never_falls_back_to_sheet_metal(self):
        with self.assertRaises(RuntimeError):
            self.find(["Sheet Metal.ipt"], "metric")


class Toolsets(unittest.TestCase):
    def names(self, toolset):
        code = ("import asyncio; from src import server as s; "
                "print(*[t.name for t in asyncio.run(s.mcp.list_tools())])")
        env = {**os.environ, "INVENTOR_MCP_TOOLS": toolset}
        return subprocess.run([sys.executable, "-c", code], env=env, check=True,
                              capture_output=True, text=True).stdout.split()

    def test_script_and_full(self):
        script, full = self.names("script"), self.names("full")
        self.assertEqual(len(script), 10)
        self.assertNotIn("execute_python", script)
        self.assertEqual(len(full), 38)
        self.assertLess(set(script), set(full))


if __name__ == "__main__":
    unittest.main()
