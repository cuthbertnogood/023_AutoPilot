# Bench2 wall time (30 clips, staged (--skip-stage))

| strategy | batch | wall_s | merge/final_s |
|----------|-------|--------|---------------|
| one-shot | — | 25.794 | 25.187 |
| tiered | 5 | 200.039 | 18.554 (mini 16.558, pub chunks 164.926) |
| tiered | 10 | 200.284 | 19.107 (mini 16.543, pub chunks 164.634) |
| tiered | 15 | 205.268 | 14.791 (mini 18.578, pub chunks 171.899) |

## Выводы

- **Минимум wall time:** one-shot **25.8 с** — один ffmpeg concat с внутреннего staged.
- **Tiered (чанки на Kingston):** **200–205 с** (~×8 медленнее one-shot при тех же 30 клипах).
- Узкое место tiered — не ffmpeg (~15–19 с финальный merge), а **перенос чанков на USB** (~165 с, порядка 80% wall). Размер батча 5/10/15 почти не влияет.
- Для продакшена при уже staged данных выгоднее **одна склейка во внутренний кэш**, затем **один** publish на внешний диск; tiered имеет смысл только если нужны промежуточные куски на SSD до конца поездки.

См. `results_latest.json`; архив 104 клипа: `results_one_shot.json`; matrix: `results_20261227T094924Z.json`; one-shot 30: `results_20261227T100440Z.json`.
