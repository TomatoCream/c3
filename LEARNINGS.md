# Learnings

## Environment & Config
- n1n1 CPU: Ryzen 9 7945HX, 2 CCDs. CCD0 = cpus 0-7,16-23; CCD1 = 8-15,24-31. SMT sibling of N is N+16.
- `aeronmd` (C media driver) is installed system-wide; nixpkgs has `aeron-cpp` 1.50.2.
- `kernel.perf_event_paranoid = 2`: change via `boot.kernel.sysctl` in ~/nix-config, not by hand.
- marimo is installed; the user plots results in marimo notebooks.

## Business Context
- Project goal: memory + M x N messaging benchmarks over swappable media (shm, Aeron IPC, Aeron UDP, network). Plan: `bench-plan.org`.

## Codebase Conventions
- Plans and notes are Org files (`.org`).
