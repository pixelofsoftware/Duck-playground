"""Compiler versions: the registry (toolchains.json) merged with what is installed on disk.

The playground never hard-codes a compiler version. Every directory ``<install_root>/<version>``
with ``bin/duckc`` is offered to students; toolchains.json adds metadata (channel, release date,
checksum, which driver knows how to call that compiler). New releases appear without restarting
the server: the install root is rescanned when its modification time changes.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from typing import Dict, List, Optional

from . import drivers

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REGISTRY_PATH = os.environ.get("DPG_TOOLCHAINS", os.path.join(ROOT, "toolchains.json"))

CHANNEL_ORDER = {"nightly": 0, "beta": 1, "stable": 2, "legacy": 3}


def version_key(version: str):
    """Sort key: numeric parts compare as numbers, so 0.10 > 0.9; anything else sorts last."""
    parts = re.split(r"[.\-+]", version)
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in parts]


def load_registry(path: str = REGISTRY_PATH) -> dict:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


class Toolchain:
    def __init__(self, version: str, path: str, meta: dict):
        self.version = version
        self.path = path
        self.meta = meta
        self.duckc = os.path.join(path, "bin", "duckc")
        self.driver = drivers.get(meta.get("driver") or self._guess_driver())
        self._version_text: Optional[str] = None
        self.std_lock = threading.Lock()

    def _guess_driver(self) -> str:
        return "dk-package" if os.path.isdir(os.path.join(self.path, "bin", "duck_lib")) else "dmf-package"

    @property
    def version_text(self) -> str:
        if self._version_text is None:
            try:
                out = subprocess.run([self.duckc, "--version"], capture_output=True, text=True, timeout=10)
                self._version_text = (out.stdout or out.stderr).strip().splitlines()[0]
            except Exception as exc:  # broken install: still listed, compile reports the error
                self._version_text = f"unavailable ({exc})"
        return self._version_text

    @property
    def channel(self) -> str:
        return self.meta.get("channel", "custom")

    def to_json(self, registry: dict) -> dict:
        tag = self.meta.get("tag", f"v{self.version}")
        notes_url = registry.get("release_notes_url", "").format(tag=tag, version=self.version) \
            if self.meta.get("tag") else None
        return {
            "version": self.version,
            "channel": self.channel,
            "released": self.meta.get("released"),
            "notes": self.meta.get("notes", ""),
            "release_notes_url": notes_url,
            "compiler": self.version_text,
            "driver": self.driver.name,
            "language": self.driver.describe(),
            "verified": bool(self.meta.get("sha256")),
        }


class Registry:
    def __init__(self, registry_path: str = REGISTRY_PATH, install_root: Optional[str] = None):
        self.registry_path = registry_path
        self._install_root = install_root
        self._lock = threading.Lock()
        self._stamp = None
        self._toolchains: Dict[str, Toolchain] = {}
        self.registry: dict = {}

    @property
    def install_root(self) -> str:
        return self._install_root or os.environ.get("DPG_INSTALL_ROOT") or \
            self.registry.get("install_root", "/opt/duckling/toolchains")

    def _scan_stamp(self):
        stamps = []
        for path in (self.registry_path, self.install_root):
            try:
                stamps.append(os.stat(path).st_mtime_ns)
            except FileNotFoundError:
                stamps.append(None)
        return tuple(stamps)

    def refresh(self) -> None:
        with self._lock:
            self.registry = load_registry(self.registry_path)
            stamp = self._scan_stamp()
            if stamp == self._stamp:
                return
            meta_by_version = {t["version"]: t for t in self.registry.get("toolchains", [])}
            found: Dict[str, Toolchain] = {}
            root = self.install_root
            if os.path.isdir(root):
                for name in os.listdir(root):
                    path = os.path.join(root, name)
                    if os.path.islink(path) or not os.access(os.path.join(path, "bin", "duckc"), os.X_OK):
                        continue
                    old = self._toolchains.get(name)
                    if old is not None and old.path == path and old.meta == meta_by_version.get(name, {}):
                        found[name] = old
                    else:
                        found[name] = Toolchain(name, path, meta_by_version.get(name, {}))
            self._toolchains = found
            self._stamp = stamp

    def all(self) -> List[Toolchain]:
        self.refresh()
        return sorted(self._toolchains.values(), key=lambda t: version_key(t.version), reverse=True)

    def get(self, version: Optional[str]) -> Optional[Toolchain]:
        self.refresh()
        if not version or version == "default":
            return self.default()
        if version in ("latest", "nightly", "stable"):
            wanted = None if version == "latest" else version
            for t in self.all():
                if wanted is None or t.channel == wanted:
                    return t
            return None
        return self._toolchains.get(version)

    def default(self) -> Optional[Toolchain]:
        items = self.all()
        if not items:
            return None
        wanted = self.registry.get("default", "latest-stable")
        if wanted not in ("latest-stable", "latest") and wanted in self._toolchains:
            return self._toolchains[wanted]
        if wanted == "latest-stable":
            for t in items:
                if t.channel == "stable":
                    return t
        return items[0]

    def listing(self) -> dict:
        items = self.all()
        default = self.default()
        return {
            "default": default.version if default else None,
            "toolchains": [t.to_json(self.registry) for t in items],
        }
