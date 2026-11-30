# map.json: what you write

`scan.json` (from `scan.py`) holds the mechanical facts. `map.json` holds the *understanding*: what you learned by reading the code. `build.py` merges the two into the page. Every key below is optional except `project`; a section with no data simply hides itself, so leave out what doesn't apply rather than padding it.

**Diagrams go in their own files.** Any `mermaid` or `er` value may be `"@diagrams/<name>.mmd"`, a path relative to `map.json`, and `build.py` inlines it. Prefer this over writing Mermaid inside JSON strings: you avoid escaping every newline and quote, and each diagram stays easy to fix when the build flags it.

Paths are repo-relative with forward slashes. Wherever you cite code, use `"path"` or `"path:line"` strings; the page turns them into click-to-open-in-editor links. Cite real lines you actually read.

```jsonc
{
  "project": {
    "name": "shelfwise",
    "tagline": "Inventory API and dashboard for small bookshops",   // one line, plain words
    "summary": "2-4 sentences: what it does, for whom, and the big idea of how.",
    "stack": ["Python 3.12", "FastAPI", "PostgreSQL", "Celery", "React"],             // chips
    "how_to_run": ["docker compose up", "make seed"],                          // commands, shortest path to seeing it work
    "entry_points": [ {"path": "app/main.py:18", "what": "FastAPI app and router wiring"} ]
  },

  "architecture": {
    "context":    { "mermaid": "@diagrams/context.mmd", "notes": "What sits outside the system and why it matters." },
    "containers": {
      "mermaid": "@diagrams/containers.mmd", "notes": "The deployable/runnable pieces and how they talk.",
      // drill-down: each key is a node id from containers.mmd; clicking that box opens the code explorer
      // on these files. Use path prefixes (dirs or files) and/or module ids from scan.json.
      "drill": {
        "api":    { "label": "API", "paths": ["app/routers", "app/main.py"] },
        "worker": { "label": "Worker", "paths": ["app/tasks.py"], "modules": ["app/jobs"] }
      }
    },
    "layers":     [ {"name": "API", "what": "FastAPI routers, request validation", "paths": ["app/routers"]} ]  // top to bottom
  },

  "modules": [
    // one per module id from scan.json imports.modules (use the same ids so the graph attaches your notes);
    // you may skip trivial ones. `role` is a short tag, used for colouring.
    { "id": "app/services", "label": "Services", "role": "core",
      "what": "Business rules: stock moves, reorders, pricing. Routers call these; they call the repositories.",
      "key_files": ["app/services/stock.py:40", "app/services/reorder.py"] }
  ],

  "flows": [
    // 2-4 of the most important things the system does, traced through real code.
    {
      "name": "A sale reduces stock and may trigger a reorder",
      "trigger": "POST /sales from the till",
      "summary": "One or two sentences on the path.",
      "mermaid": "@diagrams/sale.mmd",
      "steps": [ {"at": "app/routers/sales.py:27", "what": "Validates the sale, calls stock.record_sale()"} ]   // same order as the diagram
    }
  ],

  "data": {
    "er": "@diagrams/er.mmd",            // omit if there is no structured data model (see SKILL.md step 5)
    "notes": "Where data lives (DB, files, memory, caches) and what owns it.",
    "entities": [ {"name": "Book", "at": "app/models.py:22", "what": "A title the shop stocks; ISBN is the natural key"} ]
  },

  "states": [
    // lifecycles: a status field, an enum, a pipeline stage, a UI wizard. Omit if none.
    { "name": "Purchase order", "mermaid": "@diagrams/po-states.mmd", "at": "app/models.py:88", "notes": "" }
  ],

  "hotspot_notes": [
    // your read of the top hotspots from scan.json: why they churn, what to be careful of
    { "path": "app/services/pricing.py", "note": "Every promo adds a branch here; 600 lines, two tests. Change with care." }
  ],

  "reading_path": [
    // ordered: the 6-12 files a newcomer should read, in this order, and what they'll learn
    { "path": "README.md", "why": "What it is and how to run it" },
    { "path": "app/routers/sales.py:27", "why": "The busiest endpoint, end to end" }
  ],

  "context": {
    // Everything here hangs off the context diagram: `node` = a node id in context.mmd, which makes that box clickable.
    "actors": [
      { "node": "clerk", "name": "Shop clerk", "goal": "Record sales at the till and see low stock",
        "entry": ["app/routers/sales.py:27"], "flows": ["A sale reduces stock and may trigger a reorder"] }   // exact flow names
    ],
    "integrations": [
      { "node": "db", "name": "PostgreSQL", "kind": "Database",
        "purpose": "System of record for books, stock and orders",
        "sends": "SQL via SQLAlchemy sessions", "receives": "Rows",
        "protocol": "TCP, psycopg; pool of 10", "limits": "5 s statement timeout; no retries",
        "config": ["DATABASE_URL"],                         // names from scan.json context.config
        "libs": ["sqlalchemy", "psycopg"],                  // packages from scan.json context.libs: the page lists every function calling them
        "code": ["app/db.py::get_session", "app/db.py:12"], // symbol ids or path:line
        "failure": "fails",                                 // fails | degrades | ignored: what a run does if this is down
        "failure_detail": "Requests return 500; the reorder job retries 3 times then drops the task.",
        "failure_at": ["app/main.py:40"],                   // where that behaviour is decided
        "at": ["app/db.py:12"] }
    ],
    "trust": {
      "mermaid": "@diagrams/trust.mmd",                     // trust zones as subgraphs, edges = what crosses
      "notes": "The one line that matters most, in plain words.",
      "crossings": [
        { "from": "Browser", "to": "API", "data": "Form fields", "level": "untrusted",   // untrusted | secret | internal
          "risk": "Only validated by Pydantic; no auth on /admin", "at": ["app/routers/admin.py:9"] }
      ]
    },
    "config_notes": [
      { "name": "DATABASE_URL", "controls": "Which database to use", "system": "db", "effect": "Optional: what changes when you set it" }
    ],
    "runtime": {                                           // only when the repo keeps run traces or logs
      "source": "artifacts/llm_runs", "data": "@runtime.json",   // written by scripts/traces.py
      "findings": ["A typical run makes **8 LLM calls** and takes ~2.5 min."],
      "notes": "What the traces are and how they were counted."
    }
  },

  "symbol_notes": [
    // one line on the functions a newcomer will land on: the ones in your flows, hotspots, and "most called".
    // ids come from scan.json symbols ("path::Class.method", "path::function", "path::<module>")
    { "id": "app/services/stock.py::StockService.record_sale", "note": "Decrements stock and enqueues a reorder when below the threshold." }
  ],

  "glossary": [ { "term": "Shelf mark", "meaning": "Shop-internal location code, e.g. `F-03-B`", "at": "app/models.py:30" } ],

  "risks": [ { "title": "Reorder job is not idempotent", "detail": "A retried Celery task creates a duplicate purchase order", "at": "app/tasks.py:51" } ],

  "questions": [ "Is the legacy `/v1` router still called by anything?" ]   // things the code alone couldn't answer
}
```

