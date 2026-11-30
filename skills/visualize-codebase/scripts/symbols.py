"""Function/class index and call graph, used by scan.py.

Python is parsed with `ast`, so definitions and most calls resolve exactly:
plain names, imported names and modules, `self.method()`, `self.attr.method()`
when `self.attr = SomeClass(...)` (or an annotated parameter) is assigned in
the class, inherited methods, and `Class(...)` constructors.
JS/TS and Go use regex heuristics: definitions are reliable, calls are
best effort. A call that only matches by a unique method name elsewhere in
the repo is kept but flagged `guess`.

Output (scan.json -> "symbols"):
  nodes: [{id, name, qual, kind, file, line, end, parent, sig, doc, async, deco, ext}]
  calls: [[from_id, to_id, count, kind]]   kind: 0 call, 1 guessed by name, 2 passed as a value
"""
from __future__ import annotations

import ast
import bisect
import builtins
import collections
import posixpath
import re
import sys

MAX_SYMBOLS = 9000
MAX_CALLS = 40000
MAX_EXTERNAL = 12
PY_BUILTINS = set(dir(builtins))
# Method names too common to link by name alone.
GENERIC = {
    "get", "set", "run", "execute", "update", "append", "add", "remove", "pop", "items", "keys",
    "values", "copy", "close", "open", "read", "write", "start", "stop", "send", "call", "format",
    "join", "split", "strip", "replace", "lower", "upper", "encode", "decode", "load", "dump",
    "dumps", "loads", "info", "debug", "warning", "error", "exception", "log", "invoke", "ainvoke",
    "render", "then", "map", "filter", "reduce", "push", "forEach", "toString", "emit", "on", "off",
    "next", "init", "main", "apply", "process", "handle", "parse", "validate", "save", "delete",
    "create", "find", "count", "sort", "extend", "insert", "clear", "exists", "mkdir", "exit",
    "sleep", "wait", "match", "search", "sub", "group", "print", "setdefault", "model_dump",
    "model_validate", "build", "reset", "fetch", "test", "check", "list", "show", "hide", "length",
}
JS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
JS_KEYWORDS = {
    "if", "for", "while", "switch", "catch", "function", "return", "typeof", "new", "await", "super",
    "import", "require", "constructor", "else", "do", "try", "with", "yield", "delete", "void", "in",
    "of", "case", "throw", "export", "class", "extends", "async", "this", "instanceof",
}
JS_GLOBALS = {"console", "Math", "JSON", "Object", "Array", "Promise", "Number", "String", "Date",
              "window", "document", "setTimeout", "setInterval", "clearTimeout", "parseInt",
              "parseFloat", "Boolean", "Error", "Symbol", "Map", "Set", "RegExp", "fetch"}
GO_KEYWORDS = {"if", "for", "switch", "func", "return", "go", "defer", "select", "make", "len",
               "append", "cap", "new", "panic", "print", "println", "copy", "delete", "close",
               "string", "int", "int64", "int32", "float64", "byte", "rune", "error", "recover",
               "bool", "uint", "uint64", "complex", "real", "imag", "min", "max", "clear"}


STDLIB_PY = set(getattr(sys, "stdlib_module_names", ())) | {"os", "sys", "re", "json", "time", "typing", "pathlib"}
NODE_BUILTINS = {"fs", "path", "child_process", "http", "https", "os", "crypto", "url", "util", "events", "stream",
                 "net", "zlib", "buffer", "process", "readline", "worker_threads", "assert", "dns", "tls", "querystring"}
# Calls worth knowing about at the system boundary: (kind, regex on the normalised dotted name / source text)
PY_SINKS = [
    ("code execution", r"^(exec|eval)$"),
    ("dynamic import", r"^(__import__|importlib\.import_module)$"),
    ("process spawn", r"^(subprocess\.(run|Popen|call|check_call|check_output|getoutput|getstatusoutput)|os\.(system|popen|exec\w*|spawn\w*|startfile)|asyncio\.create_subprocess_\w+)$"),
    ("unsafe deserialization", r"^(pickle\.loads?|marshal\.loads?|dill\.loads?|shelve\.open|joblib\.load|torch\.load|yaml\.(load|unsafe_load|full_load))$"),
    ("network", r"^(requests|httpx|aiohttp|websockets|urllib3)\.\w+|^urllib\.request\.(urlopen|Request)|^socket\.(socket|create_connection)|^http\.client\.\w+"),
    ("file deletion", r"^(shutil\.rmtree|os\.(remove|unlink|rmdir|removedirs))$"),
]
JS_SINKS = [
    ("code execution", r"(?<![\w.$])eval\s*\(|new\s+Function\s*\("),
    ("process spawn", r"(?<![\w$])(?:child_process\.)?(?:exec|execSync|spawn|spawnSync|execFile|execFileSync)\s*\("),
    ("html injection", r"dangerouslySetInnerHTML|\.innerHTML\s*="),
    ("network", r"(?<![\w.$])fetch\s*\(|axios(?:\.(?:get|post|put|patch|delete|request))?\s*\(|new\s+WebSocket\s*\("),
]
GO_SINKS = [
    ("process spawn", r"\bexec\.Command(?:Context)?\s*\("),
    ("network", r"\bhttp\.(?:Get|Post|PostForm|NewRequest\w*)\s*\(|\bnet\.Dial\w*\s*\("),
    ("file deletion", r"\bos\.RemoveAll\s*\("),
]


