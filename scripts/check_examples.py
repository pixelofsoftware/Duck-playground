#!/usr/bin/env python3
"""Compile and run every bundled example with its compiler version (and optionally with every
installed version, to see what a new release breaks):

    python3 scripts/check_examples.py            # each example with its own version
    python3 scripts/check_examples.py --all      # every example x every installed version
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from playground.compiler import StdCache, execute, RequestError  # noqa: E402
from playground.drivers import strip_ansi  # noqa: E402
from playground.toolchains import ROOT, Registry  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true", help="try every example on every installed version")
    parser.add_argument("--work-dir", default=os.environ.get("DPG_WORK_DIR", "/var/tmp/duckling-playground"))
    args = parser.parse_args()
    registry = Registry()
    cache = StdCache(os.path.join(args.work_dir, "cache"))
    jobs = os.path.join(args.work_dir, "jobs")
    os.makedirs(jobs, exist_ok=True)
    failures = 0
    base = os.path.join(ROOT, "examples")
    for folder in sorted(os.listdir(base)):
        index = os.path.join(base, folder, "examples.json")
        if not os.path.exists(index):
            continue
        targets = [t.version for t in registry.all()] if args.all else [folder]
        for ex in json.load(open(index)):
            files = [{"name": n, "content": open(os.path.join(base, folder, ex["id"], n)).read()} for n in ex["files"]]
            for version in targets:
                t = registry.get(version)
                if t is None:
                    print(f"SKIP {folder}/{ex['id']} on {version}: not installed")
                    continue
                try:
                    res = execute(t, files, stdin=ex.get("stdin", ""), mode=ex.get("mode", "run"),
                                  std_cache=cache, workdir_base=jobs)
                except RequestError as exc:
                    print(f"N/A  {folder}/{ex['id']} on {version}: {exc}")
                    continue
                run = res.get("run") or {}
                ok = bool(res["compile"]["ok"]) and run.get("signal") is None and not run.get("timed_out")
                own = version == folder
                if not ok and own:
                    failures += 1
                status = "OK  " if ok else ("FAIL" if own else "BREAKS")
                out = strip_ansi(run.get("stdout") or res["compile"].get("output") or "").strip().splitlines()
                print(f"{status} {folder}/{ex['id']} on {version}: {(out[0] if out else '')[:70]}")
    print("all bundled examples pass" if failures == 0 else f"{failures} example(s) fail on their own version")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
