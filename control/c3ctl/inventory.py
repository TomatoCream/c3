"""Machine inventory: the hardware and settings that produced a result.

Collects facts from /sys, /proc and a few commands. A fact that cannot be read
(missing tool, no permission) is recorded as {"unavailable": reason}, never an
error. Raw command output is kept next to the parsed facts.

`stable` facts are hashed; if they change during a sweep the affected runs are
flagged. `volatile` facts (self-test numbers, load, temperatures) are not hashed.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _run(argv: list[str], timeout: float = 20.0) -> tuple[str | None, str]:
    """Runs a command; returns (stdout or None, reason-or-empty)."""
    if shutil.which(argv[0]) is None and not os.path.isabs(argv[0]):
        return None, f"{argv[0]} not installed"
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e)
    if p.returncode != 0:
        return None, (p.stderr.strip() or f"exit {p.returncode}")[:300]
    return p.stdout, ""


def unavailable(reason: str) -> dict[str, str]:
    return {"unavailable": reason}


def _cpu_list(s: str) -> list[int]:
    out: list[int] = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-")
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


# ---------------------------------------------------------------- topology


def cpu_topology() -> dict[str, Any]:
    """CPU layout used for placement: L3 groups (CCDs), SMT siblings, NUMA nodes."""
    cpus = sorted(
        int(Path(p).name[3:])
        for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*")
        if Path(p, "topology").exists()
    )
    siblings: dict[int, list[int]] = {}
    l3: dict[str, list[int]] = {}
    for c in cpus:
        sib = _read(f"/sys/devices/system/cpu/cpu{c}/topology/thread_siblings_list")
        siblings[c] = _cpu_list(sib) if sib else [c]
        for idx in glob.glob(f"/sys/devices/system/cpu/cpu{c}/cache/index*"):
            if _read(f"{idx}/level") == "3":
                shared = _read(f"{idx}/shared_cpu_list") or str(c)
                l3.setdefault(shared, _cpu_list(shared))
    l3_groups = sorted(l3.values(), key=lambda g: g[0]) or [cpus]
    numa = {
        Path(n).name: _cpu_list(_read(f"{n}/cpulist") or "")
        for n in sorted(glob.glob("/sys/devices/system/node/node[0-9]*"))
    }
    # Physical cores per L3 group: the first hardware thread of each core.
    phys = [[c for c in g if siblings[c][0] == c] for g in l3_groups]
    return {
        "cpus": cpus,
        "smt_siblings": {str(c): s for c, s in siblings.items()},
        "l3_groups": l3_groups,
        "physical_cores_by_l3": phys,
        "numa_nodes": numa,
    }


# ---------------------------------------------------------------- sections


def _caches() -> list[dict[str, Any]]:
    out = []
    for idx in sorted(glob.glob("/sys/devices/system/cpu/cpu0/cache/index*")):
        out.append(
            {
                k: _read(f"{idx}/{k}")
                for k in (
                    "level",
                    "type",
                    "size",
                    "coherency_line_size",
                    "ways_of_associativity",
                    "number_of_sets",
                    "shared_cpu_list",
                )
            }
        )
    return out


def _frequency() -> dict[str, Any]:
    base = "/sys/devices/system/cpu/cpu0/cpufreq"
    return {
        "driver": _read(f"{base}/scaling_driver"),
        "governor": _read(f"{base}/scaling_governor"),
        "min_khz": _read(f"{base}/cpuinfo_min_freq"),
        "max_khz": _read(f"{base}/cpuinfo_max_freq"),
        "base_khz": _read(f"{base}/base_frequency") or _read(f"{base}/amd_pstate_nominal_freq"),
        "energy_performance_preference": _read(f"{base}/energy_performance_preference"),
        "boost": _read("/sys/devices/system/cpu/cpufreq/boost")
        or _read("/sys/devices/system/cpu/intel_pstate/no_turbo"),
        "amd_pstate_status": _read("/sys/devices/system/cpu/amd_pstate/status"),
    }


def _parse_dmidecode(text: str) -> list[dict[str, str]]:
    dimms: list[dict[str, str]] = []
    for block in text.split("\n\n"):
        if "Memory Device" not in block:
            continue
        d: dict[str, str] = {}
        for line in block.splitlines():
            if ":" in line:
                k, v = line.strip().split(":", 1)
                d[k.strip()] = v.strip()
        if d.get("Size", "").lower().startswith("no module"):
            continue
        dimms.append(
            {
                k: d.get(k, "")
                for k in (
                    "Locator",
                    "Bank Locator",
                    "Size",
                    "Type",
                    "Speed",
                    "Configured Memory Speed",
                    "Manufacturer",
                    "Part Number",
                    "Rank",
                    "Data Width",
                )
            }
        )
    return dimms


def _memory(raw: dict[str, str]) -> dict[str, Any]:
    meminfo = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        k, _, v = line.partition(":")
        meminfo[k] = v.strip()
    out: dict[str, Any] = {
        "total": meminfo.get("MemTotal"),
        "swap_total": meminfo.get("SwapTotal"),
        "hugepages_2m_total": meminfo.get("HugePages_Total"),
        "hugepagesize": meminfo.get("Hugepagesize"),
        "hugepages_1g": _read(
            "/sys/kernel/mm/hugepages/hugepages-1048576kB/nr_hugepages"
        ),
        "thp_enabled": _read("/sys/kernel/mm/transparent_hugepage/enabled"),
        "thp_defrag": _read("/sys/kernel/mm/transparent_hugepage/defrag"),
        "thp_shmem_enabled": _read("/sys/kernel/mm/transparent_hugepage/shmem_enabled"),
    }
    st = os.statvfs("/dev/shm")
    out["dev_shm_bytes"] = st.f_frsize * st.f_blocks
    # DIMM details need root. Use, in order: sudo -n, a pre-generated file.
    text, why = _run(["sudo", "-n", "dmidecode", "-t", "memory"])
    if text is None:
        f = REPO / "hosts" / f"{socket.gethostname()}.dmidecode.txt"
        if f.exists():
            text, why = f.read_text(), ""
            out["dimm_source"] = str(f.relative_to(REPO))
        else:
            why = f"dmidecode needs root ({why}); run `just dimms` once to save {f.relative_to(REPO)}"
    else:
        out["dimm_source"] = "sudo dmidecode"
    if text:
        raw["dmidecode_memory"] = text
        out["dimms"] = _parse_dmidecode(text)
    else:
        out["dimms"] = unavailable(why)
    return out


def _network(raw: dict[str, str]) -> dict[str, Any]:
    nics: dict[str, Any] = {}
    addr_json, why = _run(["ip", "-j", "addr"])
    addrs = json.loads(addr_json) if addr_json else []
    if addr_json:
        raw["ip_addr"] = addr_json
    for a in addrs:
        name = a["ifname"]
        sysdir = f"/sys/class/net/{name}"
        nic: dict[str, Any] = {
            "mtu": a.get("mtu"),
            "state": a.get("operstate"),
            "mac": a.get("address"),
            "addresses": [f"{x['local']}/{x['prefixlen']}" for x in a.get("addr_info", [])],
            "speed_mbps": _read(f"{sysdir}/speed"),
            "duplex": _read(f"{sysdir}/duplex"),
            "master": _read(f"{sysdir}/master/uevent") and Path(f"{sysdir}/master").resolve().name,
            "bonding_mode": _read(f"{sysdir}/bonding/mode"),
            "bond_slaves": _read(f"{sysdir}/bonding/slaves"),
            "physical": Path(f"{sysdir}/device").exists(),
            "rx_queues": len(glob.glob(f"{sysdir}/queues/rx-*")),
            "tx_queues": len(glob.glob(f"{sysdir}/queues/tx-*")),
        }
        if nic["physical"]:
            for flag, key in (("-i", "driver"), ("-g", "rings"), ("-c", "coalesce"), ("-l", "channels"), ("-k", "offloads")):
                out, why = _run(["ethtool", flag, name])
                if out is not None:
                    raw[f"ethtool{flag}_{name}"] = out
                    nic[key] = _kv_lines(out) if key != "offloads" else _offloads(out)
                else:
                    nic[key] = unavailable(why)
            dev = Path(f"{sysdir}/device").resolve().name
            nic["pci_address"] = dev
            nic["pcie_link"] = {
                "speed": _read(f"{sysdir}/device/current_link_speed"),
                "width": _read(f"{sysdir}/device/current_link_width"),
                "max_speed": _read(f"{sysdir}/device/max_link_speed"),
                "max_width": _read(f"{sysdir}/device/max_link_width"),
            }
            nic["irqs"] = _nic_irqs(name, dev)
        nics[name] = nic
    return nics


def _kv_lines(text: str) -> dict[str, str]:
    d = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            if v.strip():
                d[k.strip()] = v.strip()
    return d


def _offloads(text: str) -> dict[str, str]:
    keep = (
        "generic-receive-offload",
        "generic-segmentation-offload",
        "tcp-segmentation-offload",
        "large-receive-offload",
        "rx-checksumming",
        "tx-checksumming",
        "rx-udp-gro-forwarding",
    )
    d = _kv_lines(text)
    return {k: d[k] for k in keep if k in d}


def _nic_irqs(name: str, pci: str) -> dict[str, str]:
    """IRQ number -> CPUs it may run on, for the NIC's interrupt lines."""
    irqs = {}
    for line in (_read("/proc/interrupts") or "").splitlines():
        if name in line or pci in line:
            irq = line.split(":", 1)[0].strip()
            if irq.isdigit():
                irqs[irq] = _read(f"/proc/irq/{irq}/smp_affinity_list") or "?"
    return irqs


