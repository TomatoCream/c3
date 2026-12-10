"""Merges what the workers wrote into one directory per run, and keeps the
sweep-level runs.csv up to date.

results/<sweep>/
  runs.csv                    one row per run: parameters + headline numbers
  hosts/<host>.json           machine inventory (+ <host>.raw/)
  <run_id>/
    run.json                  spec, placement, hosts, states, headline numbers
    timeseries.csv            every worker's interval rows
    latency_hist.csv          all reader streams merged (measure phase)
    workers.json              every worker's summary
    status                    ok | failed: reason | skipped: reason
    raw/<host>/               files as the agent returned them (logs, hists, ...)
"""

from __future__ import annotations

import csv
import io
import json
import tarfile
import base64
from collections import defaultdict
from pathlib import Path
from typing import Any


def extract(tar_b64: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(tar_b64)), mode="r:gz") as tar:
        tar.extractall(dest, filter="data")


def merge_hists(files: list[Path]) -> tuple[dict[int, tuple[int, int]], int]:
    """low_ns -> (high_ns, count), plus the total count."""
    buckets: dict[int, list[int]] = {}
    total = 0
    for f in files:
        with f.open() as fh:
            for row in csv.DictReader(fh):
                lo, hi, c = int(row["low_ns"]), int(row["high_ns"]), int(row["count"])
                b = buckets.setdefault(lo, [hi, 0])
                b[1] += c
                total += c
    return {k: (v[0], v[1]) for k, v in sorted(buckets.items())}, total


def percentile(buckets: dict[int, tuple[int, int]], total: int, q: float, vmax: int) -> int | None:
    if total == 0:
        return None
    rank = max(1, int(q * total + 0.5))
    seen = 0
    for _, (hi, c) in buckets.items():
        seen += c
        if seen >= rank:
            return min(hi, vmax)
    return vmax


def finalize_run(
    run_dir: Path,
    record: dict[str, Any],
) -> dict[str, Any]:
    """Merges worker outputs under run_dir/raw/* and writes run.json; returns headline."""
    raw = run_dir / "raw"
    summaries = [json.loads(p.read_text()) for p in sorted(raw.glob("*/*.summary.json"))]
    (run_dir / "workers.json").write_text(json.dumps(summaries, indent=2))

    # timeseries: concatenate (same header everywhere)
    ts_files = sorted(raw.glob("*/*.timeseries.csv"))
    with (run_dir / "timeseries.csv").open("w", newline="") as out:
        header_written = False
        for f in ts_files:
            lines = f.read_text().splitlines(keepends=True)
            if not lines:
                continue
            if not header_written:
                out.write(lines[0])
                header_written = True
            out.writelines(lines[1:])

    hist_files = sorted(raw.glob("*/*.hist.csv"))
    buckets, total = merge_hists(hist_files)
    with (run_dir / "latency_hist.csv").open("w") as out:
        out.write("low_ns,high_ns,count\n")
        for lo, (hi, c) in buckets.items():
            out.write(f"{lo},{hi},{c}\n")

    headline = headline_numbers(summaries, buckets, total, ts_files)
    stats = perf_stat(raw)
    if stats:
        record["perf_stat"] = stats
        headline.update(perf_stat_headline(stats, summaries))
    record["headline"] = headline
    (run_dir / "run.json").write_text(json.dumps(record, indent=2, default=str))
    return headline


