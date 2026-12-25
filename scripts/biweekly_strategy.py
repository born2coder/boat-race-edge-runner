"""Fixed t15 research arms, evaluated only from frozen, acknowledged decisions."""
from scripts import calibration_strategy as strategy
from scripts import market_strategy as market

EXPERIMENT = "market-t15-blend75-20261225-v1"
FIRST_RACE_DATE = "2026-12-26"
PHASE = "t15"
MODEL_WEIGHT = .75
VARIANTS = ("baseline", "blend75")


def blend(model, implied, weight):
    return [weight * p + (1 - weight) * q for p, q in zip(model, implied)]


def eligible(raw, probabilities, odds):
    return [
        raw_p >= market.RULES["minimumRawProbability"]
        and p * market.RULES["coefficient"] * opening >= market.RULES["minimumEV"]
        for raw_p, p, opening in zip(raw, probabilities, odds)
    ]


def selections(raw, odds):
    mixed = blend(raw, market.market_probabilities(odds), MODEL_WEIGHT)
    return {"baseline": eligible(raw, raw, odds), "blend75": eligible(raw, mixed, odds)}


def forward(rows):
    relevant = [r for r in rows if r["date"] >= FIRST_RACE_DATE and r["phase"] == PHASE]
    complete = []
    for row in relevant:
        decisions = row["shadow"].get("biweeklyDecisions")
        if isinstance(decisions, dict) and all(
            isinstance(decisions.get(arm), list)
            and len(decisions[arm]) == 120
            and all(isinstance(flag, bool) for flag in decisions[arm])
            for arm in VARIANTS
        ):
            complete.append(row)
    return strategy.frozen_forward(
        complete, VARIANTS, EXPERIMENT, "biweeklyExperimentId", "biweeklyDecisions"
    )[PHASE]
