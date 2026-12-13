"""Numerical reference for the accepted rating-v1, independent of production helpers."""

def historical(orders):
    eligible = [row for row in orders if not row.get("excluded") and not row.get("cancelled")]
    reactions, deadlines, outcomes = [], [], []
    evidence = set()
    for row in eligible:
        reaction = row.get("response_minutes")
        if reaction is None and row.get("offered_at") and row.get("accepted_at"):
            reaction = (row["accepted_at"] - row["offered_at"]).total_seconds() / 60
        available = 0
        if reaction is not None and reaction >= 0:
            reactions.append(max(0.0, 100.0 - reaction * (100.0 / 30)))
            available += 1
        for key, values in (("deadline_met", deadlines), ("successful", outcomes)):
            value = row.get(key)
            if value is not None:
                values.append(100.0 * int(value))
                available += 1
        if available:
            evidence.add(row["order_id"])

    means = [sum(values) / len(values) if values else None for values in (reactions, deadlines, outcomes)]
    observed = [value for value in means if value is not None]
    neutral = len(evidence) < 2
    return {
        "score": 50.0 if neutral else round(sum(observed) / len(observed), 2),
        "is_neutral": neutral,
        "total_orders": len(eligible),
        "evidence_orders": len(evidence),
        **{key: round(value, 2) if value is not None else None
           for key, value in zip(("response_score", "deadline_score", "outcome_score"), means, strict=True)},
    }, dict(response=len(reactions), deadline=len(deadlines), outcome=len(outcomes))


def dynamic(entries):
    etas = [eta for _, _, eta in entries]
    spread = max(etas) - min(etas)
    ranked = []
    for identity, score, eta in entries:
        bonus = 20.0 if not spread else round(20.0 * (max(etas) - eta) / spread, 2)
        ranked.append(dict(contractor_id=identity, score=round(score + bonus, 2), eta=eta, bonus=bonus))
    ranked.sort(key=lambda row: (-row["score"], row["eta"], row["contractor_id"]))
    return ranked
