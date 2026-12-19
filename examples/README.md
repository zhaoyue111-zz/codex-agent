# Generated experiment script contract

The scheduler sets `cwd` to the immutable code snapshot and sets `LAB_DIR` to
the attempt's output directory. Generated `train.py` and `evaluate.py` must
write checkpoints, logs, curves, `analysis.json`, and `validation.json` under
`LAB_DIR`; they must not write run output into the source checkout or snapshot.
`job.json` is available in `LAB_DIR`. See the two `.example` files for the
expected path handling. They deliberately contain no training code or fabricated
metrics.
