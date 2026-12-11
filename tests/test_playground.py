"""Tests for the Duckling Playground.  Run:  python3 -m unittest discover -s tests -v

Tests that need a real Duckling compiler are skipped when that version is not installed.
"""
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from playground import compiler, debugger, drivers, sandbox  # noqa: E402
from playground.server import App, make_handler  # noqa: E402
from playground.toolchains import Registry, version_key  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

WORK = os.environ.get("DPG_TEST_WORK", "/var/tmp/duckling-playground-test")
REGISTRY = Registry()


def installed(version):
    return REGISTRY.get(version) is not None


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def example(version, name):
    folder = os.path.join(ROOT, "examples", version, name)
    return [{"name": n, "content": read(os.path.join(folder, n))} for n in sorted(os.listdir(folder))]


class VersionOrdering(unittest.TestCase):
    def test_numeric_order(self):
        versions = ["0.9", "0.10", "0.2", "1.0", "0.10.1"]
        self.assertEqual(sorted(versions, key=version_key), ["0.2", "0.9", "0.10", "0.10.1", "1.0"])


class DynamicRegistry(unittest.TestCase):
    """A toolchain copied into the install root shows up without restarting the server."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="dpg-root-", dir="/var/tmp")
        self.reg_path = os.path.join(self.root, "toolchains.json")
        with open(self.reg_path, "w") as handle:
            json.dump({"install_root": os.path.join(self.root, "tc"), "default": "latest-stable",
                       "toolchains": [{"version": "0.9", "channel": "stable", "driver": "dk-package"}]}, handle)
        os.makedirs(os.path.join(self.root, "tc"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def fake(self, version, with_lib=True):
        bindir = os.path.join(self.root, "tc", version, "bin")
        os.makedirs(bindir)
        if with_lib:
            os.makedirs(os.path.join(bindir, "duck_lib"))
        path = os.path.join(bindir, "duckc")
        with open(path, "w") as handle:
            handle.write(f"#!/bin/sh\necho 'duckc {version}-fake'\n")
        os.chmod(path, 0o755)

    def test_discovery_and_default(self):
        reg = Registry(self.reg_path, install_root=os.path.join(self.root, "tc"))
        self.assertEqual(reg.all(), [])
        self.fake("0.9")
        self.fake("0.10-nightly")
        self.fake("0.0-old", with_lib=False)
        versions = [t.version for t in reg.all()]
        self.assertEqual(versions, ["0.10-nightly", "0.9", "0.0-old"])
        self.assertEqual(reg.default().version, "0.9")  # latest *stable*, not the unregistered nightly
        self.assertEqual(reg.get("0.10-nightly").channel, "custom")
        self.assertEqual(reg.get("0.0-old").driver.name, "dmf-package")  # guessed: no duck_lib
        self.assertEqual(reg.get("0.9").version_text, "duckc 0.9-fake")


class Diagnostics(unittest.TestCase):
    def test_parse(self):
        text = ("\x1b[31merror[E0]\x1b[0m: Type `str` cannot be converted to type `i64`.\n"
                "  > main.dk:3:18\n  |\n3 |     var x: i64 = \"a\";\n"
                "note: Candidate failed to match.\n   > duck_lib/core/prints.dk:38:10\n")
        found = drivers.parse_diagnostics(text)
        self.assertEqual(found[0], {"severity": "error", "message": "Type `str` cannot be converted to type `i64`.",
                                    "file": "main.dk", "line": 3, "column": 18})
        self.assertEqual(found[1]["file"], "duck_lib/core/prints.dk")

    def test_progress_split(self):
        progress, rest = drivers.split_progress("[1/2]  Compiling main (llvm): Recompiling!\nLinking executable: x\nhello")
        self.assertEqual(rest, "hello")
        self.assertIn("Linking", progress)


class Sandbox(unittest.TestCase):
    def setUp(self):
        os.makedirs(WORK, exist_ok=True)
        self.job = sandbox.make_workdir(WORK)

    def tearDown(self):
        sandbox.remove_workdir(self.job)

    def run_sh(self, script, **limits):
        return sandbox.run(["/bin/sh", "-c", script], self.job, sandbox.Limits(**limits))

    def test_timeout_kills_process_group(self):
        res = self.run_sh("sleep 30 & sleep 30", wall_seconds=1)
        self.assertTrue(res.timed_out)
        self.assertLess(res.duration, 5)

    def test_cpu_limit(self):
        res = self.run_sh("while :; do :; done", wall_seconds=10, cpu_seconds=1)
        self.assertTrue(res.timed_out)

    def test_output_truncated(self):
        res = self.run_sh("yes duck | head -c 200000", output_bytes=1000)
        self.assertTrue(res.truncated)
        self.assertEqual(len(res.stdout), 1000)

    def test_stdin_and_exit_code(self):
        res = sandbox.run(["/bin/sh", "-c", "read x; echo got $x; exit 3"], self.job, sandbox.Limits(), stdin="42\n")
        self.assertEqual(res.stdout, "got 42\n")
        self.assertEqual(res.exit_code, 3)

    def test_memory_mode_falls_back_when_address_space_cap_breaks_programs(self):
        # Simulate x86-64 emulation (Rosetta): every program dies under RLIMIT_AS.
        original, cache = sandbox._probe_memory, dict(sandbox._memory_modes)
        forced = os.environ.pop("DPG_MEMORY_LIMIT", None)
        try:
            sandbox._memory_modes.clear()
            sandbox._probe_memory = lambda mode, size: mode != "as"
            self.assertEqual(sandbox.memory_mode(512), "data")
            sandbox._memory_modes.clear()
            sandbox._probe_memory = lambda mode, size: False
            self.assertEqual(sandbox.memory_mode(512), "none")
        finally:
            sandbox._probe_memory = original
            sandbox._memory_modes.clear()
            sandbox._memory_modes.update(cache)
            if forced is not None:
                os.environ["DPG_MEMORY_LIMIT"] = forced

    def fake_emulated_program(self, fail_under):
        """A program that behaves like an x86-64 binary under Rosetta when given these caps."""
        path = os.path.join(self.job, "fake_rosetta.py")
        with open(path, "w") as handle:
            handle.write(
                "import os, resource, signal, sys\n"
                f"caps = {{'as': resource.RLIMIT_AS, 'data': resource.RLIMIT_DATA}}\n"
                f"if any(resource.getrlimit(caps[m])[0] != resource.RLIM_INFINITY for m in {fail_under!r}):\n"
                "    sys.stderr.write('rosetta error: mmap_anonymous_rw mmap failed, size=1000\\n')\n"
                "    sys.stderr.flush()\n"
                "    os.kill(os.getpid(), signal.SIGTRAP)\n"
                "print('program ran')\n")
        os.chmod(path, 0o755)
        sandbox.give_to_sandbox(self.job)
        return path

    def test_emulator_failure_is_retried_with_a_looser_cap(self):
        cache = dict(sandbox._memory_modes)
        forced = os.environ.pop("DPG_MEMORY_LIMIT", None)
        try:
            for fail_under, expected in ((["as"], "data"), (["as", "data"], "none")):
                sandbox._memory_modes.clear()
                sandbox._memory_modes[300] = "as"          # as if the startup probe had passed
                prog = self.fake_emulated_program(fail_under)
                res = sandbox.run([sys.executable, prog], self.job, sandbox.Limits(memory_mb=300))
                self.assertEqual(res.stdout, "program ran\n", (fail_under, res))
                self.assertEqual(sandbox.memory_mode(300), expected)
        finally:
            sandbox._memory_modes.clear()
            sandbox._memory_modes.update(cache)
            sandbox._emulation_failures = 0
            if forced is not None:
                os.environ["DPG_MEMORY_LIMIT"] = forced

    @unittest.skipIf(sandbox.memory_mode(256) == "none", "no per-program memory cap on this machine")
    def test_memory_limit(self):
        code = "b = bytearray(1500 * 1024 * 1024); print('allocated')"
        res = sandbox.run([sys.executable, "-c", code], self.job, sandbox.Limits(memory_mb=256))
        self.assertNotIn("allocated", res.stdout)
        self.assertNotEqual(res.exit_code, 0)

    @unittest.skipUnless(sandbox.CAPS["netns"], "network namespaces not available")
    def test_no_network(self):
        code = ("import socket\ntry:\n    socket.create_connection(('1.1.1.1', 53), timeout=3)\n    print('connected')\n"
                "except OSError as e:\n    print('blocked', e)")
        res = sandbox.run([sys.executable, "-c", code], self.job, sandbox.Limits())
        self.assertIn("blocked", res.stdout)

    @unittest.skipUnless(sandbox.CAPS["root"] and sandbox.CAPS["nobody"], "needs root to drop privileges")
    def test_runs_unprivileged(self):
        res = self.run_sh("id -u; touch /etc/dpg-test 2>/dev/null && echo WROTE; touch ok && echo local")
        self.assertEqual(res.stdout.split()[0], str(sandbox.CAPS["nobody"][0]))
        self.assertNotIn("WROTE", res.stdout)
        self.assertIn("local", res.stdout)
        self.assertFalse(os.path.exists("/etc/dpg-test"))


class Pipeline(unittest.TestCase):
    cache = compiler.StdCache(os.path.join(WORK, "cache"))

    def execute(self, version, files, **kw):
        os.makedirs(os.path.join(WORK, "jobs"), exist_ok=True)
        return compiler.execute(REGISTRY.get(version), files, std_cache=self.cache,
                                workdir_base=os.path.join(WORK, "jobs"), **kw)

    @unittest.skipUnless(installed("0.3"), "Duckling 0.3 not installed")
    def test_03_run_with_stdin(self):
        res = self.execute("0.3", example("0.3", "lists"), stdin="4\n9 -2 7 0")
        self.assertTrue(res["compile"]["ok"], res["compile"])
        self.assertEqual(res["run"]["stdout"], "sorted: -2 0 7 9\nmin = -2, max = 9, sum = 14\n")
        self.assertEqual(res["run"]["exit_code"], 0)

    @unittest.skipUnless(installed("0.3"), "Duckling 0.3 not installed")
    def test_03_compile_error_points_at_line(self):
        src = "import core.builtins.*;\nfun main() = {\n    var x: i64 = \"duck\";\n}\n"
        res = self.execute("0.3", [{"name": "main.dk", "content": src}])
        self.assertFalse(res["compile"]["ok"])
        self.assertIsNone(res["run"])
        first = res["diagnostics"][0]
        self.assertEqual((first["file"], first["line"], first["severity"]), ("main.dk", 3, "error"))
        self.assertNotIn(WORK, res["compile"]["output"])  # server paths are hidden

    @unittest.skipUnless(installed("0.3"), "Duckling 0.3 not installed")
    def test_03_infinite_loop_is_stopped(self):
        src = "import core.builtins.*;\nfun main() = {\n    var i: i64 = 0;\n    while (true) { i += 1; }\n}\n"
        res = self.execute("0.3", [{"name": "main.dk", "content": src}])
        self.assertTrue(res["run"]["timed_out"])

    @unittest.skipUnless(installed("0.3"), "Duckling 0.3 not installed")
    def test_03_ir_and_script(self):
        res = self.execute("0.3", example("0.3", "factorial"), mode="ir", ir="llvm")
        self.assertIn("define", res["ir"])
        res = self.execute("0.3", example("0.3", "factorial"), mode="ir", ir="hir")
        self.assertIn("factorial_rec", res["ir"])
        res = self.execute("0.3", example("0.3", "script"), mode="script", stdin="5")
        self.assertEqual(res["run"]["stdout"].split(), ["25", "26"])

    @unittest.skipUnless(installed("0.3"), "Duckling 0.3 not installed")
    def test_03_multiple_modules(self):
        res = self.execute("0.3", example("0.3", "modules"))
        self.assertIn("= 25", res["run"]["stdout"])

    @unittest.skipUnless(installed("0.2"), "Duckling 0.2 not installed")
    def test_02_has_no_compound_assignment(self):
        src = "import core.builtins.*;\nfun main() -> i64 = {\n    var i: i64 = 0;\n    i += 1;\n    return 0;\n}\n"
        res = self.execute("0.2", [{"name": "main.dk", "content": src}])
        self.assertFalse(res["compile"]["ok"])
        self.assertIn("Feature not implemented", drivers.strip_ansi(res["compile"]["output"]))

    @unittest.skipUnless(installed("0.1"), "Duckling 0.1 not installed")
    def test_01_dmf(self):
        res = self.execute("0.1", example("0.1", "factorial"), stdin="12")
        self.assertEqual(res["run"]["stdout"].strip(), "479001600")

    @unittest.skipUnless(installed("0.1"), "Duckling 0.1 not installed")
    def test_validation(self):
        t = REGISTRY.get("0.1")
        with self.assertRaisesRegex(compiler.RequestError, "main.dmf"):
            compiler.validate([{"name": "main.dk", "content": ""}], "", "run", t)
        with self.assertRaisesRegex(compiler.RequestError, "does not support mode"):
            compiler.validate([{"name": "main.dmf", "content": ""}], "", "ir", t)
        for bad in ("../x.dk", "a/b.dk", "main.py", ".dk", "x" * 80 + ".dk"):
            with self.assertRaises(compiler.RequestError):
                compiler.validate([{"name": bad, "content": ""}], "", "run", t)


class DebuggerNames(unittest.TestCase):
    """Readable names for what the Duckling 0.3 debug adapter reports."""

    def test_functions_and_types(self):
        f = debugger.pretty_function
        self.assertEqual(f("_Q_P4main4mainG6squareFiqiqE1vE"), "square")
        self.assertEqual(f("_Q_P4main4main8geometryG5dist2FiqiqiqE1a1bE"), "geometry.dist2")
        self.assertEqual(f("_Q_P4core4core10containersN4ListItiqE4pushEFuR_Q_CP4core4core10containersG4ListItiqEiqE4self5valueE"),
                         "core.containers.List.push")
        self.assertEqual(f("main"), "main")
        t = debugger.pretty_type
        self.assertEqual(t("_Q_CP4core4core10containersG4ListItiqE"), "List[i64]")
        self.assertEqual(t("ptr__Q_CP4core4core10containersG6String"), "&String")
        self.assertEqual(t("_Q_CP4main4mainG5Point"), "Point")

    def test_class_fields(self):
        src = ("class Rectangle {\n    width: f64;   # comment\n    height: f64;\n\n"
               "    fun area() -> f64 = width * height;\n    fun scale(f: f64) -> () = {\n        width *= f;\n    }\n}\n"
               "class Point { x: i64; y: i64; }\n")
        self.assertEqual(debugger.class_fields({"a.dk": src}), {"Rectangle": ["width", "height"], "Point": ["x", "y"]})

    def test_name_map(self):
        code = ["label label_0;", "init_pany_type var0, i64;", "init_pany_type var1, i64;",
                "mov_p64_p64 var2, var0;", "init_pany_type var2, i64;", "init_pany_type call_result3, i64;"]
        info = {"functions": {"f": {
            "parameter_indexes_to_metadata": [[0, {"name": "n"}]],
            "instr_offsets_to_variable_init": [[1, {"name": "total"}], [2, {"name": "i"}], [99, {"name": "x"}]]}}}
        names = debugger.build_name_map(info, {"f": code})["f"]
        # offsets resolve exactly; a name whose offset is outside the dump takes the lowest free slot
        self.assertEqual(names, {"arg0": "n", "var0": "total", "var1": "i", "var2": "x"})

    def test_bytecode_dump(self):
        text = "function f { i64 } -> { i64 } {\n    label label_0;\n    # Terminator: Jump\n    ret ;\n}\n"
        self.assertEqual(debugger.parse_bytecode_dump(text), {"f": ["label label_0;", "ret ;"]})


DEBUG_SRC = """import core.builtins.*;

