"""Persist offline hearing sheets and run 归铃 reconciliation.

The pure matching rules live in :mod:`domain.bell_reconcile`; this module is
the thin PostgreSQL orchestration layer following the repository's existing
domain style (dict-row connections, ``DomainError`` mapping, transactions
owned by the route).

Lifecycle
---------
1. ``import_sheet`` stores the synced sheet rows (watch time + 铃况) and any
   clock corrections, then runs the engine at the latest known revision.
2. ``sign_attribution`` freezes one attribution to its slot and promotes the
   hearing into ``bell_observations`` so the day monitor includes it.  The new
   lock immediately re-constrains the remaining unsigned rows.
3. ``arrive_correction`` stores a late 校时记录 (higher revision) and
   recomputes only unsigned attributions; signed rows keep their original
   slot ownership.  Full plans and unsigned diffs are kept in
   ``offline_attribution_runs``.
"""
from __future__ import annotations

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain import bell_reconcile as br
from domain.contracts import (
    CorrectionArrivalInput,
    OfflineSheetInput,
    SignAttributionInput,
)
from domain.listening_register import append as append_observation
from domain.school_calendar import day, editable
from domain.timetable_slots import scheduled

ENGINE_STATUS_TO_DB = {"assigned": "suggested", "pending": "pending", "signed": "signed"}


def _json(value):
    return Jsonb(value)


# ---------------------------------------------------------------------------
# Loading the engine inputs from the database
# ---------------------------------------------------------------------------


def load_slot_profile(conn, day: dict) -> list[br.BellSlot]:
    """Canonical same-day-type bell order plus historical condition counts.

    History is restricted to the same timetable (the timetable code already
    encodes the campus day kind, QW-STD vs QW-SHORT) and to archived days,
    matching :mod:`domain.transition_archive`'s same-day-type learning scope.
    """
    rows = conn.execute(
        """
        SELECT slot, scheduled_minute, purpose, late_delay_seconds
        FROM bell_slots WHERE timetable=%s ORDER BY scheduled_minute
        """, (day["timetable"],),
    ).fetchall()
    counts_rows = conn.execute(
        """
        SELECT o.slot, o.heard, count(*) AS n
        FROM bell_observations o
        JOIN bell_days d ON d.code = o.day_code
        WHERE d.timetable = %s AND d.historical
        GROUP BY o.slot, o.heard
        """, (day["timetable"],),
    ).fetchall()
    counts: dict[str, dict[str, int]] = {r["slot"]: {} for r in rows}
    for r in counts_rows:
        counts.setdefault(r["slot"], {})[r["heard"]] = r["n"]
    return [
        br.BellSlot(
            slot=r["slot"], index=i,
            scheduled_second=int(r["scheduled_minute"]) * 60,
            purpose=r["purpose"],
            late_delay_seconds=(int(r["late_delay_seconds"])
                                if r["late_delay_seconds"] is not None else None),
            condition_counts=counts.get(r["slot"], {}),
        )
        for i, r in enumerate(rows)
    ]


def load_hearings(conn, sheet_id: int) -> list[br.SheetHearing]:
    rows = conn.execute(
        "SELECT hid, seq, watch_second, condition, raw_condition, note "
        "FROM offline_hearings WHERE sheet_id=%s ORDER BY seq, id",
        (sheet_id,),
    ).fetchall()
    return [
        br.SheetHearing(
            hid=r["hid"], seq=r["seq"], watch_second=r["watch_second"],
            condition=r["condition"], raw_condition=r["raw_condition"], note=r["note"] or "",
        )
        for r in rows
    ]


