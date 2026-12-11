// Minimal syntax highlighter for Duckling (.dk / .dks / .dmf). No dependencies.
(function (global) {
  "use strict";
  var KEYWORDS = new Set(["fun", "var", "let", "const", "if", "else", "while", "for", "in", "return",
    "class", "struct", "import", "and", "or", "not", "ref", "mut", "as", "break", "continue", "match",
    "enum", "extern", "copy", "move", "true", "false", "null", "this", "type", "using", "pub", "where"]);
  var TYPES = new Set(["i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "f32", "f64", "bool", "char",
    "str", "byte", "List", "String", "ptr", "cptr", "manyptr", "slice"]);

  function esc(s) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }
  function span(cls, text) { return '<span class="' + cls + '">' + esc(text) + "</span>"; }

  // Highlight an f-string body: {expr} parts are highlighted as code.
  function fstring(text) {
    var out = "", i = 0, start = 0;
    while (i < text.length) {
      if (text[i] === "\\") { i += 2; continue; }
      if (text[i] === "{") {
        var depth = 1, j = i + 1;
        while (j < text.length && depth > 0) { if (text[j] === "{") depth++; else if (text[j] === "}") depth--; j++; }
        out += span("tok-str", text.slice(start, i + 1));
        out += '<span class="tok-interp">' + line(text.slice(i + 1, j - 1)) + "</span>";
        out += span("tok-str", "}");
        i = start = j;
        continue;
      }
      i++;
    }
    return out + span("tok-str", text.slice(start));
  }

  var TOKEN = /(#.*$)|(f?"(?:[^"\\]|\\.)*"?)|('(?:[^'\\]|\\.)*'?)|(\b\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?(?:[iuf](?:8|16|32|64))?\b)|([A-Za-z_][A-Za-z0-9_]*)|(->|==|!=|<=|>=|\+\+|\+=|-=|\*=|\/=|[-+*\/%<>=!&|^~:.;,()\[\]{}])/g;

  function line(src) {
    // A fresh RegExp per call: f-string parts call line() recursively, and a shared /g regex
    // would have its lastIndex reset under the outer loop.
    var re = new RegExp(TOKEN.source, "g");
    var out = "", last = 0, m;
    while ((m = re.exec(src)) !== null) {
      if (m.index > last) out += esc(src.slice(last, m.index));
      var t = m[0];
      if (m[1]) out += span("tok-com", t);
      else if (m[2]) out += t[0] === "f" ? fstring(t) : span("tok-str", t);
      else if (m[3]) out += span("tok-str", t);
      else if (m[4]) out += span("tok-num", t);
      else if (m[5]) {
        if (KEYWORDS.has(t)) out += span("tok-kw", t);
        else if (TYPES.has(t)) out += span("tok-type", t);
        else if (/^[A-Z]/.test(t)) out += span("tok-type", t);
        else if (src[re.lastIndex] === "(") out += span("tok-fn", t);
        else out += esc(t);
      } else out += span("tok-op", t);
      last = re.lastIndex;
      if (t.length === 0) re.lastIndex++;
    }
    return out + esc(src.slice(last));
  }

  // Returns HTML for the whole source. errorLines: Set of 1-based line numbers with errors;
  // currentLine: the line where the debugger is paused (or 0).
  function highlight(source, errorLines, currentLine) {
    var lines = source.split("\n");
    return lines.map(function (l, i) {
      var html = line(l);
      if (currentLine === i + 1) return '<span class="line-current">' + (html || " ") + "</span>";
      return errorLines && errorLines.has(i + 1) ? '<span class="line-error">' + (html || " ") + "</span>" : html;
    }).join("\n") + "\n";
  }

  global.DucklingHighlight = { highlight: highlight, escape: esc };
})(window);
