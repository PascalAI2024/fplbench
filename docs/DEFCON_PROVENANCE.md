# DefCon head provenance

**Status:** on `main`, and summarised on the [live board](https://huggingface.co/spaces/x0me/fplbench-board). The current DefCon model files were not changed. `DEFCON_CLEAN_HOLDOUT = False` in `fplbench/train.py` records that this head is not a clean holdout.

**Finding from the verification report:** the DefCon head trains on 2025-26 GW <= 28, so
it is not a clean holdout.

## What is true in the code and data

- `DEFCON_SEASON = "2025-26"`, `DEFCON_TRAIN_GW_MAX = 28`.
- The holdout-scoring head trains on 2025-26 GW <= 28. `pred_defcon` on
  `outputs/predictions/val_2025-26.csv` GW <= 28 is **in-sample**. Reported DefCon metrics
  (`defcon_auc`, logloss, Brier) use GW > 28 only, which is a time-split holdout.
- The live artifact `outputs/models/defcon.joblib` is refit on **all** labelled
  2025-26 gameweeks. It is not a clean holdout for anything in 2025-26.
- `DEFCON_CLEAN_HOLDOUT = False` in `fplbench/train.py` records this.

## Why "retrain through 2024-25 only" is not possible

DefCon labels do not exist before 2025-26. In `data/processed/panel.parquet`,
`defensive_contribution`, `tackles`, `recoveries`, and `clearances_blocks_interceptions`
are empty for 2021-22..2024-25, and `defcon_hit` has **0 positives** in those seasons
(2,809 / 2,791 / 3,413 / 2,869 rows, all 0). A head trained through 2024-25 would have
no positive class. So **no new retrain artifact was created and none was run.**
The current `defcon.joblib` and `defcon_calibrator.joblib` are untouched.

## What a clean DefCon evaluation looks like instead

1. Keep reporting GW > 28 of 2025-26 as the time-split holdout, labelled as such.
2. Treat live 2026-27 gameweeks as the first untouched DefCon data: freeze
   `pred_defcon` before each deadline (already in the `gw*_2026-27.csv` boards) and score
   after FPL data-check.
3. Optional, if Pascal wants an extra comparison artifact: a head trained on 2025-26
   GW <= 28 only, saved under a new name, e.g. in a Python shell from the repo root:
   `from fplbench.train import _defcon_train_xy, _fit_classifier; ...; joblib.dump(model, "outputs/models/defcon_gw28_holdout_head.joblib")`
   (CPU, seconds). This is **not run** and **not** a "through 2024-25" retrain.
