# c3 ring latency — spec for an implementing LLM

- You are building **c3**: a harness that measures how long a message takes to get from M writer processes to N reader processes on one machine.
  - The main subject is a **shared-memory ring buffer**.
  - Aeron and WebSocket run the same scenarios as **comparison media**.
- This file is the whole brief for the messaging benchmark. Read all of it before writing code.
  - **MUST** = do exactly that.
  - **Open choice** = pick the simplest option that works; record it in `DECISIONS.md`.
- Companion specs (separate projects; this one does not depend on them):
  - `inventory_prompt.org` (**hostinv**): machine inventory, per-run state snapshots, drift detection.
    - If hostinv is available, use it.
    - If not, implement only the minimum in [Host facts](#host-facts-minimum).
  - `write_prompt.org` (**wbench**): the fastest way to write bytes into shared memory.
    - Its results feed the ring's fill method ([Payload fill](#payload-fill)).
- Old names (do not use): "sweep" → **testsuite**, `[[block]]` → **group**, `same_ccd` / `cross_ccd` → `same_l3` / `cross_l3`.

---

## 1. Motive

- Goal: know, with numbers we trust:
  - **what** it costs to move one message from a writer's core to a reader's core;
  - **why** it costs that: cache-line transfers, CCD crossings, back-pressure, queueing.
- Questions it MUST answer:
  1. What is the latency floor for a hand-off between two cores?
     - Same L3 (CCD), different L3, and SMT siblings.
  2. How close does the ring get to that floor, at each message size from 64 B to 64 KiB?
  3. What does each ring design choice cost?
     - Commit mode, slot alignment, framing, policy, batch size, window.
  4. What happens under load?
     - Paced rates up to saturation.
     - Fan-out to 1..64 readers.
     - M writers x N readers.
  5. How do Aeron IPC / UDP and WebSocket compare at an **equal window**?
- Explainable results. Recorded automatically next to every number:
  - exact CPUs;
  - hardware counters;
  - machine state.
  - "it was faster" is not an answer; "the reader pulled 2.95 lines per message from the other CCD" is.
- Grafana-style plots (time on x) in marimo.
  - So every run MUST emit a per-interval time series, not only a summary.
- Portability:
  - one testsuite file runs on any Linux x86-64 host (AMD laptop, Intel laptop, AWS c8a / c8i);
  - ARM later;
  - the testsuite produces the longest curve the host can support (runs that don't fit are skipped, not failed).

## 2. Glossary

Use these words with exactly these meanings in code, files and docs.

| Term | Meaning |
|---|---|
| Medium | How bytes travel: `shm` (our ring), `aeron_ipc`, `aeron_udp`, `uws`; later `tcp`, `udp` |
| Writer | A process that publishes exactly one stream |
| Stream | One writer's message sequence: one ring, one Aeron stream id, one WebSocket server |
| Reader | A process that subscribes to one or more streams |
| Delivery | One message received by one reader. A message read by 3 readers = 3 deliveries |
| Message | `msg_size` bytes = **message header (32 B) + payload**. `msg_size` always includes the header |
| Framing | Bytes a medium adds around a message (ring slot header, Aeron frame header, WS frame header). Never counted in `msg_size` |
| Slot | One fixed-size cell of the ring: framing + message, rounded up to `slot_align` |
| Window | Bytes one writer may have in flight; made equal across media ([§7](#7-window-equal-across-media)) |
| L3 group | CPUs that share one L3 cache. On AMD = a CCD. Read from sysfs, never hard-coded |
| Placement | Which CPU each process and driver thread runs on |
| Scenario | M writers x N readers + which reader subscribes to which writer (default: all to all) |
| Run | One scenario, one medium, one placement, one parameter set, for a fixed time |
| Testsuite | A YAML file that expands into a list of runs |
| Group | One section of a testsuite with its own defaults and matrix; the testsuite = union of its groups |
| Node agent | Long-running process per host that spawns, pins and collects workers |

## 3. Toolchain and build

- Hot path: **C++20**.
  - clang / LLVM 18+ (libc++) or gcc 13+; CMake + Ninja.
  - `-O3 -march=native` by default.
  - `-DC3_NATIVE=OFF` gives a portable control build; the run records which build it used.
  - Binaries:
    - `c3_worker`: one writer or one reader, any medium;
    - `c3_c2c`: core-to-core floor ([§9.3](#93-the-floor-c3_c2c));
    - `c3_ringtest`: CTest unit tests.
  - Every binary has `--version`, which prints JSON:
    - compiler, flags, git commit + dirty;
    - Aeron version **and the store / install path** (version strings from packagers can lie).
- Control: **Python 3.12+**.
  - Packages: `typer`, `rich`, `pyyaml`, `pydantic` v2, `polars`, `pytest`.
  - Optional: `hostinv`.
- Notebooks: marimo + polars + plotly.
- Nix flake with a dev shell + `justfile`. Everything MUST build and run from the dev shell.
  - Trap: the Nix cc-wrapper silently drops `-march=native` unless `NIX_ENFORCE_NO_NATIVE=0`.
  - Trap: in a Nix shell, plain `clang++` may be the libstdc++ wrapper; use the flake's libc++ `$CXX`.
    - A build dir configured with the wrong compiler fails to link (`std::cout` undefined): delete it.
  - Trap: `nix develop -c` resets `PYTHONPATH`.

## 4. Architecture

```
          control plane: TCP, JSON lines, never on measured cores
  +------------+   testsuite.yaml -> runs -> agents -> results/
  | controller |
  +-----+------+
        |
  +-----v------+      one per host, long-running, pinned to agent_cpu
  | node agent |
  +-----+------+
        | spawns + pins, barrier, collects
  writers / readers / aeronmd
        \____ data plane: the medium under test ____/
```

### 4.1 Controller

- Pipeline: load testsuite → validate → expand into runs → **plan** → run one at a time → write results.
- Plan (MUST, before running anything):
  - place every run;
  - a run that doesn't fit the host's cores gets `skipped: needs N cores in one L3 group, host has M`.
- Resume: re-running skips runs whose folder has `status ok`.
- Failure:
  - a worker error or timeout makes the run `failed: <reason>`;
  - cleanup always runs;
  - the testsuite continues.
- `c3 run` starts a local agent when none is listening (unless `--no-spawn`).

### 4.2 Node agent

- Listens on `control_port` (default 7000); pinned to `agent_cpu`.
- Per run:
  - start `aeronmd` when needed (pinned, own `AERON_DIR` under `/dev/shm`);
  - spawn workers pinned to their CPUs;
  - run the barrier;
  - forward the start time;
  - return result files as a tar;
  - take a state snapshot at prepare and at end.
- Cleanup MUST verify nothing is left:
  - no worker processes;
  - no `/dev/shm/c3-*`;
  - no `aeron-*` dir.

### 4.3 Control protocol

- JSON lines over TCP, `TCP_NODELAY`.
- Every request gets exactly one reply.
- Every request and reply carries `run_id`, so a late reply from an old run is never taken for the current one.
- Never use a medium under test for control.

### 4.4 Worker protocol (agent ↔ `c3_worker`, stdin/stdout, one line each)

```
worker -> agent   READY {"tsc_hz":..., "perf_counters":0|1, "cpu":N}
agent  -> worker  START <realtime_ns> <warmup_ns> <measure_ns>
worker -> agent   DONE ok | DONE error <message>
```

- Start time:
  - a `CLOCK_REALTIME` time ~300 ms in the future;
  - workers sleep until 2 ms before it, then spin.
- Ordering:
  - readers are spawned and READY before writers publish;
  - an Aeron reader is READY only when every subscribed stream has an image;
  - a ring reader is READY once it is registered in every ring it reads.
- Pinning:
  - workers refuse to run without `--cpu`;
  - they pin themselves (`pthread_setaffinity_np`) before allocating or touching shared memory, so first-touch pages land on the right node;
  - they report the CPU they ended up on (`sched_getcpu`).

### 4.5 Run states (same for every medium)

| State | What happens |
|---|---|
| PREPARE | start driver, create rings / streams, spawn workers, pre-fault memory |
| READY | barrier: every worker connected and waiting |
| WARMUP | traffic flows; recorded, marked `warmup` |
| MEASURE | traffic for `duration_s`; only this counts in headline numbers |
| DRAIN | writers send an end marker; readers finish and count losses (`drain_timeout_ms`) |
| COLLECT | agents send result files to the controller |
| CLEANUP | kill leftovers, stop driver, delete shm; verify nothing is left |

---

## 5. Message schema

### 5.1 Layers

- Every byte on the data path belongs to exactly one layer:

| Layer | Owner | Size | Counted in `msg_size`? |
|---|---|---|---|
| Message header | c3, identical on every medium | 32 B | yes |
| Payload | c3 | `msg_size - 32` | yes |
| Ring framing | `shm` medium | 0 B (`framing: inline`, default) or 16 B (`framing: separate`) | no |
| Aeron framing | Aeron | 32 B data frame header; frame aligned to 32 B | no |
| WebSocket framing | RFC 6455 | 2 B (≤125 B payload), 4 B (≤64 KiB), 10 B above; +4 B mask client→server only | no |

- `runs.csv` records, per run:
  - `msg_size`, `header_bytes` (= 32), `payload_bytes`;
  - `framing_bytes`, `slot_bytes` (shm) or `frame_bytes` (Aeron);
  - `lines_per_msg` = cache lines one message occupies in the medium's buffer.
- Plots use `msg_size` on x; `lines_per_msg` explains the steps in the curve.

### 5.2 Message header (32 B, little-endian, every medium)

```c++
struct MsgHeader {          // offset
  uint64_t seq;             //  0  0,1,2,... per writer. In the ring (framing: inline) this is also the commit word
  uint64_t t_sched;         //  8  TSC: scheduled send time (paced) or first attempt (rate = max)
  uint64_t t_commit;        // 16  TSC: taken just before the commit store
  uint32_t len;             // 24  msg_size of this message (header included)
  uint16_t writer_id;       // 28
  uint16_t flags;           // 30  bit 0: END (end of stream)
};
static_assert(sizeof(MsgHeader) == 32);
```

- Minimum `msg_size` = 32 (header only, empty payload).
- Payload: every byte = `seq & 0xff`.
  - The reader checks every byte: this is how torn / corrupt messages are caught, and how the reader "touches" the data the way a real consumer would.
- `len` is in the header, so every medium can carry variable sizes later without a format change.
  - For now `len == msg_size` for every message of a run.
- The END message:
  - carries `flags = END` and a normal `seq`;
  - is not counted in any metric.

### 5.3 What changed from the old format, and why

- Old message header: 24 B `{seq, stamp_tsc, writer_id, flags}`. Old ring slot: 16 B slot header `{u64 ver, u32 len, u32 pad}` + message.
  - A 64 B message became 16 + 64 = 80 B → rounded to a **128 B slot = 2 cache lines**. Every "64 B" result in the old data moved two lines.
  - `seq` was stored twice (slot `ver = 2*seq+2` and header `seq`), and `len` was kept in the slot header.
  - One `stamp_tsc` meant two different things ([§8.1](#81-the-old-behaviour-do-not-copy)).
- New:
  - header 32 B, with a separate `t_sched` and `t_commit`, and `len`;
  - the ring's default `framing: inline` uses the header's `seq` as the commit word, so a 64 B message is **one** 64 B slot = one line;
  - `framing: separate` keeps the old 16 B slot header, so the difference can be measured.

---

## 6. The shm ring

### 6.1 Shape

- Single writer, multiple readers, broadcast:
  - every reader sees every message;
  - each reader has its own cursor.
- One ring per writer, in one POSIX shm segment `/dev/shm/c3-<run_id>-w<i>` (RAM-backed tmpfs, never disk).
- A reader that reads several writers polls their rings round-robin, `poll_limit` messages per ring per turn.
- Busy-poll only for now. `futex` / `eventfd` wake-up is later; keep a `wait_strategy` field in the ring header.

### 6.2 Segment layout (byte-exact)

```
offset 0      ControlLine   (64 B)   magic "C3RING03", version, policy, commit, framing,
                                     slot_size, slot_count, msg_size, batch, writer_pid, created_tsc
offset 64     WriteLine     (64 B)   write_seq (u64): next seq to be published (batch commit; slot commit: advisory)
offset 128    ReadyLine     (64 B)   ready (u32), writer_heartbeat (u64, TSC, updated every interval)
offset 192    ReaderCursor[max_readers]  (64 B each)
                 next_seq (u64), active (u32), reader_pid (u32), heartbeat (u64)
offset H      Slots[slot_count]     H rounded up to 4096 so slot 0 starts a page
```

- `max_readers` is a ring parameter (default 64); cursors cost 64 B each.
- Every field that one side writes and the other side reads has its own 64 B line.
  - `alignas(64)` and `static_assert` the offsets.
- Optional `pad_lines: 2` puts each hot field on its own 128 B pair.
  - Zen and Intel adjacent-line prefetchers pull lines in pairs; measure whether it matters.
- Segment size = `H + slot_count * slot_size`, rounded up to the page size in use.

### 6.3 Slot

| `framing` | Slot contents | `slot_size` |
|---|---|---|
| `inline` (default) | message (header + payload); header `seq` = commit word | `round_up(msg_size, slot_align)` |
| `separate` | `SlotHeader {u64 ver; u32 len; u32 pad}` then message | `round_up(16 + msg_size, slot_align)` |

- `slot_align` ∈ {16, 32, 64, 128, 256}, default 64.
  - Below 64, small messages share a line: fewer lines, more false sharing between writer and reader.
  - 128 stops a slot from sharing the adjacent-line prefetch pair with its neighbour.
- `slot_count` is a power of two; `mask = slot_count - 1`; slot of seq `s` = `s & mask`.
- `inline` + `slot_align < 32` is invalid (the 32 B header must not straddle slots).

### 6.4 Commit protocol (memory ordering is part of the spec)

- Notation: `store_rel` = release store, `load_acq` = acquire load, `EMPTY = ~0ull`.
- Slots start as `EMPTY` (inline) or `ver = 0` (separate).

**`commit: slot`** (default) — every message is its own hand-off.

```
writer publish(s):
  [block] wait-free check: if s - cached_min >= slot_count: refresh cached_min from cursors;
          still full -> return BackPressured
  [overwrite] store_rel(slot.commit, BUSY(s))          // odd marker: being written
  write payload, then header fields except seq / commit word
  t_commit = rdtsc(); header.t_commit = t_commit
  store_rel(slot.commit, PUBLISHED(s))
  (no write_seq store per message: it is a separate line; write it once per interval for late joiners)

inline:   PUBLISHED(s) = s,          BUSY(s) = s | (1ull << 63)
separate: PUBLISHED(s) = 2*s + 2,    BUSY(s) = 2*s + 1

reader poll(next):
  c = load_acq(slot.commit)
  c == PUBLISHED(next)            -> message ready
  c == EMPTY or c < PUBLISHED(next), or c == BUSY(next)  -> not yet; return
  c >  PUBLISHED(next) (and not BUSY(next))              -> lapped (overwrite only)
```

**`commit: batch`** — the writer fills `batch` slots, then publishes them with one `store_rel(write_seq)`.

- The writer also flushes early when it has nothing more to send (paced run, nothing due).
- The reader `load_acq(write_seq)` once, reads every slot below it, then stores its cursor once per poll.
- Slots still carry `seq` (inline), so the reader can check it. A wrong `seq` = lapped.

**Policies**

- `block` (lossless):
  - the writer never reuses a slot until every **live** reader has moved past it;
  - the reader's cursor `store_rel(next_seq)` happens after it is done with the slot:
    - slot commit: every `cursor_every` messages (default 1; 16 / 64 to measure the saving);
    - batch commit: once per poll.
  - The writer keeps `cached_min` and re-reads the cursors only when it thinks the ring is full.
- `overwrite` (lossy, writer never waits):
  - reader: copy the message out → `acquire fence` → re-load the commit word;
  - unchanged → deliver the copy;
  - changed → lapped:
    - count `lost += (new position - next)`;
    - jump to `max(next + 1, write_seq_estimate - slot_count + overwrite_margin)`;
  - `overwrite_margin` is a parameter (default `slot_count / 8`); record how many laps happened.
- Copy length:
  - the reader MUST clamp the length it copies to `msg_size` from the control line before reading `len` from a slot;
  - a torn `len` must never overflow the reader's buffer.

### 6.5 Reader join, leave and liveness

- A reader joins by:
  - claiming its cursor index (given by the agent);
  - setting `next_seq` = current write position;
  - storing `reader_pid`, then `store_rel(active = 1)`.
- It leaves cleanly with `active = 0`.
- **Dead readers MUST NOT block the writer forever** (the old ring did):
  - each reader updates `heartbeat` every interval (100 ms);
  - when back-pressured for longer than `dead_reader_ms` (default 2000), the writer checks `kill(reader_pid, 0)` and the heartbeat age of the blocking cursor;
  - a dead reader is set `active = 0` and the run is flagged `reader_died`.
- The writer heartbeat lets readers detect a dead writer (`writer_died`, ends the run as failed).

### 6.6 Pre-fault and memory

- The creator pre-faults every page for writing:
  - `MAP_POPULATE`;
  - then one write pass, e.g. the fill method that write_prompt measured fastest, or `memset`.
- The run then takes no page faults; verify with `getrusage` minor faults during MEASURE = 0, and record the number.
- `huge_pages: none | thp | hugetlb_2m | hugetlb_1g`:
  - `thp`: `madvise(MADV_HUGEPAGE)` on a `/dev/shm` mapping. Works only when `shmem_enabled` is `advise`, `always` or `within_size`. Verify `ShmemPmdMapped` in `/proc/self/smaps_rollup`; record the fraction actually huge.
  - `hugetlb_*`: create the segment on a hugetlbfs mount (e.g. `/mnt/hugepages-2M`). The name and the reader's open path come from the ring config.
  - Unavailable → run `skipped: <reason>`, never a crash.

### 6.7 Payload fill

- The writer builds the message **in place in the slot**: no staging buffer, no second copy.
- `fill: memset` (default). Other options:
  - `loop`: plain store loop;
  - `nt`: non-temporal + `sfence`, only for ≥ 4 KiB;
  - `rep_stosb`.
- With `fill: nt`, readers on other cores miss in every cache, by design. That is a real trade-off to measure, not a bug.
- Header field stores happen after the payload, and the commit-word store comes last.

### 6.8 Ring parameters (all appear in `runs.csv`)

| Key | Default | Values |
|---|---|---|
| `commit` | `slot` | `slot`, `batch` |
| `batch` | 1 | 1..`slot_count/2` (only with `commit: batch`) |
| `policy` | `block` | `block`, `overwrite` |
| `framing` | `inline` | `inline`, `separate` |
| `slot_align` | 64 | 16..256, power of two |
| `ring_slots` | derived from `window` | power of two; explicit value overrides `window` |
| `cursor_every` | 1 | 1, 16, 64 (`block` + `slot` only) |
| `pad_lines` | 1 | 1, 2 |
| `huge_pages` | `none` | `none`, `thp`, `hugetlb_2m`, `hugetlb_1g` |
| `fill` | `memset` | `memset`, `loop`, `nt`, `rep_stosb` |
| `poll_limit` | 64 | messages per ring per poll turn |
| `overwrite_margin` | `slot_count/8` | slots |
| `max_readers` | 64 | |
| `dead_reader_ms` | 2000 | |

---

## 7. Window: equal across media

- `window` = bytes one writer may have in flight. It is the same on every medium of a comparison run:
  - `shm`: `ring_slots` = the power of two whose `ring_slots * slot_size` is nearest to `window`;
  - Aeron:
    - publication window `AERON_IPC_PUBLICATION_TERM_WINDOW_LENGTH` / `AERON_PUBLICATION_TERM_WINDOW_LENGTH` = `window`;
    - UDP receiver window `AERON_RCV_INITIAL_WINDOW_LENGTH` = `window`;
    - `term_length` = smallest power of two ≥ 2 × window (min 64 KiB);
    - `socket_buf` ≥ window;
  - `uws`: `ws_max_backpressure = window`.
- Runs without `window` keep each medium's own setting.
- Record the derived `buffer_bytes` per run.
- Why: the old comparison let each medium keep its default buffer (ring 512 KiB..16 MiB by size; Aeron = half a term).
  - At `rate: max`, latency ≈ window / throughput, so unequal windows decided the ranking.

## 8. Latency: what is measured, from whose side, and whether blocked time counts

This is the section most likely to be got wrong. Implement it exactly.

### 8.1 The old behaviour (do not copy)

- The old code took one TSC stamp per message. The reader subtracted it on arrival, so latency was one-way, from the reader's side.
- What the stamp meant depended on `rate`:
  - paced: the stamp was the scheduled send time, so back-pressure and schedule lag **counted**;
  - `rate: max`: each failed attempt re-took the stamp, so time blocked on a full ring **did not count**. Only time queued inside the ring counted.
- So one column had two meanings.

### 8.2 Timestamps (TSC ticks; converted to ns with the calibrated `tsc_hz`)

| Name | Taken by | When |
|---|---|---|
| `t_sched` | writer | Paced: `t0 + seq * period`. `rate: max`: equal to `t_attempt`. Goes in the header |
| `t_attempt` | writer | The first `publish` call for this `seq` (kept locally, not sent) |
| `t_commit` | writer | Just before the commit store / `write_seq` store / Aeron `commit` / uws cork write. Goes in the header |
| `t_recv` | reader | `rdtsc` when the poll first hands this message to the reader, **before** payload verify or copy; one per message, not one per poll batch |

- Clock rules:
  - Use `rdtsc` (not `rdtscp`) for stamps on the hot path.
    - Order matters only around the commit: `t_commit` is read before the release store, and a release store cannot move above it.
  - Calibrate `tsc_hz` against `CLOCK_MONOTONIC_RAW` over 200 ms, take the median of 5, and record it.
    - Refuse to run when the CPU lacks `constant_tsc` + `nonstop_tsc`.
  - Measure the cost of one `rdtsc` (min / median over 1M back-to-back pairs) and record `stamp_overhead_ns`. Do not subtract it.
- Batch commit: `t_commit` is per message.
  - So in `commit: batch` the time a message waits for its batch to fill shows in `transit`. Say so in the report.

### 8.3 Metrics (each its own histogram and columns)

| Metric | Formula | Side | Blocked time included? | Recorded per |
|---|---|---|---|---|
| `e2e` (headline) | `t_recv - t_sched` | reader | **yes**: schedule lag, back-pressure wait, time in buffer, reader backlog | delivery |
| `transit` | `t_recv - t_commit` | reader | **no**: time in the medium + waiting for the reader to reach it | delivery |
| `wait` | `t_commit - t_attempt` | writer | **is** the blocked time (full ring / Aeron window / uws limit) | message |
| `lag` | `t_attempt - t_sched` | writer | how late the writer first tried (0 at `rate: max`) | message |

- Identity: `e2e = lag + wait + transit` for every delivery.
  - A test MUST check it on a real smoke run (within histogram error).
- Rules:
  - Headline = `e2e`, reader's side.
    - Reports, notebook defaults and summaries use it.
    - Columns are always prefixed: `e2e_p50`, `transit_p99`, …
  - Readers record `e2e` and `transit`; writers record `wait` and `lag`; writers never record `e2e`.
  - Paced writer behind schedule: it does not skip messages. It sends the backlog back to back, each message with its original `t_sched`.
  - `rate: max`:
    - `e2e` ≈ queueing ≈ window / throughput;
    - the report says so next to the number;
    - compare media on latency only with paced runs.
  - Lost messages (`overwrite`) have no `t_recv`: they are in no histogram, only in `lost`.
  - Phase is decided on the recording side:
    - a delivery by its `t_recv`;
    - a writer sample by its `t_commit`.
  - uws `ws_batch`: `t_commit` = the moment the message is written into the cork buffer, so corking delay lands in `transit`.
  - Aeron UDP: the driver's sender and receiver threads are inside `transit`.
  - Across hosts: TSCs are not comparable, so one-way metrics are refused.
    - Cross-host runs report throughput only until ping-pong or PTP exists (later).
  - Aggregation:
    - merge every reader-stream histogram into the run histogram (percentiles are per delivery);
    - keep the per reader-stream histograms in `raw/`.

### 8.4 Histogram

- Our own log-linear (HdrHistogram-style) histogram:
  - < 1.6 % relative error;
  - ns units, range 1 ns .. 60 s;
  - no allocation on the hot path.
- One instance per interval (reset each interval), plus one per run (the sum of the measure-phase intervals).
- Saved as CSV buckets `low_ns,high_ns,count`; Python merges by adding counts.

### 8.5 Throughput, loss, corruption

- Writer: `tx_msgs`, `tx_bytes`, `backpressure` (failed publish attempts), `wait_spins`.
- Reader, per stream:
  - `rx_msgs`, `rx_bytes`;
  - `lost` (sequence gaps), `laps`;
  - `corrupt` (payload check failed), `empty_polls`.
- `read_mode`:
  - `checksum` (default): verify every payload byte in place;
  - `copy`: memcpy out, then verify.
- Rates are over MEASURE: msgs/s and GB/s, per writer, per reader, and total.

---

## 9. Placement: CPUs, L3 groups (CCDs), SMT

### 9.1 Topology (read, never hard-coded)

- Source: sysfs (or `hostinv.topology()`):
  - `/sys/devices/system/cpu/cpu*/cache/index*/{level,shared_cpu_list}` → **L3 groups** (CPUs sharing an L3);
  - `/sys/devices/system/cpu/cpu*/topology/thread_siblings_list` → SMT siblings;
  - `/sys/devices/system/node/node*/cpulist` → NUMA nodes.
- Derived: `physical_cores_by_l3[g]` = the first hardware thread of each core in group `g`, ascending.
- `topology(root="/")` takes any root, so tests run on saved trees.
- Example only (2-CCD Zen 4 laptop): group 0 = cpus 0-7 + siblings 16-23, group 1 = 8-15 + 24-31, sibling of N = N+16.

### 9.2 Placement names

Names describe what the cores share, so they mean the same on AMD, Intel and ARM.

| Name | Writers | Readers | Aeron driver |
|---|---|---|---|
| `same_l3` | group 0 | group 0 | group 0 |
| `cross_l3` | group 0 | group 1 | group 0 (writer side) |
| `spread` | writer i on group `i % G` | reader j on group `(j+1) % G` | group 0 |
| `smt_sibling` | group 0 | reader j on the SMT sibling of writer `j % M` (needs N ≤ M) | group 0 |
| `explicit` | `cpus.writers: [..]` | `cpus.readers: [..]` | `cpus.driver: [..]` |

- Rules:
  - Use only the first hardware thread of each core. The exception is `smt_sibling` readers, which use the second thread on purpose.
  - Never use these CPUs, or their SMT siblings:
    - the agent's CPU;
    - CPUs in `reserve_cpus`;
    - by default the **first core of each group** (`skip_first_core: true`). CPU 0 takes most IRQs and housekeeping; the old code put writer 0 there.
  - The SMT sibling of every used CPU stays idle (nothing else is placed on it), except in `smt_sibling` runs.
  - `explicit` CPUs are checked against the same rules; a violation is a schema error with the reason.
  - Not enough cores in a group → `skipped`, not failed.
  - `cross_l3` on a one-group host → `skipped: one L3 group`.
- Record the exact CPUs per process, and each CPU's L3 group, in `run.json` and `runs.csv` (`writer_cpus`, `reader_cpus`, `driver_cpus`, `writer_l3`, `reader_l3`).
- Placement invariant tests:
  - no CPU used twice, no reserved / agent CPU, correct groups;
  - on made-up topologies: 2-CCD Zen, 1-L3 Intel laptop with P/E cores, 2-socket Xeon, 8-CCD EPYC, single-L3 Graviton;
  - and on saved real hosts.

### 9.3 The floor: `c3_c2c`

- Ring latency means nothing without the hardware floor. Ship `c3_c2c`:
  - two threads pinned to CPUs A and B ping-pong one cache line: store, then spin until the other side changes it;
  - one-way = round trip / 2;
  - 1M round trips; report min / p50 / p99.
  - `c3 c2c --pairs same_l3,cross_l3,smt` gives the three numbers.
  - `c3 c2c --matrix` gives an all-pairs matrix of physical cores (heatmap in the notebook).
- Also measure the lines-per-message cost:
  - ping-pong 1, 2, 4 .. 1024 lines (64 B .. 64 KiB);
  - the writer writes all the lines, the reader reads all the lines, then the reader answers.
  - This is the ideal ring at that message size: no ring, just the transfer.
- Results go in `results/c2c/<host>.csv`. The notebook draws ring `transit_p50` against this floor for the same placement and size.

---

## 10. Comparison media

All media implement one interface; the worker has no medium-specific logic beyond setup.

```c++
enum class PubResult { Ok, BackPressured, NotConnected, Error };
// fill(uint8_t* dst) writes header + payload in place; called only when space exists.
template <class Fill> PubResult publish(size_t len, Fill&& fill);
void flush();                                         // publish a partly filled batch
template <class H> int poll(H&& handler, int limit);  // handler(const uint8_t*, size_t)
```

- `publish` never spins internally: it returns `BackPressured` and the worker loop retries. That is how `wait` gets measured.

### 10.1 `aeron_ipc` / `aeron_udp`

- Use Aeron's **C API** (`aeron/aeronc.h`, `libaeron`).
  - Reason: packaged C++ clients are often built against a different C++ standard library.
- Client:
  - agent-invoker mode (no extra client thread);
  - call `do_work` from the worker loop.
- Writer i: one exclusive publication, stream id `1000 + i`.
  - Channel: `aeron:ipc` or `aeron:udp?endpoint=127.0.0.1:<udp_port_base + i>`.
- Publish:
  - `try_claim` when the message fits one frame;
  - otherwise `offer` from a staging buffer.
- Reader: use the fragment assembler only when the message exceeds the max payload.
- Media driver: the C `aeronmd`, one per host per run.
  - `AERON_DIR=/dev/shm/aeron-<run>`;
  - threading `dedicated` / `shared`; idle `noop` / `spin`;
  - `AERON_TERM_BUFFER_SPARSE_FILE=false`, `AERON_PRE_TOUCH_MAPPED_MEMORY=true`;
  - driver threads pinned per placement;
  - check every env var name against the linked `aeronmd` version.
- Pitfalls:
  - `aeronmd` rejects `AERON_RCV_INITIAL_WINDOW_LENGTH` above `SO_RCVBUF`, even for IPC-only runs: raise `socket_buf` with the window.
  - The `aeronmd` on PATH MUST match the client library build; in the dev shell, the flake's one comes first.

### 10.2 `uws` (WebSocket over loopback TCP)

- uWebSockets + uSockets (pinned source inputs); no TLS, no compression.
- Writer: one server per writer on `ws_port_base + i`.
  - It turns the event loop itself with zero-timeout passes, so it busy-spins like the other media.
  - `ws_batch` messages are corked into one write per reader.
  - `ws_max_backpressure` bytes per reader; beyond that, `publish` returns `BackPressured`.
- Reader: a minimal RFC 6455 client.
  - Blocking connect + handshake, then non-blocking `recv` and in-place frame parsing.
- Unbatched, it tops out near 300k sends/s (one syscall each). That is the medium, not a bug.

### 10.3 Later: `tcp`, `udp`

- Plain socket baselines with the same messages. The interface MUST NOT need changing for them.

---

## 11. Perf modes

| Mode | What | Use |
|---|---|---|
| `off` | nothing | headline latency |
| `counters` | in-process `perf_event_open`: cycles, instructions, LLC misses, dTLB misses; deltas per interval into the time series | default |
| `stat` | the agent wraps each worker in `perf stat` (user space), including fill-source events (AMD `ls_any_fills_from_sys.*`: line from same CCD / other CCD / DRAM; Intel `mem_load_l3_miss_retired.*`, `ocr.*`) | lines pulled per message |
| `record` | `perf record -g --user-callchains` + `perf report` text | where cycles go |
| later: `c2c`, `sched` | need `perf_event_paranoid ≤ 0` | |

- Headline numbers come only from `off` / `counters` runs; `run.json` records the mode.
- At paced rates, counters mostly measure the busy-wait. Derive per-message counter numbers only from `rate: max` runs.
- A counter that can't be opened is recorded as unavailable; the run never fails over it.
- Also record per worker, from `getrusage` at the start and end of MEASURE:
  - minor faults, major faults;
  - voluntary and involuntary context switches.
  - Any of these > 0 during MEASURE is a flag on the run.

## 12. Host facts (minimum)

- With hostinv:
  - `collect()` at the start of each testsuite → `results/<suite>/hosts/`;
  - `snapshot(cpus=…)` at prepare and end of each run;
  - `drift()` → run flags.
- Without hostinv, the minimum:
  - topology ([§9.1](#91-topology-read-never-hard-coded));
  - CPU model and flags;
  - governor, boost, EPP;
  - THP and huge page counts;
  - `perf_event_paranoid`;
  - kernel version;
  - `tsc_hz`.
  - Per run, snapshot governor, boost, THP, AC power, the used CPUs' current frequency, temperatures and load.
  - Flag the run when any of them changed.

---

## 13. Testsuite file (YAML)

- Validated with a pydantic schema. An unknown key is an error naming the file, the line and the nearest valid key.
- Sizes accept `512k`, `16m`, `1g` or integers.

```yaml
# testsuites/ring-latency.yaml
name: ring-latency
description: shm ring vs the core-to-core floor, 1x1, paced, 64 B .. 64 KiB.

topology:
  hosts:
    local: { addr: 127.0.0.1, control_port: 7000, agent_cpu: auto }   # auto = last physical core of the last L3 group

defaults:
  medium: shm
  writers: 1
  readers: 1
  repeats: 3
  warmup_s: 1
  duration_s: 5
  rate: 100000
  perf: "off"

groups:
  - name: size-placement
    matrix:
      msg_size:  [64, 128, 256, 512, 1k, 2k, 4k, 8k, 16k, 32k, 64k]
      placement: [same_l3, cross_l3, smt_sibling]

  - name: ring-design
    defaults: { msg_size: 64, placement: cross_l3 }
    matrix:
      framing:    [inline, separate]
      slot_align: [32, 64, 128]
      commit:     [slot, batch]
    commit:                 # extra matrix only for runs with that value
      batch: { batch: [8, 64] }

  - name: saturation
    defaults: { msg_size: 64, perf: counters }
    matrix:
      rate:      [1m, 5m, 10m, 20m, max]
      placement: [same_l3, cross_l3]
      window:    [64k, 512k, 8m]

  - name: fan-out
    defaults: { msg_size: 64, placement: spread }
    matrix:
      readers: [1, 2, 4, 8, 16, 32, 64]

  - name: media
    defaults: { msg_size: 64, window: 512k }
    matrix:
      medium:    [shm, aeron_ipc, aeron_udp, uws]
      placement: [same_l3, cross_l3]
    medium:
      uws: { ws_batch: [1, 64] }
```

- Expansion rules:
  - Precedence, low → high:
    1. built-in defaults;
    2. file `defaults`;
    3. group `defaults`;
    4. group `matrix`;
    5. group `medium.<name>` / `<key>.<value>` sub-matrices.
  - Medium-specific keys apply only to runs on that medium and are dropped from the others, so they don't multiply them.
  - Irrelevant keys (e.g. `batch` when `commit: slot`, ring keys on Aeron runs) are dropped before hashing, so there are no duplicate runs.
  - `repeats: K` gives K runs with `repeat = 0..K-1`.
  - The testsuite = the union of its groups:
    - duplicates are dropped (same parameters = same run, even across groups);
    - each run remembers the groups that produced it.
  - Run id = `r<NNNN>-<6 hex>`:
    - a counter in expansion order + the SHA-256 of the canonical JSON of the parameters that differ from the built-in defaults, plus `medium`, `writers`, `readers`;
    - adding a key with its default value MUST NOT change existing ids.
  - `subscribe`: `all` (default) or an explicit map `reader -> [writer ids]`.
- Built-in defaults (shared keys; the ring keys are in [§6.8](#68-ring-parameters-all-appear-in-runscsv)):

| Key | Default | Medium |
|---|---|---|
| `duration_s` / `warmup_s` / `repeats` | 3 / 1 / 1 | all |
| `interval_ms` | 100 | all |
| `drain_timeout_ms` | 3000 | all |
| `perf` | `counters` | all |
| `read_mode` | `checksum` | all |
| `subscribe` | `all` | all |
| `rate` | `max` | all |
| `msg_size` | 64 | all |
| `placement` | `same_l3` | all |
| `window` | unset (medium's own) | all |
| `threading` / `idle` | `dedicated` / `noop` | aeron |
| `term_length` / `mtu` / `socket_buf` | `16m` / 1408 / `2m` | aeron |
| `udp_port_base` | 40100 | aeron_udp |
| `ws_batch` / `ws_max_backpressure` / `ws_port_base` | 1 / `4m` / 41100 | uws |

- Ship in `testsuites/`:
  - `smoke` (1x1 every medium, ~10 s);
  - `ring-latency` (above);
  - `ring-design`;
  - `fair` (media at equal window);
  - `fan-out`;
  - `mxn` (2x2, 4x4, 8x8);
  - `all` (union; a test checks it stays the union).

## 14. Results layout (committed to git)

```
results/<testsuite>/
  testsuite.yaml        exact copy of the file that ran
  runs.csv              one row per run: parameters + headline numbers (Unix line endings)
  runs.parquet          same, typed
  run.log               one plain line per run
  hosts/<host>.json     inventory (hostinv or the minimum)
  r0042-1a2b3c/
    run.json            params, groups, exact CPUs + L3 groups, hosts + hashes, git commit,
                        state snapshots + drift flags, driver env, derived sizes, tsc_hz, stamp_overhead_ns
    status              ok | failed: <reason> | skipped: <reason>
    timeseries.csv      long format, one row per worker per stream per interval
    hist_e2e.csv  hist_transit.csv  hist_wait.csv  hist_lag.csv
    workers.json        every worker's summary
    raw/<host>/         agent files, worker logs, per reader-stream histograms, perf output
results/c2c/<host>.csv  core-to-core floor
```

- `timeseries.csv` columns:
  - `run_id, t_ns, phase, host, cpu, l3, role, id, medium, stream, msgs, bytes`;
  - `e2e_{p50,p90,p99,p999,max}`, `transit_{p50,p99,max}`, `wait_{p50,p99,max}`, `lag_{p50,p99,max}`;
  - `backpressure, lost, laps, corrupt, empty_polls, cycles, instructions, llc_miss, dtlb_miss`.
  - Reader rows leave `wait_*` / `lag_*` empty; writer rows leave `e2e_*` / `transit_*` empty.
  - Rows are buffered in memory and written after the run (no I/O on the hot path).
- `runs.csv` columns, at least:
  - every parameter, `status`, groups, flags;
  - sizes:
    - `msg_size`, `header_bytes`, `payload_bytes`;
    - `framing_bytes`, `slot_bytes`, `lines_per_msg`, `buffer_bytes`;
  - placement:
    - `writer_cpus`, `reader_cpus`, `driver_cpus`, `writer_l3`, `reader_l3`;
    - `cpu_model`, `host_hash`;
  - throughput: `tx_msgs_per_s`, `tx_gb_per_s`, `rx_msgs_per_s`, `rx_gb_per_s`;
  - integrity: `backpressure`, `lost`, `laps`, `corrupt`;
  - latency:
    - `e2e_{count,mean,p50,p90,p99,p999,p9999,max}`;
    - `transit_{p50,p99,p999,max}`, `wait_{p50,p99,p999,max}`, `lag_{p50,p99,max}`;
  - per message: `reader_ipc`, `reader_cycles_per_msg`, `reader_llc_miss_per_msg`, and the same for the writer;
  - fill source per message when `perf: stat`;
  - faults and context switches during MEASURE.

## 15. CLI (typer + rich)

- One entry point: `c3`. Every command has `--help` with examples.
- `--output classic` (or `C3_OUTPUT=classic`) prints one plain line per run.

| Command | What |
|---|---|
| `c3 run TESTSUITE.yaml [--only IDS] [--force] [--no-spawn] [--results DIR]` | Plan, then run. Live rich table: id, varying params, status, rx M msg/s, e2e p50/p99, wait p99, lost; footer with progress, ETA, failures |
| `c3 plan TESTSUITE.yaml` | Expand + place without running: run count, skipped runs and why, estimated time, CPUs per run |
| `c3 validate TESTSUITE.yaml` | Schema check only, with file:line errors |
| `c3 show results/<suite> [--sort e2e_p50] [--where medium=shm]` | Table of `runs.csv` |
| `c3 run-info results/<suite>/<run_id>` | One run: params, CPUs, metrics, the `e2e = lag + wait + transit` check, flags |
| `c3 c2c [--pairs same_l3,cross_l3,smt] [--matrix] [--lines 1..1024]` | Core-to-core floor |
| `c3 topology` | L3 groups, SMT pairs, NUMA, the CPUs each placement would use |
| `c3 agent [--port] [--cpu] [--bind] [--work-dir]` | Run a node agent |

- `justfile` recipes: `test`, `run SUITE`, `c2c`, `notebook`, `fmt`, `lint`.

## 16. Notebook (marimo + plotly)

- `notebooks/ring.py` loads any `results/*/runs.csv` with polars. Panels:
  1. **Latency vs message size**: `e2e_p50` / `p99` / `transit_p50` per placement, with the `c3_c2c` lines-transfer floor drawn on the same axes; `lines_per_msg` as a step trace.
  2. **Ring design**: framing x slot_align x commit at 64 B cross-L3. Bars for p50 / p99, plus fill-source lines per message.
  3. **Saturation**: rate on x, `e2e` p50 / p99 on y, throughput on a second axis; per window.
  4. **Where the time goes**: stacked `lag` / `wait` / `transit` per run, so blocked time is visible.
  5. **Fan-out**: readers on x, writer msgs/s and reader p99 on y.
  6. **Media at equal window**: paced runs for latency, `rate: max` for throughput. Never mixed in one chart.
  7. **One run over time**: msgs/s + e2e percentiles per interval, phases shaded.
  8. **c2c matrix** heatmap.
- Every chart filters to one host hash and warns when the selection mixes hosts or flagged runs.

## 17. Tests (`just test` MUST pass)

- C++ (CTest):
  - histogram error bound and merge;
  - `MsgHeader` layout (offsets, size);
  - payload fill / verify;
  - ring: every combination of commit x policy x framing;
    - single thread: publish / poll order, wrap-around, full → `BackPressured`;
    - two threads, 10M messages: no loss, no corruption (`block`); `lost + delivered == published` and no corruption delivered (`overwrite`);
    - torn `len` can't overflow the reader buffer;
    - dead reader (cursor active, pid gone) unblocks the writer after `dead_reader_ms`;
    - late joiner starts at the current position;
  - run the ring tests under ThreadSanitizer in a separate build.
- Python (pytest):
  - schema errors with file:line;
  - expansion: precedence, medium-only keys, sub-matrices, dropped irrelevant keys, dedup across groups, repeats;
  - run-id stability (adding default-valued keys changes no id);
  - `all` is the union;
  - placement invariants on made-up and saved topologies, `skip_first_core`, `explicit` validation;
  - plan skips runs that don't fit;
  - histogram merging;
  - `e2e = lag + wait + transit` on a recorded smoke run.
- End to end: `c3 run testsuites/smoke.yaml` completes with every run `ok` and zero page faults during MEASURE on `shm`.

## 18. Known pitfalls

- At `rate: max` with a big window, `e2e` is milliseconds of queueing. Don't report it as "Aeron is slow" or "the ring is slow".
- Compare media at equal `window`, never at each medium's default.
- `slot_align: 64` with a 16 B slot header doubles the lines for a 64 B message. Check `lines_per_msg` before explaining a step in a curve.
- `MAP_HUGETLB` / hugetlbfs fails when no huge pages are reserved: skip with the reason.
- THP on `/dev/shm` needs `shmem_enabled` ≠ `never` + `madvise`; check smaps, don't assume.
- Placing a worker on CPU 0 or next to the agent adds IRQ / housekeeping noise to p99.
- The Nix cc-wrapper drops `-march=native`; a packaged Aeron may report a wrong version string. Record the store path.

## 19. Lessons from the earlier implementation (do not repeat)

- One timestamp with two meanings (paced vs `rate: max`). → `t_sched` + `t_commit` + `t_attempt`, four metrics.
- A 64 B message used a 128 B slot (16 B slot header + 64 rounded to 64). → `framing: inline` default; `lines_per_msg` recorded.
- `seq` stored twice per message (slot version and header). → The header `seq` is the commit word.
- `slot` commit also stored `write_seq` on every message: one extra line written per message. → Only on interval ticks (advisory).
- A reader that crashed left `active = 1` and blocked the writer forever. → pid + heartbeat liveness.
- The overwrite reader copied `len` bytes read from the slot without clamping. → Clamp to `msg_size`.
- The lapped-reader skip used a fixed hidden margin. → `overwrite_margin` parameter; `laps` counted.
- Writer 0 landed on CPU 0 (the first free core). → `skip_first_core`.
- No hardware floor: nobody could say how close the ring was to ideal. → `c3_c2c`.
- Media compared at their own default buffers. → `window` equalisation.
- No check for page faults or context switches during MEASURE. → `getrusage` deltas and flags.
- The inventory was specced and coded in several places. → hostinv, or the small minimum in §12.

## 20. Out of scope for the first version (design so they fit later)

- Cross-host runs: ping-pong RTT mode, PTP offsets, NIC counters, multicast / MDC.
- `tcp` / `udp` media.
- `futex` / `eventfd` wake-up (blocking readers).
- Variable-size messages (the header already has `len`).
- CPU isolation (`isolcpus`, cpuset partitions) as a run parameter.
- Aggregation across repeats with confidence intervals.

## 21. Deliverables, in order

1. Flake + CMake + justfile; `--version` on every binary.
2. Clock, pinning, histogram, `MsgHeader`, fill / verify; C++ tests.
3. `c3_c2c` + its notebook panel. This gives the floor first.
4. The shm ring with every option in §6.8; ring tests + TSan.
5. `c3_worker` on `shm`; a 1x1 run by hand.
6. Python: schema, expansion, topology, placement, plan; pytest.
7. Agent + controller + results + CLI; `smoke` passes end to end on `shm`.
8. `ring-latency` and `ring-design` testsuites; notebook panels 1–4.
9. Aeron IPC / UDP, then uws; `fair`, `fan-out`, `mxn`; the remaining panels.
10. Perf modes.

- After each step: tests green, commit, push.
