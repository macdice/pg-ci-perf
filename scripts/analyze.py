#!/usr/bin/env python3
"""
Analyze RMIT trial results from one or more VMs (and one or more waves).

Primary statistic: per-round paired log ratio  d = log(t_target / t_base).
Its mean (a geometric-mean time ratio) is estimated with a two-level
hierarchical bootstrap (resample VMs, then rounds within each VM), after
Kalibera & Jones, "Rigorous benchmarking in reasonable time" (2013).
When every unit holds a single pair (workflow mode), a Student-t interval
on the paired differences is used instead.

Stopping rule is precision-based, NOT significance-based: we are "done"
when the CI half-width (in log space) is <= --precision.  Stopping on
p < alpha after each wave would inflate the false-positive rate.

Verdict uses a region of practical equivalence (ROPE) of +/- --rope:
  faster / slower        CI entirely below / above 0
  no meaningful change   CI entirely inside the ROPE
  inconclusive           otherwise
"""
import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

try:
    from scipy.stats import wilcoxon
except ImportError:  # pragma: no cover
    wilcoxon = None


# ---------------------------------------------------------------- loading

def load(paths):
    trials, meta = [], {}
    for root in paths:
        root = Path(root)
        files = [root] if root.is_file() else sorted(root.rglob("*.jsonl"))
        for f in files:
            for line in f.read_text().splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                if r.get("type") == "meta":
                    meta[r["unit"]] = r
                elif r.get("type") == "trial" and not r.get("warmup"):
                    trials.append(r)
    return trials, meta


def pair_rounds(trials, same_image_only=False):
    """-> {unit: [(base_rec, target_rec), ...]} for rounds where both passed."""
    by = defaultdict(dict)
    for t in trials:
        by[(t["unit"], t["round"])][t["variant"]] = t
    units = defaultdict(list)
    dropped = 0
    for (unit, rnd), v in sorted(by.items()):
        if "base" in v and "target" in v and v["base"]["rc"] == 0 and v["target"]["rc"] == 0:
            if same_image_only and v["base"].get("image") != v["target"].get("image"):
                dropped += 1
                continue
            units[unit].append((v["base"], v["target"]))
        else:
            dropped += 1
    return units, dropped


# ---------------------------------------------------------------- stats

def hier_bootstrap(groups, B, rng, conf):
    """groups: list of 1-D arrays (one per VM). Returns (est, lo, hi).

    With one observation per group (workflow mode: every pair on its own VMs),
    or a single group (local mode: one machine), there is no hierarchy to
    resample; it is a plain paired comparison and a Student-t interval is used: the
    percentile bootstrap is badly anti-conservative at small n (simulated A/A
    false-positive rate ~16% at n=6, ~10% at n=10, vs ~5% for t)."""
    groups = [np.asarray(g, float) for g in groups if len(g)]
    allv = np.concatenate(groups)
    est = allv.mean()
    G = len(groups)
    if (G == 1 or all(len(g) == 1 for g in groups)) and len(allv) >= 2:
        try:
            from scipy.stats import t as student_t
            q = student_t.ppf(0.5 + conf / 2, len(allv) - 1)
        except ImportError:  # pragma: no cover - rough fallback
            q = 1.96 + 2.5 / (len(allv) - 1)
        h = q * allv.std(ddof=1) / math.sqrt(len(allv))
        return est, est - h, est + h
    stats = np.empty(B)
    for b in range(B):
        if G >= 2:
            pick = [groups[i] for i in rng.integers(0, G, G)]
        else:
            pick = groups
        stats[b] = np.concatenate([g[rng.integers(0, len(g), len(g))] for g in pick]).mean()
    a = (1 - conf) / 2
    lo, hi = np.quantile(stats, [a, 1 - a])
    return est, lo, hi


def signed_rank_p(x):
    x = np.asarray(x, float)
    if wilcoxon is None or len(x) < 6 or np.allclose(x, 0):
        return float("nan")
    return float(wilcoxon(x).pvalue)


