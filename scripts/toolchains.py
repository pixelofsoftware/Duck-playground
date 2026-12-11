#!/usr/bin/env python3
"""Manage the Duckling compiler versions offered by the playground.

    python3 scripts/toolchains.py list                 installed + registered versions
    python3 scripts/toolchains.py install 0.3          download, verify sha256, install
    python3 scripts/toolchains.py install --all        every version in toolchains.json
    python3 scripts/toolchains.py sync                 find new releases on GitHub, register + install them
    python3 scripts/toolchains.py check                like sync, but only report what is new
    python3 scripts/toolchains.py add 0.4 --channel stable [--sha256 ...] [--url ...]
    python3 scripts/toolchains.py add-local ~/duckling/build/package --version nightly-2026-12-11 --channel nightly
    python3 scripts/toolchains.py remove 0.1
    python3 scripts/toolchains.py set-default 0.3|latest-stable|latest

Every download is checked against a SHA-256 sum: the one stored in toolchains.json or, for a new
release, the ``.sha256`` file published next to the tarball (it is then recorded in toolchains.json,
so later reinstalls are pinned to it). Installs are atomic: unpacked to a temporary directory,
verified, then renamed into place, so the running playground never sees half an install.
Only unmodified official packages are installed; the playground calls them as separate processes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from playground.toolchains import REGISTRY_PATH, version_key  # noqa: E402

REPO = "https://github.com/ducktype-org/duckling"
TAG = re.compile(r"refs/tags/(v(\d+(?:\.\d+)+(?:-[A-Za-z0-9.]+)?))$")


def load() -> dict:
    with open(REGISTRY_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def store(reg: dict) -> None:
    reg["toolchains"].sort(key=lambda t: version_key(t["version"]), reverse=True)
    tmp = REGISTRY_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(reg, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    os.replace(tmp, REGISTRY_PATH)


def root(reg: dict) -> str:
    return os.environ.get("DPG_INSTALL_ROOT") or reg.get("install_root", "/opt/duckling/toolchains")


def entry(reg: dict, version: str):
    return next((t for t in reg["toolchains"] if t["version"] == version), None)


def fetch(url: str, dest: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "duckling-playground-toolchains"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out)


def fetch_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "duckling-playground-toolchains"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", "replace")


def sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def release_url(reg: dict, meta: dict) -> str:
    return meta.get("url") or reg["release_url"].format(tag=meta.get("tag", "v" + meta["version"]),
                                                        version=meta["version"])


def safe_extract(tar: tarfile.TarFile, dest: str) -> None:
    base = os.path.realpath(dest)
    for member in tar.getmembers():
        target = os.path.realpath(os.path.join(dest, member.name))
        if not (target == base or target.startswith(base + os.sep)) or member.isdev():
            raise SystemExit(f"refusing unsafe path in archive: {member.name}")
    tar.extractall(dest)


def install(reg: dict, version: str, force: bool = False) -> bool:
    meta = entry(reg, version)
    if meta is None:
        raise SystemExit(f"{version} is not in toolchains.json; use 'add' or 'sync' first")
    target = os.path.join(root(reg), version)
    if os.path.isfile(os.path.join(target, "bin", "duckc")) and not force:
        print(f"{version}: already installed in {target}")
        return False
    url = release_url(reg, meta)
    os.makedirs(root(reg), exist_ok=True)
    work = tempfile.mkdtemp(prefix=f".install-{version}-", dir=root(reg))
    try:
        archive = os.path.join(work, "package.tar.gz")
        print(f"{version}: downloading {url}")
        fetch(url, archive)
        expected = meta.get("sha256")
        if not expected:
            text = fetch_text(url + ".sha256")
            expected = text.split()[0].lower()
            if not re.fullmatch(r"[0-9a-f]{64}", expected):
                raise SystemExit(f"{version}: no usable checksum at {url}.sha256")
            meta["sha256"] = expected
            store(reg)
            print(f"{version}: recorded published sha256 {expected}")
        actual = sha256(archive)
        if actual != expected:
            raise SystemExit(f"{version}: CHECKSUM MISMATCH\n  expected {expected}\n  got      {actual}\nNot installed.")
        print(f"{version}: sha256 OK")
        unpack = os.path.join(work, "unpack")
        with tarfile.open(archive) as tar:
            safe_extract(tar, unpack)
        tops = os.listdir(unpack)
        package = os.path.join(unpack, tops[0]) if len(tops) == 1 else unpack
        staged = os.path.join(work, "staged")
        # The official installer copies the package (with its license files) without touching shells.
        subprocess.run([sys.executable, os.path.join(package, "install.py"), "--dir", staged,
                        "--no-shell-config", "-y"], check=True, cwd=package,
                       stdout=subprocess.DEVNULL)
        out = subprocess.run([os.path.join(staged, "bin", "duckc"), "--version"], capture_output=True, text=True)
        if out.returncode != 0:
            raise SystemExit(f"{version}: installed duckc does not run: {out.stderr.strip()}")
        old = None
        if os.path.exists(target):
            old = target + ".old"
            shutil.rmtree(old, ignore_errors=True)
            os.rename(target, old)
        os.rename(staged, target)
        if old:
            shutil.rmtree(old, ignore_errors=True)
        print(f"{version}: installed in {target} ({out.stdout.strip() or out.stderr.strip()})")
        return True
    finally:
        shutil.rmtree(work, ignore_errors=True)


def remote_releases() -> list:
    out = subprocess.run(["git", "ls-remote", "--tags", REPO], capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise SystemExit(f"cannot list tags of {REPO}: {out.stderr.strip()}")
    found = []
    for line in out.stdout.splitlines():
        match = TAG.search(line.split("\t")[-1])
        if match:
            found.append((match.group(2), match.group(1)))
    return sorted(set(found), key=lambda v: version_key(v[0]))


def has_asset(reg: dict, version: str, tag: str) -> bool:
    url = reg["release_url"].format(tag=tag, version=version) + ".sha256"
    try:
        fetch_text(url)
        return True
    except Exception:
        return False


def cmd_sync(reg: dict, apply: bool) -> None:
    known = {t["version"] for t in reg["toolchains"]}
    new = []
    for version, tag in remote_releases():
        if version not in known and has_asset(reg, version, tag):
            new.append((version, tag))
    if not new:
        print("No new Duckling releases. Registered: " + ", ".join(sorted(known, key=version_key)))
    for version, tag in new:
        print(f"new release: {version} ({REPO}/releases/tag/{tag})")
        if apply:
            newest = max([version] + list(known), key=version_key) == version
            if newest:  # the previous stable becomes legacy; students still can pick it
                for t in reg["toolchains"]:
                    if t.get("channel") == "stable":
                        t["channel"] = "legacy"
            reg["toolchains"].append({"version": version, "tag": tag, "channel": "stable" if newest else "legacy",
                                      "driver": "dk-package",
                                      "notes": "Added automatically by toolchains.py sync; check examples with scripts/check_examples.py --all."})
            store(reg)
            install(reg, version)
    if apply:
        for meta in reg["toolchains"]:
            if not meta.get("local") and not os.path.isfile(os.path.join(root(reg), meta["version"], "bin", "duckc")):
                install(reg, meta["version"])


def cmd_list(reg: dict) -> None:
    base = root(reg)
    installed = {d for d in os.listdir(base) if os.path.isfile(os.path.join(base, d, "bin", "duckc"))} \
        if os.path.isdir(base) else set()
    print(f"install root: {base}   default: {reg.get('default')}")
    for meta in sorted(reg["toolchains"], key=lambda t: version_key(t["version"]), reverse=True):
        mark = "installed" if meta["version"] in installed else "-"
        print(f"  {meta['version']:<22} {meta.get('channel', 'custom'):<8} {meta.get('driver', '?'):<12} {mark}")
    for extra in sorted(installed - {t["version"] for t in reg["toolchains"]}, key=version_key):
        print(f"  {extra:<22} custom   (auto)       installed, not in toolchains.json")


def cmd_add_local(reg: dict, path: str, version: str, channel: str, driver: str | None) -> None:
    """Register a compiler you built yourself (e.g. a nightly from the Duckling sources)."""
    src = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(os.path.join(src, "bin", "duckc")):
        raise SystemExit(f"{src} has no bin/duckc")
    target = os.path.join(root(reg), version)
    if os.path.exists(target):
        raise SystemExit(f"{target} exists; remove it first")
    staged = target + ".tmp"
    shutil.copytree(src, staged, symlinks=True)
    os.rename(staged, target)
    meta = entry(reg, version) or {"version": version}
    meta.update({"channel": channel, "local": True,
                 "driver": driver or ("dk-package" if os.path.isdir(os.path.join(target, "bin", "duck_lib")) else "dmf-package"),
                 "notes": meta.get("notes") or "Locally built toolchain (not checksum-verified)."})
    if entry(reg, version) is None:
        reg["toolchains"].append(meta)
    store(reg)
    print(f"{version}: copied to {target} and registered as {channel}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p = sub.add_parser("install")
    p.add_argument("versions", nargs="*")
    p.add_argument("--all", action="store_true")
    p.add_argument("--force", action="store_true")
    sub.add_parser("sync")
    sub.add_parser("check")
    p = sub.add_parser("add")
    p.add_argument("version")
    p.add_argument("--tag")
    p.add_argument("--channel", default="stable", choices=["stable", "beta", "nightly", "legacy"])
    p.add_argument("--sha256")
    p.add_argument("--url")
    p.add_argument("--driver", default="dk-package")
    p.add_argument("--notes", default="")
    p.add_argument("--no-install", action="store_true")
    p = sub.add_parser("add-local")
    p.add_argument("path")
    p.add_argument("--version", required=True)
    p.add_argument("--channel", default="nightly", choices=["stable", "beta", "nightly", "legacy"])
    p.add_argument("--driver")
    p = sub.add_parser("remove")
    p.add_argument("version")
    p.add_argument("--forget", action="store_true", help="also delete it from toolchains.json")
    p = sub.add_parser("set-default")
    p.add_argument("version")
    args = parser.parse_args()
    reg = load()

    if args.cmd == "list":
        cmd_list(reg)
    elif args.cmd == "install":
        versions = [t["version"] for t in reg["toolchains"] if not t.get("local")] if args.all else args.versions
        if not versions:
            parser.error("give versions or --all")
        for v in versions:
            install(reg, v, args.force)
    elif args.cmd in ("sync", "check"):
        cmd_sync(reg, apply=args.cmd == "sync")
    elif args.cmd == "add":
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,40}", args.version):
            parser.error("bad version name")
        meta = entry(reg, args.version) or {"version": args.version}
        meta.update({k: v for k, v in {"tag": args.tag or meta.get("tag") or "v" + args.version,
                                       "channel": args.channel, "sha256": args.sha256 or meta.get("sha256"),
                                       "url": args.url, "driver": args.driver,
                                       "notes": args.notes or meta.get("notes")}.items() if v})
        if entry(reg, args.version) is None:
            reg["toolchains"].append(meta)
        store(reg)
        print(f"{args.version}: registered")
        if not args.no_install:
            install(reg, args.version)
    elif args.cmd == "add-local":
        cmd_add_local(reg, args.path, args.version, args.channel, args.driver)
    elif args.cmd == "remove":
        target = os.path.join(root(reg), args.version)
        if os.path.isdir(target):
            shutil.rmtree(target)
            print(f"{args.version}: removed {target}")
        if args.forget:
            reg["toolchains"] = [t for t in reg["toolchains"] if t["version"] != args.version]
            store(reg)
            print(f"{args.version}: removed from toolchains.json")
    elif args.cmd == "set-default":
        if args.version not in ("latest", "latest-stable") and entry(reg, args.version) is None:
            parser.error(f"{args.version} is not registered")
        reg["default"] = args.version
        store(reg)
        print(f"default compiler: {args.version}")


if __name__ == "__main__":
    main()
