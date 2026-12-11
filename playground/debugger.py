"""Step-through debugging of student programs on the Duckling VM.

Duckling 0.3+ ships ``VM_tc debug_adapter``, a debugger for programs compiled to DVM bytecode that
speaks the Debug Adapter Protocol (DAP) over stdin/stdout. For every debug session the playground

  1. compiles the student's package with ``duckc compile_package --dvm-backend`` (plus a text dump
     of the bytecode, used for naming variables, see below),
  2. starts ``VM_tc debug_adapter`` in the sandbox (no network, unprivileged user, CPU and memory
     limits) and talks DAP to it,
  3. turns what the adapter reports into something a student can read.

What the 0.3 adapter supports: line breakpoints, continue, pause, single step ("next", which steps
into calls), the call stack and the values of locals. It reports variables by VM slot (``var0``,
``arg0``), functions and types by their mangled names, class fields as ``_0, _1`` and lists as their
internal table, and mixes its own status lines into the program's output. This module

  * names locals: the debug info (``*.di.json``) maps an *instruction offset* to a source variable
    name; the bytecode dump shows which slot the instruction at that offset declares;
  * names parameters (``arg<i>`` -> parameter i), functions and types (demangling);
  * names class fields from the class declarations in the student's sources;
  * shows ``List[T]`` as ``[a, b, c]`` and ``String`` as text;
  * hides compiler temporaries (still available on request);
  * separates program output from the adapter's status lines.

HTTP clients drive a session with start / action / state requests (see server.py); the session
keeps running between requests and is reaped when idle.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from typing import Dict, List, Optional

from . import compiler, drivers, sandbox
from .toolchains import Toolchain

ADAPTER_LIMITS = sandbox.Limits(wall_seconds=0, cpu_seconds=60, memory_mb=1024, file_size_mb=4)
COMPILE_LIMITS = compiler.COMPILE_LIMITS
IDLE_SECONDS = 180          # a session nobody talks to for this long is closed
MAX_AGE_SECONDS = 15 * 60   # hard limit for one session
OUTPUT_BYTES = 64 * 1024
MAX_NODES = 400             # variables per snapshot (all frames' trees together)
MAX_DEPTH = 5
INPUT_SETTLE_SECONDS = 0.4
SINGLE_STEPS = 200          # single steps tried before switching to temporary breakpoints
STATUS_LINE = re.compile(r"^(Running|Paused|Sleeping|ExecutionCompleted|VM returned: \[-?\d+\])\n?$")
TEMP_NAME = re.compile(r"^[a-z_]+\d+(_\d+)?$")   # compiler-made slots: var3, call_arg0_4, addr_of15, ...
TYPE_CODES = {"iq": "i64", "jq": "u64", "ip": "i32", "jp": "u32", "is": "i16", "js": "u16",
              "ia": "i8", "ja": "u8", "d": "f64", "f": "f32", "b": "bool", "c": "char", "Sc": "str"}


class DebugError(compiler.RequestError):
    pass


def debuggable(toolchain: Toolchain) -> bool:
    return toolchain.driver.name == "dk-package" and os.access(os.path.join(toolchain.path, "bin", "VM_tc"), os.X_OK)


# ---------------------------------------------------------------- names
def _segments(s: str, i: int) -> tuple:
    """Length-prefixed identifiers starting at s[i] ("4core10containers" -> [core, containers])."""
    parts = []
    while i < len(s) and s[i].isdigit():
        j = i
        while j < len(s) and s[j].isdigit():
            j += 1
        n = int(s[i:j])
        parts.append(s[j:j + n])
        i = j + n
    return parts, i


def _type_code(s: str, i: int) -> tuple:
    """One mangled type at s[i]: primitive code or a nested _Q_C... class."""
    for code in sorted(TYPE_CODES, key=len, reverse=True):
        if s.startswith(code, i):
            return TYPE_CODES[code], i + len(code)
    if s.startswith("_Q_C", i):
        name, end = _class_name(s, i)
        return name, end
    return None, i


def _class_name(s: str, i: int = 0) -> tuple:
    """'_Q_CP4core4core10containersG4ListItiqE' -> ('List[i64]', end)."""
    if not s.startswith("_Q_CP", i):
        return s, len(s)
    _, i = _segments(s, i + 5)
    if i >= len(s) or s[i] != "G":
        return s, len(s)
    names, i = _segments(s, i + 1)
    name = names[0] if names else s
    if s.startswith("It", i):  # template arguments
        args, i = [], i + 2
        while i < len(s) and s[i] != "E":
            arg, i2 = _type_code(s, i)
            if arg is None or i2 == i:
                break
            args.append(arg)
            i = i2
        i += 1
        if args:
            name += "[" + ", ".join(args) + "]"
    if s.startswith("E", i):
        i += 1
    return name, i


def pretty_type(t: str) -> str:
    t = t or ""
    if t.startswith("ptr_"):
        inner = pretty_type(t[4:])
        return "&" + inner
    if t.startswith("dyntable_"):
        return "table of " + pretty_type(t[len("dyntable_"):])
    if t.startswith("_Q_C"):
        return _class_name(t)[0]
    return t


def pretty_function(mangled: str) -> str:
    """Readable function name from a mangled one:
    '_Q_P4main4mainG6squareFiqiqE1vE'            -> 'square'
    '_Q_P4main4main8geometryG5dist2...'          -> 'geometry.dist2'
    '_Q_P4core4core8builtinsG17builtin_input_i64' -> 'core.builtins.builtin_input_i64'
    '_Q_P4core4core10containersN4ListItiqE4push'  -> 'core.containers.List.push'
    '_Q_HtoStringNF...'                           -> 'toString'"""
    if mangled.startswith("_Q_H"):
        m = re.match(r"_Q_H([A-Za-z_]\w*?)N", mangled)
        return m.group(1) if m else mangled
    if not mangled.startswith("_Q_P"):
        return mangled
    path, i = _segments(mangled, 4)
    if not path or i >= len(mangled):
        return mangled
    modules = path[1:]
    if modules and modules[0] == path[0] and path[0] == "main":
        modules = modules[1:]                     # the student's package: no prefix for main.dk
    if modules == [path[0]]:
        modules = []
    if mangled[i] == "G":
        names, _ = _segments(mangled, i + 1)
        return ".".join(modules + names[:1]) if names else mangled
    if mangled[i] == "N":                          # method: N <Class> [template] <method>
        cls, j = _segments(mangled, i + 1)
        if mangled.startswith("I", j):
            depth = 0
            while j < len(mangled):
                if mangled[j] == "I":
                    depth += 1
                elif mangled[j] == "E":
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
                j += 1
        method, _ = _segments(mangled, j)
        if cls and method:
            return ".".join(modules + [cls[0], method[0]])
    return mangled


def parse_bytecode_dump(text: str) -> Dict[str, List[str]]:
    """Function name -> its instructions (labels count, comments do not), from `--dump-ir dbc`."""
    functions: Dict[str, List[str]] = {}
    current = None
    for line in text.splitlines():
        head = re.match(r"^function (\S+) ", line)
        if head:
            current = functions.setdefault(head.group(1), [])
            continue
        if current is None:
            continue
        stripped = line.strip()
        if stripped == "}":
            current = None
        elif stripped and not stripped.startswith("#"):
            current.append(stripped)
    return functions


def function_lines(debug_info: dict, pkg: str) -> Dict[str, Dict[str, set]]:
    """Function -> {file (relative to the package): source lines that have code}."""
    result: Dict[str, Dict[str, set]] = {}
    for fname, meta in (debug_info.get("functions") or {}).items():
        for _, info in meta.get("instr_offsets_to_metadata") or []:
            pos = ((info or {}).get("position") or {}).get("value") or {}
            path, line = pos.get("file_path", ""), pos.get("start_line")
            if path.startswith(pkg + os.sep) and isinstance(line, int):
                result.setdefault(fname, {}).setdefault(os.path.relpath(path, pkg), set()).add(line)
    return result


def prologue_info(debug_info: dict, bytecode: Dict[str, List[str]], pkg: str) -> Dict[str, dict]:
    """Duckling 0.3 declares every named local at function entry (a run of init instructions right
    after the first label), and tags each with its declaration's source position. The VM debugger
    therefore reports later declaration lines while a function starts, and resolves breakpoints on
    a function's first lines to these instructions. Function -> {slots, positions} of that prologue."""
    result: Dict[str, dict] = {}
    for fname, meta in (debug_info.get("functions") or {}).items():
        code = bytecode.get(fname, [])
        run = set()
        for offset in range(1, len(code)):
            if not code[offset].startswith("init_"):
                break
            run.add(offset)
        slots, positions = [], set()
        for offset, info in meta.get("instr_offsets_to_variable_init") or []:
            if offset not in run:
                continue
            m = re.match(r"^init_\w+\s+(\w+),", code[offset])
            pos = ((info or {}).get("position") or {}).get("value") or {}
            if m and pos.get("file_path", "").startswith(pkg + os.sep):
                slots.append(m.group(1))
                positions.add((os.path.relpath(pos["file_path"], pkg), pos.get("start_line"), pos.get("start_column")))
        if slots:
            result[fname] = {"slots": slots, "positions": positions}
    return result