def _sysctls(names: list[str]) -> dict[str, str | None]:
    return {n: _read("/proc/sys/" + n.replace(".", "/")) for n in names}


def _software(bin_dir: Path, raw: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {"python": platform.python_version()}
    worker = bin_dir / "c3_worker"
    v, why = _run([str(worker), "--version"])
    out["c3_worker"] = json.loads(v) if v else unavailable(why)
    aeronmd = shutil.which("aeronmd")
    out["aeronmd"] = (
        {"path": aeronmd, "store_path": os.path.realpath(aeronmd)}
        if aeronmd
        else unavailable("aeronmd not on PATH")
    )
    g, _ = _run(["git", "-C", str(REPO), "describe", "--always", "--dirty"])
    out["repo_git"] = g.strip() if g else None
    perf, why = _run(["perf", "--version"])
    out["perf"] = perf.strip() if perf else unavailable(why)
    return out


def _nixos() -> dict[str, Any]:
    current = os.path.realpath("/run/current-system")
    return {
        "current_system": current if current != "/run/current-system" else None,
        "nixos_version": _read("/run/current-system/nixos-version"),
    }


def _self_test(bin_dir: Path, cpu: int) -> dict[str, Any]:
    out, why = _run([str(bin_dir / "c3_membench"), "quick", "--cpu", str(cpu)], timeout=120)
    return json.loads(out) if out else unavailable(why)


def host_state() -> dict[str, Any]:
    """Short snapshot taken with every run (not hashed)."""
    temps = {}
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        if _read(f"{h}/name") == "k10temp" or _read(f"{h}/name") == "coretemp":
            for t in glob.glob(f"{h}/temp*_input"):
                label = _read(t.replace("_input", "_label")) or Path(t).name
                v = _read(t)
                if v:
                    temps[label] = int(v) / 1000
    freqs = [
        int(v) // 1000
        for p in sorted(glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"))
        if (v := _read(p))
    ]
    return {
        "time": time.time(),
        "loadavg": _read("/proc/loadavg"),
        "governor": _read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"),
        "boost": _read("/sys/devices/system/cpu/cpufreq/boost"),
        "thp": _read("/sys/kernel/mm/transparent_hugepage/enabled"),
        "cpu_mhz_min": min(freqs) if freqs else None,
        "cpu_mhz_max": max(freqs) if freqs else None,
        "temps_c": temps,
    }


# ---------------------------------------------------------------- top level


def collect(bin_dir: Path, self_test_cpu: int | None = None) -> dict[str, Any]:
    raw: dict[str, str] = {}
    lscpu, why = _run(["lscpu", "-J"])
    if lscpu:
        raw["lscpu"] = lscpu
        lscpu_fields = {
            e["field"].rstrip(":"): e.get("data")
            for e in json.loads(lscpu).get("lscpu", [])
            if "scaling MHz" not in e["field"]  # changes from moment to moment
        }
    else:
        lscpu_fields = unavailable(why)
    cpuinfo = _read("/proc/cpuinfo") or ""
    first = cpuinfo.split("\n\n")[0]
    raw["proc_cpuinfo_cpu0"] = first
    cmdline = _read("/proc/cmdline") or ""
    stable: dict[str, Any] = {
        "identity": {
            "hostname": socket.gethostname(),
            "board_vendor": _read("/sys/class/dmi/id/board_vendor"),
            "board_name": _read("/sys/class/dmi/id/board_name"),
            "product_name": _read("/sys/class/dmi/id/product_name"),
            "bios_vendor": _read("/sys/class/dmi/id/bios_vendor"),
            "bios_version": _read("/sys/class/dmi/id/bios_version"),
            "bios_date": _read("/sys/class/dmi/id/bios_date"),
        },
        "os": {
            "os_release": _read("/etc/os-release"),
            "kernel": platform.release(),
            "uname": " ".join(platform.uname()),
            "cmdline": cmdline,
            "nixos": _nixos(),
        },
        "cpu": {
            "lscpu": lscpu_fields,
            "microcode": re.search(r"microcode\s*:\s*(\S+)", first).group(1)
            if "microcode" in first
            else None,
        },
        "topology": cpu_topology(),
        "caches": _caches(),
        "frequency": _frequency(),
        "memory": _memory(raw),
        "security": {
            Path(p).name: _read(p)
            for p in sorted(glob.glob("/sys/devices/system/cpu/vulnerabilities/*"))
        },
        "network": _network(raw),
        "network_sysctls": _sysctls(
            [
                "net.core.rmem_max",
                "net.core.wmem_max",
                "net.core.rmem_default",
                "net.core.wmem_default",
                "net.core.netdev_max_backlog",
                "net.core.busy_poll",
                "net.core.busy_read",
                "net.ipv4.udp_mem",
            ]
        ),
        "time": {
            "clocksource": _read(
                "/sys/devices/system/clocksource/clocksource0/current_clocksource"
            ),
            "available_clocksources": _read(
                "/sys/devices/system/clocksource/clocksource0/available_clocksource"
            ),
            "chrony": (_run(["chronyc", "tracking"])[0] or None),
            "ptp_devices": sorted(Path(p).name for p in glob.glob("/dev/ptp*")),
        },
        "kernel_knobs": {
            **_sysctls(
                [
                    "kernel.perf_event_paranoid",
                    "kernel.numa_balancing",
                    "kernel.sched_autogroup_enabled",
                    "vm.swappiness",
                ]
            ),
            "isolcpus": re.findall(r"isolcpus=(\S+)", cmdline),
            "nohz_full": re.findall(r"nohz_full=(\S+)", cmdline),
            "irqbalance_running": bool(_run(["pgrep", "-x", "irqbalance"])[0]),
        },
        "software": _software(bin_dir, raw),
    }
    lspci, why = _run(["lspci", "-vv"])
    if lspci:
        raw["lspci_vv"] = lspci
    volatile: dict[str, Any] = {"collected_at": time.time(), "state": host_state()}
    if self_test_cpu is not None:
        volatile["self_test"] = _self_test(bin_dir, self_test_cpu)
    return {
        "host": socket.gethostname(),
        "hash": stable_hash(stable),
        "stable": stable,
        "volatile": volatile,
        "raw": raw,
    }


def stable_hash(stable: dict[str, Any]) -> str:
    blob = json.dumps(stable, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


def save(inv: dict[str, Any], out_dir: Path) -> Path:
    """Writes <host>.json (parsed) and <host>.raw/ (command output)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    host = inv["host"]
    parsed = {k: v for k, v in inv.items() if k != "raw"}
    path = out_dir / f"{host}.json"
    path.write_text(json.dumps(parsed, indent=2, default=str))
    raw_dir = out_dir / f"{host}.raw"
    raw_dir.mkdir(exist_ok=True)
    for name, text in inv.get("raw", {}).items():
        (raw_dir / f"{name}.txt").write_text(text)
    return path
