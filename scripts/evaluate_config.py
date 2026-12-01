alternatives = {
    "SingleHost-Compose": {"k1_p95_s": 2.4, "k2_reliability": 74.0, "k3_complexity": 3.0},
    "WorkerSplit-Compose": {"k1_p95_s": 1.6, "k2_reliability": 88.0, "k3_complexity": 5.0},
    "MultiNode-ManagedDB": {"k1_p95_s": 1.4, "k2_reliability": 95.0, "k3_complexity": 9.0},
}

directions = {
    "k1_p95_s": "min",
    "k2_reliability": "max",
    "k3_complexity": "min",
}

weight_sets = {
    "Weights_1_Simplicity": {"k1_p95_s": 0.25, "k2_reliability": 0.25, "k3_complexity": 0.50},
    "Weights_2_Reliability_Latency": {"k1_p95_s": 0.40, "k2_reliability": 0.45, "k3_complexity": 0.15},
}

norm_losses = {alt: {} for alt in alternatives}
for criterion, opt in directions.items():
    values = [alternatives[a][criterion] for a in alternatives]
    v_min, v_max = min(values), max(values)
    span = v_max - v_min
    for alt in alternatives:
        val = alternatives[alt][criterion]
        if span == 0:
            norm_losses[alt][criterion] = 0.0
        elif opt == "min":
            norm_losses[alt][criterion] = (val - v_min) / span
        else:
            norm_losses[alt][criterion] = (v_max - val) / span

for label, w in weight_sets.items():
    assert abs(sum(w.values()) - 1.0) < 1e-9
    scores = {
        alt: round(sum(w[c] * norm_losses[alt][c] for c in directions), 3)
        for alt in alternatives
    }
    min_score = min(scores.values())
    winners = [alt for alt, sc in scores.items() if sc == min_score]
    print(f"{label}: scores={scores}, best={winners}")