## Mermaid that renders first time

The page renders each diagram on its own and shows the source with the error if one fails, but a broken diagram is a wasted view. These rules prevent nearly all failures:

- **Quote every label** that contains anything beyond letters, digits and spaces: `A["api.py (FastAPI)"]`, `A -->|"POST /query"| B`. Parentheses, slashes, colons, dots and `#` all break unquoted labels.
- **Node ids are plain words**: `apiServer`, not `api-server` or `api.py`. Never use `end`, `graph`, `subgraph`, `class`, `style` as ids.
- **No `<br>` in sequence diagrams.** Use short messages; put detail in `steps`.
- **sequenceDiagram:** declare `participant api as sales.py` up front (no quotes: the alias text is shown literally); messages are `api->>svc: record_sale(items)`. Use `alt/else/end`, `loop/end`, `opt/end` for branches and retries. Do not put `;` or `#` in message text. Use `-->>` for returns.
- **erDiagram:** entity names are single words (`USER`, `ORDER_ITEM`); attributes are `type name` with optional `PK`/`FK`: `string id PK`. Types must be one word (`string`, `int`, `datetime`, `json`). Relationship: `USER ||--o{ ORDER : places`. Labels after `:` must be a single word or a quoted string.
- **stateDiagram-v2:** `[*] --> Pending`, `Pending --> Running : start()`. State names are single words; transition labels follow ` : `.
- **flowchart for C4:** use `flowchart LR` (context) / `flowchart TB` (containers), `subgraph sys["System name"] ... end` for the system boundary, and the classes below so the page can colour them:
  ```
  classDef person fill:#e8f0fe,stroke:#4a6fd8
  classDef system fill:#4a6fd8,stroke:#2d4ea8,color:#fff
  classDef external fill:#eceff3,stroke:#8a94a6
  classDef store fill:#fff4e0,stroke:#d49b2a
  ```
  Shapes: person `u(["User"])`, store `db[("PostgreSQL")]`, service `api["API · FastAPI"]`. Put the technology after a `·` inside the label.
- Keep each diagram readable: about 12 nodes for context/containers, 6-10 participants for a sequence. Split a flow before you cram it.