def build_name_map(debug_info: dict, bytecode: Dict[str, List[str]]) -> Dict[str, Dict[str, str]]:
    """Function -> {VM slot: source name} for parameters (arg<i>) and named locals."""
    result: Dict[str, Dict[str, str]] = {}
    for fname, meta in (debug_info.get("functions") or {}).items():
        names: Dict[str, str] = {}
        for index, info in meta.get("parameter_indexes_to_metadata") or []:
            if info.get("name"):
                names[f"arg{index}"] = info["name"]
        code = bytecode.get(fname, [])
        unresolved = []
        for offset, info in sorted(meta.get("instr_offsets_to_variable_init") or [], key=lambda x: x[0]):
            if not info.get("name"):
                continue
            match = re.match(r"^init_\w+\s+(\w+),", code[offset]) if offset < len(code) else None
            if match:
                names[match.group(1)] = info["name"]
            else:
                unresolved.append(info["name"])
        if unresolved and code:
            # Block-scoped locals (declared inside loops) are where the text dump and the real
            # bytecode disagree: the dump orders blocks differently, so their offsets do not match.
            # Duckling numbers named variables first, in declaration order (temporaries come after),
            # so they take the lowest-numbered slots that are not mapped yet.
            slots = {v for line in code for v in re.findall(r"\bvar\d+\b", line)}
            free = sorted((v for v in slots if v not in names), key=lambda v: int(v[3:]))
            for slot, name in zip(free, unresolved):
                names[slot] = name
        if names:
            result[fname] = names
    return result


CLASS_RE = re.compile(r"\bclass\s+([A-Za-z_]\w*)\s*\{")
FIELD_RE = re.compile(r"^([A-Za-z_]\w*)\s*:\s*[^;=()]+$")


