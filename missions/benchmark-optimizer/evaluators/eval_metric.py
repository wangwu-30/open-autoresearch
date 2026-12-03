#!/usr/bin/env python3
"""Frozen deterministic evaluator + holdout verifier for benchmark-optimizer."""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List

sys.dont_write_bytecode = True


def _load_fn(module_path: Path, name: str) -> Callable[[List[Dict[str, Any]]], Dict[str, Any]]:
    spec = importlib.util.spec_from_file_location(name, str(module_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load module from {module_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fn = getattr(mod, "dedup_and_index", None)
    if not callable(fn):
        raise AttributeError(f"{module_path} must define callable dedup_and_index(records)")
    return fn


def _build_dataset(n_records: int, n_keys: int, *, seed_offset: int = 0) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for i in range(n_records):
        src_idx = (i + seed_offset) % 7
        key_idx = (i * 17 + seed_offset) % n_keys
        ts = ((i * 31 + seed_offset) % 500) + (i // n_keys) * 10
        rows.append(
            {
                "source": f"src-{src_idx}",
                "key": f"k-{key_idx:04d}",
                "ts": ts,
                "value": f"v-{i}-{seed_offset}",
            }
        )
    return rows


def _holdout_cases() -> List[List[Dict[str, Any]]]:
    return [
        [],
        [{"source": "alpha", "key": "", "ts": 0, "value": None}],
        [
            {"source": "s1", "key": "a", "ts": 10, "value": "first"},
            {"source": "s1", "key": "a", "ts": 10, "value": "second-tie"},
            {"source": "s1", "key": "a", "ts": 5, "value": "older"},
            {"source": "s2", "key": "中文", "ts": 1, "value": 42},
        ],
        _build_dataset(450, 120, seed_offset=99),
    ]


def evaluate_candidate(artifact_dir: Path) -> Dict[str, Any]:
    artifact_dir = Path(artifact_dir)
    baseline_path = Path(__file__).resolve().parent.parent / "target_baseline.py"
    candidate_path = artifact_dir / "target.py"

    if not candidate_path.is_file():
        return {"passed": False, "holdout_passed": False, "errors": ["Missing artifact target.py"]}

    baseline_fn = _load_fn(baseline_path, "bench_baseline")
    try:
        cand_fn = _load_fn(candidate_path, "bench_candidate")
    except Exception as exc:
        return {"passed": False, "holdout_passed": False, "errors": [f"Failed loading target.py: {exc}"]}

    dev_data = _build_dataset(1800, 900, seed_offset=1)
    expected_dev = baseline_fn(dev_data)
    actual_dev = cand_fn(dev_data)
    if actual_dev != expected_dev:
        return {"passed": False, "holdout_passed": False, "errors": ["Dev correctness mismatch"]}

    for idx, case in enumerate(_holdout_cases()):
        if cand_fn(case) != baseline_fn(case):
            return {"passed": False, "holdout_passed": False, "errors": [f"Holdout case {idx} mismatch"]}

    bench_data = _build_dataset(3000, 1500, seed_offset=7)
    repeats = 3

    t0 = time.perf_counter()
    for _ in range(repeats):
        baseline_fn(bench_data)
    base_sec = max(time.perf_counter() - t0, 1e-9)

    t1 = time.perf_counter()
    for _ in range(repeats):
        cand_fn(bench_data)
    cand_sec = max(time.perf_counter() - t1, 1e-9)

    base_ops = (len(bench_data) * repeats) / base_sec
    cand_ops = (len(bench_data) * repeats) / cand_sec
    ratio = cand_ops / base_ops
    improved = ratio > 1.05

    return {
        "passed": improved,
        "holdout_passed": True,
        "metric_name": "score_ops_per_sec",
        "baseline_score": round(base_ops, 2),
        "candidate_score": round(cand_ops, 2),
        "improvement_ratio": round(ratio, 3),
        "errors": [] if improved else [f"Candidate did not beat baseline significantly (ratio={ratio:.3f})"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate benchmark-optimizer target.py")
    parser.add_argument("--artifact-dir", type=Path, required=True)
    args = parser.parse_args()

    res = evaluate_candidate(args.artifact_dir)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
