#!/usr/bin/env python3
"""Build an SD card map: clips → trips, counts, sizes → JSON + HTML.

Visual style follows 70mai_project dashboard filemap (bm-grid squares).
Trip = contiguous seq run (same rule as concat_normal_run.py).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

CLIP_RE = re.compile(
    r"^(?P<mode>NO|EV|PA|LA)"
    r"(?P<date>\d{8})-(?P<time>\d{6})-"
    r"(?P<seq>\d+)(?P<cam>[FB])\.MP4$",
    re.IGNORECASE,
)

RECORD_TYPES = ("Normal", "Event", "Parking", "Lapse")
CAMERAS = ("Front", "Back")
MODE_TO_TYPE = {"NO": "Normal", "EV": "Event", "PA": "Parking", "LA": "Lapse"}


@dataclass(frozen=True)
class Clip:
    name: str
    seq: int
    start_key: str
    size: int
    cam: str
    record_type: str


def parse_clip(path: Path) -> Clip | None:
    m = CLIP_RE.match(path.name)
    if not m:
        return None
    return Clip(
        name=path.name,
        seq=int(m.group("seq")),
        start_key=m.group("date") + m.group("time"),
        size=path.stat().st_size,
        cam="Front" if m.group("cam").upper() == "F" else "Back",
        record_type=MODE_TO_TYPE[m.group("mode").upper()],
    )


def list_clips(folder: Path) -> list[Clip]:
    if not folder.is_dir():
        return []
    clips: list[Clip] = []
    for p in folder.iterdir():
        if not p.is_file():
            continue
        c = parse_clip(p)
        if c:
            clips.append(c)
    clips.sort(key=lambda c: (c.seq, c.start_key, c.name))
    return clips


def contiguous_runs(clips: list[Clip]) -> list[list[Clip]]:
    if not clips:
        return []
    runs: list[list[Clip]] = [[clips[0]]]
    for c in clips[1:]:
        if c.seq == runs[-1][-1].seq + 1:
            runs[-1].append(c)
        else:
            runs.append([c])
    return runs


def fmt_bytes(n: int) -> str:
    x = float(n)
    for unit, div in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if x >= div:
            return f"{x / div:.1f} {unit}"
    return f"{n} B"


def fmt_duration(clip_count: int) -> str:
    # Each Normal/Event/Parking clip ≈ 1 minute wall time.
    mins = clip_count
    h, m = divmod(mins, 60)
    if h:
        return f"{h}h {m:02d}m"
    return f"{m} мин"


def parse_start(key: str) -> str:
    # YYYYMMDDHHMMSS → "2026-12-04 20:02:22"
    return f"{key[0:4]}-{key[4:6]}-{key[6:8]} {key[8:10]}:{key[10:12]}:{key[12:14]}"


def build_camera_payload(record_type: str, camera: str, clips: list[Clip]) -> dict:
    runs = contiguous_runs(clips)
    trips = []
    blocks = []
    for i, run in enumerate(runs):
        bytes_sum = sum(c.size for c in run)
        trip = {
            "index": i,
            "clips": len(run),
            "bytes": bytes_sum,
            "size": fmt_bytes(bytes_sum),
            "duration": fmt_duration(len(run)),
            "seq_first": run[0].seq,
            "seq_last": run[-1].seq,
            "start": parse_start(run[0].start_key),
            "end": parse_start(run[-1].start_key),
            "first": run[0].name,
            "last": run[-1].name,
        }
        trips.append(trip)
        for c in run:
            blocks.append(
                {
                    "n": c.name,
                    "s": fmt_bytes(c.size),
                    "b": c.size,
                    "t": i,
                    "seq": c.seq,
                }
            )
    total_bytes = sum(c.size for c in clips)
    return {
        "record_type": record_type,
        "camera": camera,
        "count": len(clips),
        "bytes": total_bytes,
        "size": fmt_bytes(total_bytes),
        "trip_count": len(runs),
        "avg_clip_bytes": int(total_bytes / len(clips)) if clips else 0,
        "avg_clip": fmt_bytes(int(total_bytes / len(clips))) if clips else "—",
        "trips": trips,
        "blocks": blocks,
    }


def pair_trips(front: dict, back: dict) -> list[dict]:
    """Align Front/Back trips by index (same seq runs on this card)."""
    n = max(len(front["trips"]), len(back["trips"]))
    paired = []
    for i in range(n):
        ft = front["trips"][i] if i < len(front["trips"]) else None
        bt = back["trips"][i] if i < len(back["trips"]) else None
        f_clips = ft["clips"] if ft else 0
        b_clips = bt["clips"] if bt else 0
        f_bytes = ft["bytes"] if ft else 0
        b_bytes = bt["bytes"] if bt else 0
        clips = max(f_clips, b_clips)
        copy_bytes = f_bytes + b_bytes
        paired.append(
            {
                "index": i,
                "clips": clips,
                "duration": fmt_duration(clips),
                "front_clips": f_clips,
                "back_clips": b_clips,
                "front_bytes": f_bytes,
                "back_bytes": b_bytes,
                "front_size": fmt_bytes(f_bytes) if ft else "—",
                "back_size": fmt_bytes(b_bytes) if bt else "—",
                "copy_bytes": copy_bytes,
                "copy_size": fmt_bytes(copy_bytes),
                "start": (ft or bt or {}).get("start", ""),
                "end": (ft or bt or {}).get("end", ""),
                "seq_first": (ft or bt or {}).get("seq_first"),
                "seq_last": (ft or bt or {}).get("seq_last"),
                "matched": bool(ft and bt and f_clips == b_clips),
            }
        )
    return paired


def build_payload(mount: Path) -> dict:
    groups = []
    by_type: dict[str, dict] = {}
    total_clips = 0
    total_bytes = 0

    for record_type in RECORD_TYPES:
        cams = {}
        for camera in CAMERAS:
            clips = list_clips(mount / record_type / camera)
            payload = build_camera_payload(record_type, camera, clips)
            cams[camera] = payload
            if payload["count"]:
                groups.append(payload)
                total_clips += payload["count"]
                total_bytes += payload["bytes"]
        paired = pair_trips(cams["Front"], cams["Back"])
        by_type[record_type] = {
            "Front": {
                k: cams["Front"][k]
                for k in (
                    "count",
                    "bytes",
                    "size",
                    "trip_count",
                    "avg_clip",
                    "avg_clip_bytes",
                )
            },
            "Back": {
                k: cams["Back"][k]
                for k in (
                    "count",
                    "bytes",
                    "size",
                    "trip_count",
                    "avg_clip",
                    "avg_clip_bytes",
                )
            },
            "trips": paired,
            "trip_count": len(paired),
            "copy_bytes": sum(t["copy_bytes"] for t in paired),
            "copy_size": fmt_bytes(sum(t["copy_bytes"] for t in paired)),
        }

    return {
        "collected_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mount": str(mount),
        "total_clips": total_clips,
        "total_bytes": total_bytes,
        "total_size": fmt_bytes(total_bytes),
        "note": (
            "Поездка = contiguous seq (n, n+1, …). "
            "copy_size = Front+Back без перекодирования (−c copy)."
        ),
        "by_type": by_type,
        "groups": [
            {
                "record_type": g["record_type"],
                "camera": g["camera"],
                "count": g["count"],
                "size": g["size"],
                "trip_count": g["trip_count"],
                "blocks": g["blocks"],
            }
            for g in groups
        ],
    }


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Карта SD — 70mai A810</title>
<style>
  :root {
    --bg: #0f1419;
    --panel: #1a2332;
    --muted: #8b9bb4;
    --text: #e7ecf3;
    --line: #243044;
    --accent: #5dade2;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 1.25rem 1.5rem 3rem;
    font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.45;
  }
  h1 { margin: 0 0 .25rem; font-size: 1.45rem; }
  h2 { margin: 1.5rem 0 .6rem; font-size: 1.05rem; color: var(--text); }
  .sub { color: var(--muted); font-size: .85rem; margin-bottom: 1rem; }
  .cards {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
    gap: .75rem; margin-bottom: 1rem;
  }
  .card {
    background: var(--panel); border-radius: 8px; padding: .75rem 1rem;
  }
  .card .k { color: var(--muted); font-size: .78rem; }
  .card .v { font-size: 1.15rem; font-weight: 650; margin-top: .15rem; }
  .note {
    background: #15202b; border-left: 3px solid var(--accent);
    padding: .55rem .8rem; font-size: .82rem; color: #c5d0de; margin: .75rem 0 1.25rem;
  }
  table { width: 100%; border-collapse: collapse; font-size: .82rem; margin: .4rem 0 1rem; }
  th, td { text-align: left; padding: .35rem .5rem; border-bottom: 1px solid var(--line); }
  th { color: var(--muted); font-weight: 600; }
  td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
  tr.mismatch td { color: #f5b041; }
  .section {
    background: var(--panel); border-radius: 10px; padding: .9rem 1rem 1rem;
    margin-bottom: 1rem;
  }
  .section-head {
    display: flex; flex-wrap: wrap; gap: .5rem 1rem; align-items: baseline;
    margin-bottom: .55rem;
  }
  .section-head .title { font-weight: 650; }
  .section-head .meta { color: var(--muted); font-size: .8rem; }
  .bm-group { margin-bottom: .75rem; }
  .bm-head { font-size: .78rem; color: var(--muted); margin-bottom: .25rem; }
  .bm-grid { display: flex; flex-wrap: wrap; gap: 1px; margin: .3rem 0 .2rem; }
  .bm-grid i {
    display: block; width: 9px; height: 9px; background: #4a5768;
    border-radius: 1px; cursor: default;
  }
  .bm-grid i:hover { outline: 1px solid #fff; outline-offset: 0; z-index: 1; position: relative; }
  .legend {
    display: flex; flex-wrap: wrap; gap: .45rem .9rem; font-size: .75rem;
    color: var(--muted); margin: .35rem 0 .7rem;
  }
  .legend span { display: inline-flex; align-items: center; gap: .35rem; }
  .bm-swatch {
    display: inline-block; width: 10px; height: 10px; border-radius: 1px;
    background: #4a5768;
  }
  #tip {
    position: fixed; pointer-events: none; z-index: 50;
    background: #111827; border: 1px solid #334155; color: #e7ecf3;
    font-size: .75rem; padding: .35rem .5rem; border-radius: 6px;
    max-width: 28rem; display: none; box-shadow: 0 8px 24px rgba(0,0,0,.45);
  }
  a { color: var(--accent); }
</style>
</head>
<body>
  <h1>Карта SD — 70mai A810</h1>
  <div class="sub" id="subtitle">Загрузка…</div>
  <div class="cards" id="cards"></div>
  <div class="note" id="note"></div>
  <div id="trips"></div>
  <h2>Карта файлов на флешке</h2>
  <div class="legend" id="map-legend"></div>
  <div id="map"></div>
  <div id="tip"></div>
<script>
const DATA = __DATA__;

const TRIP_COLORS = [
  "#5dade2","#58d68d","#f5b041","#af7ac5","#e59866",
  "#48c9b0","#ec7063","#85929e","#f4d03f","#5d6d7e",
  "#7fb3d5","#82e0aa","#f0b27a","#bb8fce","#76d7c4"
];

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({
    "&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"
  })[c]);
}

function tripColor(i) {
  return TRIP_COLORS[i % TRIP_COLORS.length];
}

function renderCards(d) {
  const items = [
    ["Клипов", d.total_clips],
    ["Объём", d.total_size],
    ["Normal поездок", d.by_type.Normal?.trip_count ?? 0],
    ["Normal copy", d.by_type.Normal?.copy_size ?? "—"],
    ["Event клипов", (d.by_type.Event?.Front?.count ?? 0) + (d.by_type.Event?.Back?.count ?? 0)],
    ["Parking клипов", (d.by_type.Parking?.Front?.count ?? 0) + (d.by_type.Parking?.Back?.count ?? 0)],
  ];
  document.getElementById("cards").innerHTML = items.map(([k,v]) =>
    `<div class="card"><div class="k">${esc(k)}</div><div class="v">${esc(v)}</div></div>`
  ).join("");
}

function renderTrips(d) {
  const root = document.getElementById("trips");
  const order = ["Normal", "Event", "Parking", "Lapse"];
  let html = "";
  for (const rt of order) {
    const block = d.by_type[rt];
    if (!block || !block.trips?.length) continue;
    const f = block.Front || {};
    const b = block.Back || {};
    html += `<div class="section">`;
    html += `<div class="section-head">`;
    html += `<span class="title">${esc(rt)} · поездки</span>`;
    html += `<span class="meta">Front ${esc(f.count)} · ${esc(f.size)} · avg ${esc(f.avg_clip)}` +
      ` · Back ${esc(b.count)} · ${esc(b.size)} · avg ${esc(b.avg_clip)}` +
      ` · copy ${esc(block.copy_size)}</span>`;
    html += `</div>`;
    html += `<table><thead><tr>` +
      `<th>#</th><th>Начало</th><th>Конец</th><th class="num">Клипов</th>` +
      `<th class="num">~длительность</th><th class="num">Front</th>` +
      `<th class="num">Back</th><th class="num">Поездка (−c copy)</th><th>seq</th>` +
      `</tr></thead><tbody>`;
    for (const t of block.trips) {
      const cls = t.matched ? "" : " class=\"mismatch\"";
      html += `<tr${cls}>` +
        `<td><span class="bm-swatch" style="background:${tripColor(t.index)}"></span> ${t.index}</td>` +
        `<td>${esc(t.start)}</td><td>${esc(t.end)}</td>` +
        `<td class="num">${t.clips}</td><td class="num">${esc(t.duration)}</td>` +
        `<td class="num">${esc(t.front_size)}</td><td class="num">${esc(t.back_size)}</td>` +
        `<td class="num"><strong>${esc(t.copy_size)}</strong></td>` +
        `<td>${t.seq_first}–${t.seq_last}</td></tr>`;
    }
    html += `</tbody></table>`;
    if (rt === "Normal" && block.trips.length) {
      const ex = block.trips.reduce((a, t) => t.clips > a.clips ? t : a, block.trips[0]);
      html += `<div class="meta" style="color:var(--muted);font-size:.8rem">` +
        `Пример: ${ex.clips} клипов × ~${esc(f.avg_clip)} Front ≈ поездка Front ` +
        `${esc(ex.front_size)}; Front+Back copy = <strong>${esc(ex.copy_size)}</strong> без перекодирования.` +
        `</div>`;
    }
    html += `</div>`;
  }
  root.innerHTML = html || `<div class="sub">Нет поездок</div>`;
}

function renderMap(d) {
  const legend = document.getElementById("map-legend");
  legend.innerHTML =
    `<span><i class="bm-swatch" style="background:#4a5768"></i>клип = 1 квадрат</span>` +
    `<span>цвет = номер поездки (contiguous seq)</span>` +
    `<span>hover = имя · размер · поездка</span>`;

  const map = document.getElementById("map");
  const tip = document.getElementById("tip");
  map.innerHTML = (d.groups || []).map(g => {
    const blocks = (g.blocks || []).map(b => {
      const color = tripColor(b.t);
      return `<i style="background:${color}" data-n="${esc(b.n)}" data-s="${esc(b.s)}" data-t="${b.t}" data-seq="${b.seq}" title=""></i>`;
    }).join("");
    return `<div class="bm-group">` +
      `<div class="bm-head">${esc(g.record_type)} · ${esc(g.camera)} — ${g.count} клипов · ${esc(g.size)} · ${g.trip_count} поезд.` +
      `</div><div class="bm-grid">${blocks}</div></div>`;
  }).join("") || `<div class="sub">Нет клипов</div>`;

  map.querySelectorAll(".bm-grid i").forEach(el => {
    el.addEventListener("mouseenter", ev => {
      tip.style.display = "block";
      tip.textContent = `${el.dataset.n} · ${el.dataset.s} · поездка ${el.dataset.t} · seq ${el.dataset.seq}`;
    });
    el.addEventListener("mousemove", ev => {
      tip.style.left = Math.min(ev.clientX + 14, window.innerWidth - 320) + "px";
      tip.style.top = (ev.clientY + 14) + "px";
    });
    el.addEventListener("mouseleave", () => { tip.style.display = "none"; });
  });
}

document.getElementById("subtitle").textContent =
  `${DATA.mount} · собрано ${DATA.collected_at}`;
document.getElementById("note").textContent = DATA.note || "";
renderCards(DATA);
renderTrips(DATA);
renderMap(DATA);
</script>
</body>
</html>
"""


