#!/usr/bin/env python3
"""Merge scan.json + map.json into one self-contained interactive HTML page.

Usage:
    python build.py --scan <dir>/scan.json --map <dir>/map.json --out <dir>/codebase-map.html [--no-open]

Before writing, it checks map.json against the repo and prints warnings for:
  * code references (path or path:line) that don't exist or point past the end of the file
  * module ids that don't match scan.json (their notes would not attach to the graph)
  * Mermaid patterns that commonly fail to render
Fix the warnings and re-run; the page still builds either way.
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import json
import re
import sys
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE.parent / "assets" / "template.html"
DIAGRAM_START = {
    "flowchart", "graph", "sequenceDiagram", "erDiagram", "stateDiagram-v2", "stateDiagram",
    "classDiagram", "journey", "mindmap", "timeline", "C4Context", "C4Container",
}
REF_KEYS = {"at", "path", "paths", "key_files", "evidence", "code", "entry", "failure_at"}


def iter_refs(node, where="map"):
    """Yield (location, ref-string) for every code reference in map.json."""
    if isinstance(node, dict):
        for k, v in node.items():
            loc = f"{where}.{k}"
            if k in REF_KEYS:
                for r in (v if isinstance(v, list) else [v]):
                    if isinstance(r, str) and r.strip():
                        yield loc, r.strip()
            elif k == "entry_points" and isinstance(v, list):
                for e in v:
                    if isinstance(e, dict) and e.get("path"):
                        yield loc, e["path"]
            else:
                yield from iter_refs(v, loc)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from iter_refs(v, f"{where}[{i}]")


def iter_mermaid(node, where="map"):
    if isinstance(node, dict):
        for k, v in node.items():
            loc = f"{where}.{k}"
            if k in ("mermaid", "er") and isinstance(v, str):
                yield loc, v
            else:
                yield from iter_mermaid(v, loc)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from iter_mermaid(v, f"{where}[{i}]")


RESERVED_IDS = {"end", "graph", "subgraph", "class", "style", "classDef", "click", "linkStyle"}


def lint_mermaid(src: str) -> list[str]:
    issues = []
    lines = [ln for ln in src.strip().splitlines() if ln.strip() and not ln.strip().startswith("%%")]
    if not lines:
        return ["empty diagram"]
    first = lines[0].split()[0]
    if first not in DIAGRAM_START:
        issues.append(f"starts with '{first}', expected one of flowchart / sequenceDiagram / erDiagram / stateDiagram-v2")
        return issues
    body = lines[1:]
    if first in ("flowchart", "graph"):
        for ln in body:
            s = re.sub(r'"[^"]*"', '""', ln.strip())  # quoted text is always safe
            # unquoted label containing characters that break the parser
            for m in re.finditer(r"\w+(\[\[?|\(\(?|\{\{?|\[\(|\(\[|>)([^\"\]\)\}]*?)(\]\]?|\)\)?|\}\}?|\)\]|\]\))", s):
                label = m.group(2)
                if label and re.search(r"[()\[\]{}:;#/.@]", label):
                    issues.append(f"unquoted label with special characters: {s[:80]}")
                    break
            m = re.match(r"^([\w-]+)\s*[\[\(\{>]", s)
            if m and (m.group(1) in RESERVED_IDS or "-" in m.group(1)):
                issues.append(f"node id '{m.group(1)}' is reserved or contains '-': {s[:80]}")
            if re.search(r"\|[^\"|][^|]*[()/:.][^|]*\|", s):
                issues.append(f"unquoted edge label with special characters: {s[:80]}")
    elif first == "sequenceDiagram":
        for ln in body:
            s = ln.strip()
            if "<br" in s:
                issues.append(f"<br> in a sequence diagram: {s[:80]}")
            m = re.match(r"^[\w\"]+\s*-?->>?[+-]?\s*[\w\"]+\s*:(.*)$", s) or re.match(r"^[\w\"]+\s*--?[x)]\s*[\w\"]+\s*:(.*)$", s)
            if m and (";" in m.group(1) or "#" in m.group(1)):
                issues.append(f"';' or '#' in message text: {s[:80]}")
    elif first == "erDiagram":
        in_block = False
        for ln in body:
            s = ln.strip()
            if s.endswith("{"):
                in_block = True
                continue
            if s == "}":
                in_block = False
                continue
            if in_block:
                toks = re.sub(r'"[^"]*"', "", s).split()
                extra = [t for t in toks[2:] if t not in ("PK", "FK", "UK", "PK,", "FK,", "UK,")]
                if len(toks) < 2 or extra:
                    issues.append(f"attribute should be 'type name [PK|FK]': {s[:80]}")
                elif not re.match(r"^[A-Za-z][\w\[\]()-]*$", toks[0]):
                    issues.append(f"attribute type must be one word: {s[:80]}")
            elif re.search(r"\|\|--|\}o--|\}\|--|o\{|\|\{", s):
                m = re.search(r":\s*(.+)$", s)
                if m and not (m.group(1).startswith('"') or re.match(r"^[\w-]+$", m.group(1).strip())):
                    issues.append(f"relationship label must be one word or quoted: {s[:80]}")
    elif first.startswith("stateDiagram"):
        for ln in body:
            s = ln.strip()
            m = re.match(r"^([^:]+?)\s*-->\s*([^:]+?)(\s*:.*)?$", s)
            if m:
                for st in (m.group(1), m.group(2)):
                    st = st.strip()
                    if st != "[*]" and not re.match(r"^[\w]+$", st):
                        issues.append(f"state name must be one word: {s[:80]}")
                        break
    return issues


def inline_diagrams(node, base: Path, warns: list[str], where="map"):
    """Replace "@relative/path.mmd" values of mermaid/er keys with the file's contents."""
    if isinstance(node, dict):
        for k, v in list(node.items()):
            loc = f"{where}.{k}"
            if k in ("mermaid", "er") and isinstance(v, str) and v.startswith("@"):
                p = (base / v[1:]).resolve()
                try:
                    node[k] = p.read_text(encoding="utf-8")
                except OSError:
                    warns.append(f"{loc}: diagram file '{v[1:]}' not found next to map.json")
                    node[k] = ""
            elif k == "data" and isinstance(v, str) and v.startswith("@") and v.endswith(".json"):
                try:
                    node[k] = json.loads((base / v[1:]).resolve().read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    warns.append(f"{loc}: data file '{v[1:]}' could not be read ({exc})")
                    node[k] = None
            else:
                inline_diagrams(v, base, warns, loc)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            inline_diagrams(v, base, warns, f"{where}[{i}]")


def check(scan: dict, mp: dict, root: Path) -> list[str]:
    warns = []
    cache: dict[str, int | None] = {}
    sym_ids = {n["id"] for n in (scan.get("symbols") or {}).get("nodes", [])}
    for loc, r in iter_refs(mp):
        if "::" in r:  # a symbol id from scan.json, e.g. "app/x.py::Service.run"
            if r not in sym_ids:
                close = difflib.get_close_matches(r, list(sym_ids), n=2, cutoff=0.6)
                warns.append(f"{loc}: symbol '{r}' is not in scan.json" + (f" (did you mean {' or '.join(close)}?)" if close else ""))
            continue
        m = re.match(r"^(.+?)(?::(\d+)(?:-(\d+))?)?$", r)
        path, line = m.group(1), m.group(2)
        if path.startswith(("http://", "https://")):
            continue
        p = root / path
        if path not in cache:
            if p.is_file():
                try:
                    cache[path] = sum(1 for _ in p.open("rb"))
                except OSError:
                    cache[path] = None
            elif p.is_dir():
                cache[path] = -1
            else:
                cache[path] = None
        n = cache[path]
        if n is None:
            warns.append(f"{loc}: '{r}' does not exist in the repo")
        elif line and n >= 0 and int(line) > n + 1:
            warns.append(f"{loc}: '{r}' points past the end of the file ({n} lines)")
    known = {m["id"] for m in scan["imports"]["modules"]}
    for i, m in enumerate(mp.get("modules") or []):
        if m.get("id") not in known:
            warns.append(f"map.modules[{i}]: id '{m.get('id')}' is not a module in scan.json "
                         f"(known: {', '.join(sorted(known)[:12])}...)")
    # drill-down: containers diagram node ids -> paths/modules
    cont = (mp.get("architecture") or {}).get("containers") or {}
    drill = cont.get("drill") or {}
    if drill:
        ids = set(re.findall(r"^\s*([A-Za-z_]\w*)\s*[\[\(\{>]", cont.get("mermaid") or "", re.M))
        code_paths = [f["path"] for f in scan.get("code_files", [])]
        for key, d in drill.items():
            if key not in ids:
                warns.append(f"map.architecture.containers.drill.{key}: no node '{key}' in the containers diagram "
                             f"(node ids: {', '.join(sorted(ids))})")
            for pth in d.get("paths") or []:
                pth = pth.rstrip("/")
                if not any(c == pth or c.startswith(pth + "/") for c in code_paths):
                    warns.append(f"map.architecture.containers.drill.{key}: path '{pth}' matches no source file")
            for m in d.get("modules") or []:
                if m not in known:
                    warns.append(f"map.architecture.containers.drill.{key}: module '{m}' is not in scan.json")
    # system context: clickable boxes must match node ids in the context diagram
    ctx = mp.get("context") or {}
    ctx_src = ((mp.get("architecture") or {}).get("context") or {}).get("mermaid") or ""
    ctx_ids = set(re.findall(r"^\s*([A-Za-z_]\w*)\s*[\[\(\{>]", ctx_src, re.M))
    for kind in ("integrations", "actors"):
        for i, e in enumerate(ctx.get(kind) or []):
            if e.get("node") not in ctx_ids:
                warns.append(f"map.context.{kind}[{i}]: node '{e.get('node')}' is not in the context diagram (node ids: {', '.join(sorted(ctx_ids))})")
            if kind == "integrations" and e.get("failure") not in (None, "fails", "degrades", "ignored"):
                warns.append(f"map.context.integrations[{i}]: failure must be fails, degrades or ignored (got '{e.get('failure')}')")
    flow_names = {f.get("name") for f in mp.get("flows") or []}
    for i, a in enumerate(ctx.get("actors") or []):
        for fname in a.get("flows") or []:
            if fname not in flow_names:
                warns.append(f"map.context.actors[{i}]: flow '{fname}' is not a flow name in map.flows")
    cfg_names = {c["name"] for c in (scan.get("context") or {}).get("config", [])}
    for i, n in enumerate(ctx.get("config_notes") or []):
        if n.get("name") not in cfg_names:
            warns.append(f"map.context.config_notes[{i}]: '{n.get('name')}' was not found by the scan (fine if it's set outside the code)")
    for i, n in enumerate(mp.get("symbol_notes") or []):
        if n.get("id") not in sym_ids:
            close = difflib.get_close_matches(str(n.get("id")), list(sym_ids), n=2, cutoff=0.6)
            warns.append(f"map.symbol_notes[{i}]: '{n.get('id')}' is not a symbol in scan.json"
                         + (f" (did you mean {' or '.join(close)}?)" if close else ""))
    for loc, src in iter_mermaid(mp):
        for issue in lint_mermaid(src):
            warns.append(f"{loc}: mermaid: {issue}")
    if not (mp.get("project") or {}).get("summary"):
        warns.append("map.project.summary is empty")
    return warns


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--scan", required=True)
    ap.add_argument("--map", default=None, help="map.json (optional: without it you get the scan-only views)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--no-open", action="store_true", help="don't open the page in a browser")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles default to cp1252

    scan = json.loads(Path(args.scan).read_text(encoding="utf-8"))
    mp = {}
    if args.map:
        try:
            mp = json.loads(Path(args.map).read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            sys.exit(f"map.json is not valid JSON: {e}")
    root = Path(scan["repo"]["root"])

    warns: list[str] = []
    if mp:
        inline_diagrams(mp, Path(args.map).resolve().parent, warns)
        warns += check(scan, mp, root)
    else:
        warns.append("no map.json given: only the scan-based views will show")
    data = {"scan": scan, "map": mp, "built_at": dt.datetime.now().isoformat(timespec="seconds")}
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/").replace("<!--", "<\\!--")
    name = (mp.get("project") or {}).get("name") or scan["repo"]["name"]
    html = TEMPLATE.read_text(encoding="utf-8")
    html = html.replace("__TITLE__", f"{name} · Codebase map".replace("<", "&lt;")).replace("__DATA__", payload)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")

    views = ["overview"]
    a = mp.get("architecture") or {}
    if a.get("context") or a.get("containers") or a.get("layers"): views.append("architecture")
    if len(scan["imports"]["modules"]) > 1: views.append("modules")
    if (scan.get("symbols") or {}).get("nodes"):
        views.append(f"code explorer({len(scan['symbols']['nodes'])} symbols"
                     + (f", {len(drill)} drillable containers)" if mp and (drill := ((mp.get('architecture') or {}).get('containers') or {}).get('drill') or {}) else ")"))
    if mp.get("flows"): views.append(f"flows({len(mp['flows'])})")
    if (mp.get("data") or {}).get("er") or mp.get("states"): views.append("data & states")
    if scan["hotspots"]: views.append("hotspots")
    views.append("file map")
    if scan["git"].get("available"): views.append("history")
    if mp.get("reading_path"): views.append(f"reading path({len(mp['reading_path'])})")
    if mp.get("glossary") or mp.get("risks") or mp.get("questions"): views.append("notes")
    c = mp.get("context") or {}
    if c:
        views.insert(1, "system context(" + ", ".join(x for x, ok in (("integrations", c.get("integrations")), ("actors", c.get("actors")),
                     ("trust", c.get("trust")), ("runtime", (c.get("runtime") or {}).get("data"))) if ok) + ")")
    print(f"wrote {out.resolve()}  ({out.stat().st_size // 1024} KB)")
    print("views: " + ", ".join(views))
    if warns:
        print(f"\n{len(warns)} warning(s) - fix in map.json and re-run:")
        for w in warns:
            print("  - " + w)
    else:
        print("checks: all code references resolve, module ids match, mermaid looks clean")
    if not args.no_open:
        webbrowser.open(out.resolve().as_uri())


if __name__ == "__main__":
    main()
