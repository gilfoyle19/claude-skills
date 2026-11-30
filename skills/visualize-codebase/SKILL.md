---
name: visualize-codebase
description: Deep-dive a codebase and build an interactive visual map of it as one local HTML page. The page covers C4 context (actors, every external system with its data, config, failure behaviour and trust boundaries, plus runtime stats from run traces when the repo keeps them) and container diagrams (click a container to drill into its files, then into any function's callers and callees), a clickable module dependency graph, sequence diagrams of the key flows traced through real code, ER and state diagrams, a churn × size hotspot chart, a file treemap, git history and an ordered reading path, with every claim linked to the exact file:line. Use this whenever someone wants to understand, learn, onboard onto, explore or get a picture of an existing codebase or repo: "help me understand this codebase", "visualize this project", "give me a map of this repo", "I'm new to this code, where do I start", "show me the architecture", "draw diagrams of how this works", even when they don't say "visual" or "diagram". Not for designing a system that doesn't exist yet.
disable-model-invocation: true
argument-hint: "[repo path] [quick|deep] [--out <dir>]"
---

# Visualize a codebase

The goal is a page that someone new to the code can open and, within a few minutes, know what the system is, how it's built, how its main operations work, and where to start reading. It's the visual approach to learning a codebase, done for them.

The work is split between two parties:
- **Scripts do the counting.** `scan.py` collects files, lines, languages, git churn, authors, co-change pairs, the import graph, and (through `symbols.py`) every function and class with a call graph between them. These are facts a script gets right and a model would waste time estimating.
- **You do the understanding.** You read the code and write `map.json`, which holds what no script can produce: what each part is *for*, how requests actually flow, what the data means, and what to read first. Write each diagram from code you read and cite the lines.

`build.py` merges the scan and your map into one self-contained `codebase-map.html` and opens it in the browser. Everything stays on the user's machine. Don't publish it anywhere unless they ask.

## Inputs

- **Repo:** a path in the arguments, otherwise the current working directory. If the cwd is a home folder or holds several projects, ask which one to map.
- **Depth:** `quick`, standard (the default) or `deep`. See *Budget* below.
- **Output dir:** `--out <dir>` if given, else `~/codebase-maps/<repo-name>/visualize/`. Keep the output out of the repo itself, so the user's git status stays clean. Other tools (such as `map-stack`) write `map.json` and `codebase-map.html` into `~/codebase-maps/<repo-name>/`, so never write to that parent folder. Before writing, list the output dir. If it holds files this skill didn't create, pick a fresh folder or ask; don't overwrite them.

Paths below are relative to this skill's directory. Call it `$SKILL`.

## Workflow

### 1. Scan

```bash
python $SKILL/scripts/scan.py <repo> --out <outdir>/scan.json
```

Read the summary it prints. It gives you the modules and their dependencies, hotspots, co-change pairs, entry points, key config files, and candidate files for routes, data models and state. That summary is your map of where to look. Open `scan.json` only when you need detail, such as the full module list with `top_files`. "LOC" and "lines" in the scan count non-blank lines, so take line numbers for citations from Read or `grep -n`, never from the scan. Minified, vendored and lock files are already excluded from code stats. If the history is huge, `--since "2 years ago"` keeps hotspots about the current code.

### 2. Orient: what is this and what does it talk to

Read the README, the manifests (`package.json`, `pyproject.toml`, `go.mod`, …), `docker-compose`/Dockerfiles, `.env.example`, CI workflows, and any `CLAUDE.md`/`ARCHITECTURE.md`. From these, work out:

- the one-line purpose, the stack and how to run it, for `project`.
- **C4 context:** the system as one box, its users, and the external systems it calls (databases, APIs, LLM providers, queues, auth). Env vars and client libraries in the dependencies tell you about integrations the README forgets.
- **C4 containers:** the separately runnable pieces (web app, API, worker, CLI, DB, cache) and how they talk to each other (HTTP, queue, file, in-process). Then give each code-backed container a `drill` entry: the paths (or module ids) that implement it. This makes its box clickable in the page, and the click opens the code explorer on those files. That explorer is the drill-down from containers to files (level 3) to individual functions with their callers and callees (level 4). Leave stores and external systems out of `drill`, because they have no code here.
- **Layers**, if the code has a clear layering. Skip it for small repos where layers would be invented.

### 2b. System context: what crosses the edges

The context diagram says *who* and *what*. This step adds *how*, *with what data*, and *what happens when it breaks*. It fills `map.context` (see the schema). The scan has done the legwork: `context.config` (env vars and settings fields), `context.deps` (manifests), `context.libs` (which functions call which package) and `context.sinks` (calls to `exec`/`eval`, process spawns, unsafe deserialization, network, file deletion).

- **Actors:** one box per real front door (CLI user, web user, API client, scheduled job, developer), not one generic "User". Each gets a goal, its entry points and the flows that serve it.
- **Integrations:** for every external box (APIs, databases, queues, SaaS, the file system when it matters), read the client code and record what's sent and received, the protocol, the limits (timeouts, retries, quotas), the config that controls it, and the packages it uses. The page then lists every function calling those packages.
- **Failure behaviour:** for each integration, decide `fails`, `degrades` or `ignored` by reading the error handling around the call. Follow the exception: is it caught, retried, swallowed, or does it end the run? Cite where that's decided in `failure_at`. This is the most useful column on the page, so don't guess it.
- **Trust boundaries:** draw `trust.mmd` with zones as subgraphs (untrusted input, the process, third parties, storage) and list each crossing with its level. Start from the scan's boundary calls. Every code execution, process spawn or deserialization of data from outside is a crossing worth a row, especially when model or user output reaches it.
- **Config notes:** explain the settings that change behaviour or which systems get contacted. Grep each `EXEC_*`/`*_ENABLED`-style setting for real use, and call out declared-but-unused settings; they mislead readers.
- **Runtime evidence:** look for run traces or logs (`llm_runs/`, `traces/`, `*.jsonl` logs, exported spans). If you find them, run `python $SKILL/scripts/traces.py <dir> --out <outdir>/runtime.json`, reference it as `"data": "@runtime.json"`, and turn the numbers into 3–5 plain `findings`: calls per run, run time, how often loops happen, where runs stop. Skip this when there are no traces. Never paste prompt or response text from traces into the map.

### 3. Modules

For each module in `scan.json → imports.modules` (skip trivial ones), skim its biggest files and write one sentence on what it's responsible for. Give each module a `role` from a small vocabulary: `interface`, `core`, `domain`, `data`, `integration`, `infra`, `util`, `test`, or similar words that fit this codebase. Use 3–7 roles in total, because the role colours the graph and more than 7 fold into grey. Use the exact module ids from the scan, so your notes attach to the graph nodes.

### 4. Flows: spend most of your effort here

A flow is the step most worth getting right. It's what turns a pile of files into a story, and it's the hardest thing for a newcomer to reconstruct alone.

Pick the 2–4 most important things the system *does*. The route/command candidates, the entry points and the README's feature list usually reveal them, for example "user submits a query", "nightly sync job" or "CLI `build` command". For each one:

1. Start at the real entry point (route handler, CLI command, event consumer, `main`).
2. Follow the calls by reading the code. Use Grep to find definitions, and Read to see line numbers.
3. Stop at the boundary: a response returned, a write to the DB, a message sent.
4. Write it as a `sequenceDiagram` with 4–8 participants (files, classes or external systems), using `alt` for the important branches and `loop` for retries and iterations. Then list `steps` in the same order, each with the `path:line` that does it.

If a hop goes somewhere dynamic, such as a plugin registry, DI or reflection, say so in the step and don't guess the target.

The scan's `symbols` section already holds every function, class and method, plus a call graph: exact for Python, best effort for JS/TS and Go. Use it to find callers quickly; `grep` the symbol id in `scan.json`. Then add a `symbol_notes` line for each function your flows pass through, and for the top "most called" ones in the scan summary. Those notes appear when someone drills down to that function.

### 5. Data and states

- **Data model:** read the files the scan flagged as data-model candidates (ORM models, schemas, migrations, Prisma, SQL, Pydantic or TypeScript types that get persisted) and draw an `erDiagram` of the 5–12 central entities. Draw it when the structure is real and recurring: tables, persisted classes, or JSON files with a stable shape that one piece of code reads and writes. When data is ad hoc (chat logs dumped as text, a pickle, a cache), leave out `er` and describe where state lives and who owns it in `data.notes` and `entities`.
- **States:** find anything with a lifecycle, such as a `status` enum, pipeline stages, a job runner or a UI wizard, and draw a `stateDiagram-v2` using the real transition functions. Skip this if there isn't one; an invented lifecycle teaches the wrong thing.

### 6. Hotspots, risks, glossary, questions

- Open the top ~5 hotspots and write a `hotspot_notes` line for each: *why* it churns and what to watch for. Check the co-change pairs too. Two files that always change together but don't import each other are a hidden coupling worth a risk entry.
- `risks`: real sharp edges you saw, each with a `path:line`. Examples: missing auth, a module that's both a hotspot and untested, a circular dependency the scan flagged, secrets in config, a single 1,500-line file.
- `glossary`: the project's own nouns (domain terms, internal names, acronyms) that a newcomer will trip over.
- `questions`: the things the code couldn't tell you, such as intent, history or "why two of these". These are honest gaps, not filler.

### 7. Reading path

Write 6–12 files in the order a newcomer should read them. The usual pattern is: README → entry point → the core flow's main files → the central data types → one hotspot. Each `why` says what the reader will understand after reading that file. This list is the page's "start here", so make it a real sequence.

### 8. Write, build, fix

Write `<outdir>/map.json` following [references/schema.md](references/schema.md); read it before writing your first map. Put each diagram in `<outdir>/diagrams/<name>.mmd` and reference it as `"@diagrams/<name>.mmd"`. The schema file also has the Mermaid rules that keep diagrams rendering, so follow them.

```bash
python $SKILL/scripts/build.py --scan <outdir>/scan.json --map <outdir>/map.json --out <outdir>/codebase-map.html
```

The build checks that every `path:line` you cited exists, that module ids match the scan, and that the Mermaid avoids common syntax traps. Fix every warning and re-run, using `--no-open` on re-runs so the browser doesn't open a new tab each time. A wrong line reference is worse than none, because the user will click it.

The Mermaid check is a lint, not a renderer, so a diagram can pass it and still fail in the browser. In that case the page shows the diagram's source with the parser error in place of the picture, so a slip is visible rather than silent. Following the rules in the schema file is what actually prevents it.

### 9. Report

Tell the user, briefly:
- where the page is (full absolute path). It has already been opened.
- what you found, in 3–5 bullets: what the system is, its shape, the most important flow, and the biggest hotspot or risk.
- any warnings you couldn't clear, and the open questions.

Keep the findings in the page rather than repeating them in chat.

## Budget

| Depth | Flows | Modules annotated | Data / states | Notes |
|---|---|---|---|---|
| `quick` | 1–2 | the top ~8 | ER only if obvious | integrations + failure modes; reading path; skip glossary |
| standard | 2–3 | all non-trivial | yes | everything, including the full system context; runtime if traces exist |
| `deep` | 3–5 | all | yes, plus states for every lifecycle | full glossary and risks |

On a big repo (thousands of files), map the part that matters: the main app, not every package in a monorepo. Say what you left out in `questions` or `data.notes`. If the user named an area ("just the backend"), scope the flows and modules to it, but still run the scan on the whole repo for context.

## Principles

- **Cite what you read.** Every `at`, `path` and `key_files` entry is a place you actually opened. The page turns them into click-to-open links in VS Code or Cursor.
- **Leave out rather than pad.** Every section is optional, and the page hides empty ones. A CLI with no database should have no ER diagram.
- **Write for someone learning.** Use plain words, short sentences, and the project's terms explained once. The user is trying to build a mental model, not read a spec.
- **Keep diagrams small.** About 12 nodes for C4, about 8 participants for a sequence. Split a diagram rather than cram it. The page offers zoom, but readability beats zoom.
