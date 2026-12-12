"""Topology dicts for placement tests, in the shape inventory.cpu_topology() returns.

Real hosts live in fixtures/*.json (copied from results/*/hosts/<host>.json,
key stable.topology). Hosts we have not run on are built here from their shape;
CPU numbering follows what Linux does on each.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

FIXTURES = Path(__file__).parent / "fixtures"


def _topo(cores: list[tuple[int, list[int]]], numa_of_l3: list[int] | None = None) -> dict[str, Any]:
    """cores: (l3_group, [cpus of that core]); the first cpu is the core's primary."""
    n_l3 = max(g for g, _ in cores) + 1
    l3 = [[] for _ in range(n_l3)]
    siblings: dict[int, list[int]] = {}
    for g, cpus in cores:
        cs = sorted(cpus)
        l3[g].extend(cs)
        for c in cs:
            siblings[c] = cs
    l3 = [sorted(g) for g in l3]
    numa_of_l3 = numa_of_l3 or [0] * n_l3
    numa: dict[str, list[int]] = {}
    for g, node in enumerate(numa_of_l3):
        numa.setdefault(f"node{node}", []).extend(l3[g])
    return {
        "cpus": sorted(siblings),
        "smt_siblings": {str(c): s for c, s in sorted(siblings.items())},
        "l3_groups": l3,
        "physical_cores_by_l3": [[c for c in g if siblings[c][0] == c] for g in l3],
        "numa_nodes": {k: sorted(v) for k, v in numa.items()},
    }


def intel_hybrid() -> dict[str, Any]:
    """i9-13900K/14900K shape: 8 P-cores with SMT (cpu 2k and 2k+1 are siblings),
    then 16 E-cores without SMT (cpus 16-31). One shared L3."""
    p = [(0, [2 * k, 2 * k + 1]) for k in range(8)]
    e = [(0, [c]) for c in range(16, 32)]
    return _topo(p + e)


def xeon_2s() -> dict[str, Any]:
    """Two sockets x 32 cores with SMT, one L3 and one NUMA node per socket.
    Linux numbers all first threads, then all siblings: cpu c and c+64."""
    cores = [(c // 32, [c, c + 64]) for c in range(64)]
    return _topo(cores, numa_of_l3=[0, 1])


def epyc_16ccd() -> dict[str, Any]:
    """AWS *8a shape: 128 cores, SMT off, 16 CCDs of 8 cores, one NUMA node."""
    return _topo([(c // 8, [c]) for c in range(128)])


def graviton4() -> dict[str, Any]:
    """96 cores, no SMT, one shared L3 (system level cache)."""
    return _topo([(0, [c]) for c in range(96)])


def all_topologies() -> dict[str, dict[str, Any]]:
    out = {p.stem: json.loads(p.read_text()) for p in sorted(FIXTURES.glob("*.json"))}
    out |= {
        "intel-hybrid": intel_hybrid(),
        "xeon-2s": xeon_2s(),
        "epyc-16ccd": epyc_16ccd(),
        "graviton4": graviton4(),
    }
    return out
