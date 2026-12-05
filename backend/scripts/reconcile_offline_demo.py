"""Run the offline hearing-sheet 归铃 demo end to end (stdlib only).

Usage (from ``backend/``):

    python -m scripts.reconcile_offline_demo
    python scripts/reconcile_offline_demo.py /path/to/sheet.json --out /tmp/result.json

It loads ``domain/demo_offline_sheet.json`` (the bundled worked sheet grounded
in the QW-STD seed history), replays:

1. initial reconciliation with the first clock correction (revision 1);
2. the duty officer's sign-offs of the unambiguous anchors;
3. the late-arriving correction (revision 2) recomputing only unsigned rows,
   with signed slots kept at their original ownership;

and also runs the minimal boundary-flip case.  The full JSON result is written
to ``artifacts/offline-attribution-result.json`` and a Markdown table is printed
to stdout.  The same engine backs the API routes in
``domain/offline_sync.py``.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from domain.bell_reconcile import (  # noqa: E402
    BellSlot,
    ClockCorrection,
    SheetHearing,
    SignedLock,
    fmt_clock,
    monitor_feed,
    reconcile,
    recompute_after_correction,
)

DEFAULT_FIXTURE = BACKEND / "domain" / "demo_offline_sheet.json"
DEFAULT_OUT = BACKEND.parent / "artifacts" / "offline-attribution-result.json"


def load_fixture(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def run_main(data: dict) -> dict:
    slots = [BellSlot(**row) for row in data["slots"]]
    hearings = [SheetHearing.from_dict(row) for row in data["hearings"]]
    corrections = [ClockCorrection.from_dict(row) for row in data["corrections"]]
    signoffs = [SignedLock.from_dict(row) for row in data.get("stage1_signoffs", [])]

    # Stage 1a: first sync, only revision-1 correction known, no sign-offs yet.
    stage1_initial = reconcile(
        hearings, slots, corrections=corrections, knowledge_revision=1,
        day_code=data.get("day_code"), watch_ref=data.get("watch_ref"),
    )
    # Stage 1b: duty officer signs the unambiguous anchors from stage 1.
    stage1_signed = reconcile(
        hearings, slots, corrections=corrections, knowledge_revision=1,
        signed=signoffs, day_code=data.get("day_code"), watch_ref=data.get("watch_ref"),
    )
    # Stage 2: late correction (revision 2) arrives -> recompute unsigned only;
    # the signed rows from stage 1b become immutable locks.
    stage2 = recompute_after_correction(
        stage1_signed, hearings, slots, corrections, new_revision=2,
        watch_ref=data.get("watch_ref"),
    )
    return {
        "day_code": data.get("day_code"),
        "watch_ref": data.get("watch_ref"),
        "stage1_initial": stage1_initial.to_dict(),
        "stage1_signed": stage1_signed.to_dict(),
        "stage2_recomputed": stage2.to_dict(),
        "monitor_feed_final": monitor_feed(stage2.plan),
    }


def run_flip_case(data: dict) -> dict | None:
    fc = data.get("flip_case")
    if not fc:
        return None
    slots = [BellSlot(**row) for row in data["slots"]]
    hearings = [SheetHearing.from_dict(row) for row in fc["hearings"]]
    corrections = [ClockCorrection.from_dict(row) for row in fc["corrections"]]
    signoffs = [SignedLock.from_dict(row) for row in fc.get("stage1_signoffs", [])]
    stage1 = reconcile(
        hearings, slots, corrections=corrections, knowledge_revision=1,
        signed=signoffs,
    )
    stage2 = recompute_after_correction(
        stage1, hearings, slots, corrections, new_revision=2,
    )
    return {
        "description": fc.get("description"),
        "stage1": stage1.to_dict(),
        "stage2_recomputed": stage2.to_dict(),
    }


def render_markdown(result: dict) -> str:
    main = result["main"]["stage2_recomputed"]["plan"]
    lines = [
        f"# 归铃结果（最终重算）· {main.get('day_code')} · 表 {main.get('watch_ref')}",
        "",
        f"当前生效钟差：{main['offset_label']}（校时修订 revision={main['correction_revision']}）",
        "",
        "| 听证 | 表时 | 校正真时 | 铃况 | 归铃 | 状态 | 置信 | 时间线索首选 | 冲突 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    label = {"signed": "已签认锁定", "assigned": "建议归铃", "pending": "待查"}
    for a in main["attributions"]:
        lines.append(
            f"| {a['hid']} | {a['watch_time']} | {a['corrected_time']} | "
            f"{a['condition_label']} | {a['slot'] or '—'} | {label[a['status']]} | "
            f"{a['confidence']:.2f} | {a['time_best_slot'] or '—'} | "
            f"{'是' if a['clue_conflict'] else '否'} |"
        )
    summary = main["summary"]
    lines += [
        "",
        f"汇总：{summary['hearings']} 条听证 → 已签 {summary['signed']}、"
        f"建议 {summary['assigned']}、待查 {summary['pending']}；"
        f"占用铃位 {summary['occupied_slots']} 个；待查 {', '.join(summary['pending_hids']) or '无'}。",
        "",
        "## 逐条理由",
    ]
    for a in main["attributions"]:
        lines.append(f"### {a['hid']} → {a['slot'] or '待查'}（{label[a['status']]}）")
        for reason in a["reasons"]:
            lines.append(f"- {reason}")
        if a.get("candidates"):
            parts = []
            for c in a["candidates"]:
                dist = c.get("distance_seconds")
                dist_txt = f"，距离 {fmt_clock(dist)}" if isinstance(dist, (int, float)) else ""
                clue = c.get("clue", "time")
                parts.append(f"{c.get('slot')}（{clue}{dist_txt}）")
            lines.append(f"- 候选：{'；'.join(parts)}")
        lines.append("")

    changes = result["main"]["stage2_recomputed"]["changes"]
    if changes:
        lines += ["## 晚到校时引发的未签重算变更", ""]
        for c in changes:
            lines.append(
                f"- {c['hid']}：{c['old_status']}/{c['old_slot'] or '—'} → "
                f"{c['new_status']}/{c['new_slot'] or '—'}；{c['reason']}"
            )
        lines.append("")
    warnings = result["main"]["stage2_recomputed"]["warnings"]
    if warnings:
        lines += ["## 已签铃位漂移提示（不改归属）", ""]
        lines.extend(f"- {w}" for w in warnings)
        lines.append("")
    feed = result["main"]["monitor_feed_final"]
    lines += [
        "## 进入当天监查的签认听证",
        "",
        "| 铃位 | 铃况 | 签认听证 | 见证号 |",
        "|---|---|---|---|",
    ]
    for f in feed:
        lines.append(f"| {f['slot']} | {f['heard']} | {f['hearing_hid']} | {f['witness_ref']} |")
    if result.get("flip_case"):
        fc = result["flip_case"]["stage2_recomputed"]
        lines += ["", "## 附：边界翻转重算用例", ""]
        for c in fc["changes"]:
            lines.append(f"- {c['hid']}：{c['old_slot']} → {c['new_slot']}；{c['reason']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline sheet bell reconciliation demo")
    parser.add_argument("fixture", nargs="?", default=str(DEFAULT_FIXTURE))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args(argv)

    data = load_fixture(Path(args.fixture))
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "fixture": str(Path(args.fixture).resolve()),
        "main": run_main(data),
        "flip_case": run_flip_case(data),
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(render_markdown(result))
    print(f"\n[artifact] full JSON written to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
