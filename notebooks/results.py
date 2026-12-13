import marimo

__generated_with = "0.24.2"
app = marimo.App(width="full", app_title="c3 benchmark results")


@app.cell
def _():
    import json
    from pathlib import Path

    import marimo as mo
    import plotly.express as px
    import plotly.graph_objects as go
    import polars as pl

    ROOT = Path(__file__).resolve().parents[1] / "results"
    return ROOT, go, json, mo, pl, px


@app.cell
def _(ROOT, mo):
    _sweeps = sorted(
        p.name for p in ROOT.iterdir() if (p / "runs.csv").exists()
    ) if ROOT.exists() else []
    sweep_pick = mo.ui.dropdown(
        _sweeps, value=_sweeps[-1] if _sweeps else None, label="Sweep"
    )
    mo.md(f"# c3 benchmark results\n\nResults folder: `{ROOT}`\n\n{sweep_pick}")
    return (sweep_pick,)


@app.cell
def _(ROOT, mo, pl, sweep_pick):
    mo.stop(sweep_pick.value is None, mo.md("No sweep with a `runs.csv` yet. Run `just sweep sweeps/smoke.toml`."))
    SWEEP = ROOT / sweep_pick.value
    runs_all = pl.read_csv(SWEEP / "runs.csv", infer_schema_length=10000)
    runs = runs_all.filter(pl.col("status") == "ok")
    _bad = runs_all.filter(pl.col("status") != "ok")
    _cfg = [c for c in ("medium", "policy", "writers", "readers", "msg_size", "rate", "placement") if c in runs.columns]
    _parts = [pl.col("medium")]
    if "policy" in runs.columns:
        _parts.append(pl.col("policy").fill_null(""))
    if "batch" in runs.columns:
        _parts.append(pl.when(pl.col("batch").is_not_null()).then(pl.lit("batch") + pl.col("batch").cast(pl.Utf8)).otherwise(pl.lit("")))
    if "slot_align" in runs.columns:
        _parts.append(pl.when(pl.col("slot_align").is_not_null()).then(pl.lit("align") + pl.col("slot_align").cast(pl.Utf8)).otherwise(pl.lit("")))
    for _col, _prefix in (("ws_batch", "wsbatch"), ("window", "window=")):
        if _col in runs.columns:
            _parts.append(pl.when(pl.col(_col).is_not_null()).then(pl.lit(_prefix) + pl.col(_col).cast(pl.Utf8)).otherwise(pl.lit("")))
    runs = runs.with_columns(
        pl.concat_str(_parts, separator=" ").str.replace_all(r"\s+", " ").str.strip_chars().alias("variant"),
        (pl.col("writers").cast(pl.Utf8) + "x" + pl.col("readers").cast(pl.Utf8)).alias("MxN"),
    )
    mo.vstack([
        mo.md(f"## Runs\n{runs.height} ok, {_bad.height} not ok"),
        mo.ui.table(runs_all, page_size=15),
    ])
    return SWEEP, runs


@app.cell
def _(mo):
    mo.md("""
    ## Latency by medium (paced rate)
    Median and p99 one-way latency of every reader stream, merged, for runs at a fixed rate.
    Rows: message size. Columns: M x N. Colour: medium (and shm policy).
    """)
    return


@app.cell
def _(mo, pl, px, runs):
    _paced = runs.filter(pl.col("rate") != "max")
    _long = _paced.unpivot(
        index=["variant", "MxN", "msg_size", "placement"],
        on=["lat_p50", "lat_p99", "lat_p999"],
        variable_name="percentile",
        value_name="ns",
    )
    _fig = px.bar(
        _long,
        x="percentile",
        y="ns",
        color="variant",
        barmode="group",
        facet_row="msg_size",
        facet_col="MxN",
        pattern_shape="placement",
        log_y=True,
        height=650,
        template="plotly_white",
    )
    mo.ui.plotly(_fig) if _paced.height else mo.md("_No paced runs._")
    return


@app.cell
def _(mo):
    mo.md("""
    ## Throughput, M x N (rate = max)
    Messages per second summed over every reader stream.
    """)
    return


@app.cell
def _(mo, runs):
    size_pick = mo.ui.dropdown(
        sorted(set(runs["msg_size"].to_list())), value=min(runs["msg_size"].to_list()), label="Message size"
    )
    place_pick = mo.ui.dropdown(
        sorted(set(runs["placement"].to_list())), value=sorted(set(runs["placement"].to_list()))[0], label="Placement"
    )
    mo.hstack([size_pick, place_pick], justify="start")
    return place_pick, size_pick


