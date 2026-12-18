"""Deterministic, domain-neutral experiment and cross-experiment analysis."""

import statistics


def summarize(data, spec, metric, direction):
    curve = data.get("curve", [])
    result = {"metric": metric, "direction": direction, "evidence": []}
    if not curve:
        return result | {"curve_complete": False}
    ordered = sorted(curve, key=lambda row: row["step"])
    values = [row[metric] for row in ordered]
    choose = max if direction == "max" else min
    best = choose(ordered, key=lambda row: row[metric])
    post = choose(ordered[1:], key=lambda row: row[metric]) if len(ordered) > 1 else None
    initial, final = ordered[0], ordered[-1]
    planned = spec.get("params", {}).get("training_budget")
    actual = data.get("actual_budget", {}).get("optimizer_steps")
    return result | {
        "curve_complete": True,
        "initial": initial,
        "best": best,
        "post_initialization_peak": post,
        "final": final,
        "training_delta": final[metric] - initial[metric],
        "stability_std": statistics.pstdev(values) if len(values) > 1 else 0,
        "best_at_initialization": best["step"] == initial["step"],
        "early_peak": best["step"] < final["step"],
        "planned_steps": planned,
        "actual_steps": actual,
        "budget_complete": planned is None or actual is not None and actual >= planned,
    }


def compare_rows(left, right):
    def latest(row):
        attempts = row.get("attempts", [])
        return attempts[-1].get("result", {}) if attempts else {}

    a, b = latest(left), latest(right)
    ad = a.get("research_review", {}).get("data", {})
    bd = b.get("research_review", {}).get("data", {})
    ac, bc = ad.get("actual_config", {}), bd.get("actual_config", {})
    ab, bb = ad.get("actual_budget", {}), bd.get("actual_budget", {})
    metric_a = ac.get("metric_definition")
    metric_b = bc.get("metric_definition")
    params_a, params_b = left.get("params", {}), right.get("params", {})
    training_keys = ("learning_rate", "batch_size", "optimizer", "epochs", "training_budget", "scheduler")
    checks = {
        "dataset_split_same": left.get("dataset_split_hash") == right.get("dataset_split_hash"),
        "initialization_same": left.get("initialization_hash") == right.get("initialization_hash"),
        "seed_same": left.get("seed") == right.get("seed"),
        "code_revision_same": left.get("code_revision") == right.get("code_revision"),
        "metric_definition_same": bool(metric_a and metric_b and metric_a == metric_b),
        **{
            f"{key}_same": params_a.get(key, ac.get(key)) == params_b.get(key, bc.get(key))
            and params_a.get(key, ac.get(key)) is not None
            for key in training_keys
        },
        "planned_budget_same": params_a.get("training_budget", ac.get("training_budget")) == params_b.get("training_budget", bc.get("training_budget")),
        "actual_steps_same": ab.get("optimizer_steps") == bb.get("optimizer_steps"),
    }
    curves = [ad.get("curve", []), bd.get("curve", [])]
    common = sorted(set(x.get("step") for x in curves[0]) & set(x.get("step") for x in curves[1]))
    confounders = [key for key, okay in checks.items() if not okay]
    return {
        "left": left.get("experiment_id"),
        "right": right.get("experiment_id"),
        "checks": checks,
        "common_steps": common,
        "final_iteration_comparable": checks["actual_steps_same"] and checks["planned_budget_same"],
        "confounders": confounders,
        "warning": None if not confounders else "Do not infer superiority from unequal or confounded final iterations.",
    }


def shared_anomalies(reviews):
    usable = [r for r in reviews if r.get("summary", {}).get("curve_complete")]
    anomalies = []
    if len(usable) > 1 and all(r["summary"].get("best_at_initialization") for r in usable):
        anomalies.append({
            "fact": "all experiments peak at common initialization",
            "evidence": [r.get("evidence") for r in usable],
            "possible_causes": ["optimizer/scheduler reset", "objective or pseudo-label shift", "ineffective reference gradients", "shared code defect"],
            "missing_evidence": ["optimizer state", "learning-rate trace", "branch gradient norms", "prediction-volume trace"],
            "minimum_diagnostic": "Compare initialization and first updates using the same validation definition; inspect LR, optimizer state and branch gradients.",
            "supplement_required": False,
        })
    if len(usable) > 1:
        common = set.intersection(*(set(r.get("facts", [])) for r in usable))
        for fact in sorted(common - {"post-initialization training brought no gain"}):
            anomalies.append({
                "fact": fact,
                "evidence": [r.get("evidence") for r in usable],
                "possible_causes": ["shared training implementation", "shared data or initialization", "shared evaluation path"],
                "missing_evidence": ["actual config", "per-step diagnostics", "data split manifest"],
                "minimum_diagnostic": "Compare configuration and diagnostic evidence across affected experiments before changing a method-specific variable.",
                "supplement_required": False,
            })
        prediction_hashes = [
            r.get("data", {}).get("diagnostics", {}).get("predictions_sha256")
            for r in usable
        ]
        if prediction_hashes[0] and len(set(prediction_hashes)) == 1:
            anomalies.append({
                "fact": "different methods reported the same prediction hash",
                "evidence": [r.get("evidence") for r in usable],
                "possible_causes": ["shared checkpoint selection", "shared evaluation input", "prediction cache reuse"],
                "missing_evidence": ["per-experiment prediction manifest", "checkpoint hashes", "cache keys"],
                "minimum_diagnostic": "Recompute validation predictions for each selected checkpoint and compare prediction hashes and cache dependencies.",
                "supplement_required": False,
            })
    return anomalies


def ablation_contrasts(rows):
    """Find comparisons that share seed, data split, init and non-method params."""
    result = []
    for index, left in enumerate(rows):
        for right in rows[index + 1 :]:
            if not left.get("experiment_id") or not right.get("experiment_id"):
                continue
            same = {
                "seed": left.get("seed") == right.get("seed"),
                "dataset_split_hash": left.get("dataset_split_hash") == right.get("dataset_split_hash"),
                "initialization_hash": left.get("initialization_hash") == right.get("initialization_hash"),
                "code_revision": left.get("code_revision") == right.get("code_revision"),
            }
            params_a, params_b = left.get("params", {}), right.get("params", {})
            excluded = {"method", "variant", "modules", "ablation"}
            shared_params = {
                key: [params_a.get(key), params_b.get(key)]
                for key in sorted(set(params_a) & set(params_b))
                if key not in excluded
            }
            result.append({
                "left": left["experiment_id"],
                "right": right["experiment_id"],
                "same": same,
                "shared_parameters": shared_params,
                "controlled": all(same.values()) and all(a == b for a, b in shared_params.values()),
                "difference": {"method": [left.get("method"), right.get("method")]},
            })
    return result