def headline_numbers(
    summaries: list[dict[str, Any]],
    buckets: dict[int, tuple[int, int]],
    total: int,
    ts_files: list[Path],
) -> dict[str, Any]:
    h: dict[str, Any] = defaultdict(float)
    vmax = 0
    lat_sum = 0.0
    for s in summaries:
        for st in s.get("streams", []):
            if s["role"] == "writer":
                h["tx_msgs_per_s"] += st["msgs_per_s"]
                h["tx_gb_per_s"] += st["gb_per_s"]
                h["backpressure"] += st["backpressure"]
            else:
                h["rx_msgs_per_s"] += st["msgs_per_s"]
                h["rx_gb_per_s"] += st["gb_per_s"]
                h["lost"] += st["lost"]
                h["corrupt"] += st["corrupt"]
                vmax = max(vmax, st.get("lat_max", 0))
                lat_sum += st.get("lat_mean", 0.0) * st.get("lat_count", 0)
        if s.get("timed_out_streams"):
            h["timed_out_streams"] += len(s["timed_out_streams"])
    out = dict(h)
    out["lat_count"] = total
    out["lat_mean"] = lat_sum / total if total else None
    for name, q in (("p50", 0.5), ("p90", 0.9), ("p99", 0.99), ("p999", 0.999), ("p9999", 0.9999)):
        out[f"lat_{name}"] = percentile(buckets, total, q, vmax)
    out["lat_max"] = vmax if total else None

    # Hardware counters over the measure phase, per role.
    perf: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    msgs: dict[str, float] = defaultdict(float)
    for f in ts_files:
        with f.open() as fh:
            for row in csv.DictReader(fh):
                if row["phase"] != "measure":
                    continue
                role = row["role"]
                msgs[role] += float(row["msgs"] or 0)
                for k in ("cycles", "instructions", "llc_miss", "dtlb_miss"):
                    if row.get(k):
                        perf[role][k] += float(row[k])
    for role, d in perf.items():
        if d.get("cycles"):
            out[f"{role}_ipc"] = d.get("instructions", 0) / d["cycles"]
        if msgs[role]:
            for k in ("cycles", "llc_miss", "dtlb_miss"):
                if k in d:
                    out[f"{role}_{k}_per_msg"] = d[k] / msgs[role]
    return out


PARAM_ORDER = [
    "medium", "writers", "readers", "subscribe", "msg_size", "rate", "placement",
    "policy", "commit", "batch", "slot_align", "ring_slots", "ws_batch", "threading", "idle", "term_length", "mtu",
    "read_mode", "perf", "duration_s", "warmup_s", "repeat",
]


def write_runs_csv(sweep_dir: Path) -> Path:
    rows = []
    for rj in sorted(sweep_dir.glob("r*/run.json")):
        rec = json.loads(rj.read_text())
        row = {"run_id": rec["run_id"], "status": rec["status"]}
        for k, v in rec["params"].items():
            row[k] = json.dumps(v) if isinstance(v, (dict, list)) else v
        pl = rec.get("placement") or {}
        row["writer_cpus"] = " ".join(map(str, pl.get("writers", [])))
        row["reader_cpus"] = " ".join(map(str, pl.get("readers", [])))
        row["driver_cpus"] = " ".join(map(str, pl.get("driver", [])))
        row["hosts"] = " ".join(f"{h}:{v}" for h, v in rec.get("host_inventory", {}).items())
        row["flags"] = " ".join(rec.get("flags", []))
        row.update(rec.get("headline", {}))
        rows.append(row)
    path = sweep_dir / "runs.csv"
    if not rows:
        return path
    cols: list[str] = ["run_id", "status"]
    for k in PARAM_ORDER:
        if any(k in r for r in rows):
            cols.append(k)
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    return path


def perf_stat(raw: Path) -> dict[str, dict[str, float | None]]:
    """worker -> event -> count, from `perf stat -x,` files (None = not supported)."""
    out: dict[str, dict[str, float | None]] = {}
    for f in sorted(raw.glob("*/perf/*.stat.csv")):
        worker = f.name.split(".")[0]
        ev: dict[str, float | None] = {}
        for line in f.read_text().splitlines():
            parts = line.split(",")
            if len(parts) < 3 or line.startswith("#"):
                continue
            name = parts[2].removesuffix(":u")
            try:
                ev[name] = float(parts[0])
            except ValueError:
                ev[name] = None
        out[worker] = ev
    return out


def perf_stat_headline(stats: dict[str, dict[str, float | None]], summaries: list[dict[str, Any]]) -> dict[str, float]:
    """Per role, per message: where cache lines came from (whole process lifetime)."""
    msgs: dict[str, float] = defaultdict(float)
    for s in summaries:
        for st in s.get("streams", []):
            msgs[s["role"]] += st["msgs"]
    totals: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for worker, ev in stats.items():
        role = "writer" if worker.startswith("writer") else "reader"
        for k, v in ev.items():
            if v is not None:
                totals[role][k] += v
    out: dict[str, float] = {}
    for role, ev in totals.items():
        if not msgs[role]:
            continue
        for k, short in (
            ("ls_any_fills_from_sys.near_cache", "fills_other_ccd"),
            ("ls_any_fills_from_sys.local_ccx", "fills_same_ccd"),
            ("ls_any_fills_from_sys.dram_io_all", "fills_dram"),
        ):
            if k in ev:
                out[f"{role}_{short}_per_msg"] = ev[k] / msgs[role]
    return out
