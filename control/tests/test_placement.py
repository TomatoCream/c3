"""Placement invariants over every fixture topology, plus n1n1's exact limits."""

from __future__ import annotations

import itertools
import unittest

from c3ctl.placement import PlacementError, place

from topos import all_topologies

TOPOS = all_topologies()
SIZES = [1, 2, 4, 7, 8, 16, 32, 64]
PLACEMENTS = ["same_l3", "cross_l3", "same_ccd", "cross_ccd"]


def l3_of(topo, cpu: int) -> int:
    return next(i for i, g in enumerate(topo["l3_groups"]) if cpu in g)


def agent_cpu(topo) -> int:
    return topo["cpus"][-1]


class Invariants(unittest.TestCase):
    """Whatever the host, a placement that succeeds must obey these."""

    def test_all(self) -> None:
        for (host, topo), name, m, n, drv in itertools.product(
            TOPOS.items(), PLACEMENTS, [1, 2], SIZES, [0, 3]
        ):
            with self.subTest(host=host, placement=name, m=m, n=n, driver=drv):
                agent = agent_cpu(topo)
                try:
                    pl = place(name, m, n, drv, topo, agent)
                except PlacementError:
                    continue  # whether it should fit is checked in Limits
                used = pl.writers + pl.readers + pl.driver
                self.assertEqual((len(pl.writers), len(pl.readers), len(pl.driver)), (m, n, drv))
                self.assertEqual(len(used), len(set(used)), "a CPU is used twice")
                banned = set(topo["smt_siblings"][str(agent)])
                self.assertFalse(banned & set(used), "agent's core is used")
                for c in used:
                    self.assertEqual(topo["smt_siblings"][str(c)][0], c, f"cpu {c} is not a primary thread")
                w = {l3_of(topo, c) for c in pl.writers + pl.driver}
                r = {l3_of(topo, c) for c in pl.readers}
                if name in ("same_l3", "same_ccd"):
                    self.assertEqual(len(w | r), 1, "same_l3 spans L3 groups")
                else:
                    self.assertTrue(w.isdisjoint(r), "cross_l3 readers share an L3 with writers")


class Limits(unittest.TestCase):
    """Which runs fit, on n1n1 (numbers in cpu-topology-notes.org) and elsewhere."""

    def fits(self, host: str, name: str, m: int, n: int, drv: int = 0) -> bool:
        topo = TOPOS[host]
        try:
            place(name, m, n, drv, topo, agent_cpu(topo))
            return True
        except PlacementError:
            return False

    def test_ryzen(self) -> None:
        # 8 free cores on CCD0, 7 on CCD1 (core 15 = agent).
        self.assertTrue(self.fits("ryzen-7945hx", "same_l3", 1, 7))
        self.assertFalse(self.fits("ryzen-7945hx", "same_l3", 1, 8))
        self.assertTrue(self.fits("ryzen-7945hx", "same_l3", 1, 4, drv=3))  # aeron
        self.assertFalse(self.fits("ryzen-7945hx", "same_l3", 1, 5, drv=3))
        self.assertTrue(self.fits("ryzen-7945hx", "cross_l3", 1, 7, drv=3))
        self.assertFalse(self.fits("ryzen-7945hx", "cross_l3", 1, 8))

    def test_one_l3_has_no_cross(self) -> None:
        for host in ("intel-hybrid", "graviton4"):
            with self.subTest(host=host):
                self.assertFalse(self.fits(host, "cross_l3", 1, 1))
                self.assertTrue(self.fits(host, "same_l3", 1, 1))

    def test_big_hosts(self) -> None:
        self.assertTrue(self.fits("graviton4", "same_l3", 1, 64))
        self.assertTrue(self.fits("xeon-2s", "cross_l3", 1, 31))  # socket 1 minus agent core
        self.assertFalse(self.fits("xeon-2s", "cross_l3", 1, 32))
        # 16 CCDs of 8: same_l3 caps at 1 -> 7, cross_l3 still uses one reader CCD.
        self.assertTrue(self.fits("epyc-16ccd", "same_l3", 1, 7))
        self.assertFalse(self.fits("epyc-16ccd", "same_l3", 1, 8))

    def test_aliases_match(self) -> None:
        topo = TOPOS["ryzen-7945hx"]
        for old, new in (("same_ccd", "same_l3"), ("cross_ccd", "cross_l3")):
            with self.subTest(old=old):
                self.assertEqual(place(old, 2, 2, 3, topo, 31), place(new, 2, 2, 3, topo, 31))


if __name__ == "__main__":
    unittest.main()
