#!/usr/bin/env python3
"""Merge one-shot + matrix JSON into results_latest + LATEST wall-time table."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BENCH2 = ROOT / "Output" / "Bench2"


def find_one_shot_doc(*, prefer_clips: int | None) -> dict | None:
    skip = {"results_latest.json"}
    best: dict | None = None
    for path in sorted(BENCH2.glob("results_*.json"), reverse=True):
        if path.name in skip:
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if doc.get("strategy") != "one-shot":
            continue
        clips = (doc.get("input") or {}).get("clips")
        if prefer_clips and clips == prefer_clips:
            return doc
        if best is None:
            best = doc
    archive = BENCH2 / "results_one_shot.json"
    if archive.is_file():
        try:
            doc = json.loads(archive.read_text(encoding="utf-8"))
            if doc.get("strategy") == "one-shot":
                if not prefer_clips or (doc.get("input") or {}).get("clips") == prefer_clips:
                    return doc
                if best is None:
                    best = doc
        except (json.JSONDecodeError, OSError):
            pass
    return best


def find_matrix_doc() -> dict | None:
    latest = BENCH2 / "results_latest.json"
    if latest.is_file():
        doc = json.loads(latest.read_text(encoding="utf-8"))
        if doc.get("strategy") == "matrix":
            return doc
    skip = {"results_latest.json", "results_one_shot.json"}
    for path in sorted(BENCH2.glob("results_*.json"), reverse=True):
        if path.name in skip:
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if doc.get("strategy") == "matrix":
            return doc
    return None


def main() -> int:
    matrix_doc = find_matrix_doc()
    t_clips = (matrix_doc.get("input") or {}).get("clips") if matrix_doc else None
    one = find_one_shot_doc(prefer_clips=t_clips)
    if one is None:
        print("no one-shot results found", file=sys.stderr)
        return 1
    runs: list[dict] = list(one.get("runs") or [])
    if matrix_doc:
        runs.extend(matrix_doc.get("runs") or [])
    merged = {
        "bench": "bench2",
        "collected_at": matrix_doc.get("collected_at") if matrix_doc else one.get("collected_at"),
        "input": matrix_doc.get("input") if matrix_doc else one.get("input"),
        "stage": one.get("stage"),
        "strategy": "combined",
        "runs": runs,
        "dirs": one.get("dirs") or (matrix_doc or {}).get("dirs"),
    }
    if matrix_doc and matrix_doc.get("host_load"):
        merged["host_load_matrix"] = matrix_doc["host_load"]
    if one.get("host_load"):
        merged["host_load_one_shot"] = one["host_load"]

    clips = t_clips or (one.get("input") or {}).get("clips") or "?"
    cap = f"{clips} clips, staged (--skip-stage)"
    lines = [f"# Bench2 wall time ({cap})", "", "| strategy | batch | wall_s | merge/final_s |", "|----------|-------|--------|---------------|"]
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

    one_run = next((r for r in runs if r.get("strategy") == "one-shot"), None)
    tiered = [r for r in runs if r.get("strategy") == "tiered"]
    if one_run and tiered:
        ow = float(one_run.get("wall_s") or 0)
        t_walls = [float(r.get("wall_s") or 0) for r in tiered]
        t_min, t_max = min(t_walls), max(t_walls)
        lines.extend(
            [
                "",
                "## Выводы",
                "",
                f"- **Минимум wall time:** one-shot **{ow:.1f} с** — один ffmpeg concat с внутреннего staged.",
                f"- **Tiered (чанки на Kingston):** **{t_min:.0f}–{t_max:.0f} с** "
                f"(~×{t_max / ow:.0f} медленнее one-shot при тех же 30 клипах).",
                "- Узкое место tiered — не ffmpeg (~15–19 с финальный merge), а **перенос чанков на USB** "
                "(~165 с, порядка 80% wall). Размер батча 5/10/15 почти не влияет.",
                "- Для продакшена при уже staged данных выгоднее **одна склейка во внутренний кэш**, "
                "затем **один** publish на внешний диск; tiered имеет смысл только если нужны "
                "промежуточные куски на SSD до конца поездки.",
                "",
            ]
        )

    out_json = BENCH2 / "results_latest.json"
    out_json.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    footer = "См. `results_latest.json`; архив 104 клипа: `results_one_shot.json`; matrix: `results_20261227T094924Z.json`; one-shot 30: `results_20261227T100440Z.json`.\n"
    (BENCH2 / "LATEST.md").write_text("\n".join(lines) + "\n" + footer, encoding="utf-8")
    print(out_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())