class FileCtx:
    def __init__(self, path: str, lang: str):
        self.path = path
        self.lang = lang
        self.top: dict[str, str] = {}                      # top-level name -> symbol id
        self.methods: dict[str, dict[str, str]] = collections.defaultdict(dict)  # class -> name -> id
        self.bases: dict[str, list[str]] = {}               # class -> base names (dotted)
        self.attr_types: dict[str, dict[str, str]] = collections.defaultdict(dict)  # class -> attr -> type
        self.imports: dict[str, tuple] = {}                 # alias -> ("module", file) | ("symbol", file, name) | ("pkg", dir)
        self.modalias: dict[str, str] = {}                  # python alias -> dotted module
        self.ext_names: set[str] = set()                    # names imported from outside the repo
        self.ext_src: dict[str, str] = {}                   # alias -> dotted origin, e.g. "run" -> "subprocess.run"


class Index:
    def __init__(self, R):
        self.R = R
        self.ctx: dict[str, FileCtx] = {}
        self.nodes: dict[str, dict] = {}
        self.raw: dict[str, list[tuple]] = {}               # symbol id -> call descriptors
        self.owner_class: dict[str, str | None] = {}        # symbol id -> class qual (methods)
        self.by_method: dict[tuple[str, str], list[str]] = collections.defaultdict(list)  # (lang, name) -> ids
        self.go_pkg: dict[str, dict[str, str]] = collections.defaultdict(dict)   # dir -> func name -> id
        self.go_methods: dict[str, dict[str, list[str]]] = collections.defaultdict(lambda: collections.defaultdict(list))
        self.py_call_lines: list[tuple[str, int, list[str]]] = []

    def add(self, ctx: FileCtx, *, qual: str, kind: str, line: int, end: int, parent: str | None,
            sig: str = "", doc: str = "", is_async: bool = False, deco: list[str] | None = None) -> str | None:
        if len(self.nodes) >= MAX_SYMBOLS:
            return None
        sid = f"{ctx.path}::{qual}"
        if sid in self.nodes:  # overloads / redefinitions: keep the first
            return sid
        name = qual.split(".")[-1]
        self.nodes[sid] = {
            "id": sid, "name": name, "qual": qual, "kind": kind, "file": ctx.path,
            "line": line, "end": max(end, line), "parent": parent, "sig": sig[:90], "doc": doc[:180],
            "async": is_async, "deco": deco or [], "ext": [],
        }
        if kind == "method":
            self.by_method[(ctx.lang, name)].append(sid)
        return sid


# ------------------------------------------------------------------ python
def _dotted(n) -> list[str] | None:
    parts = []
    while isinstance(n, ast.Attribute):
        parts.append(n.attr)
        n = n.value
    if isinstance(n, ast.Name):
        parts.append(n.id)
        return parts[::-1]
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "super":
        parts.append("super()")
        return parts[::-1]
    return None


def _py_module_file(R, src: str, dotted: str) -> str | None:
    if dotted.startswith("."):
        dots = len(dotted) - len(dotted.lstrip("."))
        d = posixpath.dirname(src)
        parts = d.split("/") if d else []
        if dots > 1:
            parts = parts[: max(0, len(parts) - (dots - 1))]
        rest = dotted.lstrip(".")
        p = "/".join(parts + (rest.split(".") if rest else []))
        for c in ((p + ".py") if rest else None, (p + "/" if p else "") + "__init__.py"):
            if c and c in R.files:
                return c
        return None
    return R.py_module(dotted)


def _py_calls(fn_node) -> list[tuple]:
    """Call descriptors for one function body, plus references to functions passed as values."""
    out = []
    nodes = list(ast.walk(fn_node))
    local_types: dict[str, str] = {}
    for n in nodes:  # x = SomeClass(...)  ->  x.method() resolves through SomeClass
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Call):
            t = _dotted(n.value.func)
            if t:
                local_types.setdefault(n.targets[0].id, ".".join(t))
    called, inner = set(), set()
    for n in nodes:
        if isinstance(n, ast.Call):
            called.add(id(n.func))
        if isinstance(n, ast.Attribute):
            inner.add(id(n.value))
    for n in nodes:  # obj.method / func used as a value (callback, graph node, map(fn, ...))
        if id(n) in called or id(n) in inner or not isinstance(getattr(n, "ctx", None), ast.Load):
            continue
        if isinstance(n, ast.Attribute):
            chain = _dotted(n)
            if not chain or len(chain) < 2:
                continue
            if chain[0] in ("self", "cls") and len(chain) == 2:
                out.append(("ref:self", chain[1]))
            elif len(chain) == 2 and chain[0] in local_types:
                out.append(("ref:lattr", local_types[chain[0]], chain[1]))
            elif chain[0] not in ("self", "cls"):
                out.append(("ref:attr", ".".join(chain[:-1]), chain[-1]))
        elif isinstance(n, ast.Name):
            out.append(("ref:name", n.id))
    for n in nodes:
        if not isinstance(n, ast.Call):
            continue
        chain = _dotted(n.func)
        if not chain:
            continue
        if len(chain) == 2 and chain[0] in local_types:
            out.append(("lattr", local_types[chain[0]], chain[1]))
        elif len(chain) == 1:
            out.append(("name", chain[0]))
        elif chain[0] in ("self", "cls"):
            if len(chain) == 2:
                out.append(("self", chain[1]))
            elif len(chain) == 3:
                out.append(("selfattr", chain[1], chain[2]))
        elif chain[0] == "super()":
            out.append(("super", chain[-1]))
        else:
            out.append(("attr", ".".join(chain[:-1]), chain[-1]))
    return out


