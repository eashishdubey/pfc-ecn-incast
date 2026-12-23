"""Regenerate every table (results/*.csv, results/summary.md) and figure (figures/*.svg).

    python3 experiments/run_all.py           # ~1 minute on a laptop
"""
from __future__ import annotations

import csv
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from incastsim import HeadroomParams, budget, pfc_headroom, run  # noqa: E402
from incastsim.headroom import format_breakdown  # noqa: E402
from incastsim.sim import KiB, MiB  # noqa: E402
from incastsim.svgplot import line_chart  # noqa: E402

FIG = os.path.join(ROOT, "figures")
RES = os.path.join(ROOT, "results")
md: list[str] = []


def write_csv(name, rows):
    with open(os.path.join(RES, name), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def table(rows, cols):
    md.append("| " + " | ".join(cols) + " |")
    md.append("|" + "---|" * len(cols))
    for r in rows:
        md.append("| " + " | ".join(str(r[c]) for c in cols) + " |")
    md.append("")


def r1(x):
    return round(x, 1)


# ----------------------------------------------------------------------------- E1
def e1_headroom():
    md.append("## E1 - Analytical PFC headroom\n")
    md.append("```\n" + format_breakdown(pfc_headroom(HeadroomParams(gbps=100, cable_m=10))) + "\n```\n")
    md.append("```\n" + format_breakdown(pfc_headroom(HeadroomParams(gbps=400, cable_m=100))) + "\n```\n")
    cables = [1, 3, 10, 30, 100, 300, 1000]
    speeds = [25, 100, 200, 400]
    rows, series = [], []
    for g in speeds:
        ys = []
        for c in cables:
            hb = pfc_headroom(HeadroomParams(gbps=g, cable_m=c)).buffer_bytes
            ys.append(hb / KiB)
            rows.append({"gbps": g, "cable_m": c, "headroom_kib": r1(hb / KiB)})
        series.append((f"{g}G", cables, ys))
    write_csv("e1_headroom_vs_cable.csv", rows)
    line_chart(os.path.join(FIG, "e1_headroom_vs_cable.svg"), series,
               "PFC headroom per port per lossless priority",
               "cable length (m, log scale)", "headroom (KiB)", logx=True, markers=True,
               subtitle="MTU 4096 B, 500 ns PFC generation, 1 µs peer response, 5 ns/m")

    # buffer budget for public-class switch shapes (round numbers, not any product)
    shapes = [("32x100G, 16 MiB", 100, 32, 16), ("32x400G, 64 MiB", 400, 32, 64),
              ("64x400G, 64 MiB", 400, 64, 64)]
    brow = []
    for name, g, ports, mib in shapes:
        for c in (3, 100, 300):
            for prios in (1, 2):
                b = budget(mib * MiB, HeadroomParams(gbps=g, cable_m=c), ports, prios)
                brow.append({"switch": name, "cable_m": c, "lossless_prios": prios,
                             "headroom_kib_per_pg": r1(b.headroom_per_pg / KiB),
                             "reserved_mib": round(b.reserved_bytes / MiB, 2),
                             "reserved_pct": r1(100 * b.reserved_fraction)})
    write_csv("e1_buffer_budget.csv", brow)
    md.append("Headroom carved out of the shared buffer (every port reserves it, used or not):\n")
    table(brow, list(brow[0].keys()))


# ----------------------------------------------------------------------------- E2
SCEN = [("lossy", dict(pfc=False)), ("lossy + DCQCN", dict(pfc=False, ecn=True)),
        ("PFC", dict()), ("PFC + DCQCN", dict(ecn=True))]


def e2_scenarios():
    md.append("## E2 - Four configurations, 32:1 incast of 64 MiB (32 x 2 MiB)\n")
    rows, results = [], {}
    for name, kw in SCEN:
        r = run(**kw)
        results[name] = r
        rows.append({"config": name, "completion_us": round(r.incast_completion_us),
                     "goodput_gbps": r1(r.incast_goodput_gbps), "drops": r.drops,
                     "retx_pkts": r.retx_pkts, "xoff_events": r.xoff_events,
                     "victim_nic_paused_us": round(r.paused_us_victim_nic),
                     "victim_gbps": r1(r.victim_gbps_during_incast),
                     "max_queue_mib": round(r.max_egress_queue_kib / 1024, 1),
                     "cnps": r.cnps})
    write_csv("e2_scenarios.csv", rows)
    table(rows, list(rows[0].keys()))

    def ts(key, scale=1.0, names=None, tmax=None):
        out = []
        for n in names or results:
            s = results[n].series
            pts = [(t / 1000, v * scale) for t, v in zip(s["t_us"], s[key]) if tmax is None or t <= tmax]
            out.append((n, [p[0] for p in pts], [p[1] for p in pts]))
        return out

    line_chart(os.path.join(FIG, "e2_queue.svg"), ts("r_queue_kib", 1 / 1024),
               "Egress queue toward the reading client (R)", "time (ms)", "queue (MiB)",
               subtitle="16 MiB shared buffer; incast starts at 0.05 ms")
    line_chart(os.path.join(FIG, "e2_victim.svg"),
               ts("victim_gbps", names=["PFC", "PFC + DCQCN"]),
               "Victim flow throughput (target 0 -> V, V is not congested)",
               "time (ms)", "Gb/s (5 µs bins)", ymax=110,
               subtitle="The victim shares an ingress port with incast traffic, so PFC pauses it too")
    line_chart(os.path.join(FIG, "e2_paused.svg"),
               ts("paused_nics", names=["PFC", "PFC + DCQCN"]),
               "Sender NICs currently paused (of 32)", "time (ms)", "paused NICs", step=True)
    line_chart(os.path.join(FIG, "e2_incast_rate.svg"),
               ts("incast_gbps", names=["PFC", "PFC + DCQCN"]),
               "Delivered incast throughput at R", "time (ms)", "Gb/s (5 µs bins)", ymax=110,
               subtitle="DCQCN over-reacts to the standing queue and leaves the link idle")
    return results


# ----------------------------------------------------------------------------- E3
def e3_fanin():
    md.append("## E3 - Fan-in sweep: a 32 MiB read striped over N targets\n")
    rows = []
    ns = [2, 4, 8, 16, 32, 64]
    acc = {k: {"vic": [], "pause": [], "fct": []} for k in ("PFC", "PFC + DCQCN")}
    for n in ns:
        for name, kw in (("PFC", {}), ("PFC + DCQCN", {"ecn": True})):
            r = run(n_senders=n, incast_bytes=32 * MiB // n, reserve_ports=max(32, n), **kw)
            acc[name]["vic"].append(r.victim_gbps_during_incast)
            acc[name]["pause"].append(r.paused_us_victim_nic / max(r.incast_completion_us, 1) * 100)
            acc[name]["fct"].append(r.incast_completion_us)
            rows.append({"fan_in": n, "config": name, "completion_us": round(r.incast_completion_us),
                         "xoff_events": r.xoff_events,
                         "victim_nic_paused_pct": r1(acc[name]["pause"][-1]),
                         "victim_gbps": r1(r.victim_gbps_during_incast), "drops": r.drops})
    write_csv("e3_fanin.csv", rows)
    table(rows, list(rows[0].keys()))
    line_chart(os.path.join(FIG, "e3_fanin_victim.svg"),
               [(k, ns, v["vic"]) for k, v in acc.items()],
               "Victim throughput vs incast fan-in", "fan-in N (log scale)", "victim Gb/s",
               logx=True, markers=True, ymax=100,
               subtitle="Same 32 MiB read, striped over N targets")
    line_chart(os.path.join(FIG, "e3_fanin_completion.svg"),
               [(k, ns, [x / 1000 for x in v["fct"]]) for k, v in acc.items()],
               "Read completion time vs incast fan-in", "fan-in N (log scale)", "completion (ms)",
               logx=True, markers=True,
               subtitle="Ideal at 100 Gb/s line rate is 2.7 ms")


# ----------------------------------------------------------------------------- E4
def e4_headroom_validation():
    md.append("## E4 - Is the formula right? Undersized headroom under PFC\n")
    rows, series = [], []
    scales = [0.25, 0.5, 0.75, 0.9, 1.0, 1.25]
    for cable in (3, 100, 300):
        ys = []
        for s in scales:
            r = run(cable_m=cable, headroom_scale=s, n_senders=32, incast_bytes=1 * MiB)
            ys.append(r.drops)
            rows.append({"cable_m": cable, "headroom_scale": s,
                         "headroom_kib": r1(r.headroom_per_port / KiB),
                         "formula_kib": r1(r.formula_headroom / KiB),
                         "max_used_kib": r1(r.max_headroom_used_kib),
                         "used_over_formula": round(r.max_headroom_used_kib * KiB / r.formula_headroom, 3),
                         "drops": r.drops, "retx_pkts": r.retx_pkts,
                         "completion_us": round(r.incast_completion_us)})
        series.append((f"{cable} m", scales, ys))
    write_csv("e4_headroom_validation.csv", rows)
    table(rows, list(rows[0].keys()))
    line_chart(os.path.join(FIG, "e4_headroom_drops.svg"), series,
               "Drops in the 'lossless' class vs headroom provisioned",
               "headroom / analytical worst case", "dropped packets", markers=True,
               subtitle="100 Gb/s, 32:1 incast of 32 MiB, PFC only")


# ----------------------------------------------------------------------------- E5
def e5_ecn_vs_xoff():
    md.append("## E5 - ECN must fire before PFC: sweeping Kmin (Kmax = 4 x Kmin)\n")
    rows = []
    kmins = [64, 256, 1024, 2048, 4096, 8192, 12288]
    vic, pause = [], []
    for k in kmins:
        r = run(ecn=True, kmin_bytes=k * KiB, kmax_bytes=4 * k * KiB)
        vic.append(r.victim_gbps_during_incast)
        pause.append(r.paused_us_victim_nic / r.incast_completion_us * 100)
        rows.append({"kmin_kib": k, "kmax_kib": 4 * k, "ecn_marks": r.ecn_marks, "cnps": r.cnps,
                     "xoff_events": r.xoff_events, "victim_nic_paused_pct": r1(pause[-1]),
                     "victim_gbps": r1(vic[-1]), "completion_us": round(r.incast_completion_us),
                     "max_queue_mib": round(r.max_egress_queue_kib / 1024, 1)})
    base = run()
    write_csv("e5_ecn_vs_xoff.csv", rows)
    table(rows, list(rows[0].keys()))
    md.append(f"PFC-only reference: victim {r1(base.victim_gbps_during_incast)} Gb/s, "
              f"max queue {round(base.max_egress_queue_kib / 1024, 1)} MiB.\n")
    line_chart(os.path.join(FIG, "e5_kmin_victim.svg"),
               [("PFC + DCQCN", [k / 1024 for k in kmins], vic),
                ("PFC only", [k / 1024 for k in kmins], [base.victim_gbps_during_incast] * len(kmins))],
               "Victim throughput vs ECN marking threshold", "Kmin (MiB, log scale)", "victim Gb/s",
               logx=True, markers=True, ymax=100,
               subtitle=f"XOFF fires at roughly {round(base.max_egress_queue_kib / 1024, 1)} MiB of queue in this setup")


# ----------------------------------------------------------------------------- E6
def e6_xoff_alpha():
    md.append("## E6 - Where to put XOFF: dynamic-threshold alpha, with and without DCQCN\n")
    alphas = [1 / 2, 1 / 8, 1 / 32, 1 / 128, 1 / 512]
    rows = []
    acc = {"PFC": {"fct": [], "vic": [], "q": []}, "PFC + DCQCN": {"fct": [], "vic": [], "q": []}}
    for a in alphas:
        for name, kw in (("PFC", {}), ("PFC + DCQCN", {"ecn": True})):
            r = run(dt_alpha=a, **kw)
            acc[name]["fct"].append(r.incast_completion_us / 1000)
            acc[name]["vic"].append(r.victim_gbps_during_incast)
            acc[name]["q"].append(r.max_egress_queue_kib / 1024)
            rows.append({"alpha": f"1/{round(1 / a)}", "config": name,
                         "max_queue_mib": round(r.max_egress_queue_kib / 1024, 1),
                         "completion_us": round(r.incast_completion_us), "xoff_events": r.xoff_events,
                         "victim_nic_paused_pct": r1(100 * r.paused_us_victim_nic / r.incast_completion_us),
                         "victim_gbps": r1(r.victim_gbps_during_incast), "drops": r.drops})
    write_csv("e6_xoff_alpha.csv", rows)
    table(rows, list(rows[0].keys()))
    xs = [round(1 / a) for a in alphas]
    line_chart(os.path.join(FIG, "e6_alpha_completion.svg"),
               [(k, xs, v["fct"]) for k, v in acc.items()],
               "Read completion vs XOFF threshold (alpha = 1/x)", "1/alpha (log scale; right = earlier XOFF)",
               "completion (ms)", logx=True, markers=True, ymin=4,
               subtitle="Ideal is 5.4 ms; one seed per point (see E7 for the spread)")
    line_chart(os.path.join(FIG, "e6_alpha_victim.svg"),
               [(k, xs, v["vic"]) for k, v in acc.items()],
               "Victim throughput vs XOFF threshold (alpha = 1/x)", "1/alpha (log scale; right = earlier XOFF)",
               "victim Gb/s", logx=True, markers=True, ymax=100)


# ----------------------------------------------------------------------------- E7
def e7_why_slow():
    md.append("## E7 - Why is DCQCN slow here? Marking point, XOFF depth and seed spread\n")
    seeds = range(1, 11)
    rows = []
    for a in (1 / 8, 1 / 32, 1 / 128, 1 / 512):
        for where in ("enqueue", "dequeue"):
            rs = [run(ecn=True, dt_alpha=a, ecn_mark_at=where, seed=s) for s in seeds]
            fct = [r.incast_completion_us for r in rs]
            rows.append({"alpha": f"1/{round(1 / a)}", "mark_at": where,
                         "completion_us_mean": round(sum(fct) / len(fct)),
                         "completion_us_min": round(min(fct)), "completion_us_max": round(max(fct)),
                         "victim_gbps_mean": r1(sum(r.victim_gbps_during_incast for r in rs) / len(rs)),
                         "cnps_mean": round(sum(r.cnps for r in rs) / len(rs)),
                         "drops": sum(r.drops for r in rs)})
    write_csv("e7_why_slow.csv", rows)
    md.append(f"PFC + DCQCN, {len(seeds)} seeds per row; line-rate ideal is 5369 us.\n")
    table(rows, list(rows[0].keys()))


def main():
    os.makedirs(FIG, exist_ok=True)
    os.makedirs(RES, exist_ok=True)
    t0 = time.time()
    md.append("# Results (generated by experiments/run_all.py - do not edit)\n")
    for fn in (e1_headroom, e2_scenarios, e3_fanin, e4_headroom_validation, e5_ecn_vs_xoff,
               e6_xoff_alpha, e7_why_slow):
        t = time.time()
        fn()
        print(f"{fn.__name__}: {time.time() - t:.1f}s", flush=True)
    with open(os.path.join(RES, "summary.md"), "w") as fh:
        fh.write("\n".join(md))
    print(f"done in {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