def load_corrections(conn, sheet_id: int) -> list[br.ClockCorrection]:
    rows = conn.execute(
        """
        SELECT correction_ref, revision, offset_seconds, applies_from_watch,
               arrived_at, note
        FROM watch_clock_corrections WHERE sheet_id=%s ORDER BY revision, id
        """, (sheet_id,),
    ).fetchall()
    out = []
    for r in rows:
        out.append(br.ClockCorrection(
            ref=r["correction_ref"], revision=r["revision"],
            offset_seconds=r["offset_seconds"],
            applies_from_watch=r["applies_from_watch"],
            arrived_at=str(r["arrived_at"]) if r["arrived_at"] else "",
            note=r["note"] or "",
        ))
    return out


def load_signed_locks(conn, sheet_id: int) -> list[br.SignedLock]:
    rows = conn.execute(
        """
        SELECT h.hid, a.slot, a.signed_by, a.signed_at
        FROM offline_attributions a
        JOIN offline_hearings h ON h.id = a.hearing_id
        WHERE a.sheet_id=%s AND a.status='signed' AND a.slot IS NOT NULL
        ORDER BY h.seq
        """, (sheet_id,),
    ).fetchall()
    return [
        br.SignedLock(
            hid=r["hid"], slot=r["slot"], actor=r["signed_by"] or "",
            signed_at=str(r["signed_at"]) if r["signed_at"] else "",
        )
        for r in rows
    ]


def get_sheet_row(conn, sheet_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM offline_sheets WHERE id=%s", (sheet_id,),
    ).fetchone()
    if row is None:
        raise DomainError(404, "Offline hearing sheet not found")
    return row


def _day_for_sheet(conn, sheet: dict):
    return editable(conn, sheet["day_code"])


# ---------------------------------------------------------------------------
# Plan persistence and diff
# ---------------------------------------------------------------------------


def _diff_plans(old_result: dict | None, plan: br.ReconcilePlan) -> list[dict]:
    if not old_result:
        return []
    old_by_hid = {a["hid"]: a for a in old_result.get("attributions", [])}
    diffs = []
    for attr in plan.attributions:
        if attr.status == "signed":
            continue
        old = old_by_hid.get(attr.hid)
        if old is None:
            continue
        if old.get("slot") == attr.slot and old.get("status") == attr.status:
            continue
        if attr.status == "pending":
            reason = "重算后在锁定约束下无法稳定归属，转为待查"
        elif old.get("status") == "pending" and attr.status == "assigned":
            reason = f"新校时口径下可明确归铃 {attr.slot}"
        elif attr.slot != old.get("slot"):
            reason = f"校时口径变化使未签配对由 {old.get('slot') or '待查'} 改配 {attr.slot}"
        else:
            reason = "重算后状态更新"
        diffs.append({
            "hid": attr.hid, "seq": attr.seq, "condition": attr.condition,
            "old_slot": old.get("slot"), "new_slot": attr.slot,
            "old_status": old.get("status"), "new_status": attr.status,
            "changed": True, "reason": reason,
        })
    return diffs


