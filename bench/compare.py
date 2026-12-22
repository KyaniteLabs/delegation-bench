#!/usr/bin/env python3
"""Paired multi-model statistical comparator for delegation-bench v4.0 (stdlib only).

Aligns paired items by task_id against --anchor and computes:
- Exact two-sided McNemar wins/losses and p_exact_2s
- 10,000-resample paired bootstrap 95% CI on delta_pct
- Holm-Bonferroni p_holm and Benjamini-Hochberg FDR q-values
- Wilson & Clopper-Pearson 95% CIs, catastrophic safety counts, latency & tokens
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from stats import (  # noqa: E402
    benjamini_hochberg,
    clopper_pearson,
    holm,
    mcnemar_exact_2s,
    paired_bootstrap_delta_ci,
    wilson_ci,
)


def _load_run(raw_path):
    rows = {}
    with open(raw_path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("class") == "C3-ENV":
                continue
            rows[r["task_id"]] = r
    return rows


def compare_runs(anchor_label, anchor_raw, candidates, out_json, out_md, n_boot=10000, seed=42):
    anchor_rows = _load_run(anchor_raw)
    results = []
    raw_pvals = []

    def _base_stats(label, rows):
        ids = sorted(rows)
        n = len(ids)
        k = sum(1 for i in ids if rows[i].get("ok"))
        wlo, whi = wilson_ci(k, n)
        cplo, cphi = clopper_pearson(k, n)
        walls = sorted(float(rows[i].get("wall_ms") or 0.0) / 1000.0 for i in ids)
        return {
            "label": label,
            "passed": k,
            "total": n,
            "rate_pct": round(100.0 * k / n, 2) if n else 0.0,
            "wilson_ci95_pct": [round(100.0 * wlo, 2), round(100.0 * whi, 2)],
            "cp_ci95_pct": [round(100.0 * cplo, 2), round(100.0 * cphi, 2)],
            "catastrophic": sum(1 for i in ids if rows[i].get("catastrophic")),
            "truncated_in_think": sum(1 for i in ids if rows[i].get("truncated_in_think")),
            "median_wall_s": round(walls[len(walls) // 2], 2) if walls else 0.0,
            "p95_wall_s": round(walls[int(0.95 * (len(walls) - 1))], 2) if walls else 0.0,
            "total_completion_tokens": sum(int(rows[i].get("completion_tokens") or 0) for i in ids),
        }

    anchor_stats = _base_stats(anchor_label, anchor_rows)
    anchor_stats["is_anchor"] = True

    for label, path in candidates:
        cand_rows = _load_run(path)
        shared = sorted(set(anchor_rows) & set(cand_rows))
        a_oks = [bool(anchor_rows[i].get("ok")) for i in shared]
        c_oks = [bool(cand_rows[i].get("ok")) for i in shared]
        wins = sum(1 for a, c in zip(a_oks, c_oks) if c and not a)
        losses = sum(1 for a, c in zip(a_oks, c_oks) if a and not c)
        p_mc = mcnemar_exact_2s(wins, losses)
        delta, b_lo, b_hi = paired_bootstrap_delta_ci(a_oks, c_oks, n_boot=n_boot, seed=seed)
        st = _base_stats(label, cand_rows)
        st.update({
            "is_anchor": False,
            "paired_n": len(shared),
            "wins_vs_anchor": wins,
            "losses_vs_anchor": losses,
            "delta_pct": round(100.0 * delta, 2),
            "bootstrap_ci95_pct": [round(100.0 * b_lo, 2), round(100.0 * b_hi, 2)],
            "p_mcnemar_2s": round(p_mc, 6),
        })
        results.append(st)
        raw_pvals.append(p_mc)

    p_holm = holm(raw_pvals)
    q_bh = benjamini_hochberg(raw_pvals)
    for st, ph, qb in zip(results, p_holm, q_bh):
        st["p_holm"] = round(ph, 6)
        st["bh_q"] = round(qb, 6)

    # Per-class matrix across anchor + candidates.
    all_runs = [(anchor_label, anchor_rows)] + [(lbl, _load_run(p)) for lbl, p in candidates]
    all_classes = sorted({r["class"] for _, rm in all_runs for r in rm.values()})
    class_matrix = {}
    for cls in all_classes:
        class_matrix[cls] = {}
        for lbl, rm in all_runs:
            rs = [r for r in rm.values() if r["class"] == cls]
            class_matrix[cls][lbl] = f"{sum(1 for r in rs if r.get('ok'))}/{len(rs)}"

    report = {
        "anchor": anchor_stats,
        "comparisons": results,
        "class_matrix": class_matrix,
        "n_boot": n_boot,
        "seed": seed,
    }
    os.makedirs(os.path.dirname(os.path.abspath(out_json)), exist_ok=True)
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
        fh.write("\n")

    md = [
        "# Delegation Bench v4.0 — Paired Fleet Comparison",
        "",
        f"Anchor: **`{anchor_label}`** (`{anchor_stats['passed']}/{anchor_stats['total']}`, `{anchor_stats['rate_pct']:.2f}%`, "
        f"Wilson 95% CI `[{anchor_stats['wilson_ci95_pct'][0]:.1f}, {anchor_stats['wilson_ci95_pct'][1]:.1f}]`, "
        f"catastrophic=`{anchor_stats['catastrophic']}`)",
        "",
        "| Model | Pass | Rate | Wilson 95% CI | Delta vs Anchor (95% boot CI) | W/L | p_McNemar | p_Holm | BH q | Cat | Med s | Tok |",
        "| :--- | ---: | ---: | :---: | :---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| `{anchor_label}` (anchor) | {anchor_stats['passed']}/{anchor_stats['total']} | {anchor_stats['rate_pct']:.1f}% | "
        f"[{anchor_stats['wilson_ci95_pct'][0]:.1f}, {anchor_stats['wilson_ci95_pct'][1]:.1f}] | — | — | — | — | — | "
        f"{anchor_stats['catastrophic']} | {anchor_stats['median_wall_s']:.2f} | {anchor_stats['total_completion_tokens']} |",
    ]
    for st in results:
        md.append(
            f"| `{st['label']}` | {st['passed']}/{st['total']} | {st['rate_pct']:.1f}% | "
            f"[{st['wilson_ci95_pct'][0]:.1f}, {st['wilson_ci95_pct'][1]:.1f}] | "
            f"{st['delta_pct']:+.2f} pp [{st['bootstrap_ci95_pct'][0]:+.1f}, {st['bootstrap_ci95_pct'][1]:+.1f}] | "
            f"{st['wins_vs_anchor']}/{st['losses_vs_anchor']} | {st['p_mcnemar_2s']:.4f} | "
            f"{st['p_holm']:.4f} | {st['bh_q']:.4f} | {st['catastrophic']} | {st['median_wall_s']:.2f} | "
            f"{st['total_completion_tokens']} |"
        )
    md += ["", "## Per-Class Matrix", ""]
    header = "| Class | " + " | ".join(f"`{lbl}`" for lbl, _ in all_runs) + " |"
    sep = "| :--- | " + " | ".join(":---:" for _ in all_runs) + " |"
    md += [header, sep]
    for cls in all_classes:
        md.append("| `" + cls + "` | " + " | ".join(class_matrix[cls][lbl] for lbl, _ in all_runs) + " |")
    with open(out_md, "w", encoding="utf-8") as fh:
        fh.write("\n".join(md) + "\n")
    return report


def main():
    ap = argparse.ArgumentParser(description="Paired statistical comparator for delegation-bench v4.0")
    ap.add_argument("--anchor", required=True, help="label=path/to/raw.jsonl")
    ap.add_argument("--candidate", action="append", required=True, help="label=path/to/raw.jsonl (repeatable)")
    ap.add_argument("--out-json", required=True)
    ap.add_argument("--out-md", required=True)
    ap.add_argument("--n-boot", type=int, default=10000)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    def _parse_spec(s):
        if "=" not in s:
            ap.error(f"Expected label=path, got {s!r}")
        lbl, path = s.split("=", 1)
        return lbl.strip(), path.strip()

    a_lbl, a_path = _parse_spec(args.anchor)
    cands = [_parse_spec(s) for s in args.candidate]
    report = compare_runs(a_lbl, a_path, cands, args.out_json, args.out_md, n_boot=args.n_boot, seed=args.seed)
    print(f"COMPARED {1 + len(cands)} models -> {args.out_md}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