@app.cell
def _(mo, pl, place_pick, px, runs, size_pick):
    _max = runs.filter(
        (pl.col("rate") == "max")
        & (pl.col("msg_size") == size_pick.value)
        & (pl.col("placement") == place_pick.value)
    )
    _figs = []
    for _v in sorted(set(_max["variant"].to_list())):
        _d = _max.filter(pl.col("variant") == _v)
        _grid = _d.pivot(on="readers", index="writers", values="rx_msgs_per_s", aggregate_function="mean").sort("writers")
        _z = _grid.drop("writers")
        _f = px.imshow(
            _z.to_numpy() / 1e6,
            x=[f"{c} readers" for c in _z.columns],
            y=[f"{w} writers" for w in _grid["writers"]],
            text_auto=".2f",
            color_continuous_scale="Viridis",
            title=f"{_v}: M msgs/s",
            aspect="auto",
            height=280,
        )
        _figs.append(mo.ui.plotly(_f))
    mo.hstack(_figs, wrap=True) if _figs else mo.md("_No max-rate runs for this choice._")
    return


@app.cell
def _(mo, runs):
    _labels = {
        f"{r['run_id']}  {r['variant']} {r['MxN']} {r['msg_size']}B rate={r['rate']} {r['placement']}": r["run_id"]
        for r in runs.iter_rows(named=True)
    }
    run_pick = mo.ui.multiselect(_labels, value=list(_labels)[:1], label="Runs to inspect")
    mo.vstack([mo.md("## One run over time (Grafana-style)"), run_pick])
    return (run_pick,)


@app.cell
def _(SWEEP, mo, pl, run_pick):
    mo.stop(not run_pick.value, mo.md("_Pick at least one run._"))
    ts = pl.concat(
        [
            pl.read_csv(SWEEP / rid / "timeseries.csv", infer_schema_length=10000).with_columns(
                pl.lit(rid).alias("run")
            )
            for rid in run_pick.value
        ],
        how="diagonal_relaxed",
    ).with_columns(
        # empty in a run with perf off (or on writers), which would load as text
        pl.col("cycles", "instructions", "llc_miss", "lat_p50", "lat_p99", "lat_max").cast(pl.Float64, strict=False),
        (pl.col("t_ns") / 1e9).alias("t_s"),
        (pl.col("run") + " " + pl.col("role") + pl.col("id").cast(pl.Utf8) + " s" + pl.col("stream").cast(pl.Utf8)).alias("series"),
        (pl.col("msgs") * 10).alias("msgs_per_s"),  # 100 ms intervals
        (pl.col("bytes") * 10 / 1e9).alias("gb_per_s"),
    )
    return (ts,)


@app.cell
def _(mo, pl, px, ts):
    _r = ts.filter(pl.col("role") == "reader")
    _lat = _r.unpivot(index=["t_s", "series", "phase"], on=["lat_p50", "lat_p99", "lat_max"], variable_name="q", value_name="ns")
    _f1 = px.line(_lat, x="t_s", y="ns", color="series", line_dash="q", log_y=True,
                  title="Reader latency per 100 ms (p50 / p99 / max)", template="plotly_dark", height=380)
    _f2 = px.line(ts, x="t_s", y="msgs_per_s", color="series", title="Messages per second",
                  template="plotly_dark", height=320)
    _f4 = px.line(ts, x="t_s", y="gb_per_s", color="series", title="GB per second",
                  template="plotly_dark", height=320)
    _f3 = px.line(ts.filter(pl.col("backpressure") > 0), x="t_s", y="backpressure", color="series",
                  title="Writer back pressure (failed publish attempts / interval)", template="plotly_dark", height=280)
    mo.vstack([mo.ui.plotly(_f1), mo.ui.plotly(_f2), mo.ui.plotly(_f4), mo.ui.plotly(_f3)])
    return


@app.cell
def _(mo, pl, px, ts):
    _p = ts.filter(pl.col("cycles").is_not_null()).with_columns(
        (pl.col("instructions") / pl.col("cycles")).alias("IPC"),
        (pl.col("llc_miss") / pl.col("msgs")).alias("LLC misses / msg"),
    )
    if _p.height:
        _long = _p.unpivot(index=["t_s", "series"], on=["IPC", "LLC misses / msg"], variable_name="counter", value_name="value")
        _f = px.line(_long, x="t_s", y="value", color="series", facet_row="counter", template="plotly_dark",
                     height=450, title="Hardware counters per 100 ms")
        _f.update_yaxes(matches=None)
        _out = mo.ui.plotly(_f)
    else:
        _out = mo.md("_No counters in these runs (perf = off)._")
    _out
    return


