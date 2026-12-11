# Duckling Playground

![Napisane w Duckling](https://img.shields.io/badge/napisane%20w-Duckling-f2c94c)
[![CI](https://github.com/pixelofsoftware/Duck-playground/actions/workflows/ci.yml/badge.svg)](https://github.com/pixelofsoftware/Duck-playground/actions/workflows/ci.yml)

A web playground where students write, compile and run programs in
[Duckling](https://github.com/ducktype-org/duckling), with **every installed compiler version selectable**.
Duckling is changing quickly (0.1 → 0.2 → 0.3 changed file formats, syntax and the standard library), so the
playground treats the compiler version as part of every program: you pick it, share links remember it,
and one click shows how the same code behaves on every release. The repository was created from
[duckling-template](https://github.com/pixelofsoftware/duckling-template).

> **Duckling** is a new statically typed programming language developed by DuckType.
> Language repository: **https://github.com/ducktype-org/duckling**
> · [documentation](https://docs.duckling.pl/) · [website](https://duckling.pl/) · [releases](https://github.com/ducktype-org/duckling/releases)
> · [community](https://duckling.pl/get_involved/)
>
> Duckling is in alpha (v0.3): the syntax and libraries are still changing.

![Editor with a compile error marked in the gutter](docs/screenshots/error.png)

## For students

1. Open the playground, pick an example or start typing in `main.dk`.
2. Put anything your program reads (`builtin_input_i64()`, `builtin_input_string()`, …) in **Input**.
3. **Run** (`Ctrl+Enter`). Errors are marked in the editor; click a message to jump to the line.
4. **Compiler** picks the Duckling version. Newer versions accept more of the language; older
   ones are there so you can open old exercises unchanged.
5. **Compare versions** runs your program on every installed compiler: you see where a feature
   appeared (for example `+=` or `List[T]` arrived in 0.3) or where behaviour changed.
6. **Script (DVM)** runs a `main.dks` script (top-level statements, no `main`) on the Duckling VM.
7. **IR** shows how the compiler lowers your program: HIR → MIR → LIR → LLVM IR → assembly.
8. **Debug** (Duckling 0.3+) runs your program step by step: click line numbers to set breakpoints
   (red dots), press **Debug**, then use the toolbar or keys (see [Debugger](#debugger)).
9. **Share** (`Ctrl+S`) gives a link. It stores the compiler version too, so your teacher sees the
   exact result you saw, even after newer compilers are installed.
10. **+ file** adds a module. From `main.dk` write `import geometry;` and use `geometry.point(...)`.

Your code is kept in your browser between visits (local storage).

| Version | Files | What to know |
|---|---|---|
| 0.3 (stable) | `main.dk`, `*.dk`, `main.dks` | `print`, f-strings, `List[T]`, classes with methods, `+=` |
| 0.2 | `main.dk`, `*.dk`, `main.dks` | no `+=`/`*=`, no `List`; let `main()` return `i64` (`return 0;`) |
| 0.1 | `main.dmf` | numbers only via `builtin_output_i64` etc.; `main() -> i64`; error messages are often incomplete |

![The same program on three compiler versions](docs/screenshots/compare.png)

## Debugger

![Paused at a breakpoint: current line, call stack and variables](docs/screenshots/debugger.png)

For Duckling 0.3 and newer (the versions that ship `VM_tc`, the Duckling VM with its debug adapter).

| Action | Button | Key |
|---|---|---|
| Set / remove a breakpoint | click a line number | `F9` (cursor line) |
| Start debugging | **Debug** | `F5` |
| Continue to the next breakpoint | **Continue** | `F5` |
| Run this line, stop at the next one | **Step over** | `F10` |
| Go into the function called on this line | **Step into** | `F11` |
| Finish this function, stop in the caller | **Step out** | `Shift+F11` |
| Stop a running program where it is | **Pause** | |
| End the session | **Stop** | `Shift+F5` |

While paused, the line is highlighted and the **Debugger** tab shows the call stack (click a frame to
see its variables) and the variables with their source names: `p = Point { x: 3, y: -4 }`,
`t = [1, 5, 14]`, `name = "Ada"`. Values that changed since the last stop are highlighted; compiler
temporaries are hidden unless you tick *compiler temporaries*. The **Input** box is fed to the program
when it starts; if it needs more, a field appears in the toolbar. Breakpoints are kept between visits;
the editor is read-only while debugging.

**How it works.** The server compiles the package for the VM (`duckc compile_package --dvm-backend`,
plus a text dump of the bytecode) and starts `VM_tc debug_adapter` in the sandbox for that student. It
speaks the Debug Adapter Protocol to it ([`playground/debugger.py`](playground/debugger.py)) and the page
drives the session with `/api/debug/start`, `/api/debug/action` and a long-polled `/api/debug/state`.
The 0.3 adapter reports variables by VM slot (`var0`, `arg0`), functions and types by mangled names,
fields as `_0`, lists as internal tables, and mixes its own status lines into the program output, so the
playground translates: slot → source name from the debug info (`*.di.json`, which maps instruction
offsets to names) and the bytecode dump; fields from the class declarations; lists, strings and negative
numbers into readable values. The adapter only steps *into* calls, so **step over** and **step out** are
built from single steps plus temporary breakpoints on the lines of the calling functions, and steps skip
library code. Sessions end after 3 minutes without activity, 15 minutes in total, or when the page is
closed.

**Known limits of the Duckling 0.3 debugger** (the playground labels them when they happen):
* a breakpoint on one of a function's first lines stops *when the function starts*, before that line
  runs ("Stopped at the start of main()"); step over from there;
* a few lines cannot be stopped on (for example `return x;` in some functions); such breakpoints are
  shown hollow with the reason, and stepping can run over them ("lines 20–21 ran without stopping");
* only programs (`main.dk`) can be debugged, not scripts; native (LLVM) builds carry no debug info.

## Run it on your computer with Docker (macOS, Windows, Linux)

Needs only [Docker Desktop](https://www.docker.com/products/docker-desktop/) (or Docker Engine on Linux).

```bash
git clone https://github.com/pixelofsoftware/Duck-playground.git
cd Duck-playground
docker compose up --build -d      # first time: a few minutes (Ubuntu, gcc, Duckling 0.1-0.3)
open http://localhost:8080        # macOS; on Windows/Linux open the address in a browser
```

* **Apple Silicon (M1–M4):** Duckling is published for Linux x86-64 only, so `compose.yaml` builds the
  image for `linux/amd64` and Docker Desktop runs it through Rosetta. Keep *Settings → General → Use
  Rosetta for x86_64/amd64 emulation on Apple Silicon* switched on (the default). The sandbox adapts its
  memory cap to Rosetta automatically (see [Security](#security)).
* `docker compose logs -f` shows the server log, `docker compose down` stops it. Share links are kept in
  the `playground-data` volume.
* By default only your computer can open it. For students on the same network change the port line
  in `compose.yaml` to `"8080:8080"` and give them `http://<your computer's IP>:8080`.
* A new Duckling release: `DUCKLING_SYNC=1 docker compose build --no-cache && docker compose up -d`.
* The container gets `SYS_ADMIN` only so that each student program can run in its own empty network
  namespace; programs also run as the unprivileged user `nobody`, with time and memory limits.

## Running the server

Requirements: Linux x86-64, Python 3.10+, `gcc` (Duckling links programs with it), glibc ≥ 2.38
(Ubuntu 24.04 or newer), `util-linux` (`unshare`, `setpriv`). No Python packages are needed.

```bash
python3 scripts/toolchains.py install --all     # download + sha256-verify every version in toolchains.json
python3 scripts/check_examples.py               # every bundled example compiles and runs on its version
python3 -m playground.server --host 0.0.0.0 --port 8080
```

Run it as root on a dedicated machine or container: the sandbox then runs student code as `nobody`
in an empty network namespace (see [Security](#security)). Without root it still works, with weaker
isolation. Deployment files: [`deploy/Dockerfile`](deploy/Dockerfile) and systemd units in
[`deploy/`](deploy/) (server plus a daily timer that installs new Duckling releases).

| Option / variable | Default | Meaning |
|---|---|---|
| `--host` / `DPG_HOST` | `127.0.0.1` | listen address |
| `--port` / `DPG_PORT` | `8080` | port |
| `--state-dir` / `DPG_STATE_DIR` | `./var` | share links (SQLite) |
| `--work-dir` / `DPG_WORK_DIR` | `/var/tmp/duckling-playground` | build directories, cached standard libraries |
| `--slots` / `DPG_SLOTS` | CPU count | compilations at the same time |
| `--rate` / `DPG_RATE` | `60` | runs per minute per client (0 = no limit) |
| `DPG_TRUST_PROXY` | unset | take the client address from `X-Forwarded-For` (behind a reverse proxy) |
| `DPG_INSTALL_ROOT` | from `toolchains.json` | where compiler versions are installed |

## Managing compiler versions

The playground never hard-codes a compiler. It offers every directory
`/opt/duckling/toolchains/<version>/bin/duckc`, and [`toolchains.json`](toolchains.json) adds metadata:
release channel (`stable`, `beta`, `nightly`, `legacy`), release date, SHA-256 of the official package,
notes for students, and the **driver** (see below). The install root is rescanned when it changes, so
**new versions appear without restarting the server**.

```bash
python3 scripts/toolchains.py list
python3 scripts/toolchains.py check                 # any new release on GitHub?
python3 scripts/toolchains.py sync                  # register + install it; it becomes the stable default,
                                                    # the previous stable becomes "legacy"
python3 scripts/toolchains.py install 0.3 --force   # reinstall (atomic: students never see half an install)
python3 scripts/toolchains.py add 0.4-rc1 --channel beta --sha256 <sum>
python3 scripts/toolchains.py add-local ~/duckling/build/package --version nightly-2026-12-11 --channel nightly
python3 scripts/toolchains.py set-default 0.3       # or latest-stable (default) / latest
python3 scripts/toolchains.py remove 0.1 [--forget]
python3 scripts/check_examples.py --all             # every example x every version: what does a release break?
```

Every download is checked against a SHA-256 sum, either the one pinned in `toolchains.json` or, for a
new release, the `.sha256` file published next to the tarball (then pinned for later reinstalls). A
mismatch aborts the install. Locally built compilers (`add-local`) are marked "not checksum-verified"
in the UI.

**Drivers.** The compiler's command line changes between generations: 0.1 compiles `.dmf` modules with
no separate standard library, 0.2+ compile `.dk` packages against a core/std library and can print IR.
[`playground/drivers.py`](playground/drivers.py) has one small class per generation (`dmf-package`,
`dk-package`). A release that keeps the CLI needs only a `toolchains.json` entry (`sync` does it). A
release that changes the CLI needs a new driver class; the old versions keep their old driver.

**Examples per version** live in `examples/<version>/` with an `examples.json` index. A brand-new
release without its own folder gets the examples of the newest older version that uses the same
driver, marked as such in the UI. `check_examples.py --all` shows which ones need updating.

## How it works

```
browser (static/: editor, highlighter, UI)          no framework, no build step, no external requests
   │  JSON over HTTP
playground/server.py      HTTP API, rate limit, concurrency gate, share links (SQLite)
playground/toolchains.py  registry = toolchains.json ∪ installed directories (hot reload)
playground/drivers.py     how to call each compiler generation; diagnostics parser
playground/compiler.py    one request: validate → write files → duckc → run → collect output/IR
playground/debugger.py    debug sessions: VM_tc debug_adapter over DAP, readable names and values, stepping
playground/sandbox.py     isolation: netns, nobody, rlimits, timeouts, capped output
scripts/toolchains.py     install/verify/sync compiler releases
```

Per request: a fresh job directory gets the sources in a package directory (`main/main.dk` +
submodules) and a separate temp directory. `duckc compile_package` builds against the version's
**cached core/std libraries** (compiled once per version at startup, which makes a typical compile
about 0.1 s instead of 0.4 s), then the binary runs with the student's stdin. Diagnostics
(`error[E0]: … > main.dk:3:18`) are parsed into structured records for the editor gutter, and server
paths are removed from messages. The job directory is deleted afterwards.

| API | |
|---|---|
| `GET /api/toolchains` | installed versions, channel, compiler build string, supported modes/IR/opt levels |
| `GET /api/examples?version=` | example programs for a version |
| `POST /api/run` | `{version, files:[{name,content}], stdin, mode: run\|script\|ir, ir, opt}` |
| `POST /api/compare` | `{files, stdin, versions?}` → one result per version |
| `POST /api/share`, `GET /api/share/<id>` | share links (pinned to the version) |
| `POST /api/debug/start` | `{version, files, stdin, breakpoints: {file: [lines]}}` → compile result + first snapshot |
| `POST /api/debug/action` | `{session, action: continue\|pause\|step_over\|step_into\|step_out\|input\|breakpoints\|stop}` |
| `POST /api/debug/state` | `{session, since, wait, frame, temps}`: snapshot (long poll while the program runs) |

## Design principles

The design follows what established playgrounds for evolving languages do (Go Playground, Rust
Playground, Compiler Explorer) and what a language project in the alpha phase needs:

* **Reproducibility.** The compiler version is part of every request and share link; toolchains are
  official, unmodified, checksum-verified packages; installs are atomic.
* **Versions as data, not code.** Adding a release is a registry entry. Compiler generations are
  isolated in drivers, so supporting 0.4 never breaks 0.1 exercises.
* **Differential testing.** "Compare versions" and `check_examples.py --all` run the same program on
  every release. That teaches students how a language evolves and shows maintainers regressions.
* **Visible compiler pipeline.** HIR/MIR/LIR/LLVM/asm views make the compiler's stages concrete for
  courses on language implementation.
* **Good diagnostics.** Compiler messages are kept intact (colours included), errors are pinned to
  the editor line, and the playground explains version-specific requirements (`main.dmf` vs `main.dk`)
  before calling the compiler.
* **Hermetic, bounded execution.** Duckling runs code at compile time on its VM, so both the
  compiler and the program are sandboxed.
* **No lock-in.** Python standard library and plain JavaScript only; easy to audit and to host.

## Security

| Layer | Compiler | Program | Debug session (`VM_tc`) |
|---|---|---|---|
| user | `nobody` (when the server runs as root) | `nobody` | `nobody` |
| network | none (own network namespace) | none | none |
| wall time | 30 s | 5 s | 3 min idle, 15 min total |
| CPU | 30 s | 5 s | 60 s |
| memory (address space) | 2 GiB | 512 MiB | 1 GiB |
| files written | 256 MiB each | 4 MiB each | 4 MiB each |
| output kept | 256 KiB | 64 KiB | 64 KiB |

At most 2 debug sessions per client (a new one ends the oldest) and `DPG_DEBUG_SESSIONS` in total
(default: twice the compile slots).

The memory cap is an address-space limit (`RLIMIT_AS`) where that works. Under x86-64 emulation
(Docker Desktop with Rosetta on Apple Silicon, QEMU) it kills every program ("rosetta error:
mmap_anonymous_rw mmap failed", SIGTRAP), so the sandbox (1) detects emulation (an x86-64 process that
sees an ARM `/proc/cpuinfo`) and skips `RLIMIT_AS`, (2) tests each cap on a real Duckling program through
the sandbox, and (3) if a run still fails with an emulator error, switches to the next looser cap and
runs it again: `RLIMIT_AS` → `RLIMIT_DATA` (writable memory) → the container's limit only (`mem_limit:
4g` and `pids_limit` in `compose.yaml`). `GET /api/toolchains` reports `sandbox.memory_limit` and
`sandbox.emulated_x86_64`; `DPG_MEMORY_LIMIT=as|data|none` forces a mode.

Also: a fresh directory per job, deleted afterwards; file names restricted to `[A-Za-z_][A-Za-z0-9_]*.(dk|dks|dmf)`;
request size limits; a per-client rate limit; a bound on concurrent compilations; static files
served with a strict Content-Security-Policy. For a public deployment also run the server in a
container or VM of its own and behind a TLS reverse proxy. The isolation is checked by
`tests/test_playground.py` (network blocked, `/etc` not writable, timeouts kill process groups,
memory and output limits).

## Compiler issues found while building this

These are reproducible with the official binaries and are worked around here; worth reporting upstream:

* **0.1–0.3:** when the working directory is inside `$TMPDIR` (for example under `/tmp`), `duckc`
  aborts with `Cannot join absolute path` (0.1) or `Path is not a physical file` (0.3). The
  playground keeps sources and the temp directory side by side.
* **0.3:** `compile_package -a DIR` panics when `DIR` does not exist yet (in the above situation).
* **0.1:** most diagnostics print `Template not found: type='error' ...` instead of the message.
* **0.2:** `fun main() = {...}` exits with an arbitrary status; return an `i64` explicitly.
* **0.3 debug adapter** (`VM_tc debug_adapter`): breakpoints on a function's first lines resolve to the
  instructions that declare its locals at entry, so they fire when the function starts; every stop is
  reported with reason `pause`; `next` sends no `stopped` event and always steps into calls; variables
  are reported by slot (`var0`) although the debug info has their names; negative integers are printed
  as unsigned; `evaluate` sends program input instead of evaluating; its status lines arrive as program
  output. The `--dump-ir dbc` text dump orders blocks differently from the bytecode the debug-info
  offsets refer to.

## Tests

```bash
python3 -m unittest discover -s tests -v    # sandbox, registry, pipeline on every installed version, HTTP API
python3 scripts/check_examples.py --all     # examples x versions
scripts/test.sh                             # the Duckling package from the template (see below)
```

## Duckling package from the template

The repository keeps the template's `duck` package: `src/` (`src.dk` with `fun main()`, module
`statystyki.dk`) with output tests in `tests/cases/`. It is a small local Duckling project (reads `n`
numbers, prints their sum and maximum) and a smoke test of the stable toolchain in CI. It is what students
move on to after the playground: the same code builds locally with `duck`.

```bash
duck build                              # program in .duck_build/dev/duckling_playground
printf '3\n4 -2 10\n' | duck run        # suma: 12, maksimum: 10
scripts/test.sh                         # each tests/cases/<name>.in against <name>.out (optional <name>.code)
```

Modules of the package: `src.dk` uses `import statystyki;`; a module that uses another module imports it
by package name, e.g. `import duckling_playground.statystyki;`. `quackfreeze.json` (frozen dependency
versions) is committed.

## Structure

```
.
├── playground/               # server: HTTP API, toolchain registry, compiler drivers, debugger, sandbox, share links
├── static/                   # browser UI: editor, highlighter (plain JS/CSS, no build step)
├── examples/<version>/       # example programs per compiler version + examples.json
├── toolchains.json           # compiler versions: channel, release date, SHA-256, driver
├── scripts/
│   ├── toolchains.py         # install / verify / sync Duckling releases
│   ├── check_examples.py     # every example on its version (or on all versions: --all)
│   ├── init.sh               # template: rename the duck package
│   └── test.sh               # template: build the package and run tests/cases
├── tests/
│   ├── test_playground.py    # playground tests (unittest)
│   └── cases/                # output tests of the duck package
├── src/                      # duck package from the template (src.dk, statystyki.dk)
├── quackconfig.yaml, quackfreeze.json
├── compose.yaml              # docker compose up --build: the playground on your computer
├── deploy/                   # Dockerfile, systemd units (server + daily release sync)
├── docs/screenshots/
├── .github/                  # CI, issue and pull request templates
├── .gitattributes            # .dk/.dks/.dmf as Duckling in GitHub's language statistics
└── .editorconfig
```

## CI

`.github/workflows/ci.yml` runs on every push and pull request:

1. **build-and-test** (from the template): downloads the official Duckling release, checks its SHA-256,
   runs `duck build` and `scripts/test.sh`. When moving to a new Duckling version, update
   `DUCKLING_VERSION` and `DUCKLING_SHA256`.
2. **playground**: installs every compiler version from `toolchains.json` (SHA-256 checked, cached by the
   file's hash), runs `tests/test_playground.py` and `scripts/check_examples.py --all`.

GitHub Linguist does not know Duckling yet; `.gitattributes` names `.dk`, `.dks` and `.dmf` files as
Duckling, and keeps helper scripts out of the language statistics.

## License

Code of this repository: MIT (`LICENSE`). Duckling itself (compiler, `duck`, libraries) is under the
[DuckType Compiler License 1.0](https://github.com/ducktype-org/duckling/blob/HEAD/LICENSE.md). The toolchain is
not part of this repository: the playground and CI download unmodified official packages (license files
included) and call `duckc` as a separate process, which that license permits (sections 5.1 and 5.2).
Programs compiled in the playground belong to their authors (section 6.1). This project is not affiliated
with or endorsed by DuckType.

---

**Po polsku:** playground dla języka [Duckling](https://github.com/ducktype-org/duckling): uczniowie piszą,
kompilują i uruchamiają programy w przeglądarce i wybierają wersję kompilatora (0.1, 0.2, 0.3, kolejne
wydania instaluje `python3 scripts/toolchains.py sync`). „Compare versions” uruchamia ten sam program na
wszystkich wersjach, a link „Share” zapamiętuje wersję. Uruchomienie: `python3 scripts/toolchains.py install --all`,
potem `python3 -m playground.server`. Repozytorium powstało z szablonu
[duckling-template](https://github.com/pixelofsoftware/duckling-template).