def class_fields(sources: Dict[str, str]) -> Dict[str, List[str]]:
    """Class name -> field names in declaration order. Works on the class body with method bodies
    and comments removed, so one-line classes (`class P { x: i64; y: i64; }`) work too."""
    found: Dict[str, List[str]] = {}
    for text in sources.values():
        text = re.sub(r"#[^\n]*", "", text)
        for m in CLASS_RE.finditer(text):
            depth, i, body = 1, m.end(), []
            while i < len(text) and depth > 0:
                ch = text[i]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                elif depth == 1:
                    body.append(ch)
                i += 1
            fields = []
            for stmt in "".join(body).split(";"):
                stmt = " ".join(stmt.split())
                if stmt.startswith("fun ") or " fun " in f" {stmt} " and "=" in stmt:
                    continue
                fm = FIELD_RE.match(stmt)
                if fm:
                    fields.append(fm.group(1))
            found[m.group(1)] = fields
    return found


# ---------------------------------------------------------------- DAP connection
class Adapter:
    """DAP over the pipes of a sandboxed `VM_tc debug_adapter`."""

    def __init__(self, proc, on_event):
        self.proc = proc
        self.on_event = on_event
        self.seq = 1
        self.lock = threading.Lock()
        self.pending: Dict[int, dict] = {}
        self.cond = threading.Condition()
        self.alive = True
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        f = self.proc.stdout
        try:
            while True:
                header = b""
                while not header.endswith(b"\r\n\r\n"):
                    c = f.read(1)
                    if not c:
                        raise EOFError
                    header += c
                    if len(header) > 1024:
                        raise EOFError
                length = int(header.split(b"Content-Length:")[1].split(b"\r\n")[0])
                body = b""
                while len(body) < length:
                    chunk = f.read(length - len(body))
                    if not chunk:
                        raise EOFError
                    body += chunk
                msg = json.loads(body)
                if msg.get("type") == "response":
                    with self.cond:
                        self.pending[msg.get("request_seq")] = msg
                        self.cond.notify_all()
                elif msg.get("type") == "event":
                    self.on_event(msg)
        except Exception:
            pass
        with self.cond:
            self.alive = False
            self.cond.notify_all()
        self.on_event({"type": "event", "event": "adapter-exit"})

    def send(self, command: str, args: Optional[dict] = None) -> int:
        with self.lock:
            seq = self.seq
            self.seq += 1
            body = json.dumps({"seq": seq, "type": "request", "command": command,
                               "arguments": args or {}}).encode()
            try:
                self.proc.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
        return seq

    def wait(self, seq: int, timeout: float) -> Optional[dict]:
        end = time.monotonic() + timeout
        with self.cond:
            while seq not in self.pending:
                left = end - time.monotonic()
                if left <= 0 or not self.alive:
                    return self.pending.pop(seq, None)
                self.cond.wait(left)
            return self.pending.pop(seq)

    def request(self, command: str, args: Optional[dict] = None, timeout: float = 5) -> Optional[dict]:
        return self.wait(self.send(command, args), timeout)


