"""Running untrusted processes: the compiler (Duckling evaluates code at compile time on its VM)
and the compiled student program.

Layers of isolation, applied whenever the host allows them:
  * a fresh working directory per request, removed afterwards;
  * no network: a new network namespace (``unshare -n``);
  * an unprivileged user (``nobody``) when the server runs as root;
  * resource limits: CPU seconds, address space, file size, open files, processes;
  * a wall-clock timeout that kills the whole process group;
  * stdout/stderr go to files capped by RLIMIT_FSIZE and are read back truncated.

For a public deployment also run the whole server in a container (see deploy/Dockerfile).
"""
from __future__ import annotations

import dataclasses
import os
import pwd
import resource
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Optional, Sequence


@dataclasses.dataclass
class Limits:
    wall_seconds: float = 10.0
    cpu_seconds: int = 10
    memory_mb: int = 512
    file_size_mb: int = 16
    open_files: int = 256
    processes: int = 256
    output_bytes: int = 64 * 1024


@dataclasses.dataclass
class Result:
    exit_code: Optional[int]
    signal: Optional[str]
    stdout: str
    stderr: str
    duration: float
    timed_out: bool = False
    truncated: bool = False

    def to_json(self) -> dict:
        return dataclasses.asdict(self)


def _detect() -> dict:
    caps = {"root": os.geteuid() == 0, "unshare": shutil.which("unshare"), "nobody": None}
    try:
        user = pwd.getpwnam("nobody")
        caps["nobody"] = (user.pw_uid, user.pw_gid)
    except KeyError:
        pass
    caps["netns"] = False
    if caps["unshare"]:
        probe = [caps["unshare"], "-n"] + ([] if caps["root"] else ["-r"]) + ["true"]
        try:
            caps["netns"] = subprocess.run(probe, capture_output=True, timeout=5).returncode == 0
        except Exception:
            caps["netns"] = False
    return caps


CAPS = _detect()


def describe() -> dict:
    return {
        "memory_limit": memory_mode(512),
        "emulated_x86_64": EMULATED,
        "network_isolated": bool(CAPS["netns"]),
        "unprivileged_user": bool(CAPS["root"] and CAPS["nobody"]),
    }


def make_workdir(base: Optional[str] = None) -> str:
    path = tempfile.mkdtemp(prefix="dpg-", dir=base)
    if CAPS["root"] and CAPS["nobody"]:
        os.chown(path, *CAPS["nobody"])
    os.chmod(path, 0o770 if CAPS["root"] else 0o700)
    return path


def give_to_sandbox(path: str) -> None:
    """Let the sandbox user write everything below ``path`` (files written by the server)."""
    if not (CAPS["root"] and CAPS["nobody"]):
        return
    uid, gid = CAPS["nobody"]
    for root, dirs, files in os.walk(path):
        os.chown(root, uid, gid)
        for name in files:
            os.chown(os.path.join(root, name), uid, gid)


