"""System-context facts for scan.py: configuration surface and declared dependencies.

config: every environment variable the code reads (os.environ / os.getenv / process.env / os.Getenv),
        every field of a pydantic BaseSettings class (each one is an env var), and keys listed in
        .env.example-style files. Real .env files are never opened: they hold secrets.
deps:   packages declared in pyproject.toml, requirements*.txt, package.json, go.mod and Cargo.toml,
        each with a rough category and the import name used to match it against code usage.
"""
from __future__ import annotations

import ast
import json
import posixpath
import re
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

SECRET_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE|AUTH)", re.I)
ENV_EXAMPLE_RE = re.compile(r"(^|/)\.env\.(example|sample|template|dist|defaults)$|(^|/)(example|sample)\.env$", re.I)
PY_ENV = re.compile(r"""os\.(?:environ\.get|getenv|environ\.setdefault)\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*(?:,\s*([^)\n]{0,60}))?|os\.environ\[\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*\]""")
JS_ENV = re.compile(r"""process\.env\.([A-Za-z_][A-Za-z0-9_]*)|process\.env\[\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*\]|import\.meta\.env\.([A-Za-z_][A-Za-z0-9_]*)""")
GO_ENV = re.compile(r"""os\.(?:Getenv|LookupEnv)\(\s*"([A-Za-z_][A-Za-z0-9_]*)"\s*\)""")

CATEGORIES = [
    ("llm", r"openai|anthropic|langchain|langgraph|langsmith-?sdk|litellm|llama|transformers|ollama|cohere|mistral|generativeai|genai|huggingface|sentence.transformers|tiktoken|instructor"),
    ("observability", r"langsmith|opentelemetry|sentry|prometheus|datadog|structlog|loguru|newrelic|honeycomb"),
    ("web / ui", r"fastapi|flask|django|starlette|uvicorn|gunicorn|streamlit|gradio|express|next|react|vue|svelte|nuxt|vite|tailwind|gin|echo|fiber|axum|actix"),
    ("data / storage", r"sqlalchemy|psycopg|asyncpg|pymongo|motor|redis|prisma|mongoose|^pg$|mysql|sqlite|duckdb|alembic|elasticsearch|chromadb|pinecone|qdrant|weaviate|faiss|pgvector|supabase|firebase"),
    ("queues / jobs", r"celery|kafka|pika|rq|dramatiq|bullmq|bull|temporal|apscheduler|arq"),
    ("http / rpc", r"requests|httpx|aiohttp|axios|urllib3|grpc|websockets|got$|node-fetch|ky$"),
    ("cloud", r"boto3|botocore|aws|google-cloud|azure|gcloud"),
    ("config / validation", r"pydantic|dotenv|pyyaml|^yaml$|toml|zod|joi|yup|envalid|cerberus|marshmallow"),
    ("dev / test", r"pytest|ruff|mypy|black|flake8|isort|coverage|jest|vitest|eslint|prettier|typescript|ts-node|@types/|mocha|chai|playwright|cypress|pre-commit"),
]
IMPORT_ALIASES = {
    "python-dotenv": "dotenv", "beautifulsoup4": "bs4", "pyyaml": "yaml", "scikit-learn": "sklearn",
    "pillow": "PIL", "opencv-python": "cv2", "opencv-python-headless": "cv2", "pydantic-settings": "pydantic_settings",
    "python-dateutil": "dateutil", "protobuf": "google", "google-generativeai": "google", "pyjwt": "jwt",
    "pymupdf": "fitz", "python-multipart": "multipart", "attrs": "attr", "msgpack-python": "msgpack",
}


def _category(name: str) -> str:
    n = name.lower()
    for cat, rx in CATEGORIES:
        if re.search(rx, n):
            return cat
    return "library"


def _py_dep(spec: str) -> tuple[str, str] | None:
    spec = spec.split(";")[0].strip()
    m = re.match(r"^([A-Za-z0-9_.\-]+)(\[[^\]]*\])?\s*(.*)$", spec)
    if not m or not m.group(1) or spec.startswith(("-", "#")):
        return None
    return m.group(1), m.group(3).strip()


def _add_setting_fields(tree: ast.Module, path: str, out: dict) -> None:
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        bases = [ast.unparse(b) for b in node.bases]
        if not any(b.endswith("BaseSettings") for b in bases):
            continue
        prefix = ""
        for item in node.body:  # model_config = SettingsConfigDict(env_prefix="APP_")
            if isinstance(item, ast.Assign) and any(getattr(t, "id", "") == "model_config" for t in item.targets):
                for kw in getattr(item.value, "keywords", []):
                    if kw.arg == "env_prefix" and isinstance(kw.value, ast.Constant):
                        prefix = str(kw.value.value)
        for item in node.body:
            if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name) and not item.target.id.startswith("_"):
                name = (prefix + item.target.id).upper()
                default = ast.unparse(item.value)[:60] if item.value is not None else None
                e = out.setdefault(name, _blank(name))
                e["setting"] = f"{node.name}.{item.target.id}"
                e["type"] = ast.unparse(item.annotation)[:40]
                if default is not None and e["default"] is None:
                    e["default"] = default
                e["sources"].append(f"{path}:{item.lineno}")


def _blank(name: str) -> dict:
    return {"name": name, "default": None, "type": None, "setting": None, "sources": [], "read_at": [],
            "in_example": False, "secret": bool(SECRET_RE.search(name))}