# ---------------------------------------------------------------- session
class Session:
    def __init__(self, sid: str, client: str, toolchain: Toolchain, job: str, pkg: str,
                 sources: Dict[str, str], name_map: dict, lines: Optional[dict] = None,
                 prologue: Optional[dict] = None):
        self.id = sid
        self.client = client
        self.toolchain = toolchain
        self.job = job
        self.pkg = pkg
        self.sources = sources
        self.name_map = name_map
        self.lines = lines or {}
        self.prologue = prologue or {}
        self.fields = class_fields(sources)
        self.stepping = False          # a step-over/into/out worker is driving the program
        self.cancel_step = False
        self.stop_count = 0
        self.created = self.touched = time.monotonic()
        self.state = "starting"        # starting | running | paused | exited | error
        self.vm_status = ""            # last adapter status line: running / sleeping / paused / done
        self.vm_status_since = time.monotonic()
        self.exit_code: Optional[int] = None
        self.message = ""
        self.output = ""
        self.output_truncated = False
        self.breakpoints: Dict[str, Dict[int, dict]] = {}
        self.version = 0               # bumps on every state change (for long polling)
        self.cond = threading.Condition()
        self.action_lock = threading.Lock()
        self.adapter: Optional[Adapter] = None
        self.proc = None
        self.launch_seq: Optional[int] = None

    # -- events from the adapter (reader thread)
    def on_event(self, msg: dict) -> None:
        event, body = msg.get("event"), msg.get("body") or {}
        with self.cond:
            if event == "output":
                text = body.get("output", "")
                status = STATUS_LINE.match(text)
                if status:
                    word = status.group(1)
                    status_now = {"Running": "running", "Paused": "paused", "Sleeping": "sleeping"}.get(word, "done")
                    if status_now != self.vm_status:
                        self.vm_status, self.vm_status_since = status_now, time.monotonic()
                    if word.startswith("VM returned") and self.exit_code is None:
                        self.exit_code = int(re.search(r"-?\d+", word).group())
                else:
                    self._append_output(text)
            elif event == "stopped":
                self.stop_count += 1
                if not self.stepping:
                    self.state = "paused"
            elif event == "exited":
                self.exit_code = body.get("exitCode", self.exit_code)
            elif event == "terminated":
                if self.state != "error":
                    self.state = "exited"
            elif event == "breakpoint":
                bp = body.get("breakpoint") or {}
                for per_file in self.breakpoints.values():
                    if bp.get("line") in per_file and not per_file[bp["line"]].get("final"):
                        per_file[bp["line"]] = {"line": bp["line"], "verified": bool(bp.get("verified")),
                                                "message": _short_bp_message(bp.get("message")), "final": True}
                        break
            elif event == "adapter-exit":
                if self.state not in ("exited", "error"):
                    self.state = "exited" if self.vm_status == "done" else "error"
                    if self.state == "error":
                        self.message = ("The debugger stopped unexpectedly (time or memory limit, "
                                        "or a crash of the Duckling VM).")
            self.version += 1
            self.cond.notify_all()

    def _append_output(self, text: str) -> None:
        if len(self.output) + len(text) > OUTPUT_BYTES:
            text = text[: max(0, OUTPUT_BYTES - len(self.output))]
            self.output_truncated = True
        self.output += text

    # -- lifecycle
    def start(self, breakpoints: Dict[str, List[int]], stdin: str) -> None:
        env = {"TMPDIR": os.path.join(self.job, "tmp"), "HOME": os.path.join(self.job, "tmp")}
        vm = os.path.join(self.toolchain.path, "bin", "VM_tc")
        self.proc = sandbox.popen([vm, "debug_adapter"], self.pkg, ADAPTER_LIMITS, env)
        self.adapter = Adapter(self.proc, self.on_event)
        a = self.adapter
        if not a.request("initialize", {"clientID": "duckling-playground", "adapterID": "duckling",
                                        "linesStartAt1": True, "columnsStartAt1": True}, timeout=10):
            raise DebugError("The Duckling debugger did not start.")
        for name, lines in breakpoints.items():
            self._set_breakpoints(name, lines)
        self.launch_seq = a.send("launch", {"program": os.path.join(self.pkg, "main.dk")})
        done = a.request("configurationDone", timeout=10)
        launch = a.wait(self.launch_seq, 10)
        if not done or not launch or not launch.get("success"):
            reason = (launch or {}).get("body", {}) or {}
            raise DebugError("The Duckling debugger could not load the program"
                             + (f": {reason.get('message')}" if isinstance(reason, dict) and reason.get("message") else "."))
        with self.cond:
            if self.state == "starting":
                self.state = "running"
            self.version += 1
        if stdin:
            a.request("evaluate", {"expression": stdin if stdin.endswith("\n") else stdin + "\n",
                                   "context": "repl"}, timeout=5)

    def close(self, remove_job: bool = True) -> None:
        try:
            if self.adapter and self.adapter.alive:
                self.adapter.send("disconnect", {"terminateDebuggee": True})
        except Exception:
            pass
        if self.proc is not None:
            sandbox.kill(self.proc)
        if remove_job:
            sandbox.remove_workdir(self.job)
        with self.cond:
            if self.state not in ("exited", "error"):
                self.state = "exited"
                self.message = self.message or "Debugging stopped."
            self.version += 1
            self.cond.notify_all()

    # -- breakpoints
    def _set_breakpoints(self, name: str, lines: List[int]) -> None:
        if name not in self.sources:
            raise DebugError(f"No file {name} in this program.")
        lines = sorted({int(n) for n in lines if isinstance(n, int) and 0 < n <= 100000})[:200]
        resp = self.adapter.request("setBreakpoints", {"source": {"path": os.path.join(self.pkg, name)},
                                                       "breakpoints": [{"line": n} for n in lines]}, timeout=5)
        reported = {b.get("line"): b for b in ((resp or {}).get("body") or {}).get("breakpoints", [])}
        with self.cond:
            current = {}
            for n in lines:
                b = reported.get(n, {})
                before_launch = b.get("message") == "Before launch"
                current[n] = {"line": n, "verified": bool(b.get("verified")),
                              "message": "" if before_launch else _short_bp_message(b.get("message")),
                              "final": not before_launch}
            self.breakpoints[name] = current
            self.version += 1

    # -- actions
    def action(self, name: str, body: dict) -> None:
        self.touched = time.monotonic()
        a = self.adapter
        if a is None or not a.alive:
            if name == "stop":
                return
            raise DebugError("This debugging session has ended. Start a new one.")
        if name == "pause" and self.stepping:
            self.cancel_step = True
            a.request("pause", {"threadId": 0})
            return
        if name in ("continue", "step_over", "step_into", "step_out", "next"):
            with self.cond:
                self.message = ""
        with self.action_lock:
            if name == "continue":
                self._require("paused")
                with self.cond:
                    self.state = "running"
                    self.version += 1
                a.request("continue", {"threadId": 0})
            elif name in ("step_over", "step_into", "step_out"):
                self._require("paused")
                with self.cond:
                    self.state, self.stepping, self.cancel_step = "running", True, False
                    self.version += 1
                threading.Thread(target=self._step_worker, args=(name,), daemon=True).start()
                return
            elif name == "next":
                self._require("paused")
                with self.cond:
                    self.state = "running"
                    self.version += 1
                resp = a.request("next", {"threadId": 0}, timeout=3)
                if resp and resp.get("success"):
                    time.sleep(0.05)  # an exit after the last step arrives as events
                    with self.cond:
                        if self.state == "running" and self.vm_status != "done":
                            self.state = "paused"   # the 0.3 adapter sends no 'stopped' after a step
                        self.version += 1
                        self.cond.notify_all()
            elif name == "pause":
                if self.stepping:
                    self.cancel_step = True
                if self.state == "running":
                    a.request("pause", {"threadId": 0})
            elif name == "input":
                text = body.get("text")
                if not isinstance(text, str) or len(text) > compiler.MAX_STDIN_BYTES:
                    raise DebugError("Input must be text (at most 64 KiB).")
                a.request("evaluate", {"expression": text if text.endswith("\n") else text + "\n",
                                       "context": "repl"})
            elif name == "breakpoints":
                name_ = body.get("file")
                lines = body.get("lines")
                if not isinstance(name_, str) or not isinstance(lines, list):
                    raise DebugError("Breakpoints need 'file' and a list of 'lines'.")
                self._set_breakpoints(name_, lines)
            elif name == "stop":
                pass  # handled by the manager
            else:
                raise DebugError(f"Unknown debugger action {name!r}.")

    # -- stepping that stays in the student's code ("just my code")
    def _frames(self) -> List[dict]:
        resp = self.adapter.request("stackTrace", {"threadId": 0, "startFrame": 0, "levels": 200})
        frames = (((resp or {}).get("body") or {}).get("stackFrames") or []) if resp and resp.get("success") else []
        out = []
        for f in frames:
            if f.get("name") == "vm_start_function":
                continue
            path = ((f.get("source") or {}).get("path") or "")
            rel = os.path.relpath(path, self.pkg) if path.startswith(self.pkg + os.sep) else None
            out.append({"name": f.get("name"), "file": rel if rel in self.sources else None, "line": f.get("line"),
                        "column": f.get("column"), "id": f.get("id")})
        return out

    def _frame_slots(self, frame_id) -> Optional[set]:
        sc = self.adapter.request("scopes", {"frameId": frame_id})
        refs = [x.get("variablesReference") for x in (((sc or {}).get("body") or {}).get("scopes") or [])]
        if not refs:
            return None
        v = self.adapter.request("variables", {"variablesReference": refs[0]})
        if not v or not v.get("success"):
            return None
        return {x.get("name") for x in (v.get("body") or {}).get("variables") or []}

    def _in_prologue(self, frame: dict, slots: Optional[set] = None) -> bool:
        """True while the function is still declaring its locals (nothing of its body ran yet)."""
        info = self.prologue.get(frame.get("name") or "")
        if not info or not frame.get("file"):
            return False
        if (frame["file"], frame.get("line"), frame.get("column")) not in info["positions"]:
            return False
        if slots is None:
            slots = self._frame_slots(frame.get("id"))
        return slots is not None and any(slot not in slots for slot in info["slots"])

    def _first_line(self, frame: dict) -> bool:
        lines = (self.lines.get(frame.get("name") or "") or {}).get(frame.get("file") or "")
        return bool(lines) and frame.get("line") == min(lines)

    def _skipped_note(self, origin: dict, final: dict, same_function: bool) -> str:
        """Lines of the same function that ran without a stop (the 0.3 VM cannot stop on them)."""
        if not same_function or origin.get("name") != final.get("name") or origin.get("file") != final.get("file"):
            return ""
        lines = (self.lines.get(final.get("name") or "") or {}).get(final.get("file") or "") or set()
        skipped = sorted(l for l in lines if origin["line"] < l < final["line"])
        if not skipped:
            return ""
        what = f"line {skipped[0]}" if len(skipped) == 1 else f"lines {skipped[0]}–{skipped[-1]}"
        return (f"Duckling 0.3 cannot stop on {what} here, so {'it' if len(skipped) == 1 else 'they'} "
                "ran without stopping.")

    def _user_breakpoint(self, frame: dict) -> bool:
        return bool(frame.get("file")) and frame.get("line") in self.breakpoints.get(frame["file"], {})

    def _send_breakpoints(self, per_file: Dict[str, set]) -> None:
        """Set exactly these lines per file in the adapter (does not change what the student sees)."""
        for name in set(per_file) | set(self.breakpoints):
            lines = sorted(per_file.get(name, set()))
            self.adapter.request("setBreakpoints", {"source": {"path": os.path.join(self.pkg, name)},
                                                    "breakpoints": [{"line": n} for n in lines]}, timeout=5)

    def _run_to_stop(self, deadline: float) -> bool:
        """Continue and wait for the next stop. False if the program ended or the step was cancelled."""
        with self.cond:
            before = self.stop_count
        self.adapter.request("continue", {"threadId": 0})
        with self.cond:
            while self.stop_count == before:
                if self.vm_status == "done" or not self.adapter.alive or self.state in ("exited", "error"):
                    return False
                if time.monotonic() > deadline and not self.cancel_step:
                    self.cancel_step = True
                    self.adapter.send("pause", {"threadId": 0})
                self.cond.wait(0.05)
        return True

    def _step_worker(self, kind: str) -> None:
        temps_set = False
        note = ""
        try:
            with self.action_lock:
                start = self._frames()
                if not start:
                    return
                depth0 = len(start)
                origin = (start[0]["file"], start[0]["line"])
                deadline = time.monotonic() + MAX_AGE_SECONDS

                def done(frames: List[dict]) -> bool:
                    if not frames or not frames[0]["file"]:
                        return False
                    if kind == "step_out":
                        return len(frames) < depth0
                    if kind == "step_over":
                        return len(frames) <= depth0 and ((frames[0]["file"], frames[0]["line"]) != origin
                                                          or len(frames) < depth0)
                    return (frames[0]["file"], frames[0]["line"]) != origin or len(frames) != depth0

                # Phase 1: single steps while they stay cheap (same function, next line, entering a user call).
                frames = start
                prev = start[0]
                if kind != "step_out":
                    for _ in range(SINGLE_STEPS):
                        if self.cancel_step:
                            break
                        resp = self.adapter.request("next", {"threadId": 0}, timeout=3)
                        time.sleep(0.005)
                        if not resp or not resp.get("success") or self.vm_status == "done" or not self.adapter.alive:
                            return
                        frames = self._frames()
                        if frames and frames[0]["file"] and self._in_prologue(frames[0]) \
                                and not self._first_line(frames[0]):
                            continue       # a later declaration while the function starts: not a real line
                        if (frames and len(frames) == depth0 and frames[0]["file"]
                                and (frames[0]["file"], frames[0]["line"]) == (prev["file"], prev["line"])
                                and (frames[0].get("column") or 0) <= (prev.get("column") or 0)):
                            return         # same line again: a one-line loop started its next iteration
                        prev = frames[0] if frames else prev
                        if done(frames):
                            return
                        if not frames or not frames[0]["file"] or len(frames) > depth0:
                            break          # inside a library function or (for step over) a deeper call
                    else:
                        note = "Stopped after many steps on the same line."
                        return

                # Phase 2: temporary breakpoints on every line of the functions we may return to.
                if self.cancel_step:
                    return
                target_depth = depth0 - 1 if kind == "step_out" else depth0
                callers = frames[len(frames) - target_depth:] if target_depth > 0 else []
                if kind == "step_into" and frames and not frames[0]["file"]:
                    # stepped into a library function: come back to the first user frame below it
                    first_user = next((i for i, f in enumerate(frames) if f["file"]), None)
                    callers = frames[first_user:] if first_user is not None else []
                    target_depth = len(callers)
                temp: Dict[str, set] = {name: set(lines) for name, lines in
                                        ((f, set(b)) for f, b in self.breakpoints.items())}
                for f in callers:
                    for file, lines in (self.lines.get(f["name"]) or {}).items():
                        temp.setdefault(file, set()).update(lines)
                if not callers:
                    temp = {f: set(b) for f, b in self.breakpoints.items()}
                self._send_breakpoints(temp)
                temps_set = True
                while True:
                    if not self._run_to_stop(deadline):
                        return
                    frames = self._frames()
                    if self.cancel_step or not frames:
                        return
                    if frames[0]["file"] and self._in_prologue(frames[0]):
                        continue
                    if frames[0]["file"] and (len(frames) <= target_depth or self._user_breakpoint(frames[0])):
                        note = self._skipped_note(start[0], frames[0], len(frames) == depth0)
                        return
        finally:
            if temps_set and self.adapter and self.adapter.alive:
                try:
                    self._send_breakpoints({f: set(b) for f, b in self.breakpoints.items()})
                except Exception:
                    pass
            with self.cond:
                self.stepping = False
                if self.state == "running" and self.vm_status != "done" and self.adapter and self.adapter.alive:
                    self.state = "paused"
                if note:
                    self.message = note
                self.version += 1
                self.cond.notify_all()

    def _require(self, state: str) -> None:
        if self.state != state:
            raise DebugError({"paused": "The program is not paused."}.get(state, f"Program is {self.state}."))

    # -- snapshot
    def wait_change(self, since: int, timeout: float) -> None:
        end = time.monotonic() + timeout
        with self.cond:
            while self.version == since and self.state in ("running", "starting"):
                left = end - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)

    def blocked_on_input(self) -> bool:
        """The VM says 'Sleeping' while a read waits for input; it also says so for a moment while
        input that was just sent is being delivered, so only a status that persists counts."""
        return (self.state == "running" and self.vm_status == "sleeping"
                and time.monotonic() - self.vm_status_since >= INPUT_SETTLE_SECONDS)

    def wait_settled(self, timeout: float) -> None:
        """Wait until the program pauses, ends, or blocks on input (or timeout)."""
        end = time.monotonic() + timeout
        with self.cond:
            while self.state in ("running", "starting") and not self.blocked_on_input():
                left = end - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(min(left, 0.05))

    def snapshot(self, frame: int = 0, temps: bool = False) -> dict:
        self.touched = time.monotonic()
        with self.cond:
            state, version = self.state, self.version
            data = {
                "session": self.id, "state": state, "version": version,
                "waiting_for_input": self.blocked_on_input(),
                "exit_code": self.exit_code if state == "exited" else None,
                "message": self.message, "output": self.output, "output_truncated": self.output_truncated,
                "breakpoints": {f: [{k: v for k, v in b.items() if k != "final"} for b in sorted(bs.values(), key=lambda x: x["line"])]
                                for f, bs in self.breakpoints.items()},
                "stack": [], "frame": 0, "variables": [], "location": None, "at_function_start": False,
            }
        if state == "paused" and not self.stepping and self.adapter and self.adapter.alive:
            if self.action_lock.acquire(timeout=5):
                try:
                    self._fill_stack(data, frame, temps)
                finally:
                    self.action_lock.release()
        return data

    def _fill_stack(self, data: dict, frame: int, temps: bool) -> None:
        resp = self.adapter.request("stackTrace", {"threadId": 0, "startFrame": 0, "levels": 50})
        frames = (((resp or {}).get("body") or {}).get("stackFrames") or []) if resp and resp.get("success") else []
        stack = []
        for f in frames:
            if f.get("name") == "vm_start_function":
                continue
            path = ((f.get("source") or {}).get("path") or "")
            file = os.path.relpath(path, self.pkg) if path.startswith(self.pkg + os.sep) else None
            stack.append({"id": f.get("id"), "function": pretty_function(f.get("name", "?")), "mangled": f.get("name"),
                          "file": file if file in self.sources else None, "line": f.get("line"),
                          "column": f.get("column"), "library": not (file in self.sources)})
        data["stack"] = [{k: v for k, v in s.items() if k not in ("id", "mangled")} for s in stack]
        if not stack:
            return
        frame = max(0, min(frame, len(stack) - 1))
        data["frame"] = frame
        top_user = next((s for s in stack if s["file"]), None)
        if top_user:
            data["location"] = {"file": top_user["file"], "line": top_user["line"], "column": top_user["column"]}
        chosen = stack[frame]
        scopes = self.adapter.request("scopes", {"frameId": chosen["id"]})
        refs = [s.get("variablesReference") for s in (((scopes or {}).get("body") or {}).get("scopes") or [])]
        if not refs:
            return
        names = self.name_map.get(chosen["mangled"], {})
        budget = [MAX_NODES]
        raw = self._fetch(refs[0], MAX_DEPTH, budget)
        top = stack[0]
        if frame == 0 and top["file"] and self._in_prologue(
                {"name": top["mangled"], "file": top["file"], "line": top["line"], "column": top["column"]},
                {item["name"] for item in raw}):
            data["at_function_start"] = True
            data["message"] = (f"Stopped at the start of {top['function']}(), before its first line runs. "
                               "Duckling 0.3 stops here for breakpoints on a function's first lines; "
                               "use Step over to go on line by line.")
        out = []
        for item in raw:
            if item["name"] == "ret0":
                if chosen["function"] != "main" or temps:
                    node = self._present(item, "(return value)", False)
                    node["order"] = 10 ** 9
                    out.append(node)
                continue
            source_name = names.get(item["name"])
            temp = source_name is None and (TEMP_NAME.match(item["name"]) is not None or item["name"].isdigit())
            if temp and not temps:
                continue
            out.append(self._present(item, source_name or item["name"], temp))
        out.sort(key=lambda v: (v["temp"], v["order"]))
        for v in out:
            v.pop("order", None)
        data["variables"] = out

    def _fetch(self, ref: int, depth: int, budget: list) -> List[dict]:
        if depth <= 0 or budget[0] <= 0:
            return []
        resp = self.adapter.request("variables", {"variablesReference": ref})
        if not resp or not resp.get("success"):
            return []
        items = []
        for v in (resp.get("body") or {}).get("variables") or []:
            if budget[0] <= 0:
                break
            budget[0] -= 1
            item = {"name": v.get("name"), "value": v.get("value"), "type": v.get("type", "")}
            child = v.get("variablesReference") or 0
            item["children"] = self._fetch(child, depth - 1, budget) if child else []
            items.append(item)
        return items

    def _present(self, item: dict, name: str, temp: bool) -> dict:
        node = self._value(item)
        node.update(name=name, temp=temp, order=_slot_order(item["name"]))
        return node

    def _value(self, item: dict) -> dict:
        """Readable value tree: {value, type, children:[{name, value, type, children}]}."""
        raw_type = item.get("type", "")
        type_name = pretty_type(raw_type)
        kids = item.get("children") or []
        base = type_name.split("[")[0]
        if base == "String" and len(kids) >= 2:
            chars = _table_values(kids[0])
            length = _int(kids[1].get("value"))
            if chars is not None and length is not None:
                text = "".join(chr(int(c)) if c.lstrip("-").isdigit() and 0 <= int(c) < 0x110000 else "?"
                               for c in chars[:length])
                return {"value": json.dumps(text, ensure_ascii=False), "type": "String", "children": []}
        if base == "List" and len(kids) >= 2:
            values = _table_nodes(kids[0])
            length = _int(kids[1].get("value"))
            if values is not None and length is not None:
                elems = [dict(self._value(v), name=f"[{i}]") for i, v in enumerate(values[:length])]
                shown = ", ".join(e["value"] for e in elems[:20]) + (", …" if length > 20 else "")
                return {"value": f"[{shown}]", "type": type_name, "children": elems}
        if kids and item.get("value") == "<data>":
            fields = self.fields.get(base, [])
            children = []
            for i, k in enumerate(kids):
                label = k["name"]
                if re.fullmatch(r"_\d+", label) and int(label[1:]) < len(fields):
                    label = fields[int(label[1:])]
                children.append(dict(self._value(k), name=label))
            summary = ", ".join(f"{c['name']}: {c['value']}" for c in children[:6])
            return {"value": f"{base} {{ {summary}{', …' if len(children) > 6 else ''} }}", "type": type_name,
                    "children": children}
        if item.get("value") == "<pointer>" and len(kids) == 1:
            inner = self._value(kids[0])
            return {"value": inner["value"], "type": type_name, "children": inner.get("children", [])}
        value = item.get("value", "")
        bits = {"i64": 64, "i32": 32, "i16": 16, "i8": 8}.get(raw_type)
        number = _int(value)
        if bits and number is not None and number >= 2 ** (bits - 1):
            value = str(number - 2 ** bits)      # the 0.3 adapter prints negative integers as unsigned
        elif raw_type == "char" and number is not None and 0 <= number < 0x110000:
            value = repr(chr(number))
        return {"value": value, "type": type_name,
                "children": [dict(self._value(k), name=k["name"]) for k in kids]}