def remove_workdir(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


def _wrap(cmd: Sequence[str], isolate: bool) -> list:
    prefix: list = []
    if not isolate:
        return list(cmd)
    if CAPS["netns"]:
        prefix = [CAPS["unshare"], "-n"]
        if CAPS["root"]:
            if CAPS["nobody"]:
                uid, gid = CAPS["nobody"]
                prefix += ["--setgid", str(gid), "--setuid", str(uid)]
        else:
            prefix += ["-r"]
        prefix.append("--")
    elif CAPS["root"] and CAPS["nobody"] and shutil.which("setpriv"):
        uid, gid = CAPS["nobody"]
        prefix = ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--"]
    return prefix + list(cmd)


# How memory is capped. RLIMIT_AS (address space) is the strictest, but x86-64 emulation (Rosetta in
# Docker Desktop on Apple Silicon, QEMU) reserves huge address ranges up front, so under RLIMIT_AS
# programs die with "rosetta error: mmap_anonymous_rw mmap failed" (SIGTRAP). RLIMIT_DATA counts only
# writable private memory and may work there; if not, the container's own memory limit (compose.yaml)
# is what bounds programs. Three safeguards pick the mode:
#   1. emulation is detected (an x86-64 process that sees an ARM /proc/cpuinfo) and RLIMIT_AS skipped;
#   2. each cap is tried on a probe program, ideally a real Duckling program, through the sandbox;
#   3. a run that still fails with an emulator error downgrades the mode and is run again.
MEMORY_MODES = ("as", "data", "none")
EMULATOR_ERRORS = ("rosetta error", "qemu: uncaught target signal", "qemu: unhandled")
_probe_program = shutil.which("true") or "/bin/true"
_memory_modes: dict = {}
_memory_lock = __import__("threading").Lock()


def _detect_emulation() -> bool:
    import platform
    if platform.machine().lower() not in ("x86_64", "amd64"):
        return False
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as handle:
            cpuinfo = handle.read()
    except OSError:
        cpuinfo = ""
    if "vendor_id" not in cpuinfo and ("CPU implementer" in cpuinfo or "Features" in cpuinfo):
        return True               # x86-64 code on an ARM CPU: Rosetta or QEMU
    try:
        with open("/proc/self/maps", encoding="utf-8", errors="replace") as handle:
            return "rosetta" in handle.read().lower()
    except OSError:
        return False


EMULATED = _detect_emulation()
_emulation_failures = 0


def _set_memory(mode: str, size: int) -> None:
    if mode == "as":
        resource.setrlimit(resource.RLIMIT_AS, (size, size))
    elif mode == "data":
        resource.setrlimit(resource.RLIMIT_DATA, (size, size))


def set_probe_program(path: str) -> None:
    """Probe memory caps with this program from now on (a real Duckling program is the best test)."""
    global _probe_program
    if os.access(path, os.X_OK) and path != _probe_program:
        with _memory_lock:
            _probe_program = path
            _memory_modes.clear()     # decide again with the better probe


def _probe_memory(mode: str, size: int) -> bool:
    try:
        res = subprocess.run(_wrap([_probe_program], True), cwd="/", preexec_fn=lambda: _set_memory(mode, size),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                             timeout=30)
        # Judge by "killed?" and "emulator error?", not by the exit code: a Duckling 0.2 program
        # with an empty main() exits with an arbitrary status. unshare reports a signal as 128+n.
        killed = res.returncode < 0 or res.returncode > 128
        return not killed and not is_emulator_failure(res.stderr.decode("utf-8", "replace"))
    except Exception:
        return False


def _log(message: str) -> None:
    import sys
    print(f"sandbox: {message}", file=sys.stderr, flush=True)


def memory_mode(memory_mb: int) -> str:
    """The memory cap that works on this machine for a limit of memory_mb (cached)."""
    forced = os.environ.get("DPG_MEMORY_LIMIT", "").strip().lower()
    if forced in MEMORY_MODES:
        return forced
    with _memory_lock:
        if memory_mb not in _memory_modes:
            size = memory_mb * 1024 * 1024
            candidates = ("data",) if (EMULATED or _emulation_failures) else ("as", "data")
            _memory_modes[memory_mb] = next((m for m in candidates if _probe_memory(m, size)), "none")
            if _memory_modes[memory_mb] != "as":
                _log(f"memory cap for {memory_mb} MiB: {_memory_modes[memory_mb]} "
                     f"(emulated x86-64: {EMULATED}, probe: {_probe_program})")
        return _memory_modes[memory_mb]


def is_emulator_failure(text: str) -> bool:
    low = (text or "").lower()
    return any(e in low for e in EMULATOR_ERRORS)


def downgrade_memory(memory_mb: int, reason: str = "") -> bool:
    """A program failed under the current cap because of the emulator: use the next looser one.
    False if there is nothing looser (or the mode is forced)."""
    global _emulation_failures
    if os.environ.get("DPG_MEMORY_LIMIT", "").strip().lower() in MEMORY_MODES:
        return False
    current = memory_mode(memory_mb)
    if current == "none":
        return False
    with _memory_lock:
        _emulation_failures += 1
        nxt = MEMORY_MODES[MEMORY_MODES.index(current) + 1]
        _memory_modes[memory_mb] = nxt
        for mb, mode in list(_memory_modes.items()):
            if mode == "as":              # the emulator breaks RLIMIT_AS for every size
                _memory_modes[mb] = "data"
    _log(f"emulator failure under the '{current}' memory cap ({reason.strip()[:80]}); now using '{nxt}'")
    return True


def _preexec(limits: Limits):
    mode = memory_mode(limits.memory_mb)   # decided in the parent, before fork

    def apply() -> None:
        os.setsid()
        mb = 1024 * 1024
        resource.setrlimit(resource.RLIMIT_CPU, (limits.cpu_seconds, limits.cpu_seconds + 1))
        _set_memory(mode, limits.memory_mb * mb)
        resource.setrlimit(resource.RLIMIT_FSIZE, (limits.file_size_mb * mb, limits.file_size_mb * mb))
        resource.setrlimit(resource.RLIMIT_NOFILE, (limits.open_files, limits.open_files))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        if not CAPS["root"]:
            # Under root the limit would count every process of 'nobody' at once; there the
            # per-request concurrency semaphore and the CPU limit bound fork bombs instead.
            resource.setrlimit(resource.RLIMIT_NPROC, (limits.processes, limits.processes))
    return apply


def _read(path: str, limit: int) -> tuple:
    try:
        with open(path, "rb") as handle:
            data = handle.read(limit + 1)
    except FileNotFoundError:
        return "", False
    truncated = len(data) > limit
    return data[:limit].decode("utf-8", errors="replace"), truncated


def run(cmd: Sequence[str], cwd: str, limits: Limits, stdin: str = "", env: Optional[dict] = None,
        isolate: bool = True) -> Result:
    """Run ``cmd`` in ``cwd``. ``isolate=False`` is only for trusted commands (warming the
    standard library cache): no namespace, no user switch, limits still apply.
    A run killed by the x86-64 emulator because of the memory cap is repeated with a looser cap."""
    for _ in range(len(MEMORY_MODES)):
        result = _run_once(cmd, cwd, limits, stdin, env, isolate)
        if not (is_emulator_failure(result.stderr) and downgrade_memory(limits.memory_mb, result.stderr)):
            return result
    return result


def _run_once(cmd: Sequence[str], cwd: str, limits: Limits, stdin: str, env: Optional[dict],
              isolate: bool) -> Result:
    out_path = os.path.join(cwd, ".stdout")
    err_path = os.path.join(cwd, ".stderr")
    in_path = os.path.join(cwd, ".stdin")
    with open(in_path, "w", encoding="utf-8") as handle:
        handle.write(stdin)
    base_env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": cwd, "LANG": "C.UTF-8", "TMPDIR": cwd}
    base_env.update(env or {})
    start = time.monotonic()
    timed_out = False
    with open(in_path, "rb") as fin, open(out_path, "wb") as fout, open(err_path, "wb") as ferr:
        if isolate and CAPS["root"] and CAPS["nobody"]:
            for path in (out_path, err_path):
                os.chown(path, *CAPS["nobody"])
        proc = subprocess.Popen(_wrap(cmd, isolate), cwd=cwd, stdin=fin, stdout=fout, stderr=ferr,
                                env=base_env, preexec_fn=_preexec(limits), close_fds=True)
        try:
            proc.wait(timeout=limits.wall_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    duration = time.monotonic() - start
    stdout, t1 = _read(out_path, limits.output_bytes)
    stderr, t2 = _read(err_path, limits.output_bytes)
    code = proc.returncode
    sig = None
    if code is not None and code < 0:
        sig = signal.Signals(-code).name if -code in signal.Signals._value2member_map_ else str(-code)
        code = None
    elif code is not None and code > 128 and timed_out is False and code - 128 in (5, 6, 9, 11, 24, 25):
        # A shell-style status from unshare when the child died of a signal.
        sig = signal.Signals(code - 128).name
    if sig == "SIGXCPU" or (timed_out and sig is None):
        timed_out = True
    for path in (out_path, err_path, in_path):
        try:
            os.unlink(path)
        except OSError:
            pass
    return Result(exit_code=code, signal=sig, stdout=stdout, stderr=stderr, duration=round(duration, 3),
                  timed_out=timed_out, truncated=t1 or t2)


def popen(cmd: Sequence[str], cwd: str, limits: Limits, env: Optional[dict] = None) -> subprocess.Popen:
    """Start a long-lived sandboxed process with stdin/stdout pipes (the debug adapter).

    The same isolation as run() applies (namespace, user, rlimits); the caller enforces wall-clock
    limits and must call kill() when done. stderr is discarded."""
    base_env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": cwd, "LANG": "C.UTF-8", "TMPDIR": cwd}
    base_env.update(env or {})
    return subprocess.Popen(_wrap(cmd, True), cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=base_env, preexec_fn=_preexec(limits),
                            close_fds=True, bufsize=0)


def kill(proc: subprocess.Popen) -> None:
    """Kill a process started by popen() together with everything it started."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    for pipe in (proc.stdin, proc.stdout):
        try:
            if pipe:
                pipe.close()
        except OSError:
            pass
