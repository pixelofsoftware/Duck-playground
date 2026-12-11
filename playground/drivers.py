"""Drivers: how to lay out sources and call one generation of the Duckling compiler.

The compiler's command line and file layout change between releases (0.1 used ``.dmf`` modules,
0.2+ use ``.dk`` packages with a separately compiled standard library, 0.2+ can print IR, ...).
A driver captures one such generation. A new compiler release that keeps the CLI needs only an
entry in toolchains.json; a release that changes the CLI needs a new driver here (a small class).
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Optional

PROGRESS = re.compile(
    r"^(\[\d+/[\d?]+\]\s+Compiling .*|Archiving static library: .*|Linking executable: .*|"
    r"Using compiled standard library binaries.*)$")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
LOCATION = re.compile(r"^\s*>\s*(?P<file>[^\s:]+):(?P<line>\d+):(?P<col>\d+)")
HEADLINE = re.compile(r"^(?P<sev>error|warning|note|help)(\[[^\]]*\])?:\s*(?P<msg>.*)$")


def strip_ansi(text: str) -> str:
    return ANSI.sub("", text)


def split_progress(text: str) -> tuple:
    """Separate the compiler's progress lines from its diagnostics."""
    progress, rest = [], []
    for line in text.splitlines():
        (progress if PROGRESS.match(strip_ansi(line).strip()) else rest).append(line)
    return "\n".join(progress), "\n".join(rest)


def parse_diagnostics(text: str) -> List[dict]:
    """Turn rustc-style diagnostics (``error[E0]: msg`` then ``> file:line:col``) into records
    the editor can mark in the gutter."""
    found: List[dict] = []
    pending: Optional[dict] = None
    for raw in strip_ansi(text).splitlines():
        head = HEADLINE.match(raw.strip())
        if head:
            pending = {"severity": head.group("sev"), "message": head.group("msg").strip()}
            continue
        loc = LOCATION.match(raw)
        if loc and pending is not None:
            found.append(dict(pending, file=loc.group("file"),
                              line=int(loc.group("line")), column=int(loc.group("col"))))
            pending = None
    return found


class Driver:
    name = "base"
    source_ext = ".dk"
    script_ext: Optional[str] = None
    package = "main"
    ir_kinds: List[str] = []
    opt_levels = ["0", "1", "2", "3", "s", "z"]
    uses_std_cache = False
    hello = ""

    @property
    def entry(self) -> str:
        return self.package + self.source_ext

    def describe(self) -> dict:
        modes = ["run"] + (["script"] if self.script_ext else []) + (["ir"] if self.ir_kinds else [])
        return {"source_ext": self.source_ext, "script_ext": self.script_ext, "entry": self.entry,
                "script_entry": (self.package + self.script_ext) if self.script_ext else None,
                "modes": modes, "ir_kinds": self.ir_kinds, "opt_levels": self.opt_levels}

    def accepts(self, filename: str, mode: str) -> bool:
        ext = self.script_ext if mode == "script" else self.source_ext
        return filename.endswith(ext or "\0")

    def package_dir(self, work: str) -> str:
        return os.path.join(work, self.package)

    def compile_cmd(self, duckc: str, opt: str, std_cache: Optional[str], ir: Optional[str]) -> List[str]:
        raise NotImplementedError

    def script_cmd(self, duckc: str, std_cache: Optional[str]) -> List[str]:
        raise NotImplementedError

    def executable(self, work: str) -> str:
        return os.path.join(work, "out", "package_llvm.exe")

    def collect_ir(self, work: str, ir: str, compile_stdout: str) -> str:
        return ""

    def warmup_cmd(self, duckc: str, cache: str) -> Optional[List[str]]:
        return None


class DkPackage(Driver):
    """Duckling 0.2 and newer: a package directory with ``<package>.dk`` as root module, other
    ``.dk`` files as submodules, the core/std libraries compiled once per version and reused."""
    name = "dk-package"
    source_ext = ".dk"
    script_ext = ".dks"
    ir_kinds = ["hir", "mir", "lir", "llvm", "asm"]
    uses_std_cache = True

    def _std(self, std_cache: Optional[str]) -> List[str]:
        return ["--custom-std-artifacts-path", std_cache] if std_cache else []

    def compile_cmd(self, duckc, opt, std_cache, ir):
        cmd = [duckc, "compile_package", self.package, "-n", self.package, "-a", "out", "-O", opt]
        if ir in ("hir", "mir", "lir"):
            cmd += ["--print-ir", ir]
        elif ir in ("llvm", "asm"):
            cmd += ["--dump-ir", ir]
        return cmd + self._std(std_cache)

    def script_cmd(self, duckc, std_cache):
        return [duckc, "run", self.package + self.script_ext] + self._std(std_cache)

    def collect_ir(self, work, ir, compile_stdout):
        if ir in ("hir", "mir", "lir"):
            _, rest = split_progress(compile_stdout)
            return strip_ansi(rest).strip()
        ext = {"llvm": ".ll", "asm": ".s"}[ir]
        folder = os.path.join(work, "out", "duck_debug_artifacts")
        parts = []
        if os.path.isdir(folder):
            for name in sorted(os.listdir(folder)):
                if name.endswith(ext) and not name.endswith(".opt" + ext):
                    module = name[: -len(ext)].split(".", 1)[-1]
                    with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as handle:
                        parts.append(f"; ===== module {module} =====\n" + handle.read())
        return "\n".join(parts)

    def warmup_cmd(self, duckc, cache):
        return [duckc, "compile_package", self.package, "-n", self.package, "-a", cache]


class DmfPackage(Driver):
    """Duckling 0.1: ``.dmf`` modules, no separate standard library, no IR printing."""
    name = "dmf-package"
    source_ext = ".dmf"
    ir_kinds: List[str] = []

    def compile_cmd(self, duckc, opt, std_cache, ir):
        return [duckc, "compile_package", self.package, "-n", "package_" + self.package, "-a", "out", "-O", opt]


DRIVERS: Dict[str, Driver] = {d.name: d for d in (DkPackage(), DmfPackage())}


def get(name: str) -> Driver:
    if name not in DRIVERS:
        raise KeyError(f"unknown driver {name!r}; known: {', '.join(DRIVERS)}")
    return DRIVERS[name]