@app.cell
def _(SWEEP, go, mo, pl, run_pick):
    _fig = go.Figure()
    for _rid in run_pick.value:
        _h = pl.read_csv(SWEEP / _rid / "latency_hist.csv")
        if _h.height == 0:
            continue
        _h = _h.with_columns((pl.col("count").cum_sum() / pl.col("count").sum()).alias("cdf"))
        _fig.add_trace(go.Scatter(x=_h["high_ns"], y=1 / (1 - _h["cdf"].clip(upper_bound=0.999999)), mode="lines", name=_rid))
    _fig.update_layout(
        title="Latency distribution (measure phase, all reader streams)",
        xaxis_title="ns (log)", yaxis_title="percentile",
        xaxis_type="log", yaxis_type="log", template="plotly_white", height=400,
        yaxis=dict(tickvals=[2, 10, 100, 1000, 10000, 100000], ticktext=["50%", "90%", "99%", "99.9%", "99.99%", "99.999%"]),
    )
    mo.ui.plotly(_fig)
    return


@app.cell
def _(mo, runs):
    _media = sorted(set(runs["medium"].to_list()))
    _rates = sorted(set(runs["rate"].cast(str).to_list()))
    grid_medium = mo.ui.multiselect(_media, value=_media, label="Medium")
    grid_rate = mo.ui.dropdown(_rates, value=_rates[-1], label="Rate")
    grid_metric = mo.ui.dropdown(
        {"GB/s": "gb_per_s", "M msgs/s": "m_msgs_per_s", "p50 ns (readers)": "lat_p50",
         "p99 ns (readers)": "lat_p99", "max ns (readers)": "lat_max", "back pressure": "backpressure",
         "lost": "lost"},
        value="GB/s", label="Metric",
    )
    mo.vstack([
        mo.md("## Every run over time\nOne small chart per run, one line per worker and stream."),
        mo.hstack([grid_medium, grid_rate, grid_metric], justify="start"),
    ])
    return grid_medium, grid_metric, grid_rate