def scan_config(repo: Path, files: list[str], texts: dict[str, str]) -> list[dict]:
    out: dict[str, dict] = {}
    for path, text in texts.items():
        starts = None

        def line_of(i):
            nonlocal starts
            if starts is None:
                starts = [0] + [k + 1 for k, c in enumerate(text) if c == "\n"]
            import bisect
            return bisect.bisect_right(starts, i)

        if path.endswith(".py"):
            for m in PY_ENV.finditer(text):
                name = m.group(1) or m.group(3)
                e = out.setdefault(name, _blank(name))
                e["read_at"].append(f"{path}:{line_of(m.start())}")
                if m.group(2) and e["default"] is None:
                    e["default"] = m.group(2).strip().rstrip(",")[:60]
            if "BaseSettings" in text:
                try:
                    _add_setting_fields(ast.parse(text), path, out)
                except (SyntaxError, ValueError):
                    pass
        elif path.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte")):
            for m in JS_ENV.finditer(text):
                name = m.group(1) or m.group(2) or m.group(3)
                out.setdefault(name, _blank(name))["read_at"].append(f"{path}:{line_of(m.start())}")
        elif path.endswith(".go"):
            for m in GO_ENV.finditer(text):
                out.setdefault(m.group(1), _blank(m.group(1)))["read_at"].append(f"{path}:{line_of(m.start())}")
    for f in files:
        if ENV_EXAMPLE_RE.search(f):
            try:
                lines = (repo / f).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for ln in lines:
                m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", ln)
                if m:
                    e = out.setdefault(m.group(1), _blank(m.group(1)))
                    e["in_example"] = True
                    if f not in e["sources"]:
                        e["sources"].append(f)
    for e in out.values():
        e["read_at"] = sorted(set(e["read_at"]))[:12]
    return sorted(out.values(), key=lambda e: (not e["secret"], e["name"]))


def scan_deps(repo: Path, files: list[str]) -> list[dict]:
    deps: list[dict] = []
    seen = set()

    def add(name, spec, source, dev=False, eco="python"):
        key = (name.lower(), eco)
        if key in seen:
            return
        seen.add(key)
        imp = IMPORT_ALIASES.get(name.lower(), name.lower().replace("-", "_") if eco == "python" else name)
        deps.append({"name": name, "spec": spec, "source": source, "dev": dev, "ecosystem": eco,
                     "category": "dev / test" if dev and _category(name) == "library" else _category(name), "import_name": imp})

    for f in sorted(files, key=lambda x: (x.count("/"), x)):
        base = posixpath.basename(f)
        p = repo / f
        try:
            if base == "pyproject.toml" and tomllib:
                data = tomllib.loads(p.read_text(encoding="utf-8"))
                proj = data.get("project", {})
                for s in proj.get("dependencies", []):
                    d = _py_dep(s)
                    if d:
                        add(d[0], d[1], f)
                for grp, items in (proj.get("optional-dependencies") or {}).items():
                    for s in items:
                        d = _py_dep(s)
                        if d:
                            add(d[0], d[1], f, dev=grp in ("dev", "test", "tests", "lint", "docs"))
                for grp, items in (data.get("dependency-groups") or {}).items():
                    for s in items:
                        if isinstance(s, str) and (d := _py_dep(s)):
                            add(d[0], d[1], f, dev=True)
                poetry = data.get("tool", {}).get("poetry", {})
                for name, spec in (poetry.get("dependencies") or {}).items():
                    if name.lower() != "python":
                        add(name, spec if isinstance(spec, str) else json.dumps(spec)[:40], f)
                for name, spec in (poetry.get("dev-dependencies") or {}).items():
                    add(name, spec if isinstance(spec, str) else "", f, dev=True)
            elif re.match(r"requirements[\w.-]*\.(txt|in)$", base):
                dev = bool(re.search(r"dev|test|lint", base))
                for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
                    d = _py_dep(ln)
                    if d:
                        add(d[0], d[1], f, dev=dev)
            elif base == "package.json" and "node_modules" not in f:
                data = json.loads(p.read_text(encoding="utf-8"))
                for name, spec in (data.get("dependencies") or {}).items():
                    add(name, spec, f, eco="node")
                for name, spec in (data.get("devDependencies") or {}).items():
                    add(name, spec, f, dev=True, eco="node")
            elif base == "go.mod":
                txt = p.read_text(encoding="utf-8", errors="replace")
                for m in re.finditer(r"^\s*(?:require\s+)?([a-z0-9.\-]+\.[a-z]+/[^\s]+)\s+(v[^\s]+)(\s*//\s*indirect)?", txt, re.M):
                    if not m.group(3):
                        add(m.group(1), m.group(2), f, eco="go")
            elif base == "Cargo.toml" and tomllib:
                data = tomllib.loads(p.read_text(encoding="utf-8"))
                for name, spec in (data.get("dependencies") or {}).items():
                    add(name, spec if isinstance(spec, str) else str(spec.get("version", "")), f, eco="rust")
                for name, spec in (data.get("dev-dependencies") or {}).items():
                    add(name, spec if isinstance(spec, str) else "", f, dev=True, eco="rust")
        except (OSError, ValueError, KeyError, AttributeError):
            continue
    return deps