def _py_sig(fn) -> str:
    a = fn.args
    names = [x.arg for x in a.posonlyargs + a.args if x.arg not in ("self", "cls")]
    if a.vararg:
        names.append("*" + a.vararg.arg)
    names += [x.arg for x in a.kwonlyargs]
    if a.kwarg:
        names.append("**" + a.kwarg.arg)
    return "(" + ", ".join(names) + ")"


def _short(node) -> str:
    try:
        return ast.unparse(node)[:40]
    except Exception:
        return ""


def _py_file(I: Index, path: str, text: str) -> None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return
    ctx = FileCtx(path, "py")
    I.ctx[path] = ctx
    R = I.R
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    ctx.modalias[a.asname] = a.name
                    f = _py_module_file(R, path, a.name)
                    if f:
                        ctx.imports[a.asname] = ("module", f)
                    else:
                        ctx.ext_names.add(a.asname)
                        ctx.ext_src[a.asname] = a.name
                else:
                    root = a.name.split(".")[0]
                    ctx.modalias.setdefault(root, root)
                    f = _py_module_file(R, path, a.name)
                    if f and "." not in a.name:
                        ctx.imports[root] = ("module", f)
                    elif not f:
                        ctx.ext_names.add(root)
                        ctx.ext_src.setdefault(root, root)
        elif isinstance(node, ast.ImportFrom):
            mod = "." * node.level + (node.module or "")
            modfile = _py_module_file(R, path, mod) if mod else None
            for a in node.names:
                if a.name == "*":
                    continue
                alias = a.asname or a.name
                joined = (mod + a.name) if (not mod or mod.endswith(".")) else f"{mod}.{a.name}"
                sub = _py_module_file(R, path, joined)
                if sub and (posixpath.basename(sub)[:-3] == a.name or sub.endswith(f"/{a.name}/__init__.py")):
                    ctx.imports[alias] = ("module", sub)
                elif modfile:
                    ctx.imports[alias] = ("symbol", modfile, a.name)
                elif not mod.startswith("."):
                    ctx.ext_names.add(alias)
                    ctx.ext_src[alias] = f"{mod}.{a.name}"

    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            chain = _dotted(n.func)
            if chain:
                I.py_call_lines.append((path, n.lineno, chain))
    module_calls = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            sid = I.add(ctx, qual=node.name, kind="function", line=node.lineno, end=node.end_lineno or node.lineno,
                        parent=None, sig=_py_sig(node), doc=(ast.get_docstring(node) or "").split("\n")[0],
                        is_async=isinstance(node, ast.AsyncFunctionDef), deco=[_short(d) for d in node.decorator_list[:2]])
            if sid:
                ctx.top[node.name] = sid
                I.raw[sid] = _py_calls(node)
                I.owner_class[sid] = None
        elif isinstance(node, ast.ClassDef):
            cid = I.add(ctx, qual=node.name, kind="class", line=node.lineno, end=node.end_lineno or node.lineno,
                        parent=None, sig="(" + ", ".join(_short(b) for b in node.bases) + ")" if node.bases else "",
                        doc=(ast.get_docstring(node) or "").split("\n")[0], deco=[_short(d) for d in node.decorator_list[:2]])
            if not cid:
                continue
            ctx.top[node.name] = cid
            ctx.bases[node.name] = [b for b in (".".join(_dotted(x) or []) for x in node.bases) if b]
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    t = _dotted(item.annotation)
                    if t:
                        ctx.attr_types[node.name][item.target.id] = ".".join(t)
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                qual = f"{node.name}.{item.name}"
                mid = I.add(ctx, qual=qual, kind="method", line=item.lineno, end=item.end_lineno or item.lineno,
                            parent=node.name, sig=_py_sig(item), doc=(ast.get_docstring(item) or "").split("\n")[0],
                            is_async=isinstance(item, ast.AsyncFunctionDef), deco=[_short(d) for d in item.decorator_list[:2]])
                if not mid:
                    continue
                ctx.methods[node.name][item.name] = mid
                I.raw[mid] = _py_calls(item)
                I.owner_class[mid] = node.name
                # attribute types: self.x = Cls(...) / self.x = param_with_annotation
                ann = {x.arg: _dotted(x.annotation) for x in item.args.args + item.args.kwonlyargs if x.annotation is not None}
                for n in ast.walk(item):
                    targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) else []
                    for t in targets:
                        if not (isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self"):
                            continue
                        val = n.value
                        typ = None
                        if isinstance(val, ast.Call):
                            typ = _dotted(val.func)
                        elif isinstance(val, ast.Name) and ann.get(val.id):
                            typ = ann[val.id]
                        if isinstance(n, ast.AnnAssign) and typ is None:
                            typ = _dotted(n.annotation)
                        if typ:
                            ctx.attr_types[node.name].setdefault(t.attr, ".".join(typ))
        else:
            calls = _py_calls(node)
            if calls:
                module_calls.extend(calls)
    if module_calls:
        last = max((getattr(n, "end_lineno", 1) or 1) for n in tree.body)
        sid = I.add(ctx, qual="<module>", kind="module", line=1, end=last, parent=None, sig="", doc="Top-level code")
        if sid:
            I.raw[sid] = module_calls
            I.owner_class[sid] = None


# ------------------------------------------------------------------ JS / TS
JS_CLASS = re.compile(r"^[ \t]*(?:export[ \t]+)?(?:default[ \t]+)?(?:abstract[ \t]+)?class[ \t]+(\w+)(?:[ \t]*<[^>{]*>)?(?:[ \t]+extends[ \t]+([\w.]+))?", re.M)
JS_FUNC = re.compile(r"^[ \t]*(?:export[ \t]+)?(default[ \t]+)?(async[ \t]+)?function\b[ \t]*\*?[ \t]*(\w+)[ \t]*(?:<[^>]*>)?\(([^)]*)\)", re.M)
JS_ARROW = re.compile(r"^[ \t]*(?:export[ \t]+)?(?:const|let|var)[ \t]+(\w+)(?:[ \t]*:[^=\n]+)?[ \t]*=[ \t]*(async[ \t]+)?(?:function\b[^(\n]*\(([^)]*)\)|\(([^)]*)\)[^=\n]*=>|(\w+)[ \t]*=>)", re.M)
JS_METHOD = re.compile(r"^[ \t]+(?:(?:public|private|protected|static|readonly|override|async|get|set)[ \t]+)*(#?\w+)[ \t]*(?:<[^>]*>)?\(([^)]*)\)[ \t]*(?::[^{\n]+)?\{", re.M)
JS_IMPORT_DEFAULT = re.compile(r"""import\s+([\w$]+)\s*(?:,\s*\{([^}]*)\})?\s*from\s*['"]([^'"]+)['"]""")
JS_IMPORT_NAMED = re.compile(r"""import\s*(?:type\s*)?\{([^}]*)\}\s*from\s*['"]([^'"]+)['"]""")
JS_IMPORT_NS = re.compile(r"""import\s*\*\s*as\s+(\w+)\s+from\s*['"]([^'"]+)['"]""")
JS_REQUIRE = re.compile(r"""(?:const|let|var)\s+(\w+)\s*=\s*require\(\s*['"]([^'"]+)['"]\s*\)""")
JS_REQUIRE_NAMED = re.compile(r"""(?:const|let|var)\s*\{([^}]*)\}\s*=\s*require\(\s*['"]([^'"]+)['"]\s*\)""")


def _block_end(text: str, start: int) -> int:
    """Index just past the brace block that opens at or after `start` (rough: skips strings/comments)."""
    i = text.find("{", start)
    if i < 0:
        nl = text.find("\n", start)
        return len(text) if nl < 0 else nl
    depth, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in "\"'`":
            q = c
            i += 1
            while i < n and text[i] != q:
                i += 2 if text[i] == "\\" else 1
        elif c == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i)
            i = n if nl < 0 else nl
        elif c == "/" and i + 1 < n and text[i + 1] == "*":
            e = text.find("*/", i + 2)
            i = n if e < 0 else e + 1
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _js_calls(body: str) -> list[tuple]:
    out = []
    for m in re.finditer(r"\bthis\.(\w+)\.(\w+)\s*\(", body):
        out.append(("selfattr", m.group(1), m.group(2)))
    for m in re.finditer(r"\bthis\.(#?\w+)\s*\(", body):
        out.append(("self", m.group(1)))
    for m in re.finditer(r"(?<![\w$.])([A-Za-z_$][\w$]*)\.(\w+)\s*\(", body):
        if m.group(1) != "this":
            out.append(("attr", m.group(1), m.group(2)))
    for m in re.finditer(r"(?<![\w$.])(?:new\s+)?([A-Za-z_$][\w$]*)\s*(?:<[^>()]*>)?\(", body):
        if m.group(1) not in JS_KEYWORDS:
            out.append(("name", m.group(1)))
    return out


