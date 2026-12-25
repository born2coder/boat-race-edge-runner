"""Reproducible retrospective audit of complete, DB-acknowledged EDGE grids.

Supply immutable day files and a read-only receipt export. Run as a module from
the repository root. This module never writes a purchase or observation record.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import timedelta
import json
import math
from pathlib import Path

from scripts import biweekly_strategy as candidate
from scripts import calibration_strategy as strategy
from scripts import edge_calibration as edge
from scripts import market_strategy as market

EXPERIMENT = "edge-biweekly-20261225-v1"
MODEL_WEIGHTS = (0.0, 0.25, 0.5, 0.75, 1.0)
MIN_DAYS = 3
MIN_RACES = 100
MIN_SETTLED = 300
MIN_HITS = 10
MAX_DAY_END_DRAWDOWN = 20_000
MAX_TOP1_SHARE = .30
MAX_TOP5_SHARE = .65
MIN_ROI = .75


def record_choices(row, probabilities, cap=None):
    """Hold the existing raw eligibility floor and EV settings constant."""
    eligible = candidate.eligible(row["p"], probabilities, row["odds"])
    selected = sorted((i for i in range(120) if eligible[i]),
                      key=lambda i: (-probabilities[i], row["combinations"][i]))
    chosen = set(selected[:cap])
    return [i in chosen for i in range(120)]


def load_rows(paths, receipts, as_of, model_sha):
    cutoff = edge.stamp(as_of + "T00:00:00+09:00")
    rows, seen, coverage = [], set(), {}
    for path in paths:
        day = json.loads(path.read_text())
        if day["date"] >= as_of:
            continue
        counts = Counter()
        matched = []
        ack_ids = set(day.get("forward_observations_sent", []))
        db = receipts.get(day["date"], {})
        counts.update(roster=len(day["races"]), git_ack=len(ack_ids), db_observations=len(db),
                      ack_ids_in_db=len(ack_ids & db.keys()))
        for race in day["races"].values():
            result = race.get("result") or {}
            valid_result = result.get("combination") in edge.COMBOS and edge.finite(
                result.get("payout_per_100_yen")
            )
            valid_snapshots = {}
            for phase in edge.PHASES:
                snapshot = race.get("snapshots", {}).get(phase)
                if not snapshot:
                    continue
                snapshot_id = snapshot["snapshot_id"]
                if snapshot_id not in ack_ids:
                    counts["no_git_ack"] += 1
                    continue
                try:
                    db_race, db_at, source_at = db[snapshot_id]
                    local = edge.stamp(race["receipts"][snapshot_id])
                    db_at = edge.stamp(db_at)
                    close = edge.stamp(snapshot.get("close_at") or race["start_at"])
                    if (db_race != race["race_id"] or edge.stamp(source_at) != local
                            or not local <= db_at < close):
                        raise ValueError("Receipt provenance mismatch")
                except (KeyError, TypeError, ValueError):
                    counts["unmatched_or_late_db_receipt"] += 1
                    continue
                counts["matched_receipt"] += 1
                if result.get("cancelled") or result.get("refunded_lanes"):
                    counts["cancelled_or_refunded"] += 1
                    continue
                try:
                    obtained = edge.stamp(result["evidence"]["obtained_at"])
                    if not valid_result or not close < obtained < cutoff:
                        raise ValueError("Invalid or mistimed settlement")
                except (KeyError, TypeError, ValueError):
                    counts["missing_or_mistimed_settlement"] += 1
                    continue
                valid_snapshots[phase] = snapshot
            if valid_snapshots:
                matched.append({**race, "snapshots": valid_snapshots})
        by_race = {race["race_id"]: race for race in matched}
        day_rows, rejected = edge.examples([{**day, "races": by_race}], as_of, model_sha)
        counts.update(rejected)
        for row in day_rows:
            key = (row["race_id"], row["phase"])
            if key in seen:
                counts["duplicate_race_phase"] += 1
                continue
            seen.add(key)
            row["settled_at"] = edge.stamp(by_race[row["race_id"]]["result"]["evidence"]["obtained_at"])
            row["market"] = market.market_probabilities(row["odds"])
            rows.append(row)
            counts[row["phase"]] += 1
        coverage[path.name if path.name not in coverage else str(path)] = dict(counts)
    return rows, coverage


def metrics(rows, weight):
    projected = [{**row, "p": candidate.blend(row["p"], row["market"], weight)} for row in rows]
    scored = edge.probability_metrics(projected, 1.0)
    if scored is None:
        return None
    ranks = [
        sorted(range(120), key=lambda i: (-row["p"][i], row["combinations"][i])).index(row["winner"])
        for row in projected
    ]
    scored.update(top1=ranks.count(0) / len(ranks), top3=sum(r < 3 for r in ranks) / len(ranks))
    return scored


def fit_weight(rows):
    if len(rows) < MIN_RACES or len({r["date"] for r in rows}) < edge.MIN_TRAIN_DAYS:
        return None
    return min(MODEL_WEIGHTS, key=lambda w: sum(
        -math.log(max(w * row["p"][row["winner"]] + (1 - w) * row["market"][row["winner"]], 1e-15))
        for row in rows
    ))


def scores(rows, choices, variants):
    results = strategy.summarize(rows, choices, variants=variants)
    for name, result in results.items():
        payouts = [row["payout"] for row, flags in zip(rows, choices) if flags[name][row["winner"]]]
        top = max(payouts, default=0)
        result.update(
            skippedRaces=sum(not any(flags[name]) for flags in choices),
            hitRate=result["hits"] / result["tickets"] if result["tickets"] else None,
            top1PayoutShare=top / result["payout"] if top else None,
            roiWithoutLargestPayout=(result["payout"] - top) / result["stake"] if result["stake"] else None,
        )
    return results


def decision(result, baseline, days):
    if days < MIN_DAYS or result["evaluatedRaces"] < MIN_RACES or result["tickets"] < MIN_SETTLED:
        return ["insufficient_sample"]
    if result["roi"] < MIN_ROI:
        return ["below_roi_floor"]
    reasons = []
    if result["hits"] < MIN_HITS:
        reasons.append("insufficient_hits")
    if result["maxDailyDrawdown"] > min(MAX_DAY_END_DRAWDOWN, baseline["maxDailyDrawdown"]):
        reasons.append("drawdown")
    if result["top1PayoutShare"] > MAX_TOP1_SHARE or result["top5PayoutShare"] > MAX_TOP5_SHARE:
        reasons.append("payout_concentration")
    if result is not baseline and (baseline["roi"] is None or result["roi"] <= baseline["roi"]
                                   or result["roiWithoutLargestPayout"] <= baseline["roiWithoutLargestPayout"]):
        reasons.append("no_robust_roi_gain")
    return reasons


def period(rows, weight):
    variants = ("baseline", "cap3", "blend", "blendCap3")
    probabilities = {
        "model": metrics(rows, 1.0),
        "market": metrics(rows, 0.0),
        "previousBlend50": metrics(rows, .5),
        "fittedBlend": metrics(rows, weight) if weight is not None else None,
    }
    choices, previous = [], []
    active = variants if weight is not None else variants[:2]
    for row in rows:
        probabilities_for_choice = row["p"]
        baseline = record_choices(row, probabilities_for_choice)
        flags = {"baseline": baseline, "cap3": record_choices(row, probabilities_for_choice, 3)}
        if weight is not None:
            mixed = candidate.blend(row["p"], row["market"], weight)
            flags.update(blend=record_choices(row, mixed), blendCap3=record_choices(row, mixed, 3))
        choices.append(flags)
        previous.append(market.selections(row["p"], row["odds"]))
    days = sorted({row["date"] for row in rows})
    policies = scores(rows, choices, active)
    previous_policies = scores(rows, previous, market.VARIANTS)
    return {
        "days": days,
        "probabilities": probabilities, "policies": policies,
        "previousPolicies": previous_policies,
        "retrospectiveGateFailures": {
            name: decision(result, policies["baseline"], len(days))
            for name, result in {**previous_policies, **policies}.items()
            if name != "marketBaseline"
        },
        "previousFrozen": market.forward(rows),
        "biweeklyFrozen": candidate.forward(rows),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", required=True, type=Path)
    parser.add_argument("--receipts", required=True, type=Path)
    parser.add_argument("--reference", action="append", type=Path, default=[])
    parser.add_argument("--model-sha", required=True)
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--validation-start", required=True)
    parser.add_argument("--second-validation-start", required=True)
    args = parser.parse_args()
    start, middle = args.validation_start, args.second_validation_start
    if not start < middle < args.as_of:
        parser.error("Expected validation-start < second-validation-start < as-of")
    db = {
        path.stem: {item[0]: item[1:] for item in json.loads(path.read_text())}
        for path in args.receipts.glob("*.json")
    }
    paths = sorted(args.days.glob("*.json"))
    days = {path.stem for path in paths if path.stem < args.as_of}
    if missing := days - db.keys():
        parser.error("Missing DB receipt exports for " + ", ".join(sorted(missing)))
    rows, coverage = load_rows([*paths, *args.reference], db, args.as_of, args.model_sha)
    report = {"experiment": EXPERIMENT, "coverage": coverage, "phases": {}}
    for phase in edge.PHASES:
        cohort = [row for row in rows if row["phase"] == phase]
        training_cutoff = edge.stamp(start + "T00:00:00+09:00")
        # Even late settlements from a training race must precede the split.
        training = [row for row in cohort if row["date"] < start and row["settled_at"] < training_cutoff]
        weight = fit_weight(training)
        report["phases"][phase] = {
            "trainingRaces": len(training), "weight": weight,
            "all": period(cohort, None),
            "validation1": period([row for row in cohort if start <= row["date"] < middle], weight),
            "validation2": period([row for row in cohort if middle <= row["date"]], weight),
        }
    print(json.dumps(report, allow_nan=False, ensure_ascii=False))


if __name__ == "__main__":
    main()
