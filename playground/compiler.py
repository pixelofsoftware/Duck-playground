"""One playground request: write the student's files, compile with the chosen compiler version,
run the program, collect output, diagnostics and IR."""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
from typing import List, Optional

from . import drivers, sandbox
from .toolchains import Toolchain

FILENAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}\.(dk|dks|dmf)$")
MAX_FILES = 16
MAX_SOURCE_BYTES = 128 * 1024
MAX_STDIN_BYTES = 64 * 1024

COMPILE_LIMITS = sandbox.Limits(wall_seconds=30, cpu_seconds=30, memory_mb=2048, file_size_mb=256,
                                output_bytes=256 * 1024)
RUN_LIMITS = sandbox.Limits(wall_seconds=5, cpu_seconds=5, memory_mb=512, file_size_mb=4,
                            output_bytes=64 * 1024)
IR_BYTES = 512 * 1024


class RequestError(ValueError):
    """A problem with the request itself (shown to the student, HTTP 400)."""


def validate(files: List[dict], stdin: str, mode: str, toolchain: Toolchain, ir: Optional[str] = None) -> None:
    driver = toolchain.driver
    if not isinstance(mode, str) or mode not in driver.describe()["modes"]:
        raise RequestError(f"Duckling {toolchain.version} does not support mode '{mode}'.")
    if mode == "ir" and (not isinstance(ir, str) or ir not in driver.ir_kinds):
        raise RequestError(f"Duckling {toolchain.version} can show: {', '.join(driver.ir_kinds)}.")
    if not isinstance(stdin, str):
        raise RequestError("Standard input must be text.")
    if not files:
        raise RequestError("No source files.")
    if not isinstance(files, list):
        raise RequestError("'files' must be a list of {name, content} objects.")
    if len(files) > MAX_FILES:
        raise RequestError(f"At most {MAX_FILES} files.")
    total = 0
    names = set()
    for f in files:
        if not isinstance(f, dict):
            raise RequestError("Each file must be an object with 'name' and 'content'.")
        name, content = f.get("name"), f.get("content")
        if not isinstance(name, str) or not isinstance(content, str) or not FILENAME.match(name):
            raise RequestError(f"Invalid file name {name!r}: use letters, digits and _, "
                               f"ending in .dk, .dks or .dmf.")
        if name in names:
            raise RequestError(f"Duplicate file {name}.")
        names.add(name)
        total += len(content.encode("utf-8"))
    if total > MAX_SOURCE_BYTES:
        raise RequestError(f"Sources are larger than {MAX_SOURCE_BYTES // 1024} KiB.")
    if len(stdin.encode("utf-8")) > MAX_STDIN_BYTES:
        raise RequestError(f"Standard input is larger than {MAX_STDIN_BYTES // 1024} KiB.")
    if mode == "script":
        entry = driver.package + driver.script_ext
        if entry not in names:
            raise RequestError(f"Script mode runs {entry}; add a file with that name.")
    else:
        if driver.entry not in names:
            raise RequestError(f"Duckling {toolchain.version} needs a root module named {driver.entry} "
                               f"(this version uses {driver.source_ext} files).")
        wrong = [n for n in names if not n.endswith(driver.source_ext)]
        if wrong:
            raise RequestError(f"Duckling {toolchain.version} compiles {driver.source_ext} files; "
                               f"rename or remove: {', '.join(sorted(wrong))}.")


class StdCache:
    """Per-version cache of the compiled core and standard libraries (cuts compile time ~4x)."""

    def __init__(self, base: str):
        self.base = base
        self._probe_set = False

    def _use_as_probe(self, target: str) -> None:
        """The warm-up builds a real (empty) Duckling program: the best test for the memory cap."""
        exe = _probe_from(target)
        if exe and not self._probe_set:
            os.chmod(exe, 0o755)
            sandbox.set_probe_program(exe)
            self._probe_set = True

    def path(self, toolchain: Toolchain) -> Optional[str]:
        driver = toolchain.driver
        if not driver.uses_std_cache:
            return None
        os.makedirs(self.base, exist_ok=True)
        target = os.path.join(self.base, "std", toolchain.version)
        marker = os.path.join(target, ".dpg-ready")
        if os.path.exists(marker):
            self._use_as_probe(target)
            return target
        with toolchain.std_lock:
            if os.path.exists(marker):
                return target
            job = tempfile.mkdtemp(prefix="dpg-warm-", dir=self.base)
            work, tmp = os.path.join(job, "src"), os.path.join(job, "tmp")
            try:
                os.makedirs(tmp)
                os.makedirs(os.path.join(work, driver.package))
                with open(os.path.join(work, driver.package, driver.entry), "w") as handle:
                    handle.write("fun main() = {\n}\n")
                shutil.rmtree(target, ignore_errors=True)
                os.makedirs(target)  # must exist up front, see execute()
                result = sandbox.run(driver.warmup_cmd(toolchain.duckc, target), work, COMPILE_LIMITS,
                                     env={"TMPDIR": tmp, "HOME": tmp}, isolate=False)  # trusted: only the shipped core/std sources
                if result.exit_code != 0 or not os.path.exists(os.path.join(target, "std.a")):
                    shutil.rmtree(target, ignore_errors=True)
                    return None  # compile without the cache; slower but correct
                for root, dirs, names in os.walk(target):
                    os.chmod(root, 0o755)
                    for n in names:
                        os.chmod(os.path.join(root, n), 0o755 if n.endswith(".exe") else 0o644)
                open(marker, "w").close()
                self._use_as_probe(target)
                return target
            finally:
                shutil.rmtree(job, ignore_errors=True)