def _js_names(spec: str) -> list[tuple[str, str]]:
    out = []
    for part in spec.split(","):
        part = part.strip().replace("type ", "")
        if not part:
            continue
        bits = re.split(r"\s+as\s+|\s*:\s*", part)
        out.append((bits[0].strip(), (bits[-1] if len(bits) > 1 else bits[0]).strip()))
    return out


def _js_file(I: Index, path: str, text: str) -> None:
    ctx = FileCtx(path, "js")
    I.ctx[path] = ctx
    R = I.R
    for m in re.finditer(r"""import\s+(.+?)\s+from\s*['"]([^'".][^'"]*)['"]""", text):
        clause, spec = m.group(1), m.group(2)
        named = re.search(r"\{([^}]*)\}", clause)
        for orig, alias in _js_names(named.group(1) if named else ""):
            ctx.ext_names.add(alias)
            ctx.ext_src[alias] = f"{spec}.{orig}"
        rest = re.sub(r"\{[^}]*\}", "", clause)
        for alias in re.findall(r"(?:\*\s*as\s+)?([A-Za-z_$][\w$]*)", rest):  # default or namespace import
            if alias not in ("type", "as"):
                ctx.ext_names.add(alias)
                ctx.ext_src[alias] = spec
    for m in re.finditer(r"""(?:const|let|var)\s+(\w+)\s*=\s*require\(\s*['"]([^'".][^'"]*)['"]\s*\)""", text):
        ctx.ext_names.add(m.group(1))
        ctx.ext_src[m.group(1)] = m.group(2)
    for m in JS_IMPORT_DEFAULT.finditer(text):
        f = R.js(path, m.group(3))
        if f:
            ctx.imports[m.group(1)] = ("symbol", f[0], "default")
            for orig, alias in _js_names(m.group(2) or ""):
                ctx.imports[alias] = ("symbol", f[0], orig)
    for m in JS_IMPORT_NAMED.finditer(text):
        f = R.js(path, m.group(2))
        if f:
            for orig, alias in _js_names(m.group(1)):
                ctx.imports[alias] = ("symbol", f[0], orig)
    for m in JS_IMPORT_NS.finditer(text):
        f = R.js(path, m.group(2))
        if f:
            ctx.imports[m.group(1)] = ("module", f[0])
    for m in JS_REQUIRE.finditer(text):
        f = R.js(path, m.group(2))
        if f:
            ctx.imports[m.group(1)] = ("module", f[0])
    for m in JS_REQUIRE_NAMED.finditer(text):
        f = R.js(path, m.group(2))
        if f:
            for orig, alias in _js_names(m.group(1)):
                ctx.imports[alias] = ("symbol", f[0], orig)

    starts = [0] + [i + 1 for i, c in enumerate(text) if c == "\n"]
    line_of = lambda idx: bisect.bisect_right(starts, idx)
    taken: list[tuple[int, int]] = []
    inside = lambda pos: any(a <= pos < b for a, b in taken)

    for m in JS_CLASS.finditer(text):
        if inside(m.start()):
            continue
        cname = m.group(1)
        end = _block_end(text, m.end())
        cid = I.add(ctx, qual=cname, kind="class", line=line_of(m.start()), end=line_of(end - 1), parent=None,
                    sig=f"(extends {m.group(2)})" if m.group(2) else "")
        if not cid:
            continue
        ctx.top[cname] = cid
        if m.group(2):
            ctx.bases[cname] = [m.group(2)]
        taken.append((m.start(), end))
        body = text[m.end():end]
        for am in re.finditer(r"\bthis\.(\w+)\s*=\s*new\s+([\w.]+)", body):
            ctx.attr_types[cname].setdefault(am.group(1), am.group(2))
        cursor = m.end()
        for mm in JS_METHOD.finditer(text, m.end(), end):
            if mm.start() < cursor or mm.group(1) in JS_KEYWORDS - {"constructor"}:
                continue
            mend = _block_end(text, mm.end() - 1)
            mid = I.add(ctx, qual=f"{cname}.{mm.group(1)}", kind="method", line=line_of(mm.start()),
                        end=line_of(mend - 1), parent=cname, sig="(" + " ".join(mm.group(2).split())[:80] + ")",
                        is_async="async" in mm.group(0).split("(")[0])
            if mid:
                ctx.methods[cname][mm.group(1)] = mid
                I.raw[mid] = _js_calls(text[mm.end():mend])
                I.owner_class[mid] = cname
            cursor = mend

    defs = []
    for m in JS_FUNC.finditer(text):
        defs.append((m.start(), m.group(3), bool(m.group(2)), m.group(4), m.end(), bool(m.group(1))))
    for m in JS_ARROW.finditer(text):
        params = m.group(3) if m.group(3) is not None else m.group(4) if m.group(4) is not None else m.group(5) or ""
        defs.append((m.start(), m.group(1), bool(m.group(2)), params, m.end(), False))
    for start, name, is_async, params, after, is_default in sorted(defs):
        if inside(start):
            continue
        rest = text[after:after + 400]
        brace = re.match(r"[^{;\n]*?(?:=>)?\s*\{", rest)
        end = _block_end(text, after) if (brace or rest.lstrip().startswith("{")) else (text.find("\n", after) if text.find("\n", after) > 0 else len(text))
        sid = I.add(ctx, qual=name, kind="function", line=line_of(start), end=line_of(max(start, end - 1)), parent=None,
                    sig="(" + " ".join((params or "").split())[:80] + ")", is_async=is_async)
        if not sid:
            continue
        ctx.top[name] = sid
        if is_default:
            ctx.top["default"] = sid
        I.raw[sid] = _js_calls(text[after:end])
        I.owner_class[sid] = None
        taken.append((start, end))
    md = re.search(r"export\s+default\s+(?:async\s+)?(?:function|class)\s+(\w+)", text) or re.search(r"export\s+default\s+(\w+)\s*;?\s*$", text, re.M)
    if md and md.group(1) in ctx.top:
        ctx.top["default"] = ctx.top[md.group(1)]


