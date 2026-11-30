#!/usr/bin/env python3
"""Summarise a folder of run traces (LLM calls, pipeline steps, request logs) into runtime.json.

Layouts understood:
  <dir>/<run_id>/**/*.json      one JSON object per call, grouped into runs by top-level folder
  <dir>/*.jsonl                 one run per file, one JSON object per line
  <dir>/*.json                  a list of call objects, or one object per file (all one "run")

Fields are found by common names, wherever they sit in the object (up to 3 levels deep):
  stage     agent_name, agent, node, node_name, stage, step, name, operation, span_name
  time      timestamp, time, created_at, start_time, started_at, ts
  duration  duration, duration_ms, latency, latency_ms, elapsed, elapsed_s, execution_time_s
  tokens    input_tokens / prompt_tokens, output_tokens / completion_tokens, total_tokens
  sizes     *_length_chars, *_chars
  model     model, model_name

Usage:
    python traces.py <trace_dir> --out <dir>/runtime.json [--max-runs 500]

Only counts, names, sizes and timings are kept: prompt and response text never leave the trace folder.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import re
import statistics
import sys
from pathlib import Path

STAGE_KEYS = ("agent_name", "agent", "node_name", "node", "stage", "step", "span_name", "operation", "name")
TIME_KEYS = ("timestamp", "start_time", "started_at", "created_at", "time", "ts")
DUR_KEYS = {"duration": 1, "duration_s": 1, "elapsed": 1, "elapsed_s": 1, "execution_time_s": 1, "latency": 1,
            "latency_s": 1, "duration_ms": 0.001, "latency_ms": 0.001, "elapsed_ms": 0.001}
TOK_IN = ("input_tokens", "prompt_tokens")
TOK_OUT = ("output_tokens", "completion_tokens")
MAX_BYTES = 3_000_000


def _walk(obj, depth=0):
    """Yield (key, value) pairs from nested dicts, shallow first."""
    if not isinstance(obj, dict) or depth > 3:
        return
    for k, v in obj.items():
        yield k, v
    for v in obj.values():
        if isinstance(v, dict):
            yield from _walk(v, depth + 1)


def _first(obj, keys, want=(str,)):
    found = {}
    for k, v in _walk(obj):
        if k in keys and k not in found and isinstance(v, want) and not isinstance(v, bool):
            found[k] = v
    for k in keys:
        if k in found:
            return found[k]
    return None


def _time(v):
    if isinstance(v, (int, float)):
        return float(v / 1000 if v > 1e12 else v)
    if isinstance(v, str):
        try:
            return dt.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _record(obj: dict, fallback_stage: str) -> dict:
    stage = _first(obj, STAGE_KEYS) or fallback_stage
    stage = re.sub(r"(_[0-9a-f]{8})$", "", str(stage))[:60]
    rec = {"stage": stage, "t": _time(_first(obj, TIME_KEYS, (str, int, float)))}
    for k, f in DUR_KEYS.items():
        v = _first(obj, (k,), (int, float))
        if v is not None:
            rec["dur"] = v * f
            break
    tin, tout = _first(obj, TOK_IN, (int, float)), _first(obj, TOK_OUT, (int, float))
    if tin is not None:
        rec["tin"] = tin
    if tout is not None:
        rec["tout"] = tout
    for k, v in _walk(obj):
        if isinstance(v, (int, float)) and not isinstance(v, bool) and k.endswith("_chars"):
            if "prompt" in k or "input" in k:
                rec.setdefault("cin", v)
            elif "response" in k or "output" in k or "completion" in k:
                rec.setdefault("cout", v)
    model = _first(obj, ("model_name", "model"))
    if model:
        rec["model"] = str(model)[:60]
    seq = _first(obj, ("call_number", "sequence", "index", "step_number"), (int,))
    if seq is not None:
        rec["seq"] = seq
    return rec


RECORD_KEYS = set(STAGE_KEYS + TIME_KEYS) - {"name", "time"} | {"run_id", "call_number", "trace_id", "span_id"}


def _is_record(obj: dict) -> bool:
    return bool(RECORD_KEYS & set(obj.keys()))


def _load(path: Path):
    if path.stat().st_size > MAX_BYTES:
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".jsonl":
        out = []
        for ln in text.splitlines():
            try:
                o = json.loads(ln)
                if isinstance(o, dict):
                    out.append(o)
            except ValueError:
                pass
        return out
    try:
        o = json.loads(text)
    except ValueError:
        return []
    if isinstance(o, list):
        return [x for x in o if isinstance(x, dict)]
    return [o] if isinstance(o, dict) else []


def collect(root: Path, max_runs: int) -> dict[str, list[dict]]:
    runs: dict[str, list[dict]] = {}
    subdirs = sorted([d for d in root.iterdir() if d.is_dir()], key=lambda d: d.stat().st_mtime, reverse=True)
    for d in subdirs[:max_runs]:
        recs = []
        by_folder = collections.defaultdict(list)
        for f in sorted(d.rglob("*.json")):
            by_folder[f.parent].append(f)
        for folder, fs in by_folder.items():
            # a folder often holds one call: metadata plus payload files (parsed output, request...).
            # Only objects that look like call records count; payloads are ignored.
            stage_hint = re.sub(r"^\d+[_-]", "", folder.name if folder != d else "")
            found = False
            for f in fs:
                for o in _load(f):
                    if _is_record(o):
                        recs.append(_record(o, stage_hint or f.stem))
                        found = True
            if not found and folder != d:
                recs.append({"stage": re.sub(r"(_[0-9a-f]{8})$", "", stage_hint)[:60], "t": None})
        if recs:
            runs[d.name] = recs
    for f in sorted(root.glob("*.jsonl"))[:max_runs]:
        recs = [_record(o, f.stem) for o in _load(f)]
        if recs:
            runs[f.stem] = recs
    loose = [r for f in sorted(root.glob("*.json")) for r in (_record(o, f.stem) for o in _load(f))]
    if loose:
        runs["(top level)"] = loose
    for recs in runs.values():
        recs.sort(key=lambda r: (r.get("t") is None, r.get("t") or 0, r.get("seq") or 0))
    return runs


def summarise(root: Path, runs: dict[str, list[dict]]) -> dict:
    per_stage = collections.defaultdict(lambda: {"calls": 0, "runs": set(), "per_run": [], "cin": [], "cout": [],
                                                 "tin": [], "tout": [], "dur": [], "gap": []})
    calls_per_run, spans, loops, models = [], [], 0, collections.Counter()
    sequences = []
    for rid, recs in runs.items():
        calls_per_run.append(len(recs))
        ts = [r["t"] for r in recs if r.get("t")]
        if len(ts) >= 2:
            spans.append(max(ts) - min(ts))
        counts = collections.Counter(r["stage"] for r in recs)
        if any(n > 1 for n in counts.values()):
            loops += 1
        for st, n in counts.items():
            per_stage[st]["per_run"].append(n)
            per_stage[st]["runs"].add(rid)
        for i, r in enumerate(recs):
            e = per_stage[r["stage"]]
            e["calls"] += 1
            for k in ("cin", "cout", "tin", "tout", "dur"):
                if k in r:
                    e[k].append(r[k])
            if r.get("t") and i + 1 < len(recs) and recs[i + 1].get("t"):
                gap = recs[i + 1]["t"] - r["t"]
                if 0 <= gap < 3600:
                    e["gap"].append(gap)
            if r.get("model"):
                models[r["model"]] += 1
        sequences.append({"run": rid, "stages": [r["stage"] for r in recs][:60]})
    n_runs = len(runs) or 1
    avg = lambda xs: round(statistics.mean(xs), 1) if xs else None
    stages = []
    first_pos = {}
    for rid, recs in runs.items():
        seen_here = set()
        for i, r in enumerate(recs):
            if r["stage"] not in seen_here:
                seen_here.add(r["stage"])
                first_pos.setdefault(r["stage"], []).append(i / max(1, len(recs) - 1))
    for st, e in per_stage.items():
        stages.append({
            "stage": st, "calls": e["calls"], "runs_with": len(e["runs"]), "pct_runs": round(100 * len(e["runs"]) / n_runs),
            "avg_per_run": round(e["calls"] / max(1, len(e["runs"])), 2), "max_per_run": max(e["per_run"]) if e["per_run"] else 0,
            "avg_prompt_chars": avg(e["cin"]), "avg_response_chars": avg(e["cout"]),
            "avg_tokens_in": avg(e["tin"]), "avg_tokens_out": avg(e["tout"]),
            "avg_duration_s": avg(e["dur"]), "avg_gap_s": avg(e["gap"]),
            "_order": statistics.median(first_pos.get(st, [0])),
        })
    stages.sort(key=lambda s: (s["_order"], -s["calls"]))
    for s in stages:
        s.pop("_order")
    q = lambda xs: {"min": min(xs), "median": statistics.median(xs), "max": max(xs), "mean": round(statistics.mean(xs), 1)} if xs else None
    return {
        "source": root.as_posix(), "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "runs": len(runs), "records": sum(calls_per_run),
        "calls_per_run": q(calls_per_run), "span_seconds": q([round(s, 1) for s in spans]),
        "runs_with_repeats": loops, "pct_runs_with_repeats": round(100 * loops / n_runs),
        "models": [{"model": m, "calls": n} for m, n in models.most_common(8)],
        "stages": stages,
        # typical runs first: closest to the median call count, preferring ones that loop
        "sequence_examples": sorted(sequences, key=lambda q: (abs(len(q["stages"]) - statistics.median(calls_per_run)),
                                                              len(set(q["stages"])) == len(q["stages"])))[:3],
        "has": {"tokens": any(s["avg_tokens_in"] for s in stages), "sizes": any(s["avg_prompt_chars"] for s in stages),
                "timing": bool(spans), "durations": any(s["avg_duration_s"] for s in stages)},
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("trace_dir")
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-runs", type=int, default=500)
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    root = Path(args.trace_dir).resolve()
    if not root.is_dir():
        sys.exit(f"not a directory: {root}")
    runs = collect(root, args.max_runs)
    if not runs:
        sys.exit("no JSON trace records found")
    data = summarise(root, runs)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=1), encoding="utf-8")
    c, sp = data["calls_per_run"], data["span_seconds"]
    print(f"{data['runs']} runs, {data['records']} records -> {out}")
    print(f"calls per run: median {c['median']} (min {c['min']}, max {c['max']})")
    if sp:
        print(f"run span (first to last record): median {sp['median']}s, max {sp['max']}s")
    print(f"runs that repeated a stage (loops/retries): {data['runs_with_repeats']} ({data['pct_runs_with_repeats']}%)")
    print("stages (in typical order): ")
    for s in data["stages"][:25]:
        extra = []
        if s["avg_prompt_chars"]:
            extra.append(f"prompt ~{int(s['avg_prompt_chars'])} chars")
        if s["avg_tokens_in"]:
            extra.append(f"~{int(s['avg_tokens_in'])} tok in")
        if s["avg_gap_s"]:
            extra.append(f"~{s['avg_gap_s']}s to next call")
        print(f"  {s['stage']}: in {s['pct_runs']}% of runs, {s['avg_per_run']}/run (max {s['max_per_run']}) {'; '.join(extra)}")


if __name__ == "__main__":
    main()