def _probe_from(target: str) -> Optional[str]:
    exe = os.path.join(target, "package_llvm.exe")
    return exe if os.path.isfile(exe) else None


def _clean_paths(text: str, work: str, package_dir: str, toolchain: Optional[Toolchain] = None) -> str:
    prefixes = [package_dir + os.sep, work + os.sep, package_dir, work]
    if toolchain is not None:
        prefixes.insert(0, os.path.join(toolchain.path, "bin") + os.sep)
    for prefix in prefixes:
        text = text.replace(prefix, "")
    return text


def execute(toolchain: Toolchain, files: List[dict], stdin: str = "", mode: str = "run",
            ir: Optional[str] = None, opt: str = "0", std_cache: Optional[StdCache] = None,
            workdir_base: Optional[str] = None) -> dict:
    """Compile (and unless mode == 'ir', run). Returns a JSON-ready dict."""
    validate(files, stdin, mode, toolchain, ir)
    driver = toolchain.driver
    if opt not in driver.opt_levels:
        raise RequestError(f"Unknown optimisation level {opt!r}.")

    started = time.monotonic()
    cache = std_cache.path(toolchain) if std_cache else None
    job = sandbox.make_workdir(workdir_base)
    # Duckling 0.1-0.3 crash ("Cannot join absolute path", "Path is not a physical file") when
    # the working directory lies inside $TMPDIR, so sources and temporary files are siblings.
    work = os.path.join(job, "src")
    tmp = os.path.join(job, "tmp")
    env = {"TMPDIR": tmp, "HOME": tmp}
    pkg = driver.package_dir(work)
    try:
        os.makedirs(tmp)
        os.makedirs(pkg)
        # Create the artifact directory up front: some duckc versions panic when it is missing.
        os.makedirs(os.path.join(work, "out"))
        for f in files:
            target = pkg if mode != "script" else work
            with open(os.path.join(target, f["name"]), "w", encoding="utf-8") as handle:
                handle.write(f["content"])
        sandbox.give_to_sandbox(job)

        response = {"version": toolchain.version, "compiler": toolchain.version_text, "mode": mode,
                    "compile": None, "run": None, "ir": None, "diagnostics": []}

        if mode == "script":
            res = sandbox.run(driver.script_cmd(toolchain.duckc, cache), work, COMPILE_LIMITS, stdin=stdin,
                              env=env)
            progress, stdout = drivers.split_progress(res.stdout)
            log, stderr = drivers.split_progress(_clean_paths(res.stderr, work, pkg, toolchain))
            run = res.to_json()
            run.update(stdout=stdout + ("\n" if res.stdout.endswith("\n") and stdout else ""), stderr=stderr)
            response["run"] = run
            response["diagnostics"] = drivers.parse_diagnostics(stderr + "\n" + stdout)
            response["compile"] = {"ok": not response["diagnostics"], "log": progress + log}
        else:
            res = sandbox.run(driver.compile_cmd(toolchain.duckc, opt, cache, ir if mode == "ir" else None),
                              work, COMPILE_LIMITS, env=env)
            out = _clean_paths(res.stdout, work, pkg, toolchain)
            err = _clean_paths(res.stderr, work, pkg, toolchain)
            progress, out_rest = drivers.split_progress(out)
            progress2, err_rest = drivers.split_progress(err)
            exe = driver.executable(work)
            ok = res.exit_code == 0 and (mode == "ir" or os.path.exists(exe))
            messages = err_rest if mode == "ir" else "\n".join(x for x in (out_rest, err_rest) if x.strip())
            response["compile"] = {
                "ok": ok, "exit_code": res.exit_code, "signal": res.signal, "timed_out": res.timed_out,
                "duration": res.duration, "output": messages.strip("\n"),
                "log": "\n".join(x for x in (progress, progress2) if x),
            }
            response["diagnostics"] = drivers.parse_diagnostics(messages)
            if not ok and res.timed_out:
                response["compile"]["output"] += "\nCompilation took too long and was stopped."
            if mode == "ir" and res.exit_code == 0:
                text = driver.collect_ir(work, ir, out)
                response["ir"] = text[:IR_BYTES] + ("\n... (truncated)" if len(text) > IR_BYTES else "")
            elif ok:
                response["run"] = sandbox.run([exe], work, RUN_LIMITS, stdin=stdin, env=env).to_json()
        response["duration"] = round(time.monotonic() - started, 3)
        return response
    finally:
        sandbox.remove_workdir(job)


class Gate:
    """Bounds how many compilations run at once (the rest wait in line)."""

    def __init__(self, slots: int):
        self.sem = threading.BoundedSemaphore(max(1, slots))

    def __enter__(self):
        if not self.sem.acquire(timeout=60):
            raise RequestError("The playground is busy, please try again in a moment.")
        return self

    def __exit__(self, *exc):
        self.sem.release()