def write_html(payload: dict, path: Path) -> None:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    html = HTML_TEMPLATE.replace("__DATA__", data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mount", default="/Volumes/NO NAME", help="SD mount root")
    ap.add_argument(
        "--json-out",
        type=Path,
        default=Path("Input/Info/sd_map.json"),
        help="JSON output path",
    )
    ap.add_argument(
        "--html-out",
        type=Path,
        default=Path("Input/Info/sd_map.html"),
        help="HTML output path",
    )
    ap.add_argument(
        "--open",
        action="store_true",
        help="Open HTML in default browser (macOS open)",
    )
    args = ap.parse_args()

    mount = Path(args.mount)
    if not mount.is_dir():
        print(f"mount missing: {mount}", file=sys.stderr)
        return 1

    payload = build_payload(mount)
    args.json_out.parent.mkdir(parents=True, exist_ok=True)
    args.json_out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    write_html(payload, args.html_out)

    print(
        f"{payload['total_clips']} clips · {payload['total_size']} · "
        f"Normal trips={payload['by_type']['Normal']['trip_count']} "
        f"copy={payload['by_type']['Normal']['copy_size']}",
        file=sys.stderr,
    )
    print(f"wrote {args.json_out}", file=sys.stderr)
    print(f"wrote {args.html_out}", file=sys.stderr)

    if args.open:
        import subprocess

        subprocess.run(["open", str(args.html_out.resolve())], check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