# ------------------------------------------------------------------ Go
GO_FUNC = re.compile(r"^func[ \t]*(?:\([ \t]*\w*[ \t]*\*?[ \t]*(\w+)(?:\[[^\]]*\])?[ \t]*\))?[ \t]*(\w+)[ \t]*(?:\[[^\]]*\])?\(([^)]*)\)", re.M)
GO_TYPE = re.compile(r"^type[ \t]+(\w+)[ \t]+(?:struct|interface)\b", re.M)
GO_IMPORT_BLOCK = re.compile(r"import\s*\(([^)]*)\)", re.S)
GO_IMPORT_ONE = re.compile(r'import\s+(\w+\s+)?"([^"]+)"')


def _go_file(I: Index, path: str, text: str) -> None:
    ctx = FileCtx(path, "go")
    I.ctx[path] = ctx
    R = I.R
    pkg_dir = posixpath.dirname(path)
    specs = [(a.strip() if a else None, s) for a, s in GO_IMPORT_ONE.findall(text)]
    for blk in GO_IMPORT_BLOCK.findall(text):
        specs += [(a or None, s) for a, s in re.findall(r'(?:(\w+)[ \t]+)?"([^"]+)"', blk)]
    for alias, spec in specs:
        f = R.go(spec)
        if f:
            ctx.imports[alias or spec.rsplit("/", 1)[-1]] = ("pkg", posixpath.dirname(f[0]))
        else:
            ctx.ext_names.add(alias or spec.rsplit("/", 1)[-1])
            ctx.ext_src[alias or spec.rsplit("/", 1)[-1]] = spec
    starts = [0] + [i + 1 for i, c in enumerate(text) if c == "\n"]
    line_of = lambda idx: bisect.bisect_right(starts, idx)
    for m in GO_TYPE.finditer(text):
        tid = I.add(ctx, qual=m.group(1), kind="class", line=line_of(m.start()), end=line_of(_block_end(text, m.end()) - 1), parent=None)
        if tid:
            ctx.top[m.group(1)] = tid
    for m in GO_FUNC.finditer(text):
        recv, name, params = m.group(1), m.group(2), m.group(3)
        end = _block_end(text, m.end())
        qual = f"{recv}.{name}" if recv else name
        sid = I.add(ctx, qual=qual, kind="method" if recv else "function", line=line_of(m.start()),
                    end=line_of(end - 1), parent=recv, sig="(" + " ".join(params.split())[:80] + ")")
        if not sid:
            continue
        body = text[m.end():end]
        calls = []
        for cm in re.finditer(r"(?<![\w.])(\w+)\.(\w+)\s*\(", body):
            calls.append(("attr", cm.group(1), cm.group(2)))
        for cm in re.finditer(r"(?<![\w.])(\w+)\s*\(", body):
            if cm.group(1) not in GO_KEYWORDS:
                calls.append(("name", cm.group(1)))
        I.raw[sid] = calls
        I.owner_class[sid] = recv
        if recv:
            ctx.methods[recv][name] = sid
            I.go_methods[pkg_dir][name].append(sid)
        else:
            ctx.top[name] = sid
            I.go_pkg[pkg_dir][name] = sid


