"""Editable-problem baseline for benchmark-optimizer (intentionally O(N^2) scan)."""
from __future__ import annotations

from typing import Any, Dict, List


def dedup_and_index(records: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Deduplicate records by (source, key) keeping the highest (ts, seq) and group sorted by source."""
    deduped: List[Dict[str, Any]] = []
    for idx, rec in enumerate(records):
        src = str(rec["source"])
        key = str(rec["key"])
        ts = int(rec["ts"])
        val = rec["value"]

        found_pos = -1
        for pos, cur in enumerate(deduped):
            if cur["source"] == src and cur["key"] == key:
                found_pos = pos
                break

        candidate = {"source": src, "key": key, "ts": ts, "seq": idx, "value": val}
        if found_pos == -1:
            deduped.append(candidate)
        else:
            prev = deduped[found_pos]
            if (ts, idx) >= (prev["ts"], prev["seq"]):
                deduped[found_pos] = candidate

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for item in deduped:
        src = item["source"]
        grouped.setdefault(src, []).append({"key": item["key"], "ts": item["ts"], "value": item["value"]})

    for src in grouped:
        grouped[src].sort(key=lambda r: r["key"])
    return dict(sorted(grouped.items()))
