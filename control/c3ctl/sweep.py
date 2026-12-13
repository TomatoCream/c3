"""Sweep files (TOML) and their expansion into runs.

    name = "local-2x2"

    [topology.hosts.n1n1]
    addr = "127.0.0.1"
    control_port = 7000
    agent_cpu = 31

    [defaults]            # scalars shared by every run
    duration_s = 3
    ...

    [matrix]              # every combination of these lists
    medium = ["shm", "aeron_ipc"]
    writers = [1, 2]
    ...

    [medium.shm]          # extra matrix only for runs on that medium
    policy = ["block", "overwrite"]

Instead of one [matrix], a file may hold several [[block]]s, each with its own
defaults (over the file's [defaults]), matrix and medium tables; the sweep's
runs are their union, duplicates dropped (see sweeps/all.toml):

    [[block]]
    name = "fan-out"      # label only, not a run parameter
    defaults = { writers = 1 }
    matrix = { medium = ["shm", "uws"], readers = [1, 2, 4, 7] }
    medium = { uws = { ws_batch = [1, 64] } }

Each run gets an id "r0007-1a2b3c": a counter plus a hash of its parameters,
so a re-run of the same sweep can skip runs that already finished.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "duration_s": 3,
    "warmup_s": 1,
    "repeats": 1,
    "interval_ms": 100,
    "drain_timeout_ms": 3000,
    "perf": "counters",
    "read_mode": "checksum",
    "subscribe": "all",
    "rate": "max",
    "msg_size": 64,
    "placement": "same_ccd",
    # shm
    "policy": "block",
    "ring_slots": 4096,
    "commit": "slot",   # slot: hand off every message | batch: hand off `batch` at once
    "batch": 1,
    "slot_align": 64,   # bytes; 16/32 pack small messages into one cache line
    # aeron
    "threading": "dedicated",
    "idle": "noop",
    "term_length": "16m",
    "mtu": 1408,
    "socket_buf": "2m",
    "udp_port_base": 40100,
    # uws (WebSocket)
    "ws_batch": 1,               # messages corked into one write per reader
    "ws_max_backpressure": "4m", # bytes buffered per reader before the writer backs off
    "ws_port_base": 41100,
}

AERON_KEYS = {"threading", "idle", "term_length", "mtu", "socket_buf", "udp_port_base"}
UWS_KEYS = {"ws_batch", "ws_max_backpressure", "ws_port_base"}
SHM_KEYS = {"policy", "ring_slots", "commit", "batch", "slot_align"}
# Left out of a run's parameters while at these values, so run ids made before
# the knob existed stay the same.
SHM_IMPLICIT = {"commit": "slot", "slot_align": 64}


def parse_size(v: Any) -> int:
    if isinstance(v, int):
        return v
    s = str(v).strip().lower()
    mult = {"k": 1 << 10, "m": 1 << 20, "g": 1 << 30}
    if s and s[-1] in mult:
        return int(float(s[:-1]) * mult[s[-1]])
    return int(s)


def apply_window(params: dict[str, Any]) -> dict[str, Any]:
    """`window` = bytes one writer may have in flight, the same on every medium.
    It sets each medium's own knob:
      shm    ring_slots: the power of two whose ring is nearest to `window`
      aeron  the publication (and UDP receiver) window, see aeron_env();
             term_length is made at least twice that, socket_buf at least that
      uws    ws_max_backpressure (kernel socket buffers come on top)
    Runs without `window` are left alone, so their ids do not change."""
    if "window" not in params:
        return params
    window = parse_size(params["window"])
    out = dict(params)
    m = out["medium"]
    if m == "shm":
        align = int(out.get("slot_align", 64))
        slot = (16 + int(out["msg_size"]) + align - 1) & ~(align - 1)  # slot_size_for()
        out["ring_slots"] = 1 << max(1, round(math.log2(window / slot)))
    elif m.startswith("aeron"):
        out["term_length"] = max(64 << 10, 1 << (2 * window - 1).bit_length())
        if m == "aeron_udp":
            out["socket_buf"] = max(window, parse_size(out["socket_buf"]))
    elif m == "uws":
        out["ws_max_backpressure"] = window
    return out


@dataclass
class Host:
    name: str
    addr: str
    control_port: int
    agent_cpu: int | None


@dataclass
class Run:
    index: int
    params: dict[str, Any]

    @property
    def key(self) -> str:
        blob = json.dumps(self.params, sort_keys=True).encode()
        return hashlib.sha256(blob).hexdigest()[:6]

    @property
    def run_id(self) -> str:
        return f"r{self.index:04d}-{self.key}"


@dataclass
class Sweep:
    name: str
    path: Path
    hosts: list[Host]
    runs: list[Run]
    raw: dict[str, Any]


def _as_list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else [v]


def _relevant(params: dict[str, Any]) -> dict[str, Any]:
    """Drops parameters that do not apply to the run's medium, so they don't
    create duplicate runs or show up as misleading columns."""
    m = params["medium"]
    out = dict(params)
    if m != "shm":
        for k in SHM_KEYS:
            out.pop(k, None)
    if not m.startswith("aeron"):
        for k in AERON_KEYS:
            out.pop(k, None)
    if m != "aeron_udp":
        out.pop("udp_port_base", None)
    if m != "uws":
        for k in UWS_KEYS:
            out.pop(k, None)
    if m == "shm":
        if out.get("commit", "slot") == "slot":
            out.pop("batch", None)  # only means something in batch mode
        for k, v in SHM_IMPLICIT.items():
            if out.get(k) == v:
                out.pop(k)
    return out


PORT_KEYS = {"udp_port_base", "ws_port_base", "repeats"}  # repeats: each run has "repeat"


def resolve(params: dict[str, Any]) -> dict[str, Any]:
    """The opposite of _relevant: every setting that applies to the run's medium,
    with defaults filled in, so a runs.csv row is complete on its own. Ports are
    left out (they never change a result). batch = 1 when commit = "slot": one
    message per hand-off."""
    m = params["medium"]
    keys = set(DEFAULTS) - PORT_KEYS - SHM_KEYS - AERON_KEYS - UWS_KEYS
    if m == "shm":
        keys |= SHM_KEYS
    if m.startswith("aeron"):
        keys |= AERON_KEYS - PORT_KEYS
        if m == "aeron_ipc":
            keys -= {"mtu", "socket_buf"}
    if m == "uws":
        keys |= UWS_KEYS - PORT_KEYS
    out = {k: DEFAULTS[k] for k in keys if k in DEFAULTS}
    out.update({k: v for k, v in params.items() if k not in PORT_KEYS})
    if m == "aeron_ipc":  # in the run id for old runs, but no network on IPC
        out.pop("mtu", None)
        out.pop("socket_buf", None)
    if m == "shm" and out.get("commit") == "slot":
        out["batch"] = 1
    return out


def load(path: Path) -> Sweep:
    raw = tomllib.loads(path.read_text())
    name = raw.get("name", path.stem)
    hosts = [
        Host(
            name=h,
            addr=cfg.get("addr", "127.0.0.1"),
            control_port=int(cfg.get("control_port", 7000)),
            agent_cpu=cfg.get("agent_cpu"),
        )
        for h, cfg in raw.get("topology", {}).get("hosts", {}).items()
    ]
    if not hosts:
        raise ValueError("sweep needs at least one [topology.hosts.<name>]")

    runs: list[Run] = []
    seen: set[str] = set()
    for block in _blocks(raw):
        base = {**DEFAULTS, **raw.get("defaults", {}), **block.get("defaults", {})}
        matrix = {k: _as_list(v) for k, v in block.get("matrix", {}).items()}
        if "medium" not in matrix:
            matrix["medium"] = ["shm"]
        per_medium = block.get("medium", {})
        keys = list(matrix)
        for combo in itertools.product(*(matrix[k] for k in keys)):
            common = dict(zip(keys, combo))
            extra = {k: _as_list(v) for k, v in per_medium.get(common["medium"], {}).items()}
            ekeys = list(extra)
            for ecombo in itertools.product(*(extra[k] for k in ekeys)):
                params = {**base, **common, **dict(zip(ekeys, ecombo))}
                repeats = int(params.pop("repeats", 1))
                params = apply_window(_relevant(params))
                for rep in range(repeats):
                    p = {**params, "repeat": rep}
                    k = json.dumps(p, sort_keys=True)
                    if k in seen:  # also drops runs repeated across blocks
                        continue
                    seen.add(k)
                    runs.append(Run(index=len(runs), params=p))
    return Sweep(name=name, path=path, hosts=hosts, runs=runs, raw=raw)


BLOCK_KEYS = {"name", "defaults", "matrix", "medium"}


def _blocks(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """A sweep is a list of blocks, each with its own defaults, matrix and
    per-medium matrix; its runs are the union. A file without [[block]] is one
    block made of its top-level [matrix] and [medium.*]."""
    if "block" not in raw:
        return [{"matrix": raw.get("matrix", {}), "medium": raw.get("medium", {})}]
    if "matrix" in raw or "medium" in raw:
        raise ValueError("use either [[block]] or top-level [matrix] / [medium.*], not both")
    for i, b in enumerate(raw["block"]):
        unknown = set(b) - BLOCK_KEYS
        if unknown:
            raise ValueError(f"block {i}: unknown keys {sorted(unknown)} (allowed: {sorted(BLOCK_KEYS)})")
    return raw["block"]


def subscriptions(params: dict[str, Any]) -> dict[int, list[int]]:
    """reader id -> writer ids it reads."""
    m, n = int(params["writers"]), int(params["readers"])
    sub = params.get("subscribe", "all")
    if sub == "all":
        return {j: list(range(m)) for j in range(n)}
    if sub == "one":  # reader j reads writer j % M
        return {j: [j % m] for j in range(n)}
    if isinstance(sub, dict):
        return {int(j): [int(w) for w in ws] for j, ws in sub.items()}
    raise ValueError(f"bad subscribe value {sub!r}")
