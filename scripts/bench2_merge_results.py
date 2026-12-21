#!/usr/bin/env python3
"""Merge one-shot + matrix JSON into results_latest + LATEST wall-time table."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BENCH2 = ROOT / "Output" / "Bench2"


def main() -> int:
    one_path = BENCH2 / "results_one_shot.json"
    matrix_path = BENCH2 / "results_latest.json"
    if not one_path.is_file():
        print(f"missing {one_path}", file=sys.stderr)
        return 1
    one = json.loads(one_path.read_text(encoding="utf-8"))
    runs: list[dict] = list(one.get("runs") or [])
    matrix_doc: dict | None = None
    if matrix_path.is_file():
        matrix_doc = json.loads(matrix_path.read_text(encoding="utf-8"))
        if matrix_doc.get("strategy") == "matrix":
            runs.extend(matrix_doc.get("runs") or [])
    merged = {
        "bench": "bench2",
        "collected_at": one.get("collected_at"),
        "input": one.get("input"),
        "stage": one.get("stage"),
        "strategy": "combined",
        "runs": runs,
        "dirs": one.get("dirs"),
    }
    if matrix_doc and matrix_doc.get("host_load"):
        merged["host_load_matrix"] = matrix_doc["host_load"]

    lines = ["# Bench2 wall time (104 clips, staged)", "", "| strategy | batch | wall_s | merge/final_s |", "|----------|-------|--------|---------------|"]
    for r in runs:
        if r.get("strategy") == "one-shot":
            lines.append(
                f"| one-shot | — | {r.get('wall_s')} | {r.get('final_merge_s')} |"
            )
        elif r.get("strategy") == "tiered":
            ps = r.get("phases_s") or {}
            lines.append(
                f"| tiered | {r.get('batch_size')} | {r.get('wall_s')} | "
                f"{ps.get('final_merge_s')} (mini {ps.get('mini_merge_s')}, pub chunks {ps.get('chunk_publish_s')}) |"
            )

    out_json = BENCH2 / "results_latest.json"
    out_json.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    (BENCH2 / "LATEST.md").write_text("\n".join(lines) + "\n\nСм. `results_latest.json`, бэкап one-shot: `results_one_shot.json`.\n", encoding="utf-8")
    print(out_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())