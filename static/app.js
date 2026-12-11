// Duckling Playground front end. Plain JavaScript, no build step, no external requests.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var H = window.DucklingHighlight;
  var STORAGE = "dpg-workspace-v1";
  var CHANNELS = [["stable", "Stable"], ["beta", "Beta"], ["nightly", "Nightly"], ["legacy", "Older releases"], ["custom", "Custom builds"]];

  var state = {
    toolchains: [], byVersion: {}, defaultVersion: null, sandbox: {},
    version: null, files: [], active: 0, mode: "run", ir: "mir", opt: "0",
    diagnostics: [], examples: [], examplesFrom: null, busy: false, dirty: false, lastResult: null,
    breakpoints: {},   // file name -> sorted line numbers (kept between visits)
    debug: null        // the running debug session: {session, snap, frame, temps, polling, prevValues}
  };

  // ---------------------------------------------------------------- helpers
  function api(path, body) {
    var opts = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
    return fetch(path, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
        return data;
      });
    });
  }
  function el(tag, attrs, children) {
    var e = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === "text") e.textContent = attrs[k];
      else if (k === "html") e.innerHTML = attrs[k];
      else if (k.slice(0, 2) === "on") e.addEventListener(k.slice(2), attrs[k]);
      else e.setAttribute(k, attrs[k]);
    });
    (children || []).forEach(function (c) { if (c) e.appendChild(typeof c === "string" ? document.createTextNode(c) : c); });
    return e;
  }
  function toast(msg) {
    var t = el("div", { class: "toast", text: msg });
    document.body.appendChild(t);
    setTimeout(function () { t.remove(); }, 2600);
  }
  function setStatus(msg, busy) {
    $("status").textContent = msg;
    $("status").classList.toggle("busy", !!busy);
  }
  function toolchain() { return state.byVersion[state.version]; }
  function lang() { return (toolchain() || {}).language || { modes: ["run"], ir_kinds: [], opt_levels: ["0"], source_ext: ".dk", entry: "main.dk" }; }
  function stripAnsi(s) { return (s || "").replace(/\x1b\[[0-9;]*[A-Za-z]/g, ""); }

  // ANSI SGR colours from the compiler -> HTML spans.
  function ansiToHtml(text) {
    var out = "", open = 0, parts = (text || "").split(/\x1b\[([0-9;]*)m/);
    for (var i = 0; i < parts.length; i++) {
      if (i % 2 === 0) { out += H.escape(parts[i]); continue; }
      var codes = parts[i].split(";").filter(Boolean).map(Number);
      if (!codes.length || codes.indexOf(0) >= 0 || codes.indexOf(39) >= 0) { while (open) { out += "</span>"; open--; } }
      codes.forEach(function (c) {
        if (c === 1) { out += '<span class="ansi-bold">'; open++; }
        else if (c >= 31 && c <= 37) { out += '<span class="ansi-' + c + '">'; open++; }
      });
    }
    while (open) { out += "</span>"; open--; }
    return out;
  }

  // ---------------------------------------------------------------- versions
  function populateVersions() {
    var sel = $("version");
    sel.innerHTML = "";
    CHANNELS.forEach(function (ch) {
      var items = state.toolchains.filter(function (t) { return (t.channel || "custom") === ch[0]; });
      if (!items.length) return;
      var group = el("optgroup", { label: ch[1] });
      items.forEach(function (t) {
        var label = "Duckling " + t.version + (t.version === state.defaultVersion ? " (default)" : "") + (t.released ? " · " + t.released : "");
        group.appendChild(el("option", { value: t.version, text: label }));
      });
      sel.appendChild(group);
    });
  }

  function renderVersionInfo() {
    var t = toolchain(), box = $("version-info");
    box.innerHTML = "";
    if (!t) return;
    box.appendChild(el("span", { class: "badge " + (t.channel || "custom"), text: t.channel || "custom" }));
    box.appendChild(el("span", { text: t.compiler }));
    if (t.notes) box.appendChild(el("span", { text: t.notes }));
    if (t.release_notes_url) box.appendChild(el("a", { href: t.release_notes_url, target: "_blank", rel: "noopener", text: "release notes" }));
    if (!t.verified) box.appendChild(el("span", { text: "⚠ not checksum-verified (custom build)" }));
  }

  function applyCapabilities() {
    var l = lang();
    document.querySelectorAll("#modes button").forEach(function (b) {
      var supported = l.modes.indexOf(b.dataset.mode) >= 0;
      b.disabled = !supported;
      b.title = supported ? b.title.replace(/ \(not in this version\)$/, "") : b.title.replace(/ \(not in this version\)$/, "") + " (not in this version)";
    });
    if (l.modes.indexOf(state.mode) < 0) state.mode = "run";
    $("debug").disabled = !l.debug;
    $("debug").title = l.debug ? "Run step by step: click line numbers to set breakpoints (F9)."
      : "Duckling " + state.version + " has no debugger; it arrived with Duckling 0.3.";
    var irSel = $("ir-kind");
    irSel.innerHTML = "";
    var names = { hir: "HIR (high-level)", mir: "MIR (mid-level)", lir: "LIR (low-level)", llvm: "LLVM IR", asm: "Assembly" };
    l.ir_kinds.forEach(function (k) { irSel.appendChild(el("option", { value: k, text: names[k] || k })); });
    if (l.ir_kinds.indexOf(state.ir) < 0) state.ir = l.ir_kinds[0] || null;
    if (state.ir) irSel.value = state.ir;
    var optSel = $("opt");
    optSel.innerHTML = "";
    l.opt_levels.forEach(function (o) { optSel.appendChild(el("option", { value: o, text: "-O" + o })); });
    if (l.opt_levels.indexOf(state.opt) < 0) state.opt = l.opt_levels[0];
    optSel.value = state.opt;
    renderMode();
  }

  function renderMode() {
    document.querySelectorAll("#modes button").forEach(function (b) { b.classList.toggle("active", b.dataset.mode === state.mode); });
    $("ir-field").hidden = state.mode !== "ir";
    $("run").innerHTML = state.mode === "ir" ? "&#9654; Compile" : "&#9654; Run";
  }

  function filesFitVersion() {
    var l = lang();
    if (state.mode === "script") return state.files.some(function (f) { return f.name === l.script_entry; });
    return state.files.some(function (f) { return f.name === l.entry; }) &&
      state.files.every(function (f) { return f.name.slice(-l.source_ext.length) === l.source_ext || f.name.slice(-4) === ".dks"; });
  }

  function setVersion(version, opts) {
    opts = opts || {};
    if (state.debug) stopDebug(true);
    if (!state.byVersion[version]) version = state.defaultVersion;
    state.version = version;
    $("version").value = version;
    applyCapabilities();
    renderVersionInfo();
    return loadExamples().then(function () {
      if (opts.keepFiles && !filesFitVersion()) offerExampleForVersion();
      else hideBanner();
    });
  }

  function offerExampleForVersion() {
    var l = lang();
    var what = state.mode === "script" ? "a script named " + l.script_entry
      : "a root module named " + l.entry + " (this version compiles " + l.source_ext + " files)";
    showBanner("Duckling " + state.version + " expects " + what + ". The syntax may also differ between versions.", [
      ["Load an example for " + state.version, function () { loadExample(0, true); hideBanner(); }],
      state.mode !== "script" ? ["Rename my files", function () { convertFiles(); hideBanner(); }] : null,
      ["Keep as is", hideBanner]
    ]);
  }

  function convertFiles() {
    var l = lang();
    state.files.forEach(function (f) {
      if (f.name.slice(-4) === ".dks") return;
      f.name = f.name.replace(/\.(dk|dmf)$/, l.source_ext);
    });
    if (!state.files.some(function (f) { return f.name === l.entry; }) && state.files.length) state.files[0].name = l.entry;
    renderAll();
    save();
  }

  // ---------------------------------------------------------------- banner
  function showBanner(message, actions, isError) {
    var b = $("banner");
    b.innerHTML = "";
    b.classList.toggle("error", !!isError);
    b.appendChild(el("span", { text: message }));
    b.appendChild(el("span", { class: "spacer" }));
    (actions || []).forEach(function (a) { if (a) b.appendChild(el("button", { text: a[0], onclick: a[1] })); });
    b.hidden = false;
  }
  function hideBanner() { $("banner").hidden = true; }

  // ---------------------------------------------------------------- examples
  function loadExamples() {
    var sel0 = $("examples");
    sel0.disabled = true;  // avoid loading an example of the previous version while switching
    return api("/api/examples?version=" + encodeURIComponent(state.version)).then(function (data) {
      state.examples = data.examples || [];
      state.examplesFrom = data.from;
      var sel = $("examples");
      sel.innerHTML = "";
      sel.appendChild(el("option", { value: "", text: state.examples.length ? "Load example…" : "No examples" }));
      state.examples.forEach(function (ex, i) {
        sel.appendChild(el("option", { value: String(i), text: ex.title + (data.from && data.from !== state.version ? " (" + data.from + ")" : "") }));
      });
    }).catch(function () { state.examples = []; }).then(function () { sel0.disabled = false; });
  }

  function loadExample(index, force) {
    var ex = state.examples[index];
    if (!ex) return;
    if (!force && state.dirty && !confirm("Replace your code with the example \"" + ex.title + "\"?")) return;
    if (state.debug) stopDebug(true);
    state.breakpoints = {};
    state.files = ex.files.map(function (f) { return { name: f.name, content: f.content }; });
    state.active = 0;
    $("stdin").value = ex.stdin || "";
    if (ex.mode && lang().modes.indexOf(ex.mode) >= 0) state.mode = ex.mode;
    else if (state.mode === "script" && !ex.mode) state.mode = "run";
    renderMode();
    state.diagnostics = [];
    state.dirty = false;
    hideBanner();
    renderAll();
    save();
    if (state.examplesFrom && state.examplesFrom !== state.version) {
      toast("Example written for Duckling " + state.examplesFrom + " — newer versions may need changes.");
    }
  }

  // ---------------------------------------------------------------- editor
  function current() { return state.files[state.active]; }

  function errorLinesFor(name) {
    var set = new Set();
    state.diagnostics.forEach(function (d) { if (d.file === name && d.severity === "error") set.add(d.line); });
    return set;
  }

  function bpInfo(file, line) {
    var snap = state.debug && state.debug.snap;
    var list = snap && snap.breakpoints && snap.breakpoints[file];
    if (!list) return null;
    for (var i = 0; i < list.length; i++) if (list[i].line === line) return list[i];
    return null;
  }

  function currentLineFor(name) {
    var snap = state.debug && state.debug.snap;
    if (!snap || snap.state !== "paused") return 0;
    var fr = snap.stack && snap.stack[state.debug.frame || 0];
    var where = fr && fr.file ? fr : snap.location;
    return where && where.file === name ? where.line : 0;
  }

  function renderEditor() {
    var f = current(), code = $("code");
    if (!f) { code.value = ""; $("highlight").innerHTML = ""; return; }
    if (code.value !== f.content) code.value = f.content;
    code.readOnly = !!state.debug;
    var errs = errorLinesFor(f.name);
    var cur = currentLineFor(f.name);
    $("highlight").innerHTML = H.highlight(f.content, errs, cur);
    var lines = f.content.split("\n").length, gutter = $("gutter"), html = "";
    var messages = {};
    state.diagnostics.forEach(function (d) {
      if (d.file === f.name) (messages[d.line] = messages[d.line] || []).push(d.severity + ": " + d.message);
    });
    var bps = state.breakpoints[f.name] || [];
    for (var i = 1; i <= lines; i++) {
      var cls = errs.has(i) ? ["error"] : (messages[i] ? ["warning"] : []);
      var title = messages[i] ? messages[i].slice() : [];
      if (bps.indexOf(i) >= 0) {
        var info = bpInfo(f.name, i);
        if (info && info.verified === false && info.message) { cls.push("bp-off"); title.push(info.message); }
        else { cls.push("bp"); title.push("Breakpoint (click to remove)"); }
      } else if (!title.length) title.push("Click to set a breakpoint");
      if (cur === i) cls.push("current");
      html += '<div data-line="' + i + '"' + (cls.length ? ' class="' + cls.join(" ") + '"' : "") +
        ' title="' + H.escape(title.join("\n")).replace(/"/g, "&quot;") + '">' + i + "</div>";
    }
    gutter.innerHTML = html;
    syncScroll();
  }

  function toggleBreakpoint(line) {
    var f = current();
    if (!f) return;
    var list = (state.breakpoints[f.name] || []).slice();
    var at = list.indexOf(line);
    if (at >= 0) list.splice(at, 1); else list.push(line);
    list.sort(function (a, b) { return a - b; });
    if (list.length) state.breakpoints[f.name] = list; else delete state.breakpoints[f.name];
    renderEditor();
    save();
    if (state.debug && state.debug.snap && ["exited", "error"].indexOf(state.debug.snap.state) < 0) {
      debugCall("/api/debug/action", { action: "breakpoints", file: f.name, lines: list });
    }
  }

  function syncScroll() {
    var code = $("code");
    $("highlight").scrollTop = code.scrollTop;
    $("highlight").scrollLeft = code.scrollLeft;
    $("gutter").scrollTop = code.scrollTop;
  }

  function renderTabs() {
    var tabs = $("tabs");
    tabs.innerHTML = "";
    var l = lang();
    state.files.forEach(function (f, i) {
      var hasErr = state.diagnostics.some(function (d) { return d.file === f.name && d.severity === "error"; });
      var isEntry = f.name === l.entry || f.name === l.script_entry;
      var tab = el("button", { class: "tab" + (i === state.active ? " active" : ""), title: isEntry ? "root module (double-click to rename)" : "double-click to rename",
        onclick: function () { state.active = i; renderTabs(); renderEditor(); $("code").focus(); },
        ondblclick: function () { renameFile(i); } }, [
        hasErr ? el("span", { class: "dot" }) : null, f.name,
        state.files.length > 1 ? el("span", { class: "x", text: "×", title: "Delete file",
          onclick: function (ev) { ev.stopPropagation(); deleteFile(i); } }) : null
      ]);
      tabs.appendChild(tab);
    });
    tabs.appendChild(el("button", { class: "tab add", text: "+ file", title: "Add a module to the package", onclick: addFile }));
  }

  function validName(name) { return /^[A-Za-z_][A-Za-z0-9_]{0,63}\.(dk|dks|dmf)$/.test(name); }

  function addFile() {
    if (state.debug) { toast("Stop debugging before changing files."); return; }
    var ext = lang().source_ext;
    var name = prompt("New module name (e.g. helpers" + ext + "):", "module" + (state.files.length) + ext);
    if (!name) return;
    if (!/\.(dk|dks|dmf)$/.test(name)) name += ext;
    if (!validName(name)) return alert("Use letters, digits and _ only, ending in .dk, .dks or .dmf.");
    if (state.files.some(function (f) { return f.name === name; })) return alert(name + " already exists.");
    var mod = name.replace(/\.[^.]+$/, "");
    var body = ext === ".dk" ? "# Module " + mod + ": use it from main.dk with `import " + mod + ";` and " + mod + ".name\nimport core.builtins.*;\n\n" : "";
    state.files.push({ name: name, content: body });
    state.active = state.files.length - 1;
    renderAll(); save();
  }
  function renameFile(i) {
    if (state.debug) { toast("Stop debugging before changing files."); return; }
    var name = prompt("Rename file:", state.files[i].name);
    if (!name || name === state.files[i].name) return;
    if (!validName(name)) return alert("Use letters, digits and _ only, ending in .dk, .dks or .dmf.");
    if (state.files.some(function (f) { return f.name === name; })) return alert(name + " already exists.");
    state.files[i].name = name;
    renderAll(); save();
  }
  function deleteFile(i) {
    if (state.debug) { toast("Stop debugging before changing files."); return; }
    if (!confirm("Delete " + state.files[i].name + "?")) return;
    state.files.splice(i, 1);
    state.active = Math.max(0, Math.min(state.active, state.files.length - 1));
    renderAll(); save();
  }

  function renderAll() { renderTabs(); renderEditor(); }

  // Editing helpers: Tab / Shift+Tab indent, Enter keeps indentation, Ctrl+Enter runs.
  function onKeyDown(e) {
    var ta = e.target, v = ta.value, s = ta.selectionStart, end = ta.selectionEnd;
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); run(); return; }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); share(); return; }
    if (e.key === "Tab") {
      e.preventDefault();
      var lineStart = v.lastIndexOf("\n", s - 1) + 1;
      if (s === end && !e.shiftKey) { insert(ta, "    "); return; }
      var block = v.slice(lineStart, end), changed;
      if (e.shiftKey) changed = block.replace(/^ {1,4}/gm, "");
      else changed = block.replace(/^/gm, "    ");
      ta.value = v.slice(0, lineStart) + changed + v.slice(end);
      ta.selectionStart = lineStart; ta.selectionEnd = lineStart + changed.length;
      onInput();
      return;
    }
    if (e.key === "Enter" && !e.shiftKey) {
      var ls = v.lastIndexOf("\n", s - 1) + 1;
      var indent = (v.slice(ls, s).match(/^\s*/) || [""])[0];
      var before = v.slice(0, s).trimEnd();
      if (before.slice(-1) === "{") indent += "    ";
      e.preventDefault();
      insert(ta, "\n" + indent);
      return;
    }
    if (e.key === "}") {
      var ls2 = v.lastIndexOf("\n", s - 1) + 1;
      if (/^\s+$/.test(v.slice(ls2, s)) && s === end) {
        e.preventDefault();
        var cut = Math.max(ls2, s - 4);
        ta.value = v.slice(0, cut) + "}" + v.slice(s);
        ta.selectionStart = ta.selectionEnd = cut + 1;
        onInput();
      }
    }
  }
  function insert(ta, text) {
    var s = ta.selectionStart, e = ta.selectionEnd;
    if (document.execCommand && document.execCommand("insertText", false, text)) return; // keeps undo history
    ta.value = ta.value.slice(0, s) + text + ta.value.slice(e);
    ta.selectionStart = ta.selectionEnd = s + text.length;
    onInput();
  }
  function onInput() {
    var f = current();
    if (!f) return;
    f.content = $("code").value;
    state.dirty = true;
    if (state.diagnostics.length) {
      state.diagnostics = state.diagnostics.filter(function (d) { return d.file !== f.name; });
      renderTabs();
      updateErrorBadge();
    }
    renderEditor();
    saveSoon();
  }

  function goTo(file, line, col) {
    var i = state.files.findIndex(function (f) { return f.name === file; });
    if (i < 0) return;
    state.active = i;
    renderAll();
    var ta = $("code"), lines = ta.value.split("\n"), pos = 0;
    for (var k = 0; k < line - 1 && k < lines.length; k++) pos += lines[k].length + 1;
    pos += Math.max(0, (col || 1) - 1);
    ta.focus();
    ta.setSelectionRange(pos, pos);
    ta.scrollTop = Math.max(0, (line - 6) * 20);
    syncScroll();
  }

  // ---------------------------------------------------------------- output
  function showOut(name) {
    document.querySelectorAll(".out-tabs button").forEach(function (b) { b.classList.toggle("active", b.dataset.out === name); });
    ["output", "compiler", "ir", "compare", "debugger"].forEach(function (n) { $("out-" + n).hidden = n !== name; });
  }

  function exitText(r) {
    if (!r) return "";
    if (r.timed_out) return "stopped: time limit exceeded";
    if (r.signal) return "killed by " + r.signal + (r.signal === "SIGSEGV" ? " (invalid memory access)" : r.signal === "SIGABRT" ? " (panic / abort)" : "");
    return "exit code " + r.exit_code;
  }

  function renderDiagnostics(container, diags) {
    var names = state.files.map(function (f) { return f.name; });
    var mine = diags.filter(function (d) { return names.indexOf(d.file) >= 0 || d.severity === "error"; });
    if (!mine.length) return;
    var ul = el("ul", { class: "diag-list" });
    mine.forEach(function (d) {
      var clickable = names.indexOf(d.file) >= 0;
      ul.appendChild(el("li", { class: d.severity, title: clickable ? "Go to " + d.file + ":" + d.line : "",
        onclick: function () { if (clickable) goTo(d.file, d.line, d.column); } }, [
        el("code", { text: d.file + ":" + d.line + ":" + d.column }), d.severity + ": " + d.message
      ]));
    });
    container.appendChild(ul);
  }

  function updateErrorBadge() {
    var errors = state.diagnostics.filter(function (d) { return d.severity === "error"; }).length;
    var compTab = document.querySelector('.out-tabs button[data-out="compiler"]');
    compTab.innerHTML = "Compiler" + (errors ? ' <span class="count">' + errors + "</span>" : "");
  }

  function renderResult(res) {
    state.lastResult = res;
    state.diagnostics = res.diagnostics || [];
    renderAll();
    var out = $("out-output"), comp = $("out-compiler"), ir = $("out-ir");
    out.innerHTML = ""; comp.innerHTML = "";
    var c = res.compile || {}, r = res.run;
    var errors = state.diagnostics.filter(function (d) { return d.severity === "error"; }).length;

    // Compiler tab
    comp.appendChild(el("div", { class: "section-label", text: res.compiler + (c.duration != null ? " · " + c.duration.toFixed(2) + " s" : "") }));
    renderDiagnostics(comp, state.diagnostics);
    if (c.output) comp.appendChild(el("pre", { html: ansiToHtml(c.output) }));
    else if (c.ok) comp.appendChild(el("div", { class: "placeholder", text: "No warnings or errors." }));
    if (c.log) {
      comp.appendChild(el("div", { class: "section-label", text: "Build log" }));
      comp.appendChild(el("pre", { class: "meta", text: stripAnsi(c.log) }));
    }
    updateErrorBadge();

    // Output tab
    if (!c.ok && res.mode !== "script") {
      out.appendChild(el("div", { class: "section-label exit-bad", text: c.timed_out ? "Compilation timed out" : "Compilation failed" }));
      renderDiagnostics(out, state.diagnostics.filter(function (d) { return d.severity === "error"; }).slice(0, 5));
      if (!state.diagnostics.length && c.output) out.appendChild(el("pre", { class: "stderr", html: ansiToHtml(c.output) }));
      out.appendChild(el("div", { class: "meta", text: "Details in the Compiler tab." }));
    } else if (res.mode === "ir") {
      out.appendChild(el("div", { class: "placeholder", text: "Compiled. See the IR tab." }));
    }
    if (r) {
      out.appendChild(el("pre", { text: r.stdout || "" }));
      if (!r.stdout && !r.stderr) out.appendChild(el("div", { class: "placeholder", text: "(no output)" }));
      if (r.stderr) { out.appendChild(el("div", { class: "section-label", text: "stderr" })); out.appendChild(el("pre", { class: "stderr", html: ansiToHtml(r.stderr) })); }
      var ok = r.exit_code === 0 && !r.signal && !r.timed_out;
      var meta = el("div", { class: "meta" }, [el("span", { class: ok ? "exit-ok" : "exit-bad", text: exitText(r) }),
        " · ran in " + (r.duration || 0).toFixed(2) + " s" + (r.truncated ? " · output truncated" : "")]);
      out.appendChild(meta);
    }

    // IR tab
    if (res.mode === "ir") {
      ir.innerHTML = "";
      if (res.ir != null) ir.appendChild(el("pre", { html: res.ir ? H.highlight(res.ir) : "(empty)" }));
      else ir.appendChild(el("div", { class: "placeholder", text: "No IR: compilation failed." }));
    }

    showOut(res.mode === "ir" && c.ok ? "ir" : (!c.ok && errors ? "compiler" : "output"));
    if (!c.ok && errors && res.mode !== "script") showOut("output");
    var where = "Duckling " + res.version;
    if (!c.ok) setStatus(where + ": compilation failed" + (errors ? " (" + errors + " error" + (errors > 1 ? "s" : "") + ")" : "") + ".");
    else if (r) setStatus(where + ": compiled in " + (c.duration != null ? c.duration.toFixed(2) + " s" : "-") + ", " + exitText(r) + ".");
    else setStatus(where + ": compiled.");
    var firstErr = state.diagnostics.find(function (d) { return d.severity === "error" && state.files.some(function (f) { return f.name === d.file; }); });
    if (firstErr && current() && firstErr.file !== current().name) {
      var i = state.files.findIndex(function (f) { return f.name === firstErr.file; });
      if (i >= 0) { state.active = i; renderAll(); }
    }
  }

  function request() {
    return { version: state.version, files: state.files, stdin: $("stdin").value, mode: state.mode, ir: state.ir, opt: state.opt };
  }

  function setBusy(b) {
    state.busy = b;
    ["run", "compare", "share"].forEach(function (id) { $(id).disabled = b; });
    $("debug").disabled = b || !lang().debug;
  }

  function run() {
    if (state.busy) return;
    if (state.debug) stopDebug(true);
    if (!filesFitVersion()) { offerExampleForVersion(); return; }
    setBusy(true);
    setStatus("Compiling with Duckling " + state.version + "…", true);
    api("/api/run", request()).then(renderResult).catch(function (err) {
      setStatus("Error: " + err.message);
      showBanner(err.message, [["Dismiss", hideBanner]], true);
    }).then(function () { setBusy(false); save(); });
  }

  function compare() {
    if (state.busy) return;
    setBusy(true);
    setStatus("Running on every installed compiler version…", true);
    var versions = state.toolchains.map(function (t) { return t.version; });
    api("/api/compare", { versions: versions, files: state.files, stdin: $("stdin").value, opt: state.opt }).then(function (data) {
      var box = $("out-compare");
      box.innerHTML = "";
      var table = el("table", { class: "cmp-table" }, [el("thead", {}, [el("tr", {}, [el("th", { text: "Version" }), el("th", { text: "Result" }), el("th", { text: "Output / first error" })])])]);
      var body = el("tbody"), seen = {};
      data.results.forEach(function (res) {
        var status, cls, text;
        if (res.error) { status = "n/a"; cls = "na"; text = res.error; }
        else if (!res.compile.ok) {
          status = "compile error"; cls = "bad";
          var d = (res.diagnostics || []).find(function (x) { return x.severity === "error"; });
          text = d ? d.file + ":" + d.line + ": " + d.message : stripAnsi(res.compile.output).split("\n").slice(0, 4).join("\n");
        } else {
          var r = res.run, ok = r.exit_code === 0 && !r.signal && !r.timed_out;
          status = ok ? "ok" : exitText(r); cls = ok ? "ok" : "bad";
          text = r.stdout + (r.stderr ? "\n[stderr] " + r.stderr : "");
        }
        var key = cls + "|" + text, same = seen[key];
        if (!same) seen[key] = res.version;
        var t = state.byVersion[res.version] || {};
        body.appendChild(el("tr", {}, [
          el("td", {}, [el("strong", { text: res.version }), " ", el("span", { class: "badge " + (t.channel || "custom"), text: t.channel || "" })]),
          el("td", { class: "cmp-status " + cls, text: status }),
          el("td", {}, [same ? el("span", { class: "same-note", text: "same as " + same }) : el("pre", { text: text || "(no output)" })])
        ]));
      });
      table.appendChild(body);
      box.appendChild(table);
      showOut("compare");
      setStatus("Compared " + data.results.length + " versions.");
    }).catch(function (err) { setStatus("Error: " + err.message); }).then(function () { setBusy(false); });
  }

  function share() {
    if (state.busy) return;
    api("/api/share", request()).then(function (data) {
      var url = location.origin + "/s/" + data.id;
      history.replaceState(null, "", "/s/" + data.id);
      var done = function () { toast("Link copied: " + url); };
      if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(url).then(done, function () { prompt("Share this link:", url); });
      else prompt("Share this link:", url);
      setStatus("Shared as " + url + " (pinned to Duckling " + state.version + ").");
    }).catch(function (err) { showBanner(err.message, [["Dismiss", hideBanner]], true); });
  }

  // ---------------------------------------------------------------- debugger
  // A session lives on the server; every call returns a snapshot: state (running / paused /
  // exited / error), location, call stack, variables of the selected frame, program output and
  // breakpoint verification. While the program runs, the page long-polls /api/debug/state.
  function startDebug() {
    if (state.busy) return;
    var l = lang();
    if (!l.debug) {
      var newest = state.toolchains.find(function (t) { return t.language && t.language.debug; });
      showBanner("Duckling " + state.version + " has no debugger (it arrived with Duckling 0.3).",
        [newest ? ["Switch to Duckling " + newest.version, function () { setVersion(newest.version, { keepFiles: true }).then(save); }] : null,
         ["Dismiss", hideBanner]]);
      return;
    }
    if (state.mode === "script") { showBanner("The debugger works with programs (main.dk), not scripts. Switch to Run mode.", [["Dismiss", hideBanner]]); return; }
    if (!filesFitVersion()) { offerExampleForVersion(); return; }
    if (state.debug) stopDebug(true);
    setDebugState("Starting…");
    setDebugNote("");
    if (!Object.keys(state.breakpoints).length) toast("Tip: click a line number to set a breakpoint, or use Pause / Step while it runs.");
    setBusy(true);
    setStatus("Compiling for the Duckling VM and starting the debugger…", true);
    api("/api/debug/start", { version: state.version, files: state.files, stdin: $("stdin").value, breakpoints: state.breakpoints })
      .then(function (res) {
        if (!res.debug) {          // compilation failed: show it like a normal run
          renderResult({ version: res.version, compiler: res.compiler, mode: "run", compile: res.compile, run: null, diagnostics: res.diagnostics });
          return;
        }
        state.diagnostics = [];
        state.debug = { session: res.debug.session, snap: null, frame: 0, temps: false, polling: false, prevValues: {}, version: res.version };
        setDebugState("Starting…");
        setDebugNote("");
        $("debugbar").hidden = false;
        hideBanner();
        applySnapshot(res.debug);
        showOut("debugger");
      })
      .catch(function (err) { setStatus("Error: " + err.message); showBanner(err.message, [["Dismiss", hideBanner]], true); })
      .then(function () { setBusy(false); });
  }

  function debugCall(path, body) {
    if (!state.debug) return Promise.resolve(null);
    body.session = state.debug.session;
    body.frame = state.debug.frame;
    body.temps = state.debug.temps;
    var sessionAtCall = state.debug.session;
    return api(path, body).then(function (snap) {
      if (state.debug && state.debug.session === sessionAtCall) applySnapshot(snap);
      return snap;
    }).catch(function (err) {
      if (/session has ended/.test(err.message)) { endDebug("The debugging session has ended."); return null; }
      setDebugNote(err.message);
      return null;
    });
  }

  function debugAction(name) {
    if (!state.debug) return;
    if (name === "stop") { stopDebug(false); return; }
    var snap = state.debug.snap || {};
    if (name !== "pause" && snap.state !== "paused") return;
    if (name === "pause" && snap.state !== "running") return;
    if (name !== "pause") state.debug.frame = 0;
    rememberValues();
    setDebugState("Running…");
    setDebugNote("");
    debugCall("/api/debug/action", { action: name });
  }

  function stopDebug(silent) {
    if (!state.debug) return;
    var sid = state.debug.session;
    api("/api/debug/action", { action: "stop", session: sid }).catch(function () {});
    endDebug(silent ? "" : "Debugging stopped.");
  }

  function endDebug(message) {
    var last = state.debug && state.debug.snap;
    state.debug = null;
    $("debugbar").hidden = true;
    renderAll();
    if (message) setStatus(message);
    if (last && last.state === "exited") {
      setStatus("Program finished" + (last.exit_code != null ? " with exit code " + last.exit_code : "") + ". Debugging ended.");
    }
  }

  function setDebugState(text) { $("debug-state").textContent = text; }
  function setDebugNote(text) { $("debug-note").textContent = text || ""; }

  function applySnapshot(snap) {
    if (!state.debug || !snap) return;
    state.debug.snap = snap;
    state.debug.frame = snap.frame || 0;
    var st = snap.state;
    document.querySelectorAll("#debugbar [data-dbg]").forEach(function (b) {
      var a = b.dataset.dbg;
      b.disabled = a === "stop" ? false : a === "pause" ? st !== "running" : st !== "paused";
    });
    $("debug-input").hidden = !(st === "running" && snap.waiting_for_input);
    var where = snap.location ? snap.location.file + ":" + snap.location.line : "";
    var fn = snap.stack && snap.stack[0] ? snap.stack[0].function + "()" : "";
    if (st === "paused") setDebugState("Paused" + (where ? " at " + where : "") + (fn ? " in " + fn : ""));
    else if (st === "running") setDebugState(snap.waiting_for_input ? "Waiting for input…" : "Running…");
    else if (st === "exited") setDebugState("Program finished" + (snap.exit_code != null ? " (exit code " + snap.exit_code + ")" : ""));
    else if (st === "error") setDebugState("Debugger stopped");
    setDebugNote(snap.message || (snap.output_truncated ? "Output truncated." : ""));
    if (st === "running" && snap.waiting_for_input) setTimeout(function () { $("debug-input-text").focus(); }, 0);

    // output
    var out = $("out-output");
    out.innerHTML = "";
    out.appendChild(el("pre", { text: snap.output || "" }));
    if (!snap.output) out.appendChild(el("div", { class: "placeholder", text: "(no output yet)" }));
    if (st === "exited" && snap.exit_code != null) {
      out.appendChild(el("div", { class: "meta" }, [el("span", { class: snap.exit_code === 0 ? "exit-ok" : "exit-bad", text: "exit code " + snap.exit_code })]));
    }

    // jump to the paused line
    if (st === "paused" && snap.location) {
      var fr = snap.stack[state.debug.frame] && snap.stack[state.debug.frame].file ? snap.stack[state.debug.frame] : snap.location;
      var idx = state.files.findIndex(function (f) { return f.name === fr.file; });
      if (idx >= 0 && idx !== state.active) state.active = idx;
      renderAll();
      revealLine(fr.line);
    } else {
      renderAll();
    }
    renderDebugPanel(snap);
    setStatus("Debugging with Duckling " + state.debug.version + ": " + $("debug-state").textContent);

    if (st === "exited" || st === "error") {
      var msg = st === "error" ? (snap.message || "The debugger stopped.") : "";
      var dbg = state.debug;
      setTimeout(function () { if (state.debug === dbg) endDebug(msg); }, 50);
      if (st === "exited") showOut("output");
      return;
    }
    if (st === "running" && !state.debug.polling) poll();
  }

  function poll() {
    if (!state.debug) return;
    var dbg = state.debug;
    dbg.polling = true;
    api("/api/debug/state", { session: dbg.session, since: dbg.snap.version, wait: 8, frame: 0, temps: dbg.temps })
      .then(function (snap) {
        dbg.polling = false;
        if (state.debug !== dbg) return;
        applySnapshot(snap);
      })
      .catch(function (err) {
        dbg.polling = false;
        if (state.debug !== dbg) return;
        if (/session has ended/.test(err.message)) endDebug("The debugging session has ended.");
        else setTimeout(poll, 1000);
      });
  }

  function revealLine(line) {
    var ta = $("code");
    var top = (line - 1) * 20, view = ta.clientHeight;
    if (top < ta.scrollTop + 20 || top > ta.scrollTop + view - 60) ta.scrollTop = Math.max(0, top - view / 3);
    syncScroll();
  }

  function rememberValues() {
    var snap = state.debug && state.debug.snap;
    var prev = {};
    if (snap && snap.state === "paused") {
      var key = (snap.stack[state.debug.frame] || {}).function || "";
      (function walk(list, path) {
        (list || []).forEach(function (v) { prev[path + v.name] = v.value; walk(v.children, path + v.name + "."); });
      })(snap.variables, key + ":");
    }
    state.debug.prevValues = prev;
  }

  function renderDebugPanel(snap) {
    var box = $("out-debugger");
    box.innerHTML = "";
    if (snap.state !== "paused") {
      box.appendChild(el("div", { class: "placeholder", text: snap.state === "running"
        ? (snap.waiting_for_input ? "The program is waiting for input: type it in the field at the top right and press Send." : "The program is running. Press Pause to stop it where it is.")
        : "Not paused." }));
      return;
    }
    box.appendChild(el("div", { class: "dbg-section", text: "Call stack" }));
    var ul = el("ul", { class: "stack-list" });
    snap.stack.forEach(function (f, i) {
      ul.appendChild(el("li", {
        class: (i === state.debug.frame ? "selected " : "") + (f.library ? "library" : ""),
        title: f.library ? "Library code" : "Show this frame",
        onclick: function () { selectFrame(i); }
      }, [el("span", { text: f.function + "()" }), el("span", { class: "where", text: f.file ? f.file + ":" + f.line : "library" })]));
    });
    box.appendChild(ul);

    var head = el("div", { class: "dbg-section" }, [el("span", { text: "Variables" })]);
    var cb = el("input", { type: "checkbox" });
    cb.checked = state.debug.temps;
    cb.addEventListener("change", function () { state.debug.temps = cb.checked; debugCall("/api/debug/state", {}); });
    head.appendChild(el("label", { title: "Also show values the compiler created for intermediate results" }, [cb, " compiler temporaries"]));
    box.appendChild(head);
    var vars = el("div", { class: "vars" });
    var key = (snap.stack[state.debug.frame] || {}).function || "";
    var prev = state.debug.prevValues || {};
    var hasPrev = Object.keys(prev).length > 0;
    function node(v, path) {
      var changed = hasPrev && prev[path + v.name] !== undefined && prev[path + v.name] !== v.value;
      var label = [el("span", { class: "vname", text: v.name }), " = ", el("span", { class: "vval", text: v.value }), " ",
        el("span", { class: "vtype", text: v.type ? ": " + v.type : "" })];
      if (v.children && v.children.length) {
        var d = el("details", { class: (v.temp ? "temp " : "") + (changed ? "changed" : "") }, [el("summary", {}, label)]);
        if (v.children.length <= 8) d.open = false;
        v.children.forEach(function (c) { d.appendChild(node(c, path + v.name + ".")); });
        return d;
      }
      return el("div", { class: "leaf " + (v.temp ? "temp " : "") + (changed ? "changed" : "") }, label);
    }
    if (!snap.variables.length) vars.appendChild(el("div", { class: "placeholder", text: "No variables here yet." }));
    snap.variables.forEach(function (v) { vars.appendChild(node(v, key + ":")); });
    box.appendChild(vars);
    box.appendChild(el("div", { class: "dbg-help", html:
      "<kbd>F5</kbd> continue · <kbd>F10</kbd> step over · <kbd>F11</kbd> step into · <kbd>Shift</kbd>+<kbd>F11</kbd> step out · " +
      "<kbd>Shift</kbd>+<kbd>F5</kbd> stop · <kbd>F9</kbd> breakpoint on the cursor line. Changed values are highlighted. " +
      "The debugger runs your program on the Duckling VM (Duckling 0.3+). Known 0.3 limits: breakpoints on a function's " +
      "first lines stop when the function starts, and a few lines cannot be stopped on." }));
  }

  function selectFrame(i) {
    if (!state.debug) return;
    state.debug.frame = i;
    debugCall("/api/debug/state", {});
  }

  // ---------------------------------------------------------------- persistence
  var saveTimer = null;
  function saveSoon() { clearTimeout(saveTimer); saveTimer = setTimeout(save, 400); }
  function save() {
    try {
      localStorage.setItem(STORAGE, JSON.stringify({ version: state.version, files: state.files, active: state.active,
        stdin: $("stdin").value, mode: state.mode, ir: state.ir, opt: state.opt, breakpoints: state.breakpoints }));
    } catch (e) { /* storage full or disabled */ }
  }
  function restore() {
    try { return JSON.parse(localStorage.getItem(STORAGE) || "null"); } catch (e) { return null; }
  }

  function applyWorkspace(ws) {
    state.files = (ws.files || []).filter(function (f) { return f && validName(f.name) && typeof f.content === "string"; });
    state.active = Math.min(ws.active || 0, Math.max(0, state.files.length - 1));
    state.mode = ws.mode || "run";
    state.ir = ws.ir || state.ir;
    state.opt = ws.opt || "0";
    state.breakpoints = {};
    if (ws.breakpoints && typeof ws.breakpoints === "object") {
      Object.keys(ws.breakpoints).forEach(function (k) {
        var v = ws.breakpoints[k];
        if (Array.isArray(v)) state.breakpoints[k] = v.filter(function (n) { return typeof n === "number"; });
      });
    }
    $("stdin").value = ws.stdin || "";
  }

  // ---------------------------------------------------------------- theme
  function initTheme() {
    var saved = localStorage.getItem("dpg-theme");
    var dark = saved ? saved === "dark" : window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    $("theme").addEventListener("click", function () {
      var next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      document.documentElement.dataset.theme = next;
      localStorage.setItem("dpg-theme", next);
    });
  }

  // ---------------------------------------------------------------- start
  function bind() {
    var code = $("code");
    code.addEventListener("input", onInput);
    code.addEventListener("keydown", onKeyDown);
    code.addEventListener("scroll", syncScroll);
    $("stdin").addEventListener("input", saveSoon);
    $("stdin").addEventListener("keydown", function (e) { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); run(); } });
    $("run").addEventListener("click", run);
    $("debug").addEventListener("click", startDebug);
    document.querySelectorAll("#debugbar [data-dbg]").forEach(function (b) {
      b.addEventListener("click", function () { debugAction(b.dataset.dbg); });
    });
    $("debug-input").addEventListener("submit", function (e) {
      e.preventDefault();
      var text = $("debug-input-text").value;
      $("debug-input-text").value = "";
      if (state.debug) debugCall("/api/debug/action", { action: "input", text: text });
    });
    $("gutter").addEventListener("click", function (e) {
      var line = e.target && e.target.dataset && Number(e.target.dataset.line);
      if (line) toggleBreakpoint(line);
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "F9") {
        e.preventDefault();
        var ta = $("code"), line = ta.value.slice(0, ta.selectionStart).split("\n").length;
        toggleBreakpoint(line);
        return;
      }
      if (!state.debug) { if (e.key === "F5" && !e.shiftKey && !$("debug").disabled) { e.preventDefault(); startDebug(); } return; }
      var map = { F5: e.shiftKey ? "stop" : "continue", F10: "step_over", F11: e.shiftKey ? "step_out" : "step_into" };
      if (map[e.key]) { e.preventDefault(); debugAction(map[e.key]); }
    });
    window.addEventListener("pagehide", function () {
      if (state.debug && navigator.sendBeacon) {
        navigator.sendBeacon("/api/debug/action", JSON.stringify({ action: "stop", session: state.debug.session }));
      }
    });
    $("compare").addEventListener("click", compare);
    $("share").addEventListener("click", share);
    $("version").addEventListener("change", function () { setVersion(this.value, { keepFiles: true }).then(save); });
    $("examples").addEventListener("change", function () { if (this.value !== "") loadExample(Number(this.value)); this.value = ""; });
    $("ir-kind").addEventListener("change", function () { state.ir = this.value; save(); });
    $("opt").addEventListener("change", function () { state.opt = this.value; save(); });
    document.querySelectorAll("#modes button").forEach(function (b) {
      b.addEventListener("click", function () {
        if (b.disabled) return;
        state.mode = b.dataset.mode;
        renderMode();
        if (state.mode === "script" && !filesFitVersion()) {
          var idx = state.examples.findIndex(function (ex) { return ex.mode === "script"; });
          showBanner("Script mode runs " + lang().script_entry + " (top-level statements, no main) on the Duckling VM.", [
            idx >= 0 ? ["Load script example", function () { loadExample(idx, false); hideBanner(); }] : null,
            ["Dismiss", hideBanner]]);
        } else hideBanner();
        renderTabs();
        save();
      });
    });
    document.querySelectorAll(".out-tabs button").forEach(function (b) { b.addEventListener("click", function () { showOut(b.dataset.out); }); });
    document.addEventListener("keydown", function (e) {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && e.target.id !== "code" && e.target.id !== "stdin") { e.preventDefault(); run(); }
    });
  }

  function start() {
    initTheme();
    bind();
    api("/api/toolchains").then(function (data) {
      state.toolchains = data.toolchains || [];
      state.defaultVersion = data.default;
      state.sandbox = data.sandbox || {};
      state.toolchains.forEach(function (t) { state.byVersion[t.version] = t; });
      if (!state.toolchains.length) {
        showBanner("No Duckling compiler is installed on this server. Ask your teacher to run: python3 scripts/toolchains.py sync", [], true);
        return;
      }
      $("sandbox-info").textContent = state.sandbox.network_isolated ? " · Programs run without network access." : "";
      populateVersions();
      var params = new URLSearchParams(location.search);
      var shareMatch = location.pathname.match(/^\/s\/([A-Za-z0-9]+)$/);
      if (shareMatch) return openShare(shareMatch[1]);
      var ws = restore();
      var wanted = params.get("version") || (ws && ws.version) || state.defaultVersion;
      if (ws && ws.files && ws.files.length) {
        applyWorkspace(ws);
        return setVersion(wanted, { keepFiles: true }).then(function () { renderAll(); setStatus("Restored your last session."); });
      }
      return setVersion(wanted).then(function () { loadExample(0, true); setStatus("Ready. Pick an example or start typing."); });
    }).catch(function (err) {
      showBanner("Cannot reach the playground server: " + err.message, [["Retry", function () { location.reload(); }]], true);
    });
  }

  function openShare(id) {
    return api("/api/share/" + id).then(function (data) {
      applyWorkspace(data);
      var available = !!state.byVersion[data.version];
      return setVersion(available ? data.version : state.defaultVersion, { keepFiles: true }).then(function () {
        renderAll();
        state.dirty = false;
        var newest = state.defaultVersion;
        if (!available) {
          showBanner("This program was written for Duckling " + data.version + ", which is no longer installed. Showing it with " + state.version + ".", [
            ["Compare versions", compare], ["Dismiss", hideBanner]]);
        } else if (newest && newest !== data.version) {
          showBanner("Shared program pinned to Duckling " + data.version + ". The default compiler is now " + newest + ".", [
            ["Try on " + newest, function () { setVersion(newest, { keepFiles: true }); hideBanner(); }],
            ["Compare versions", function () { hideBanner(); compare(); }],
            ["Dismiss", hideBanner]]);
        }
        setStatus("Opened shared program " + id + " (Duckling " + data.version + ").");
      });
    }).catch(function (err) {
      showBanner(err.message, [["Start fresh", function () { location.href = "/"; }]], true);
    });
  }

  start();
})();
