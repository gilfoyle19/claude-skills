#!/usr/bin/env python3
"""Collect the mechanical facts about a codebase so the model doesn't have to.

Produces scan.json with: file inventory + LOC, language mix, directory tree
(for the treemap), git history (churn, authors, monthly activity, co-change
pairs), hotspots (churn x size), an internal import graph rolled up to modules,
and candidate entry points / routes / data-model files to start reading from.

Usage:
    python scan.py <repo> --out <dir>/scan.json [--since "2 years ago"]

Prints a compact human-readable summary to stdout; the JSON holds everything.
Only the standard library is used, and nothing leaves the machine.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path

from symbols import build_symbols  # sibling module: function/class index + call graph
from context import scan_config, scan_deps  # sibling module: config surface + declared dependencies

IGNORE_DIRS = {
    ".git", "node_modules", "dist", "build", "out", "target", "vendor", ".venv",
    "venv", "env", "__pycache__", ".next", ".nuxt", ".cache", "coverage",
    ".idea", ".vscode", ".mypy_cache", ".pytest_cache", ".tox", "site-packages",
    "bower_components", ".gradle", "bin", "obj", ".terraform", ".svelte-kit",
}
LANG_BY_EXT = {
    ".py": "Python", ".js": "JavaScript", ".jsx": "JavaScript", ".mjs": "JavaScript",
    ".cjs": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript", ".go": "Go",
    ".java": "Java", ".kt": "Kotlin", ".kts": "Kotlin", ".rs": "Rust", ".rb": "Ruby",
    ".php": "PHP", ".cs": "C#", ".c": "C", ".h": "C/C++ header", ".cpp": "C++",
    ".cc": "C++", ".hpp": "C++", ".swift": "Swift", ".scala": "Scala",
    ".vue": "Vue", ".svelte": "Svelte", ".dart": "Dart", ".ex": "Elixir",
    ".exs": "Elixir", ".lua": "Lua", ".sql": "SQL", ".prisma": "Prisma",
    ".graphql": "GraphQL", ".proto": "Protobuf", ".sh": "Shell", ".ps1": "PowerShell",
    ".html": "HTML", ".css": "CSS", ".scss": "SCSS", ".yml": "YAML", ".yaml": "YAML",
    ".toml": "TOML", ".json": "JSON", ".md": "Markdown", ".tf": "Terraform",
    ".ipynb": "Notebook",
}
# Files that count toward the inventory but are noise for hotspots/structure.
NOISE_RE = re.compile(
    r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|Cargo\.lock|"
    r"go\.sum|composer\.lock|Gemfile\.lock|uv\.lock)$|\.min\.(js|css)$|\.map$|"
    r"(^|/)CHANGELOG|\.snap$|(^|/)(third_party|third-party|vendored|_vendor)/|\.bundle\.js$|\.generated\.\w+$|_pb2\.py$"
)
CODE_LANGS = {
    "Python", "JavaScript", "TypeScript", "Go", "Java", "Kotlin", "Rust", "Ruby",
    "PHP", "C#", "C", "C/C++ header", "C++", "Swift", "Scala", "Vue", "Svelte",
    "Dart", "Elixir", "Lua",
}
MAX_FILE_BYTES = 1_500_000


def run_git(repo: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def list_files(repo: Path, is_git: bool) -> list[str]:
    if is_git:
        out = run_git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        if out is not None:
            files = [f for f in out.split("\0") if f]
            return [f for f in files
                    if not any(p in IGNORE_DIRS for p in f.split("/")[:-1])
                    and (repo / f).is_file()]
    files = []
    for root, dirs, names in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS and not d.startswith(".")]
        for n in names:
            files.append(Path(root, n).relative_to(repo).as_posix())
    return files


def read_text(p: Path) -> str | None:
    try:
        if p.stat().st_size > MAX_FILE_BYTES:
            return None
        data = p.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8000]:
        return None
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------- imports
PY_IMPORT = re.compile(
    r"^[ \t]*(?:from[ \t]+(\.*[\w.]*)[ \t]+import[ \t]+(\([^)]*\)|[\w*, \t]+)|import[ \t]+([\w., \t]+))", re.M)
JS_IMPORT = re.compile(
    r"""(?:import\s[^'"]*?from\s*|import\s*\(\s*|import\s+|require\s*\(\s*|export\s[^'"]*?from\s*)['"]([^'"]+)['"]""")
GO_IMPORT_BLOCK = re.compile(r"import\s*\(([^)]*)\)", re.S)
GO_IMPORT_ONE = re.compile(r'import\s+(?:\w+\s+)?"([^"]+)"')
JAVA_IMPORT = re.compile(r"^\s*import\s+(?:static\s+)?([\w.]+)(?:\.\*)?\s*;", re.M)
C_INCLUDE = re.compile(r'^\s*#\s*include\s+"([^"]+)"', re.M)
JS_EXTS = [".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte"]


class Resolver:
    def __init__(self, files: list[str], repo: Path):
        self.files = set(files)
        self.repo = repo
        self.py_mods: dict[str, str] = {}
        for f in files:
            if f.endswith(".py"):
                parts = f[:-3].split("/")
                if parts[-1] == "__init__":
                    parts = parts[:-1]
                # Register under every suffix so "src/pkg/x.py" resolves "pkg.x".
                for i in range(len(parts)):
                    key = ".".join(parts[i:])
                    if key:
                        self.py_mods.setdefault(key, f)
        self.by_basename: dict[str, list[str]] = collections.defaultdict(list)
        for f in files:
            self.by_basename[posixpath.basename(f)].append(f)
        self.go_module = None
        gm = repo / "go.mod"
        if gm.exists():
            m = re.search(r"^module\s+(\S+)", gm.read_text(errors="replace"), re.M)
            if m:
                self.go_module = m.group(1)
        self.go_dirs: dict[str, str] = {}
        for f in files:
            if f.endswith(".go") and not f.endswith("_test.go"):
                self.go_dirs.setdefault(posixpath.dirname(f), f)
        self.java: dict[str, str] = {}
        for f in files:
            if f.endswith((".java", ".kt")):
                self.java[f.rsplit(".", 1)[0].replace("/", ".")] = f

    def py(self, src: str, mod: str, names: str | None) -> list[str]:
        if mod.startswith("."):
            dots = len(mod) - len(mod.lstrip("."))
            base = posixpath.dirname(src).split("/") if posixpath.dirname(src) else []
            base = base[: len(base) - (dots - 1)] if dots > 1 else base
            rest = mod.lstrip(".")
            cands = []
            prefix = "/".join(base + (rest.split(".") if rest else []))
            targets = [prefix] if rest else []
            if names:
                for n in re.split(r"[,\s()]+", names):
                    if n and n != "*":
                        targets.append((prefix + "/" if prefix else "") + n)
            for t in targets:
                for c in (t + ".py", t + "/__init__.py"):
                    if c in self.files:
                        cands.append(c)
                        break
            return cands
        parts = mod.split(".")
        for i in range(len(parts), 0, -1):
            f = self.py_module(".".join(parts[:i]))
            if f:
                return [f]
        return []

    def py_module(self, dotted: str) -> str | None:
        """File for an absolute module name, only when it's rooted at a source root.

        Every path suffix is registered, so "langsmith" would also match a local
        pkg/services/langsmith.py; that's a different module, so reject matches whose
        leftover prefix is itself inside a package.
        """
        f = self.py_mods.get(dotted)
        if not f:
            return None
        stem = f[:-len("/__init__.py")] if f.endswith("/__init__.py") else f[:-3]
        modpath = dotted.replace(".", "/")
        prefix = stem[: -len(modpath)].rstrip("/") if stem.endswith(modpath) else ""
        if prefix and f"{prefix}/__init__.py" in self.files:
            return None
        return f

    def js(self, src: str, spec: str) -> list[str]:
        if spec.startswith("."):
            base = posixpath.normpath(posixpath.join(posixpath.dirname(src), spec))
        elif spec.startswith(("@/", "~/")):
            base = None
            for root in ("src", "app", ""):
                cand = posixpath.join(root, spec[2:]) if root else spec[2:]
                if self._js_try(cand):
                    base = cand
                    break
            if base is None:
                return []
        else:
            return []
        hit = self._js_try(base)
        return [hit] if hit else []

    def _js_try(self, base: str) -> str | None:
        if base in self.files:
            return base
        for e in JS_EXTS:
            if base + e in self.files:
                return base + e
        for e in JS_EXTS:
            if f"{base}/index{e}" in self.files:
                return f"{base}/index{e}"
        return None

    def go(self, spec: str) -> list[str]:
        if self.go_module and spec.startswith(self.go_module):
            d = spec[len(self.go_module):].lstrip("/")
            f = self.go_dirs.get(d)
            return [f] if f else []
        return []

    def java_(self, spec: str) -> list[str]:
        f = self.java.get(spec)
        if f:
            return [f]
        # package wildcard / static member: walk up
        parts = spec.split(".")
        while len(parts) > 1:
            parts.pop()
            f = self.java.get(".".join(parts))
            if f:
                return [f]
        return []

    def c(self, src: str, spec: str) -> list[str]:
        rel = posixpath.normpath(posixpath.join(posixpath.dirname(src), spec))
        if rel in self.files:
            return [rel]
        hits = [f for f in self.by_basename.get(posixpath.basename(spec), []) if f.endswith(spec)]
        return hits[:1]


def imports_of(path: str, text: str, R: Resolver) -> set[str]:
    out: set[str] = set()
    ext = posixpath.splitext(path)[1]
    if ext == ".py":
        for m in PY_IMPORT.finditer(text):
            if m.group(1) is not None:
                out.update(R.py(path, m.group(1), m.group(2)))
            else:
                for mod in m.group(3).split(","):
                    mod = mod.strip().split(" as ")[0].strip()
                    if mod:
                        out.update(R.py(path, mod, None))
    elif ext in JS_EXTS:
        for m in JS_IMPORT.finditer(text):
            out.update(R.js(path, m.group(1)))
    elif ext == ".go":
        specs = GO_IMPORT_ONE.findall(text)
        for blk in GO_IMPORT_BLOCK.findall(text):
            specs += re.findall(r'"([^"]+)"', blk)
        for s in specs:
            out.update(R.go(s))
    elif ext in (".java", ".kt"):
        for m in JAVA_IMPORT.finditer(text):
            out.update(R.java_(m.group(1)))
    elif ext in (".c", ".h", ".cpp", ".cc", ".hpp"):
        for m in C_INCLUDE.finditer(text):
            out.update(R.c(path, m.group(1)))
    out.discard(path)
    return out


# ---------------------------------------------------------------- modules
def strip_root(parts: list[str]) -> list[str]:
    return parts[1:] if parts and parts[0] in ("src", "lib", "app", "pkg", "internal") and len(parts) > 1 else parts


def module_of(path: str, depth: int) -> str:
    d = posixpath.dirname(path)
    if not d:
        return "(root)"
    parts = d.split("/")
    lead = parts[: 1] if parts[0] in ("src", "lib", "pkg", "internal") else []
    rest = parts[len(lead):]
    return "/".join(lead + rest[:depth]) or "(root)"


def choose_depth(code_files: list[str]) -> int:
    best = 1
    for depth in (1, 2, 3):
        n = len({module_of(f, depth) for f in code_files})
        if n > 40:
            break
        best = depth
        if n >= 8:
            break
    return best


# ---------------------------------------------------------------- signals
ENTRY_NAMES = {
    "main.py", "__main__.py", "app.py", "server.py", "manage.py", "wsgi.py", "asgi.py",
    "cli.py", "main.go", "main.rs", "index.js", "index.ts", "server.js", "server.ts",
    "app.js", "app.ts", "main.ts", "main.tsx", "main.js", "index.tsx", "Program.cs",
    "Application.java", "main.c", "main.cpp", "lib.rs",
}
KEY_FILE_RE = re.compile(
    r"(^|/)(README(\.\w+)?|package\.json|pyproject\.toml|setup\.py|setup\.cfg|"
    r"requirements[\w.-]*\.txt|go\.mod|Cargo\.toml|pom\.xml|build\.gradle(\.kts)?|"
    r"Gemfile|composer\.json|Dockerfile[\w.-]*|docker-compose[\w.-]*\.ya?ml|compose\.ya?ml|"
    r"\.env\.example|\.env\.sample|Makefile|Procfile|serverless\.ya?ml|"
    r"openapi[\w.-]*\.(ya?ml|json)|swagger[\w.-]*\.(ya?ml|json)|"
    r"\.github/workflows/[\w.-]+\.ya?ml|vercel\.json|netlify\.toml|fly\.toml|"
    r"CLAUDE\.md|AGENTS\.md|ARCHITECTURE\.md|CONTRIBUTING\.md)$", re.I)
DATA_RE = re.compile(
    r"(^|/)(models?|entities|entity|schemas?|domain|migrations?|db|database|prisma|alembic)(/|\.|$)|"
    r"\.prisma$|\.sql$|(^|/)\w*(model|schema|entity|entities)s?\.\w+$", re.I)
ROUTE_RE = re.compile(
    r"@(?:app|router|api|bp|blueprint)\.(?:get|post|put|patch|delete|route|websocket)\s*\(|"
    r"\b(?:app|router|server)\.(?:get|post|put|patch|delete|use|all)\s*\(\s*['\"`/]|"
    r"@(?:Get|Post|Put|Patch|Delete|Request)Mapping|@(?:Get|Post|Put|Patch|Delete)\(|"
    r"\bpath\s*\(\s*['\"]|\bHandleFunc\s*\(|\.(?:GET|POST|PUT|DELETE|PATCH)\s*\(\s*\"|"
    r"@(?:mcp|server)\.(?:tool|resource|prompt)\b|@click\.command|@app\.command|"
    r"add_argument\s*\(|subparsers\.add_parser", re.I)
STATE_RE = re.compile(
    r"\b(status|state|stage|phase)\b\s*(?:[:=]|==|in\s*\(|\.\s*(?:PENDING|ACTIVE))|class\s+\w*(Status|State)\b|"
    r"enum\s+\w*(Status|State)\b", re.I)


# ---------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("repo")
    ap.add_argument("--out", required=True, help="path to write scan.json")
    ap.add_argument("--since", default=None, help='limit git history, e.g. "2 years ago"')
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles default to cp1252

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        sys.exit(f"not a directory: {repo}")
    is_git = run_git(repo, "rev-parse", "--is-inside-work-tree") is not None
    if is_git:
        top = run_git(repo, "rev-parse", "--show-toplevel")
        if top and Path(top.strip()).resolve() != repo:
            print(f"note: {repo} is inside the git repo {top.strip()}; scanning only this folder.")
    files = list_files(repo, is_git)

    inventory = []
    lang_loc: collections.Counter = collections.Counter()
    lang_files: collections.Counter = collections.Counter()
    texts: dict[str, str] = {}
    for f in files:
        ext = posixpath.splitext(f)[1].lower()
        lang = LANG_BY_EXT.get(ext) or ("Dockerfile" if posixpath.basename(f).startswith("Dockerfile") else None)
        text = read_text(repo / f)
        loc = sum(1 for line in text.splitlines() if line.strip()) if text is not None else 0
        if NOISE_RE.search(f):  # lock files, minified/vendored code: not the project's own code
            lang = "Generated"
        if text is not None and lang in CODE_LANGS:
            texts[f] = text
        if lang and lang != "Generated":
            lang_loc[lang] += loc
            lang_files[lang] += 1
        inventory.append({"path": f, "lang": lang or "Other", "loc": loc})
    loc_by_path = {i["path"]: i["loc"] for i in inventory}
    lang_by_path = {i["path"]: i["lang"] for i in inventory}

    # --- git history
    git = {"available": False}
    churn: collections.Counter = collections.Counter()
    authors_by_file: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    last_touch: dict[str, str] = {}
    cochange: collections.Counter = collections.Counter()
    if is_git:
        log_args = ["log", "--no-merges", "--no-renames", "--date=short",
                    "--format=\x1e%h\x1f%an\x1f%ad\x1f%s", "--name-only", "--relative"]
        if args.since:
            log_args.insert(1, f"--since={args.since}")
        out = run_git(repo, *log_args) or ""
        commits = []
        for chunk in out.split("\x1e")[1:]:
            lines = chunk.strip("\n").split("\n")
            head = lines[0].split("\x1f")
            if len(head) < 4:
                continue
            fs = [ln.strip() for ln in lines[1:] if ln.strip()]
            commits.append({"hash": head[0], "author": head[1], "date": head[2], "subject": head[3], "files": fs})
        per_month: collections.Counter = collections.Counter()
        authors: collections.Counter = collections.Counter()
        author_first: dict[str, str] = {}
        author_last: dict[str, str] = {}
        for c in commits:
            per_month[c["date"][:7]] += 1
            authors[c["author"]] += 1
            author_first[c["author"]] = min(author_first.get(c["author"], c["date"]), c["date"])
            author_last[c["author"]] = max(author_last.get(c["author"], c["date"]), c["date"])
            live = [f for f in c["files"] if f in loc_by_path and not NOISE_RE.search(f)]
            for f in live:
                churn[f] += 1
                authors_by_file[f][c["author"]] += 1
                last_touch[f] = max(last_touch.get(f, c["date"]), c["date"])
            code = sorted(f for f in live if lang_by_path.get(f) in CODE_LANGS)
            if 2 <= len(code) <= 25:  # huge commits are refactors/formatting: no signal
                for i in range(len(code)):
                    for j in range(i + 1, len(code)):
                        cochange[(code[i], code[j])] += 1
        if commits:
            months = sorted(per_month)
            # fill gaps so the chart has a continuous x-axis
            filled, y, m = [], int(months[0][:4]), int(months[0][5:])
            ey, em = int(months[-1][:4]), int(months[-1][5:])
            while (y, m) <= (ey, em):
                k = f"{y:04d}-{m:02d}"
                filled.append({"month": k, "commits": per_month.get(k, 0)})
                m += 1
                if m == 13:
                    y, m = y + 1, 1
            git = {
                "available": True,
                "total_commits": len(commits),
                "first_commit": commits[-1]["date"],
                "last_commit": commits[0]["date"],
                "commits_by_month": filled,
                "contributors": [
                    {"name": a, "commits": n, "first": author_first[a], "last": author_last[a]}
                    for a, n in authors.most_common(15)],
                "contributor_count": len(authors),
                "recent_commits": [{k: c[k] for k in ("hash", "author", "date", "subject")} for c in commits[:15]],
            }

    # --- hotspots: churn x size, both normalised to the max
    cand = [f for f in loc_by_path if lang_by_path[f] in CODE_LANGS and not NOISE_RE.search(f)]
    max_churn = max((churn[f] for f in cand), default=0) or 1
    max_loc = max((loc_by_path[f] for f in cand), default=0) or 1
    hotspots = []
    for f in cand:
        if churn[f] == 0 and git["available"]:
            continue
        score = (churn[f] / max_churn) * (loc_by_path[f] / max_loc) if git["available"] else loc_by_path[f] / max_loc
        hotspots.append({
            "path": f, "commits": churn[f], "loc": loc_by_path[f], "score": round(score, 4),
            "authors": len(authors_by_file[f]),
            "top_author": authors_by_file[f].most_common(1)[0][0] if authors_by_file[f] else None,
            "last_touch": last_touch.get(f),
        })
    hotspots.sort(key=lambda h: (-h["score"], -h["commits"]))
    hotspots = hotspots[:60]
    cochange_list = [{"a": a, "b": b, "count": n} for (a, b), n in cochange.most_common(25) if n >= 2]

    # --- import graph
    R = Resolver(list(loc_by_path), repo)
    file_edges: list[tuple[str, str]] = []
    for f, text in texts.items():
        for t in imports_of(f, text, R):
            file_edges.append((f, t))
    code_files = list(texts)
    depth = choose_depth(code_files)
    mod_loc: collections.Counter = collections.Counter()
    mod_files: dict[str, list[str]] = collections.defaultdict(list)
    mod_lang: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for f in code_files:
        m = module_of(f, depth)
        mod_loc[m] += loc_by_path[f]
        mod_files[m].append(f)
        mod_lang[m][lang_by_path[f]] += loc_by_path[f]
    mod_churn = collections.Counter()
    for f in code_files:
        mod_churn[module_of(f, depth)] += churn[f]
    edge_w: collections.Counter = collections.Counter()
    fan_in: collections.Counter = collections.Counter()
    for a, b in file_edges:
        fan_in[b] += 1
        ma, mb = module_of(a, depth), module_of(b, depth)
        if ma != mb and mb in mod_loc:
            edge_w[(ma, mb)] += 1
    modules = [{
        "id": m, "loc": mod_loc[m], "files": len(mod_files[m]), "commits": mod_churn[m],
        "lang": mod_lang[m].most_common(1)[0][0],
        "top_files": sorted(mod_files[m], key=lambda f: -loc_by_path[f])[:12],
    } for m in sorted(mod_loc, key=lambda m: -mod_loc[m]) if mod_loc[m] > 0]
    # cycles between modules are worth flagging
    cycles = sorted({tuple(sorted((a, b))) for (a, b) in edge_w if (b, a) in edge_w})
    most_imported = [{"path": f, "imported_by": n} for f, n in fan_in.most_common(15)]

    # --- directory tree for the treemap (code + config, no noise)
    tree: dict = {"name": repo.name, "children": {}}
    for f in inventory:
        if f["loc"] == 0 or NOISE_RE.search(f["path"]):
            continue
        node = tree
        parts = f["path"].split("/")
        for p in parts[:-1]:
            node = node["children"].setdefault(p, {"name": p, "children": {}})
        node["children"][parts[-1]] = {"name": parts[-1], "path": f["path"], "loc": f["loc"],
                                       "lang": f["lang"], "commits": churn.get(f["path"], 0)}

    def finalize(n: dict) -> dict:
        if "children" in n:
            n["children"] = [finalize(c) for c in n["children"].values()]
        return n
    tree = finalize(tree)

    # --- starting points for the model's reading
    entry_points = [f for f in loc_by_path if posixpath.basename(f) in ENTRY_NAMES]
    entry_points.sort(key=lambda f: (f.count("/"), f))
    key_files = sorted([f for f in loc_by_path if KEY_FILE_RE.search(f)], key=lambda f: (f.count("/"), f))
    data_files = sorted([f for f in code_files + [f for f in loc_by_path if f.endswith((".prisma", ".sql"))]
                         if DATA_RE.search(f)], key=lambda f: (f.count("/"), f))
    route_files, state_files = [], []
    for f, text in texts.items():
        n = len(ROUTE_RE.findall(text))
        if n:
            route_files.append({"path": f, "matches": n})
        s = len(STATE_RE.findall(text))
        if s >= 3:
            state_files.append({"path": f, "matches": s})
    route_files.sort(key=lambda r: -r["matches"])
    state_files.sort(key=lambda r: -r["matches"])

    # --- function/class index + call graph (for the code explorer's drill-down)
    symbols = build_symbols(texts, R)
    context = {
        "config": scan_config(repo, files, texts),
        "deps": scan_deps(repo, files),
        "libs": symbols.pop("libs"),
        "sinks": symbols.pop("sinks"),
    }
    file_edge_list = sorted({(a, b) for a, b in file_edges})

    total_loc = sum(lang_loc.values())
    scan = {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "repo": {"name": repo.name, "root": repo.as_posix(), "is_git": is_git},
        "totals": {"files": len(inventory), "loc": total_loc, "code_files": len(code_files),
                   "code_loc": sum(loc_by_path[f] for f in code_files)},
        "languages": [{"lang": l, "loc": n, "files": lang_files[l], "code": l in CODE_LANGS}
                      for l, n in lang_loc.most_common() if n],
        "git": git,
        "hotspots": hotspots,
        "cochange": cochange_list,
        "imports": {
            "module_depth": depth, "modules": modules,
            "module_edges": [{"from": a, "to": b, "weight": w} for (a, b), w in edge_w.most_common()],
            "cycles": [list(c) for c in cycles], "most_imported": most_imported,
            "file_edge_count": len(file_edges),
            "file_edges": [list(e) for e in file_edge_list[:12000]],
        },
        "code_files": [{"path": f, "module": module_of(f, depth), "loc": loc_by_path[f], "lang": lang_by_path[f]}
                       for f in sorted(code_files)],
        "symbols": symbols,
        "context": context,
        "tree": tree,
        "signals": {
            "entry_points": entry_points[:25], "key_files": key_files[:40],
            "data_files": data_files[:40], "route_files": route_files[:25],
            "state_files": state_files[:15],
        },
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(scan, indent=1), encoding="utf-8")

    # --- summary for the model to read instead of the whole JSON
    p = print
    p(f"# scan of {repo.name}  ->  {out}")
    p(f"files {len(inventory)}, code files {len(code_files)}, LOC {total_loc}")
    p("languages: " + ", ".join(f"{l['lang']} {l['loc']}" for l in scan["languages"][:8]))
    if git["available"]:
        p(f"git: {git['total_commits']} commits, {git['contributor_count']} contributors, "
          f"{git['first_commit']} .. {git['last_commit']}")
    else:
        p("git: no history (hotspots ranked by size only)")
    p(f"\nmodules (depth {depth}): " + ", ".join(f"{m['id']}({m['loc']})" for m in modules[:25]))
    p("module edges: " + ", ".join(f"{e['from']}->{e['to']}x{e['weight']}" for e in scan["imports"]["module_edges"][:30]))
    if cycles:
        p("module cycles: " + ", ".join(f"{a}<->{b}" for a, b in cycles[:10]))
    p("\nmost imported: " + ", ".join(f"{m['path']}({m['imported_by']})" for m in most_imported[:10]))
    p("\nhotspots (commits, loc):")
    for h in hotspots[:12]:
        p(f"  {h['path']}  {h['commits']}c  {h['loc']}l")
    if cochange_list:
        p("change together: " + "; ".join(f"{c['a']} + {c['b']} ({c['count']})" for c in cochange_list[:8]))
    s = scan["signals"]
    p("\nentry points: " + ", ".join(s["entry_points"][:12]))
    p("key files: " + ", ".join(s["key_files"][:20]))
    p("data-model candidates: " + ", ".join(s["data_files"][:15]))
    p("route/command candidates: " + ", ".join(f"{r['path']}({r['matches']})" for r in s["route_files"][:12]))
    p("state/lifecycle candidates: " + ", ".join(f"{r['path']}({r['matches']})" for r in s["state_files"][:8]))
    st = symbols["stats"]
    p(f"\nsymbols: {st['classes']} classes, {st['functions']} functions, {st['methods']} methods; "
      f"{st['calls']} resolved call edges ({st['guessed']} guessed by name), "
      f"{st['references']} functions passed as values (callbacks, graph nodes)"
      + ("; TRUNCATED at the symbol cap" if st["truncated"] else ""))
    fan = collections.Counter()
    for a, b, n, g in symbols["calls"]:
        fan[b] += 1
    p("most called (by distinct callers): " + ", ".join(f"{sid}({n})" for sid, n in fan.most_common(10)))
    p("symbol ids look like 'path::Class.method'; use them for map.json symbol_notes")
    cfg = context["config"]
    p(f"\nconfig: {len(cfg)} env vars / settings ({sum(c['secret'] for c in cfg)} look secret); "
      + ", ".join(c["name"] for c in cfg[:30]))
    p("declared deps: " + ", ".join(f"{d['name']}[{d['category']}]" for d in context["deps"] if not d["dev"])[:900])
    ext = [l for l in context["libs"] if not l["stdlib"]]
    p("external libraries used (functions calling them): " + ", ".join(f"{l['package']}({l['symbol_count']})" for l in ext[:20]))
    kinds = collections.Counter(x["kind"] for x in context["sinks"])
    p("boundary calls: " + (", ".join(f"{k} x{n}" for k, n in kinds.most_common()) or "none found"))
    for x in [x for x in context["sinks"] if x["kind"] in ("code execution", "process spawn", "unsafe deserialization")][:10]:
        p(f"  {x['kind']}: {x['call']} at {x['file']}:{x['line']}")


if __name__ == "__main__":
    main()