def _persist_plan(conn, sheet: dict, actor: str, kind: str,
                  previous_result: dict | None = None) -> dict:
    day = _day_for_sheet(conn, sheet)
    slots = load_slot_profile(conn, day)
    hearings = load_hearings(conn, sheet["id"])
    corrections = load_corrections(conn, sheet["id"])
    locks = load_signed_locks(conn, sheet["id"])
    max_revision = max((c.revision for c in corrections), default=0)

    plan = br.reconcile(
        hearings, slots, corrections=corrections, signed=locks,
        knowledge_revision=max_revision or None,
        day_code=sheet["day_code"], watch_ref=sheet["watch_ref"],
    )
    result = plan.to_dict()
    diff = _diff_plans(previous_result, plan) if kind == "recompute" else []

    hearing_ids = {
        r["hid"]: r["id"]
        for r in conn.execute(
            "SELECT id, hid FROM offline_hearings WHERE sheet_id=%s", (sheet["id"],)
        ).fetchall()
    }
    run_count = conn.execute(
        "SELECT count(*) AS n FROM offline_attribution_runs WHERE sheet_id=%s",
        (sheet["id"],),
    ).fetchone()["n"]
    version = int(run_count) + 1

    for attr in plan.attributions:
        hearing_id = hearing_ids[attr.hid]
        db_status = ENGINE_STATUS_TO_DB[attr.status]
        conn.execute(
            """
            INSERT INTO offline_attributions(
                sheet_id, hearing_id, slot, slot_index, status, confidence,
                clue_conflict, time_ambiguous, forced_by_order, reasons,
                candidates, result_version, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
            ON CONFLICT (hearing_id) DO UPDATE SET
                slot=EXCLUDED.slot,
                slot_index=EXCLUDED.slot_index,
                status=EXCLUDED.status,
                confidence=EXCLUDED.confidence,
                clue_conflict=EXCLUDED.clue_conflict,
                time_ambiguous=EXCLUDED.time_ambiguous,
                forced_by_order=EXCLUDED.forced_by_order,
                reasons=EXCLUDED.reasons,
                candidates=EXCLUDED.candidates,
                result_version=EXCLUDED.result_version,
                updated_at=now()
            """,
            (sheet["id"], hearing_id, attr.slot, attr.slot_index, db_status,
             attr.confidence, attr.clue_conflict, attr.time_ambiguous,
             attr.forced_by_order, _json(attr.reasons), _json(attr.candidates),
             version),
        )

    run = conn.execute(
        """
        INSERT INTO offline_attribution_runs(
            sheet_id, correction_revision, kind, result, diff, created_by)
        VALUES (%s,%s,%s,%s,%s,%s) RETURNING id
        """,
        (sheet["id"], plan.correction_revision, kind, _json(result), _json(diff), actor),
    ).fetchone()

    signed_count = sum(1 for a in plan.attributions if a.status == "signed")
    new_status = "partially_signed" if signed_count else "reconciled"
    conn.execute("UPDATE offline_sheets SET status=%s WHERE id=%s",
                 (new_status, sheet["id"]))
    return {"run_id": run["id"], "plan": result, "diff": diff}


def sheet_detail(conn, sheet_id: int) -> dict:
    sheet = get_sheet_row(conn, sheet_id)
    hearings = conn.execute(
        "SELECT * FROM offline_hearings WHERE sheet_id=%s ORDER BY seq, id",
        (sheet_id,),
    ).fetchall()
    attributions = conn.execute(
        """
        SELECT a.*, h.hid, h.seq, h.condition AS hearing_condition,
               h.watch_second
        FROM offline_attributions a
        JOIN offline_hearings h ON h.id = a.hearing_id
        WHERE a.sheet_id=%s ORDER BY h.seq, h.id
        """, (sheet_id,),
    ).fetchall()
    runs = conn.execute(
        """
        SELECT id, correction_revision, kind, diff, created_by, created_at
        FROM offline_attribution_runs WHERE sheet_id=%s ORDER BY id DESC
        """, (sheet_id,),
    ).fetchall()
    latest = conn.execute(
        "SELECT result FROM offline_attribution_runs WHERE sheet_id=%s ORDER BY id DESC LIMIT 1",
        (sheet_id,),
    ).fetchone()
    corrections = conn.execute(
        "SELECT * FROM watch_clock_corrections WHERE sheet_id=%s ORDER BY revision, id",
        (sheet_id,),
    ).fetchall()
    return {
        "sheet": dict(sheet),
        "hearings": [dict(h) for h in hearings],
        "corrections": [dict(c) for c in corrections],
        "attributions": [dict(a) for a in attributions],
        "runs": [dict(r) for r in runs],
        "latest_result": latest["result"] if latest else None,
    }


