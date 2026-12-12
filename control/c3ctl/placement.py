"""Turns a placement name into exact CPUs for writers, readers and driver threads.

Placements (one host), named by what the cores share so they mean the same on
any CPU (an L3 group is a CCD on AMD, a socket or die on Intel/ARM servers):
  same_l3      everything on physical cores of the first L3 group
  cross_l3     writers + driver on L3 group 0, readers on L3 group 1
  spread       writer i on group (i % 2), reader j on group ((j + 1) % 2), driver on group 0
  smt_sibling  writers on CCD 0; reader j on the SMT sibling of writer (j % M)'s core;
               only valid when N <= M

same_ccd / cross_ccd are the old names for same_l3 / cross_l3; sweep files and
run ids keep using them.

Only physical cores (first hardware thread of each core) are used, except for
smt_sibling readers. The agent's CPU and its sibling are never used.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class PlacementError(ValueError):
    pass


ALIASES = {"same_ccd": "same_l3", "cross_ccd": "cross_l3"}


@dataclass
class Placement:
    writers: list[int]
    readers: list[int]
    driver: list[int] = field(default_factory=list)

    def ccd_of(self, topo: dict[str, Any], cpu: int) -> int:
        for i, g in enumerate(topo["l3_groups"]):
            if cpu in g:
                return i
        return -1


class _Pool:
    def __init__(self, topo: dict[str, Any], agent_cpu: int | None):
        banned: set[int] = set()
        if agent_cpu is not None:
            banned |= set(topo["smt_siblings"].get(str(agent_cpu), [agent_cpu]))
        self.free = [[c for c in g if c not in banned] for g in topo["physical_cores_by_l3"]]

    def take(self, ccd: int, what: str) -> int:
        if ccd >= len(self.free):
            raise PlacementError(f"no CCD {ccd} on this host for {what}")
        if not self.free[ccd]:
            raise PlacementError(f"CCD {ccd} has no free physical core for {what}")
        return self.free[ccd].pop(0)


def place(
    name: str,
    writers: int,
    readers: int,
    driver_threads: int,
    topo: dict[str, Any],
    agent_cpu: int | None,
) -> Placement:
    pool = _Pool(topo, agent_cpu)
    nccd = len(topo["physical_cores_by_l3"])
    name = ALIASES.get(name, name)

    if name == "same_l3":
        w = [pool.take(0, f"writer {i}") for i in range(writers)]
        r = [pool.take(0, f"reader {j}") for j in range(readers)]
        d = [pool.take(0, "driver") for _ in range(driver_threads)]
    elif name == "cross_l3":
        if nccd < 2:
            raise PlacementError("cross_l3 needs two L3 groups; this host has one")
        w = [pool.take(0, f"writer {i}") for i in range(writers)]
        d = [pool.take(0, "driver") for _ in range(driver_threads)]
        r = [pool.take(1, f"reader {j}") for j in range(readers)]
    elif name == "spread":
        w = [pool.take(i % 2 if nccd > 1 else 0, f"writer {i}") for i in range(writers)]
        r = [pool.take((j + 1) % 2 if nccd > 1 else 0, f"reader {j}") for j in range(readers)]
        d = [pool.take(0, "driver") for _ in range(driver_threads)]
    elif name == "smt_sibling":
        if readers > writers:
            raise PlacementError("smt_sibling needs readers <= writers")
        w = [pool.take(0, f"writer {i}") for i in range(writers)]
        r = []
        for j in range(readers):
            sib = [c for c in topo["smt_siblings"][str(w[j % writers])] if c != w[j % writers]]
            if not sib:
                raise PlacementError("no SMT siblings on this host")
            r.append(sib[0])
        d = [pool.take(0, "driver") for _ in range(driver_threads)]
    else:
        raise PlacementError(f"unknown placement {name!r}")
    return Placement(writers=w, readers=r, driver=d)


def scaling_cpus(name: str, threads: int, topo: dict[str, Any], agent_cpu: int | None) -> list[int]:
    """CPU lists for the memory thread-scaling test.

    packed      fill CCD 0 physical cores, then CCD 1
    spread      alternate CCDs, physical cores only
    packed_smt  physical cores of CCD 0, then their SMT siblings, then CCD 1 ...
    """
    pool = _Pool(topo, agent_cpu)
    phys = pool.free
    if name == "packed":
        order = [c for g in phys for c in g]
    elif name == "spread":
        order = []
        for i in range(max(len(g) for g in phys)):
            for g in phys:
                if i < len(g):
                    order.append(g[i])
    elif name == "packed_smt":
        order = []
        for g in phys:
            order.extend(g)
            order.extend(
                s for c in g for s in topo["smt_siblings"][str(c)] if s != c
            )
    else:
        raise PlacementError(f"unknown scaling placement {name!r}")
    if threads > len(order):
        raise PlacementError(f"{threads} threads > {len(order)} usable CPUs")
    return order[:threads]
