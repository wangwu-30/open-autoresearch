# Mission: `benchmark-optimizer`

Optimize a self-contained target module against a frozen evaluator (`evaluators/eval_metric.py`) with both a deterministic dev check and a sealed holdout correctness suite.

## Rules

1. **Frozen Evaluator**: Never modify `missions/benchmark-optimizer/evaluators/eval_metric.py`.
2. **Candidate Deliverable (`artifact_dir`)**:
   - Write your improved implementation to `target.py` exposing `dedup_and_index(records: list[dict]) -> dict`.
   - Optionally include `notes.md` describing the algorithmic change.
3. **Acceptance Criteria**:
   - Must match the baseline's exact output on **both** dev cases and sealed holdout cases.
   - Must achieve strictly higher `score_ops_per_sec` than `target_baseline.py` (`improvement_ratio > 1.0`).
4. **Dead Ends**: If an optimization attempt breaks holdout correctness or fails to beat the baseline, record a `dead_end_recorded` fact so subsequent contributors do not repeat the same attempt.
