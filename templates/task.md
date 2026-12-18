# Research task template

Task type: research (benchmark / optimization are also supported).
Hypothesis IDs and falsifiable predictions: fill before dispatch.
Experiment matrix: explicit method, variant, seed, fixed validation split and initialization hash.
Metric: task-defined name, direction, aggregation rule and units.
Budget: planned optimizer updates, learning rate, data budget and supplementary budget.
Required evidence: full curves, validation metrics, actual configuration and budget,
per-sample or region diagnostics when relevant, ablations and failure analysis.
Completion: matrix + evaluation + ablation + failure analysis + hypothesis decisions
+ final report + whitelist export. Negative and inconclusive outcomes are valid.
Never use independent test results for adaptive decisions. Compare matched budgets.
