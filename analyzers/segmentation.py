"""Medical segmentation adapter. Core scheduling contains no Dice semantics."""

import statistics


METRICS = ("Dice", "mIoU", "HD95", "ASD", "Precision", "Recall", "FP", "FN", "foreground_voxels")


def analyze(data):
    samples = data.get("sample_metrics", [])
    allowed = [row for row in samples if row.get("split") in ("train", "validation")]
    test = [row for row in samples if row.get("split") == "test"]
    aggregates = {}
    for metric in METRICS:
        values = [row[metric] for row in allowed if isinstance(row.get(metric), (int, float))]
        if values:
            aggregates[metric] = {"mean": statistics.fmean(values), "count": len(values)}
    empty = sum(row.get("foreground_voxels") == 0 for row in allowed)
    groups = {}
    for key in ("quality_group", "lesion_size_group", "region"):
        for value in sorted({row.get(key) for row in allowed if row.get(key) is not None}):
            rows = [row for row in allowed if row.get(key) == value]
            groups[f"{key}:{value}"] = {
                metric: statistics.fmean([r[metric] for r in rows if isinstance(r.get(metric), (int, float))])
                for metric in METRICS
                if any(isinstance(r.get(metric), (int, float)) for r in rows)
            }
    paired = {}
    for metric in ("Dice", "mIoU", "HD95", "ASD", "Precision", "Recall", "foreground_voxels"):
        before = f"initial_{metric}"
        after = f"best_{metric}"
        pairs = [row[after] - row[before] for row in allowed if isinstance(row.get(after), (int, float)) and isinstance(row.get(before), (int, float))]
        if pairs:
            paired[metric] = {"mean_change": statistics.fmean(pairs), "improved": sum(v > 0 for v in pairs), "decreased": sum(v < 0 for v in pairs), "count": len(pairs)}
    low_quality = [row for row in allowed if row.get("quality_group") in ("low", "low_quality")]
    high_quality = [row for row in allowed if row.get("quality_group") in ("high", "high_quality")]
    quality_effect = {}
    for metric in ("Dice", "mIoU", "Precision", "Recall"):
        lows = [row[f"best_{metric}"] - row[f"initial_{metric}"] for row in low_quality if isinstance(row.get(f"best_{metric}"), (int, float)) and isinstance(row.get(f"initial_{metric}"), (int, float))]
        highs = [row[f"best_{metric}"] - row[f"initial_{metric}"] for row in high_quality if isinstance(row.get(f"best_{metric}"), (int, float)) and isinstance(row.get(f"initial_{metric}"), (int, float))]
        if lows or highs:
            quality_effect[metric] = {"low_quality_mean_change": statistics.fmean(lows) if lows else None, "high_quality_mean_change": statistics.fmean(highs) if highs else None}
    diagnostics = data.get("diagnostics", {})
    facts = []
    for row in allowed:
        if (
            isinstance(row.get("initial_foreground_voxels"), (int, float))
            and isinstance(row.get("best_foreground_voxels"), (int, float))
            and isinstance(row.get("initial_Dice"), (int, float))
            and isinstance(row.get("best_Dice"), (int, float))
            and row["best_foreground_voxels"] > row["initial_foreground_voxels"]
            and row["best_Dice"] < row["initial_Dice"]
        ):
            facts.append("prediction foreground expanded while Dice declined")
            break
        if (
            all(isinstance(row.get(f"{phase}_{metric}"), (int, float)) for phase, metric in (("initial", "Precision"), ("best", "Precision"), ("initial", "Recall"), ("best", "Recall"), ("initial", "foreground_voxels"), ("best", "foreground_voxels")))
            and row["best_Precision"] < row["initial_Precision"]
            and row["best_Recall"] > row["initial_Recall"]
            and row["best_foreground_voxels"] > row["initial_foreground_voxels"]
        ):
            facts.append("precision declined while recall and predicted foreground increased")
            break
    coverage = diagnostics.get("supervision_coverage")
    if isinstance(coverage, dict):
        before, after = coverage.get("before"), coverage.get("after")
        if isinstance(before, (int, float)) and isinstance(after, (int, float)) and after <= before:
            facts.append("added supervision did not increase effective coverage")
    gradients = diagnostics.get("branch_gradient_norms")
    if isinstance(gradients, dict) and gradients.get("loss", 0) > 0 and gradients.get("total", 0) < 1e-10:
        facts.append("loss is nonzero while branch gradient norm is near zero")
    return {
        "adapter": "segmentation",
        "selection_information": "train_and_validation_only",
        "test_rows_excluded_from_decisions": len(test),
        "aggregates": aggregates,
        "empty_prediction_cases": empty,
        "groups": groups,
        "paired_initial_to_best_change": paired,
        "low_quality_vs_high_quality_change": quality_effect,
        "supervision_coverage": diagnostics.get("supervision_coverage"),
        "branch_gradient_norms": diagnostics.get("branch_gradient_norms"),
        "reference_complementarity": diagnostics.get("reference_complementarity"),
        "facts": facts,
    }