def bh(pvals):
    p = np.asarray(pvals, float)
    q = np.full_like(p, np.nan)
    ok = ~np.isnan(p)
    if ok.sum() == 0:
        return q
    pv = p[ok]
    n = len(pv)
    order = np.argsort(pv)
    ranked = pv[order] * n / np.arange(1, n + 1)
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    out = np.empty(n)
    out[order] = np.minimum(ranked, 1)
    q[ok] = out
    return q


def pct(x):
    return (math.exp(x) - 1) * 100


def verdict(lo, hi, rope):
    if hi < 0:
        return "faster"
    if lo > 0:
        return "slower"
    if lo >= -rope and hi <= rope:
        return "no meaningful change"
    return "inconclusive"


# ---------------------------------------------------------------- main

def analyze(a):
    rng = np.random.default_rng(a.seed)
    if a.rope is None:
        a.rope = 2 * a.precision
    trials, meta = load(a.paths)
    units, dropped = pair_rounds(trials, a.same_image_only)
    if not units:
        return {"error": "no complete paired rounds found", "converged": False}, "No complete paired rounds found.\n"

    res = {"units": len(units), "pairs": sum(len(v) for v in units.values()),
           "dropped_rounds": dropped, "metrics": {}}

    # ---- whole-step metrics
    for metric in ("wall", "cpu"):
        groups = []
        for pairs in units.values():
            d = [math.log(t[metric] / b[metric]) for b, t in pairs
                 if b.get(metric) and t.get(metric)]
            if d:
                groups.append(d)
        if not groups:
            continue
        est, lo, hi = hier_bootstrap(groups, a.boot, rng, a.conf)
        allv = np.concatenate(groups)
        hw = (hi - lo) / 2
        res["metrics"][metric] = {
            "est": est, "lo": lo, "hi": hi, "halfwidth": hw,
            "pct": pct(est), "pct_lo": pct(lo), "pct_hi": pct(hi),
            "p_signed_rank": signed_rank_p(allv),
            "verdict": verdict(lo, hi, a.rope),
            "n": int(len(allv)),
        }

    prim = res["metrics"].get(a.metric) or res["metrics"]["wall"]
    res["primary"] = a.metric
    res["converged"] = bool(prim["halfwidth"] <= a.precision)
    # Rough sample-size projection: halfwidth ~ 1/sqrt(n).
    n = prim["n"]
    res["suggested_total_pairs"] = int(math.ceil(n * (prim["halfwidth"] / a.precision) ** 2))

    # ---- order-effect diagnostic (target first vs second)
    first, second = [], []
    for pairs in units.values():
        for b, t in pairs:
            d = math.log(t["wall"] / b["wall"])
            (first if t["position"] == 0 else second).append(d)
    if first and second:
        res["order_effect_pct"] = pct(np.mean(second) - np.mean(first))

    # ---- one pair per unit = each sample on its own VMs (workflow mode):
    #      check whether launch-time pairing buys anything.
    all_pairs = [pr for prs in units.values() for pr in prs]
    if all(len(v) == 1 for v in units.values()) and len(all_pairs) >= 4:
        lb = np.log([b["wall"] for b, _ in all_pairs])
        lt = np.log([t["wall"] for _, t in all_pairs])
        diffs = []
        for _ in range(a.boot):
            diffs.append(lt[rng.integers(0, len(lt), len(lt))].mean()
                         - lb[rng.integers(0, len(lb), len(lb))].mean())
        alpha = (1 - a.conf) / 2
        ulo, uhi = np.quantile(diffs, [alpha, 1 - alpha])
        try:
            from scipy.stats import mannwhitneyu
            p_mw = float(mannwhitneyu(lt, lb).pvalue)
        except ImportError:
            p_mw = float("nan")
        res["unpaired"] = {"pct": pct(lt.mean() - lb.mean()), "pct_lo": pct(ulo), "pct_hi": pct(uhi),
                           "p_rank_sum": p_mw,
                           "pair_corr": float(np.corrcoef(lb, lt)[0, 1])}
    mism = sum(1 for b, t in all_pairs if b.get("image") and b.get("image") != t.get("image"))
    if mism:
        res["image_mismatch_pairs"] = mism

    # ---- per-VM table
    per_unit = []
    for u, pairs in sorted(units.items()):
        d = [math.log(t["wall"] / b["wall"]) for b, t in pairs]
        per_unit.append({"unit": u, "pairs": len(pairs),
                         "base_median_wall": float(np.median([b["wall"] for b, _ in pairs])),
                         "pct": pct(float(np.mean(d))),
                         "machine": meta.get(u, {}).get("machine", "?"),
                         "ncpu": meta.get(u, {}).get("ncpu", "?")})
    res["per_unit"] = per_unit

    # ---- per-test analysis
    tgroups = defaultdict(lambda: defaultdict(list))
    base_dur = defaultdict(list)
    seen_b, seen_t = set(), set()
    for u, pairs in units.items():
        for b, t in pairs:
            bt, tt = b.get("tests", {}), t.get("tests", {})
            seen_b.update(bt)
            seen_t.update(tt)
            for name in bt.keys() & tt.keys():
                x, y = bt[name], tt[name]
                if x["r"] != "OK" or y["r"] != "OK" or not x["d"] or not y["d"]:
                    continue
                tgroups[name][u].append(math.log(y["d"] / x["d"]))
                base_dur[name].append(x["d"])
    rows = []
    for name, g in tgroups.items():
        if np.median(base_dur[name]) < a.min_test_seconds:
            continue
        groups = list(g.values())
        allv = np.concatenate([np.asarray(x) for x in groups])
        if len(allv) < 3:
            continue
        est, lo, hi = hier_bootstrap(groups, a.test_boot, rng, a.conf)
        rows.append({"test": name, "base_median": float(np.median(base_dur[name])),
                     "pct": pct(est), "pct_lo": pct(lo), "pct_hi": pct(hi),
                     "p": signed_rank_p(allv), "n": int(len(allv))})
    for r, q in zip(rows, bh([r["p"] for r in rows])):
        r["q"] = float(q)
    rows.sort(key=lambda r: -abs(r["pct"]))
    res["tests"] = rows
    res["only_in_base"] = sorted(seen_b - seen_t)
    res["only_in_target"] = sorted(seen_t - seen_b)
    return res, render(res, a)