# ------------------------------------------------------------------ resolution
def _resolve_name(I: Index, path: str, name: str, depth: int = 0) -> str | None:
    ctx = I.ctx.get(path)
    if ctx is None or depth > 4:
        return None
    if name in ctx.top:
        sid = ctx.top[name]
        node = I.nodes[sid]
        if node["kind"] == "class":
            init = ctx.methods.get(name, {}).get("__init__") or ctx.methods.get(name, {}).get("constructor")
            return init or sid
        return sid
    if ctx.lang == "go":
        return I.go_pkg.get(posixpath.dirname(path), {}).get(name)
    imp = ctx.imports.get(name)
    if imp and imp[0] == "symbol":
        return _resolve_name(I, imp[1], imp[2], depth + 1)
    return None


def _resolve_class(I: Index, path: str, dotted: str, depth: int = 0) -> tuple[str, str] | None:
    """Return (file, class name) for a class reference as written in `path`."""
    ctx = I.ctx.get(path)
    if ctx is None or depth > 4 or not dotted:
        return None
    if "." in dotted:
        prefix, cls = dotted.rsplit(".", 1)
        f = _module_for_prefix(I, ctx, prefix)
        return _resolve_class(I, f, cls, depth + 1) if f else None
    if dotted in ctx.top and I.nodes[ctx.top[dotted]]["kind"] == "class":
        return (path, dotted)
    imp = ctx.imports.get(dotted)
    if imp and imp[0] == "symbol":
        return _resolve_class(I, imp[1], imp[2], depth + 1)
    return None


def _module_for_prefix(I: Index, ctx: FileCtx, prefix: str) -> str | None:
    imp = ctx.imports.get(prefix)
    if imp and imp[0] == "module":
        return imp[1]
    if ctx.lang == "py":
        first, _, rest = prefix.partition(".")
        if first in ctx.modalias:
            return _py_module_file(I.R, ctx.path, ctx.modalias[first] + ("." + rest if rest else ""))
    return None