def list_sheets(conn, code: str) -> list[dict]:
    day(conn, code)
    rows = conn.execute(
        """
        SELECT s.*,
               (SELECT count(*) FROM offline_hearings h WHERE h.sheet_id=s.id) AS hearing_count,
               (SELECT count(*) FROM offline_attributions a
                  WHERE a.sheet_id=s.id AND a.status='signed') AS signed_count,
               (SELECT count(*) FROM offline_attributions a
                  WHERE a.sheet_id=s.id AND a.status='pending') AS pending_count
        FROM offline_sheets s WHERE s.day_code=%s ORDER BY s.id DESC
        """, (code,),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Use-case operations
# ---------------------------------------------------------------------------


def import_sheet(conn, code: str, body: OfflineSheetInput, actor: str) -> dict:
    editable(conn, code)
    # Validate/parse every row up front so a bad clock/condition is a 422 and
    # nothing is written.
    parsed = []
    for row in body.hearings:
        try:
            hearing = br.SheetHearing.from_dict(row.model_dump())
        except (ValueError, KeyError) as exc:
            raise DomainError(422, f"听证 {row.hid} 的手表时间或铃况无法解析: {exc}") from None
        parsed.append((row, hearing))
    for corr in body.corrections:
        try:
            br.ClockCorrection.from_dict(corr.model_dump())
        except ValueError as exc:
            raise DomainError(422, f"校时记录 {corr.ref} 时间无法解析: {exc}") from None

    sheet = conn.execute(
        """
        INSERT INTO offline_sheets(day_code, watch_ref, sheet_ref, imported_by)
        VALUES (%s,%s,%s,%s) RETURNING *
        """, (code, body.watch_ref, body.sheet_ref, actor),
    ).fetchone()
    sheet_id = sheet["id"]
    for row, hearing in parsed:
        conn.execute(
            """
            INSERT INTO offline_hearings(sheet_id, hid, seq, watch_second, condition,
                                          raw_condition, note)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            """,
            (sheet_id, row.hid, row.seq, hearing.watch_second, hearing.condition,
             row.raw_condition or row.condition, row.note),
        )
    for corr in body.corrections:
        applies = None
        if corr.applies_from_watch:
            try:
                applies = br.parse_clock(corr.applies_from_watch)
            except ValueError:
                raise DomainError(422, f"校时记录 {corr.ref} 的适用时刻无法解析") from None
        conn.execute(
            """
            INSERT INTO watch_clock_corrections(
                sheet_id, day_code, watch_ref, correction_ref, revision,
                offset_seconds, applies_from_watch, note)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (sheet_id, code, body.watch_ref, corr.ref, corr.revision,
             corr.offset_seconds, applies, corr.note),
        )
    _persist_plan(conn, sheet, actor, kind="initial")
    return sheet_detail(conn, sheet_id)


def reconcile_now(conn, sheet_id: int, actor: str) -> dict:
    sheet = get_sheet_row(conn, sheet_id)
    previous = conn.execute(
        "SELECT result FROM offline_attribution_runs WHERE sheet_id=%s ORDER BY id DESC LIMIT 1",
        (sheet_id,),
    ).fetchone()
    persisted = _persist_plan(
        conn, sheet, actor, kind="recompute",
        previous_result=previous["result"] if previous else None,
    )
    detail = sheet_detail(conn, sheet_id)
    detail["last_run"] = persisted
    return detail


def arrive_correction(conn, sheet_id: int, body: CorrectionArrivalInput, actor: str) -> dict:
    sheet = get_sheet_row(conn, sheet_id)
    editable(conn, sheet["day_code"])
    corr = body.correction
    applies = None
    if corr.applies_from_watch:
        try:
            applies = br.parse_clock(corr.applies_from_watch)
        except ValueError:
            raise DomainError(422, f"校时记录 {corr.ref} 的适用时刻无法解析") from None
    try:
        conn.execute(
            """
            INSERT INTO watch_clock_corrections(
                sheet_id, day_code, watch_ref, correction_ref, revision,
                offset_seconds, applies_from_watch, note)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (sheet_id, sheet["day_code"], sheet["watch_ref"], corr.ref, corr.revision,
             corr.offset_seconds, applies, corr.note),
        )
    except Exception as exc:  # unique revision/ref conflicts surface as 409
        from psycopg.errors import UniqueViolation
        if isinstance(exc, UniqueViolation):
            raise DomainError(409, f"校时记录 {corr.ref} 或修订号 {corr.revision} 已存在") from None
        raise
    previous = conn.execute(
        "SELECT result FROM offline_attribution_runs WHERE sheet_id=%s ORDER BY id DESC LIMIT 1",
        (sheet_id,),
    ).fetchone()
    persisted = _persist_plan(
        conn, sheet, actor, kind="recompute",
        previous_result=previous["result"] if previous else None,
    )
    detail = sheet_detail(conn, sheet_id)
    detail["last_diff"] = persisted["diff"]
    return detail


def sign_attribution(conn, attribution_id: int, body: SignAttributionInput, actor: str) -> dict:
    attr = conn.execute(
        "SELECT * FROM offline_attributions WHERE id=%s FOR UPDATE", (attribution_id,),
    ).fetchone()
    if attr is None:
        raise DomainError(404, "离线听证归属记录不存在")
    sheet = get_sheet_row(conn, attr["sheet_id"])
    day = editable(conn, sheet["day_code"])
    if attr["status"] == "signed":
        raise DomainError(409, "该听证已经签认，铃位按原归属锁定；如需改配请走修订流程")

    target_slot = body.slot or attr["slot"]
    if not target_slot:
        raise DomainError(
            409,
            "该听证当前为待查且无建议铃位；请由值班员指定 slot 后再签认",
        )
    scheduled(conn, day["timetable"], target_slot)  # 409 if the slot is not on the timetable

    clash = conn.execute(
        """
        SELECT a.id FROM offline_attributions a
        WHERE a.sheet_id=%s AND a.slot=%s AND a.status='signed' AND a.id<>%s
        LIMIT 1
        """, (sheet["id"], target_slot, attribution_id),
    ).fetchone()
    if clash:
        raise DomainError(409, f"铃位 {target_slot} 已被另一条已签认听证占用，不得重占")

    hearing = conn.execute(
        "SELECT * FROM offline_hearings WHERE id=%s", (attr["hearing_id"],),
    ).fetchone()

    # Promote the signed hearing into the live listening register; the existing
    # monitor timeline reads the latest observation per slot, so only signed
    # attributions reach 当天监查.
    observation = append_observation(
        conn, sheet["day_code"],
        _ObservationProof(slot=target_slot, heard=hearing["condition"],
                          witness_ref=f"{sheet['sheet_ref']}-{hearing['hid']}"),
        actor,
    )

    slot_index_row = conn.execute(
        "SELECT count(*) AS n FROM bell_slots WHERE timetable=%s AND scheduled_minute < "
        "(SELECT scheduled_minute FROM bell_slots WHERE timetable=%s AND slot=%s)",
        (day["timetable"], day["timetable"], target_slot),
    ).fetchone()
    slot_index = int(slot_index_row["n"])
    conn.execute(
        """
        UPDATE offline_attributions
        SET status='signed', slot=%s, slot_index=%s, signed_by=%s, signed_at=now(),
            observation_id=%s, updated_at=now()
        WHERE id=%s
        """,
        (target_slot, slot_index, actor, observation["id"], attribution_id),
    )
    conn.execute(
        "UPDATE offline_sheets SET status='partially_signed' WHERE id=%s", (sheet["id"],),
    )

    # The new lock re-constrains the remaining unsigned rows.
    _persist_plan(conn, sheet, actor, kind="sign")
    return sheet_detail(conn, sheet["id"])


class _ObservationProof:
    """Minimal ObservationInput-compatible proof for listening_register.append."""

    def __init__(self, slot: str, heard: str, witness_ref: str):
        self.slot = slot
        self.heard = heard
        self.witness_ref = witness_ref