def render(res, a):
    L = []
    prim = res["metrics"][res["primary"]]
    icon = {"faster": "🟢", "slower": "🔴", "no meaningful change": "⚪", "inconclusive": "🟡"}
    head = {"faster": "Target is **faster**", "slower": "Target is **slower**",
            "no meaningful change": "**No meaningful change**",
            "inconclusive": "**Inconclusive**"}[prim["verdict"]]
    L.append(f"## {icon.get(prim['verdict'], '')} {head} ({res['primary']} time)\n")
    L.append(f"Time ratio target/base: **{prim['pct']:+.2f}%**, "
             f"{a.conf:.0%} CI [{prim['pct_lo']:+.2f}%, {prim['pct_hi']:+.2f}%] "
             f"— {res['pairs']} paired rounds on "
             + (f"{res['units']} VMs" if res['units'] > 1 else "1 machine")
             + (f", {res['dropped_rounds']} incomplete/failed rounds dropped" if res['dropped_rounds'] else "")
             + ".\n")
    L.append(f"Converged: **{'yes' if res['converged'] else 'no'}** "
             f"(CI half-width {prim['halfwidth']*100:.2f}% vs target {a.precision*100:.2f}%; "
             f"ROPE ±{a.rope*100:.1f}%). "
             + ("" if res["converged"] else
                f"Projected total pairs needed: ~{res['suggested_total_pairs']}.") + "\n")
    if 1 < res["units"] < 3:
        L.append("> ⚠️ Fewer than 3 VMs: the CI cannot account for between-host variation.\n")
    elif res["units"] == 1:
        L.append("> One machine: the result holds for this machine; other hosts may differ.\n")

    L.append("| metric | change | CI | signed-rank p | verdict |\n|---|---|---|---|---|")
    for m, v in res["metrics"].items():
        L.append(f"| {m} | {v['pct']:+.2f}% | [{v['pct_lo']:+.2f}%, {v['pct_hi']:+.2f}%] "
                 f"| {v['p_signed_rank']:.3g} | {v['verdict']} |")
    if "cpu" in res["metrics"]:
        L.append("\n_cpu = VM-wide busy CPU seconds during the step (all processes)._")
    if "order_effect_pct" in res:
        L.append(f"\nOrder-effect diagnostic (target-second minus target-first): "
                 f"{res['order_effect_pct']:+.2f}%  — large values suggest warm-up/cache carry-over.\n")

    if "unpaired" in res:
        u = res["unpaired"]
        L.append(f"\n**Pairing check** (each sample on fresh VMs): unpaired estimate {u['pct']:+.2f}% "
                 f"[{u['pct_lo']:+.2f}%, {u['pct_hi']:+.2f}%], rank-sum p={u['p_rank_sum']:.3g}; "
                 f"correlation of base/target within launch pairs r={u['pair_corr']:+.2f} "
                 f"({'pairing helps' if u['pair_corr'] > 0.3 else 'pairing buys little'}).\n")
    if res.get("image_mismatch_pairs"):
        L.append(f"> ⚠️ {res['image_mismatch_pairs']} pairs ran on different runner image versions; "
                 f"consider `--same-image-only`.\n")
    if len(res["per_unit"]) > a.top:
        L.append(f"\n_{len(res['per_unit'])} units; showing the first {a.top}._")
    L.append("\n### Per VM\n\n| VM | arch | ncpu | pairs | base median wall | change |\n|---|---|---|---|---|---|")
    for u in res["per_unit"][: a.top]:
        L.append(f"| `{u['unit']}` | {u['machine']} | {u['ncpu']} | {u['pairs']} | "
                 f"{u['base_median_wall']:.1f}s | {u['pct']:+.2f}% |")

    sig = [r for r in res["tests"] if r["q"] == r["q"] and r["q"] < a.fdr]
    L.append(f"\n### Per test ({len(res['tests'])} tests ≥ {a.min_test_seconds}s; "
             f"{len(sig)} significant at FDR {a.fdr})\n")
    L.append("_In a parallel run, per-test times also reflect contention from neighbours._\n")
    shown = (sig or res["tests"])[: a.top]
    if shown:
        L.append("| test | base median | change | CI | q |\n|---|---|---|---|---|")
        for r in shown:
            L.append(f"| `{r['test']}` | {r['base_median']:.2f}s | {r['pct']:+.1f}% | "
                     f"[{r['pct_lo']:+.1f}%, {r['pct_hi']:+.1f}%] | {r['q']:.3g} |")
    for k in ("only_in_base", "only_in_target"):
        if res[k]:
            L.append(f"\n{k.replace('_', ' ').capitalize()}: " + ", ".join(f"`{t}`" for t in res[k][:30])
                     + (" …" if len(res[k]) > 30 else ""))
    return "\n".join(L) + "\n"