@app.cell
def _(grid_medium, grid_rate, mo, pl, runs):
    grid_runs = runs.filter(
        pl.col("medium").is_in(grid_medium.value) & (pl.col("rate").cast(pl.Utf8) == grid_rate.value)
    )
    GRID_PAGE = 24
    _pages = max(1, -(-grid_runs.height // GRID_PAGE))
    grid_page = mo.ui.number(start=1, stop=_pages, value=1, label=f"Page (of {_pages}, {grid_runs.height} runs)")
    grid_page
    return GRID_PAGE, grid_page, grid_runs


@app.cell
def _(GRID_PAGE, SWEEP, grid_metric, grid_page, grid_runs, mo, pl, px):
    _start = (int(grid_page.value) - 1) * GRID_PAGE
    _frames = []
    for _r in grid_runs.slice(_start, GRID_PAGE).iter_rows(named=True):
        _file = SWEEP / _r["run_id"] / "timeseries.csv"
        if not _file.exists():
            continue
        _title = f"{_r['run_id'][:5]} {_r['variant']}<br>{_r['msg_size']}B {_r['placement']}"
        _frames.append(pl.read_csv(_file, infer_schema_length=10000).with_columns(pl.lit(_title).alias("title")))
    mo.stop(not _frames, mo.md("_No runs for this choice._"))
    _t = pl.concat(_frames, how="diagonal_relaxed").with_columns(
        pl.col("lat_p50", "lat_p99", "lat_max").cast(pl.Float64, strict=False),
        (pl.col("t_ns") / 1e9).alias("t_s"),
        (pl.col("role") + pl.col("id").cast(pl.Utf8) + " s" + pl.col("stream").cast(pl.Utf8)).alias("worker"),
        (pl.col("msgs") * 10 / 1e6).alias("m_msgs_per_s"),  # 100 ms intervals
        (pl.col("bytes") * 10 / 1e9).alias("gb_per_s"),
    ).filter(pl.col("phase") != "drain")
    _metric = grid_metric.value
    if _metric.startswith("lat_"):
        _t = _t.filter(pl.col("role") == "reader")
    _rows = -(-len(_frames) // 4)
    _f = px.line(_t, x="t_s", y=_metric, color="worker", facet_col="title", facet_col_wrap=4,
                 facet_row_spacing=min(0.08, 0.5 / _rows), log_y=_metric.startswith("lat_"),
                 template="plotly_white", height=240 * _rows + 80)
    _f.for_each_annotation(lambda a: a.update(text=a.text.removeprefix("title=")))
    mo.ui.plotly(_f)
    return


@app.cell
def _(SWEEP, json, mo):
    _rows = []
    for _f in sorted((SWEEP / "hosts").glob("*.json")):
        _inv = json.loads(_f.read_text())
        _s = _inv["stable"]
        _cpu = _s["cpu"]["lscpu"]
        _dimms = _s["memory"]["dimms"]
        _rows.append({
            "host": _inv["host"],
            "inventory hash": _inv["hash"],
            "cpu": _cpu.get("Model name") if isinstance(_cpu, dict) else "?",
            "cores / threads": f"{_cpu.get('Core(s) per socket')} / {_cpu.get('CPU(s)')}" if isinstance(_cpu, dict) else "?",
            "L3 groups": str(_s["topology"]["l3_groups"]),
            "memory": _s["memory"]["total"],
            "dimms": (f"{len(_dimms)} x {_dimms[0]['Size']} {_dimms[0]['Type']} @ {_dimms[0]['Configured Memory Speed']}"
                      if isinstance(_dimms, list) and _dimms else _dimms.get("unavailable", "?")),
            "kernel": _s["os"]["kernel"],
            "governor / boost": f"{_s['frequency']['governor']} / {_s['frequency']['boost']}",
            "THP": _s["memory"]["thp_enabled"],
            "self-test": json.dumps(_inv["volatile"].get("self_test", {})),
        })
    mo.vstack([mo.md("## Machines"), mo.ui.table(_rows)]) if _rows else mo.md("_No inventory._")
    return


@app.cell
def _(ROOT, mo):
    _mem = sorted((ROOT / "mem").glob("*/all.csv")) if (ROOT / "mem").exists() else []
    mem_pick = mo.ui.dropdown({p.parent.name: str(p) for p in _mem}, value=_mem[-1].parent.name if _mem else None, label="Memory run")
    mo.vstack([mo.md("## Memory hierarchy (phases 1-2)"), mem_pick])
    return (mem_pick,)


@app.cell
def _(mem_pick, mo, pl, px):
    mo.stop(mem_pick.value is None, mo.md("_No memory results. Run `just mem`._"))
    mem = pl.read_csv(mem_pick.value)
    _bw = mem.filter(pl.col("test") == "bw")
    _lat = mem.filter(pl.col("test") == "lat").with_columns((pl.col("method") + " " + pl.col("page")).alias("variant"))
    _sc = mem.filter(pl.col("test") == "scale").with_columns((pl.col("method") + " " + pl.col("placement")).alias("variant"))
    _sw = mem.filter(pl.col("test").str.starts_with("shmwrite"))
    _cliffs = [32 * 1024, 1 << 20, 32 << 20]
    _f1 = px.line(_bw, x="size_bytes", y="median", color="method", log_x=True, markers=True,
                  title="Bandwidth vs working set (one core)", labels={"median": "GB/s"}, template="plotly_white", height=380)
    _f2 = px.line(_lat, x="size_bytes", y="median", color="variant", log_x=True, log_y=True, markers=True,
                  title="Load latency vs working set", labels={"median": "ns / load"}, template="plotly_white", height=380)
    for _f in (_f1, _f2):
        for _c in _cliffs:
            _f.add_vline(x=_c, line_dash="dot", line_color="gray")
    _f3 = px.line(_sc.sort("threads"), x="threads", y="median", color="variant", markers=True,
                  title="Thread scaling (1 GiB)", labels={"median": "GB/s"}, template="plotly_white", height=380)
    _f4 = px.bar(_sw, x="method", y="median", color="test", facet_col="placement", barmode="group",
                 title="Ways to write into shared memory (placement column = how the region was created)",
                 labels={"median": "GB/s"}, template="plotly_white", height=420)
    mo.vstack([mo.ui.plotly(_f1), mo.ui.plotly(_f2), mo.ui.plotly(_f3), mo.ui.plotly(_f4)])
    return


if __name__ == "__main__":
    app.run()