def _method(I: Index, path: str, cls: str, name: str, depth: int = 0) -> str | None:
    ctx = I.ctx.get(path)
    if ctx is None or depth > 5:
        return None
    hit = ctx.methods.get(cls, {}).get(name)
    if hit:
        return hit
    for b in ctx.bases.get(cls, []):
        rc = _resolve_class(I, path, b)
        if rc:
            hit = _method(I, rc[0], rc[1], name, depth + 1)
            if hit:
                return hit
    return None


def _guess(I: Index, lang: str, name: str) -> str | None:
    if name in GENERIC or name.startswith("__"):
        return None
    hits = I.by_method.get((lang, name), [])
    return hits[0] if len(hits) == 1 else None


def _normalise(ctx: FileCtx, chain: list[str]) -> str | None:
    """Dotted external name for a call as written, e.g. ['sp', 'run'] -> 'subprocess.run'."""
    root = chain[0]
    if root in ctx.ext_src:
        return ".".join([ctx.ext_src[root]] + chain[1:])
    if ctx.lang == "py" and len(chain) == 1 and root in PY_BUILTINS and root not in ctx.top and root not in ctx.imports:
        return root
    return None


def _package(ctx: FileCtx, dotted: str) -> tuple[str, bool]:
    """(package name, is_stdlib) for a normalised external name."""
    if ctx.lang == "py":
        pkg = dotted.split(".")[0]
        return pkg, pkg in STDLIB_PY or pkg in PY_BUILTINS
    if ctx.lang == "js":
        spec = dotted.rsplit(".", 1)[0] if "." in dotted else dotted
        parts = spec.split("/")
        pkg = "/".join(parts[:2]) if spec.startswith("@") else parts[0]
        pkg = pkg[5:] if pkg.startswith("node:") else pkg
        return pkg, pkg in NODE_BUILTINS
    pkg = dotted.rsplit(".", 1)[0] if "." in dotted.split("/")[-1] else dotted
    return pkg, "." not in pkg.split("/")[0]


def _enclosing(by_file: dict[str, list[dict]], path: str, line: int) -> str | None:
    best = None
    for n in by_file.get(path, []):
        if n["line"] <= line <= n["end"] and (best is None or n["end"] - n["line"] < best["end"] - best["line"]):
            best = n
    return best["id"] if best else None


def _sinks_and_libs(I: Index, texts: dict[str, str]) -> tuple[list[dict], list[dict]]:
    by_file: dict[str, list[dict]] = collections.defaultdict(list)
    for n in I.nodes.values():
        by_file[n["file"]].append(n)
    sinks, seen = [], set()
    libs: dict[str, dict] = {}

    def note_lib(ctx, dotted, sid):
        pkg, std = _package(ctx, dotted)
        e = libs.setdefault(pkg, {"package": pkg, "stdlib": std, "lang": ctx.lang, "calls": 0, "symbols": set(),
                                  "files": set(), "names": collections.Counter()})
        e["calls"] += 1
        e["files"].add(ctx.path)
        e["names"][dotted.split(".", 1)[-1] if ctx.lang == "py" else dotted.rsplit(".", 1)[-1]] += 1
        if sid:
            e["symbols"].add(sid)

    for path, line, chain in I.py_call_lines:
        ctx = I.ctx[path]
        dotted = _normalise(ctx, chain)
        if not dotted:
            continue
        sid = _enclosing(by_file, path, line)
        if dotted not in PY_BUILTINS:
            note_lib(ctx, dotted, sid)
        for kind, rx in PY_SINKS:
            if re.search(rx, dotted) and (path, line, kind) not in seen:
                seen.add((path, line, kind))
                sinks.append({"kind": kind, "call": dotted, "file": path, "line": line, "symbol": sid})
                break
    for path, text in texts.items():
        ctx = I.ctx.get(path)
        if ctx is None or ctx.lang == "py":
            continue
        starts = [0] + [i + 1 for i, c in enumerate(text) if c == "\n"]
        rules = JS_SINKS if ctx.lang == "js" else GO_SINKS
        if ctx.lang == "js" and not any("child_process" in v for v in ctx.ext_src.values()):
            rules = [r for r in rules if r[0] != "process spawn"]
        for kind, rx in rules:
            for m in re.finditer(rx, text):
                line = bisect.bisect_right(starts, m.start())
                if (path, line, kind) in seen:
                    continue
                seen.add((path, line, kind))
                sinks.append({"kind": kind, "call": m.group(0).strip().rstrip("(").strip(), "file": path, "line": line,
                              "symbol": _enclosing(by_file, path, line)})
        for m in re.finditer(r"(?<![\w.$])([A-Za-z_$][\w$]*)(?:\.(\w+))?\s*\(", text):
            root = m.group(1)
            if root in ctx.ext_src:
                line = bisect.bisect_right(starts, m.start())
                note_lib(ctx, ctx.ext_src[root] + ("." + m.group(2) if m.group(2) else ""), _enclosing(by_file, path, line))
    out_libs = []
    for e in sorted(libs.values(), key=lambda e: (e["stdlib"], -len(e["symbols"]), -e["calls"])):
        out_libs.append({"package": e["package"], "stdlib": e["stdlib"], "lang": e["lang"], "calls": e["calls"],
                         "symbol_count": len(e["symbols"]), "symbols": sorted(e["symbols"])[:60],
                         "files": sorted(e["files"])[:40], "top_names": [n for n, _ in e["names"].most_common(8)]})
    sinks.sort(key=lambda x: (x["kind"], x["file"], x["line"]))
    return sinks[:400], out_libs[:300]