def _int(v) -> Optional[int]:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _table_nodes(pointer_node: dict) -> Optional[List[dict]]:
    """Children of the table a `ptr_dyntable_*` field points to, in index order."""
    for child in pointer_node.get("children") or []:
        if child.get("name") == "referenced":
            items = [c for c in child.get("children") or [] if str(c.get("name", "")).isdigit()]
            return sorted(items, key=lambda c: int(c["name"]))
    if pointer_node.get("value") == "null":
        return []
    return None


def _table_values(pointer_node: dict) -> Optional[List[str]]:
    nodes = _table_nodes(pointer_node)
    return None if nodes is None else [str(n.get("value", "")) for n in nodes]


def _slot_order(name: str) -> int:
    m = re.search(r"(\d+)$", name or "")
    prefix = 0 if (name or "").startswith("arg") else 1
    return prefix * 100000 + (int(m.group(1)) if m else 99999)


def _short_bp_message(message: Optional[str]) -> str:
    if not message:
        return ""
    if "No instruction at given position" in message:
        return "No code on this line: the breakpoint will not be hit."
    return message[:200]


# ---------------------------------------------------------------- manager
class DebugManager:
    def __init__(self, std_cache: compiler.StdCache, workdir_base: str, max_sessions: int, per_client: int = 2):
        self.std_cache = std_cache
        self.workdir_base = workdir_base
        self.max_sessions = max(1, max_sessions)
        self.per_client = max(1, per_client)
        self.sessions: Dict[str, Session] = {}
        self.lock = threading.Lock()
        threading.Thread(target=self._reaper, daemon=True).start()

    def _reaper(self) -> None:
        while True:
            time.sleep(5)
            now = time.monotonic()
            for s in list(self.sessions.values()):
                ended_long_ago = s.state in ("exited", "error") and now - s.touched > 15
                if now - s.touched > IDLE_SECONDS or now - s.created > MAX_AGE_SECONDS or ended_long_ago:
                    self.stop(s.id)

    def get(self, sid) -> Session:
        if not isinstance(sid, str) or sid not in self.sessions:
            raise DebugError("This debugging session has ended. Start a new one.")
        return self.sessions[sid]

    def stop(self, sid: str) -> None:
        with self.lock:
            s = self.sessions.pop(sid, None)
        if s is not None:
            s.close()

    def stop_all(self) -> None:
        for sid in list(self.sessions):
            self.stop(sid)

    def start(self, toolchain: Toolchain, files: List[dict], stdin: str, breakpoints, client: str) -> dict:
        if not debuggable(toolchain):
            raise DebugError(f"Duckling {toolchain.version} has no debugger (it arrived with Duckling 0.3).")
        compiler.validate(files, stdin, "run", toolchain)
        if breakpoints is None:
            breakpoints = {}
        if not isinstance(breakpoints, dict) or not all(isinstance(v, list) for v in breakpoints.values()):
            raise DebugError("'breakpoints' must map file names to lists of line numbers.")
        with self.lock:
            mine = sorted((s for s in self.sessions.values() if s.client == client), key=lambda s: s.created)
        for old in mine[: max(0, len(mine) - self.per_client + 1)]:
            self.stop(old.id)          # starting a new session ends this client's oldest one
        if len(self.sessions) >= self.max_sessions:
            raise DebugError("Too many debugging sessions are running. Try again in a minute.")

        driver = toolchain.driver
        cache = self.std_cache.path(toolchain) if self.std_cache else None
        job = sandbox.make_workdir(self.workdir_base)
        keep = False
        try:
            tmp = os.path.join(job, "tmp")
            pkg = os.path.join(job, "src", driver.package)
            os.makedirs(tmp)
            os.makedirs(os.path.join(pkg, "duck_build"))
            sources = {}
            for f in files:
                with open(os.path.join(pkg, f["name"]), "w", encoding="utf-8") as handle:
                    handle.write(f["content"])
                sources[f["name"]] = f["content"]
            sandbox.give_to_sandbox(job)
            cmd = [toolchain.duckc, "compile_package", ".", "-n", driver.package, "--dvm-backend",
                   "-a", "duck_build", "--dump-ir", "dbc"]
            if cache:
                cmd += ["--custom-std-artifacts-path", cache]
            res = sandbox.run(cmd, pkg, COMPILE_LIMITS, env={"TMPDIR": tmp, "HOME": tmp})
            out = compiler._clean_paths(res.stdout, os.path.join(job, "src"), pkg, toolchain)
            err = compiler._clean_paths(res.stderr, os.path.join(job, "src"), pkg, toolchain)
            _, out_rest = drivers.split_progress(out)
            _, err_rest = drivers.split_progress(err)
            messages = "\n".join(x for x in (out_rest, err_rest) if x.strip()).strip("\n")
            ok = res.exit_code == 0 and os.path.exists(os.path.join(pkg, "duck_build", "package_dvm.dbc"))
            result = {"version": toolchain.version, "compiler": toolchain.version_text,
                      "compile": {"ok": ok, "output": messages, "duration": res.duration,
                                  "timed_out": res.timed_out},
                      "diagnostics": drivers.parse_diagnostics(messages), "debug": None}
            if not ok:
                return result
            name_map, lines, prologue = _load_debug_info(pkg)
            sid = secrets.token_urlsafe(18)
            session = Session(sid, client, toolchain, job, pkg, sources, name_map, lines, prologue)
            with self.lock:
                self.sessions[sid] = session
            keep = True
            try:
                session.start(breakpoints, stdin)
            except DebugError:
                # Under x86-64 emulation the memory cap can kill the VM before it answers: retry once
                # with a looser cap (the adapter's stderr is not captured, so this cannot be confirmed).
                if not sandbox.downgrade_memory(ADAPTER_LIMITS.memory_mb, "debug adapter did not start"):
                    self.stop(sid)
                    raise
                with self.lock:
                    self.sessions.pop(sid, None)
                session.close(remove_job=False)
                session = Session(sid, client, toolchain, job, pkg, sources, name_map, lines, prologue)
                with self.lock:
                    self.sessions[sid] = session
                try:
                    session.start(breakpoints, stdin)
                except DebugError:
                    self.stop(sid)
                    raise
            session.wait_settled(1.0)
            result["debug"] = session.snapshot()
            return result
        finally:
            if not keep:
                sandbox.remove_workdir(job)


def _load_debug_info(pkg: str) -> tuple:
    """(name map, function lines) for the compiled package in pkg/duck_build."""
    build = os.path.join(pkg, "duck_build")
    try:
        with open(os.path.join(build, "package_dvm.di.json"), encoding="utf-8") as handle:
            info = json.load(handle)
    except (OSError, ValueError):
        return {}, {}, {}
    bytecode: Dict[str, List[str]] = {}
    dumps = os.path.join(build, "duck_debug_artifacts")
    if os.path.isdir(dumps):
        for name in os.listdir(dumps):
            if name.endswith(".dbc") and not name.startswith(("core.", "std.")):
                with open(os.path.join(dumps, name), encoding="utf-8", errors="replace") as handle:
                    bytecode.update(parse_bytecode_dump(handle.read()))
    return build_name_map(info, bytecode), function_lines(info, pkg), prologue_info(info, bytecode, pkg)