class Point { x: i64; y: i64; }

fun square(v: i64) -> i64 = {
    var r: i64 = v * v;
    return r;
}

fun main() = {
    var name = builtin_input_string();
    var n = builtin_input_i64();
    var p: Point;
    p.x = 3;
    p.y = -4;
    var t: List[i64];
    var total: i64 = 0;
    var i: i64 = 1;
    while (i <= n) {
        total += square(i);
        t.push(total);
        i += 1;
    }
    print(f"{name}: {total}\\n");
    while (true) { i += 1; }
}
"""


@unittest.skipUnless(REGISTRY.get("0.3") is not None and debugger.debuggable(REGISTRY.get("0.3")),
                     "Duckling 0.3 debugger not installed")
class DebugSessions(unittest.TestCase):
    def setUp(self):
        os.makedirs(os.path.join(WORK, "jobs"), exist_ok=True)
        self.manager = debugger.DebugManager(compiler.StdCache(os.path.join(WORK, "cache")),
                                             os.path.join(WORK, "jobs"), max_sessions=4)
        self.t = REGISTRY.get("0.3")

    def tearDown(self):
        self.manager.stop_all()

    def start(self, breakpoints, stdin="Ada\n3\n", src=DEBUG_SRC):
        res = self.manager.start(self.t, [{"name": "main.dk", "content": src}], stdin, breakpoints, "test")
        self.assertTrue(res["compile"]["ok"], res["compile"])
        return self.manager.get(res["debug"]["session"]), res["debug"]

    def act(self, session, action, **body):
        session.action(action, body)
        session.wait_settled(5)
        end = time.monotonic() + 10
        while session.stepping and time.monotonic() < end:
            time.sleep(0.02)
        return session.snapshot()

    @staticmethod
    def values(snap):
        return {v["name"]: v["value"] for v in snap["variables"]}

    def test_breakpoints_variables_and_steps(self):
        session, snap = self.start({"main.dk": [21, 999]})
        self.assertEqual(snap["state"], "paused")
        self.assertEqual(snap["location"], {"file": "main.dk", "line": 21, "column": snap["location"]["column"]})
        bps = {b["line"]: b for b in snap["breakpoints"]["main.dk"]}
        self.assertTrue(bps[21]["verified"])
        self.assertFalse(bps[999]["verified"])
        v = self.values(snap)
        self.assertEqual(v["name"], '"Ada"')                      # String shown as text
        self.assertEqual(v["n"], "3")
        self.assertEqual(v["p"], "Point { x: 3, y: -4 }")         # field names, signed value
        self.assertEqual(v["total"], "1")
        self.assertEqual(v["t"], "[]")
        snap = self.act(session, "continue")
        self.assertEqual(snap["location"]["line"], 21)
        self.assertEqual(self.values(snap)["t"], "[1]")           # List shown as its elements
        snap = self.act(session, "step_over")                     # over a library call, stays in main
        self.assertEqual([f["function"] for f in snap["stack"]], ["main"])
        self.assertEqual(snap["location"]["line"], 22)
        snap = self.act(session, "step_into")
        self.assertIn(snap["location"]["line"], (19, 20))
        if snap["location"]["line"] == 20:
            snap = self.act(session, "step_into")
            self.assertEqual(snap["stack"][0]["function"], "square")
            self.assertEqual(self.values(snap)["v"], "3")
            snap = self.act(session, "step_out")
            self.assertEqual(snap["stack"][0]["function"], "main")

    def test_pause_input_and_stop(self):
        session, snap = self.start({}, stdin="")
        deadline = time.monotonic() + 5
        while not session.snapshot()["waiting_for_input"] and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(session.snapshot()["waiting_for_input"])
        session.action("input", {"text": "Bo"})
        session.action("input", {"text": "2"})
        time.sleep(1.0)                                           # now in the endless loop
        snap = self.act(session, "pause")
        self.assertEqual(snap["state"], "paused")
        self.assertEqual(snap["location"]["line"], 25)
        self.assertEqual(snap["output"], "Bo: 5\n")
        self.manager.stop(session.id)
        with self.assertRaises(debugger.DebugError):
            self.manager.get(session.id)
        self.assertFalse(os.path.exists(session.job))             # work directory removed

    @unittest.skipUnless(sandbox.CAPS["root"] and sandbox.CAPS["nobody"], "needs root to drop privileges")
    def test_adapter_is_sandboxed(self):
        session, _ = self.start({"main.dk": [21]})
        with open(f"/proc/{session.proc.pid}/status") as handle:
            uid = next(line for line in handle if line.startswith("Uid:")).split()[1]
        self.assertEqual(int(uid), sandbox.CAPS["nobody"][0])

    def test_refusals(self):
        old = REGISTRY.get("0.2")
        if old is not None:
            with self.assertRaisesRegex(debugger.DebugError, "no debugger"):
                self.manager.start(old, [{"name": "main.dk", "content": ""}], "", {}, "test")
        res = self.manager.start(self.t, [{"name": "main.dk", "content": 'fun main() = {\n    var x: i64 = "a";\n}\n'}],
                                 "", {}, "test")
        self.assertFalse(res["compile"]["ok"])
        self.assertIsNone(res["debug"])
        self.assertEqual(res["diagnostics"][0]["line"], 2)


@unittest.skipUnless(REGISTRY.all(), "no Duckling toolchain installed")
class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = tempfile.mkdtemp(prefix="dpg-state-", dir="/var/tmp")
        app = App(cls.state, WORK, slots=2, rate_per_minute=0)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.state, ignore_errors=True)

    def call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def test_toolchains_and_examples(self):
        status, data = self.call("/api/toolchains")
        self.assertEqual(status, 200)
        versions = [t["version"] for t in data["toolchains"]]
        self.assertIn(data["default"], versions)
        for v in versions:
            status, ex = self.call(f"/api/examples?version={v}")
            self.assertEqual(status, 200)
            self.assertTrue(ex["examples"], v)

    def test_every_installed_version_runs_its_first_example(self):
        for t in REGISTRY.all():
            status, ex = self.call(f"/api/examples?version={t.version}")
            first = next(e for e in ex["examples"] if e.get("mode", "run") == "run")
            status, res = self.call("/api/run", {"version": t.version, "files": first["files"], "stdin": first["stdin"]})
            self.assertEqual(status, 200, res)
            self.assertTrue(res["compile"]["ok"], (t.version, res["compile"]))

    def test_compare_and_share(self):
        files = example("0.3", "modules") if installed("0.3") else example("0.1", "factorial")
        status, data = self.call("/api/compare", {"files": files, "stdin": "3"})
        self.assertEqual(status, 200)
        self.assertEqual(len(data["results"]), len(REGISTRY.all()))
        version = REGISTRY.default().version
        files = self.call(f"/api/examples?version={version}")[1]["examples"][0]["files"]
        status, shared = self.call("/api/share", {"version": version, "files": files, "stdin": "x"})
        self.assertEqual(status, 200)
        status, loaded = self.call(f"/api/share/{shared['id']}")
        self.assertEqual((loaded["version"], loaded["files"], loaded["stdin"]), (version, files, "x"))
        self.assertEqual(self.call("/api/share/doesnotexist")[0], 404)

    def test_malformed_requests_are_400_not_500(self):
        version = REGISTRY.default().version
        ok_file = {"name": "main.dk", "content": ""}
        bodies = [
            {"version": version, "files": ["not-an-object"]},
            {"version": version, "files": "main.dk"},
            {"version": version, "files": {"name": "main.dk", "content": ""}},
            {"version": version, "files": [ok_file], "stdin": ["x"]},
            {"version": version, "files": [ok_file], "mode": ["run"]},
            {"version": version, "files": [ok_file], "mode": "ir", "ir": {"x": 1}},
            {"version": ["0.3"], "files": [ok_file]},
            {"version": {"v": 1}, "files": [ok_file]},
        ]
        for path in ("/api/run", "/api/share"):
            for body in bodies:
                status, data = self.call(path, body)
                self.assertEqual(status, 400, (path, body, data))
                self.assertIn("error", data)
        status, data = self.call("/api/compare", {"versions": [["0.3"]], "files": [ok_file]})
        self.assertEqual(status, 200)
        self.assertIn("error", data["results"][0])

    @unittest.skipUnless(REGISTRY.get("0.3") is not None and debugger.debuggable(REGISTRY.get("0.3")),
                         "Duckling 0.3 debugger not installed")
    def test_debugger_endpoints(self):
        status, data = self.call("/api/toolchains")
        flags = {t["version"]: t["language"]["debug"] for t in data["toolchains"]}
        self.assertTrue(flags["0.3"])
        files = [{"name": "main.dk", "content": DEBUG_SRC}]
        status, res = self.call("/api/debug/start", {"version": "0.3", "files": files, "stdin": "Ada\n2\n",
                                                     "breakpoints": {"main.dk": [21]}})
        self.assertEqual(status, 200, res)
        sid = res["debug"]["session"]
        self.assertEqual(res["debug"]["state"], "paused")
        status, snap = self.call("/api/debug/action", {"session": sid, "action": "continue"})
        self.assertEqual((status, snap["state"], snap["location"]["line"]), (200, "paused", 21))
        status, snap = self.call("/api/debug/state", {"session": sid, "frame": 0, "temps": True})
        self.assertTrue(any(v["temp"] for v in snap["variables"]))
        self.assertEqual(self.call("/api/debug/action", {"session": sid, "action": "jump"})[0], 400)
        self.assertEqual(self.call("/api/debug/action", {"session": sid, "action": "stop"})[0], 200)
        self.assertEqual(self.call("/api/debug/state", {"session": sid})[0], 400)
        self.assertEqual(self.call("/api/debug/start", {"version": "0.3", "files": files, "breakpoints": [1]})[0], 400)

    def test_server_header_hides_python_version(self):
        with urllib.request.urlopen(self.base + "/api/health") as resp:
            self.assertEqual(resp.headers["Server"], "DucklingPlayground")

    def test_errors(self):
        self.assertEqual(self.call("/api/run", {"version": "9.9", "files": []})[0], 400)
        self.assertEqual(self.call("/api/run", {"version": "default", "files": [{"name": "../a.dk", "content": ""}]})[0], 400)
        with urllib.request.urlopen(self.base + "/") as resp:
            self.assertIn(b"Duckling Playground", resp.read())
        self.assertEqual(self.call("/static/../playground/server.py")[0], 404)


if __name__ == "__main__":
    unittest.main()