def build_symbols(texts: dict[str, str], R) -> dict:
    I = Index(R)
    for path in sorted(texts):
        text = texts[path]
        if path.endswith(".py"):
            _py_file(I, path, text)
        elif path.endswith(JS_EXTS):
            _js_file(I, path, text)
        elif path.endswith(".go") and not path.endswith("_test.go"):
            _go_file(I, path, text)

    edges: collections.Counter = collections.Counter()
    guesses: set[tuple[str, str]] = set()
    refs: set[tuple[str, str]] = set()
    for sid, calls in I.raw.items():
        node = I.nodes[sid]
        path, ctx = node["file"], I.ctx[node["file"]]
        cls = I.owner_class.get(sid)
        ext: list[str] = []
        for c in calls:
            target, guess, label = None, False, None
            kind = c[0]
            is_ref = kind.startswith("ref:")
            if is_ref:
                kind = kind[4:]
            if kind == "lattr":
                rc = _resolve_class(I, path, c[1])
                target = _method(I, rc[0], rc[1], c[2]) if rc else None
                if not target:
                    continue
                kind = "done"
            if kind == "name":
                target = _resolve_name(I, path, c[1])
                if not target and c[1] in ctx.ext_names:
                    label = c[1]
            elif kind == "self" and cls:
                target = _method(I, path, cls, c[1])
            elif kind == "super" and cls:
                for b in ctx.bases.get(cls, []):
                    rc = _resolve_class(I, path, b)
                    target = _method(I, rc[0], rc[1], c[1]) if rc else None
                    if target:
                        break
            elif kind == "selfattr" and cls:
                typ = ctx.attr_types.get(cls, {}).get(c[1])
                rc = _resolve_class(I, path, typ) if typ else None
                target = _method(I, rc[0], rc[1], c[2]) if rc else None
                if not target and not rc:
                    target = _guess(I, ctx.lang, c[2])
                    guess = target is not None
            elif kind == "attr":
                prefix, name = c[1], c[2]
                if ctx.lang == "go":
                    imp = ctx.imports.get(prefix)
                    if imp and imp[0] == "pkg":
                        target = I.go_pkg.get(imp[1], {}).get(name)
                    else:
                        cands = I.go_methods.get(posixpath.dirname(path), {}).get(name, [])
                        if len(cands) == 1:
                            target = cands[0]
                else:
                    f = _module_for_prefix(I, ctx, prefix)
                    if f:
                        target = _resolve_name(I, f, name)
                    else:
                        rc = _resolve_class(I, path, prefix)
                        if rc:
                            target = _method(I, rc[0], rc[1], name)
                        elif prefix not in ctx.imports and prefix not in ctx.modalias:
                            target = _guess(I, ctx.lang, name)
                            guess = target is not None
                root = prefix.split(".")[0]
                if not target and (root in ctx.ext_names or (ctx.lang == "py" and root in ctx.modalias and not _module_for_prefix(I, ctx, root))):
                    label = f"{prefix}.{name}"
            if is_ref:
                # a value reference only counts when it names a function or method in the repo
                if (target and target != sid and not guess and I.nodes[target]["kind"] in ("function", "method")
                        and I.nodes[target]["name"] not in ("__init__", "constructor")):
                    refs.add((sid, target))
                continue
            if target and target != sid:
                edges[(sid, target)] += 1
                if guess:
                    guesses.add((sid, target))
            elif label and label not in ext and len(ext) < MAX_EXTERNAL:
                ext.append(label)
        node["ext"] = ext

    # kind flag: 0 = call, 1 = call matched by method name only, 2 = passed as a value (callback, graph node)
    calls_out = [[a, b, n, 1 if (a, b) in guesses else 0] for (a, b), n in edges.most_common(MAX_CALLS)]
    calls_out += [[a, b, 1, 2] for (a, b) in sorted(refs - set(edges))][: max(0, MAX_CALLS - len(calls_out))]
    kinds = collections.Counter(n["kind"] for n in I.nodes.values())
    sinks, libs = _sinks_and_libs(I, texts)
    return {
        "sinks": sinks,
        "libs": libs,
        "nodes": sorted(I.nodes.values(), key=lambda n: (n["file"], n["line"])),
        "calls": calls_out,
        "stats": {
            "symbols": len(I.nodes), "classes": kinds["class"], "functions": kinds["function"],
            "methods": kinds["method"], "calls": len(edges), "guessed": len(guesses), "references": len(refs - set(edges)),
            "truncated": len(I.nodes) >= MAX_SYMBOLS,
        },
    }
