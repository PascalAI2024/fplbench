# Points-head selection protocol (draft)

**Status:** documentation of the local draft protocol, on branch `docs/gw13-board-text-holdout-notes-20261201`. Not merged to main. Not on Hugging Face. The lock JSON, selection scripts, and `train.evaluate()` wiring remain on the local draft branch `draft/fpl-holdout-gw13-20261201` and are not included in this documentation-only push.

## Problem

`train.evaluate()` used to publish `pred_points_decomposed` when its MAE **on the
2025-26 holdout** was at most 0.980. 2025-26 was therefore both the selection set and
the reported holdout, so the published **0.8764** is optimistic (the raw head scored
0.9734 on the same rows). That legacy result is kept, labelled, in
`outputs/selection/legacy_2025-26_selection_NOT_CLEAN.json`.

## New protocol

1. Candidates: `pred_points_decomposed`, raw `pred_points`.
2. Selection data: **2021-22 .. 2024-25 only.** 2025-26 rows are never loaded
   (`pd.read_parquet(..., filters=[season in ...])` plus an assertion).
3. Walk-forward folds 2022-23, 2023-24, 2024-25: fit minutes + points heads (same
   LightGBM params as `train.py`) on strictly earlier selection seasons, score the next.
4. Rule (fixed in `fplbench/selection.py` before any 2025-26 scoring): choose
   decomposed iff pooled MAE is strictly lower **and** it wins >= 2 of 3 folds; else raw.
5. The result is written to `outputs/selection/points_head_lock.json` with a self-hash.
   `train.evaluate()` reads it; the legacy 0.980 rule only runs if no lock exists.
6. `scripts/score_holdout_once.py` scores 2025-26 once with the locked head from the
   saved predictions and writes `outputs/selection/holdout_2025-26_receipt.json`. It
   refuses to run without a verified lock or a second time.

Run: `python scripts/lock_points_selection.py --panel data/processed/panel.parquet`
(CPU only, about 12 s). The lock is immutable (the script refuses to overwrite it).

## Result of the lock

Decomposed won all three folds (MAE decomposed vs raw): 2022-23 0.9437 vs 1.0569,
2023-24 0.8560 vs 0.9768, 2024-25 0.9530 vs 1.0679; pooled 0.9157 vs 1.0321.
Winner: `pred_points_decomposed`.

## Honest limits

- 2025-26 was already known to Pascal and to whoever wrote this protocol (decomposed
  0.8764 vs raw 0.9734). The lock was computed mechanically without loading 2025-26, but
  nobody can un-know that result. The score recorded in the receipt is a post-lock
  re-score of the same saved predictions, numerically identical to the old figure. Treat
  it as "selection no longer leaks", **not** "untouched season".
- The only untouched holdout is **live 2026-27** scoring (frozen forecasts, scored after
  FPL data-check), which the board already tracks.
- `apply_quantile_models` still tunes the p10/p90 coverage shift on 2025-26 labels
  (current shift is 0.0) and the DefCon calibrator is chosen against 2025-26 GW>28.
  Those are the same class of issue and are not changed here.
- `predict.py` hard-codes decomposed points for the live board. If a future lock chose
  raw, `predict.py` would need to follow it.