def build_parser():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("paths", nargs="+", help="jsonl files or directories (searched recursively)")
    p.add_argument("--metric", default="wall", choices=["wall", "cpu"])
    p.add_argument("--precision", type=float, default=0.02, help="target CI half-width, log scale (~fraction)")
    p.add_argument("--rope", type=float, default=None,
                   help="practical-equivalence band, log scale (default: 2 x precision, so a "
                        "converged comparison of a zero effect normally reads 'no meaningful change')")
    p.add_argument("--conf", type=float, default=0.95)
    p.add_argument("--boot", type=int, default=5000)
    p.add_argument("--test-boot", type=int, default=1000)
    p.add_argument("--min-test-seconds", type=float, default=1.0)
    p.add_argument("--fdr", type=float, default=0.05)
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--seed", type=int, default=12345)
    p.add_argument("--json", help="write machine-readable result here")
    p.add_argument("--markdown", help="append markdown report here (e.g. $GITHUB_STEP_SUMMARY)")
    p.add_argument("--same-image-only", action="store_true",
                   help="drop pairs whose two runs used different runner images")
    return p


def main():
    a = build_parser().parse_args()

    res, md = analyze(a)
    if a.json:
        Path(a.json).write_text(json.dumps(res, indent=2, default=float))
    if a.markdown:
        with open(a.markdown, "a") as f:
            f.write(md)
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
