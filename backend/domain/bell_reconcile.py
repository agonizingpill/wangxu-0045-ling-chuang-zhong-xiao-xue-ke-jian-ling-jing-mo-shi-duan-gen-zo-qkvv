"""Offline hearing-sheet to bell-slot reconciliation (归铃).

This module is deliberately framework-free (stdlib only) so the matching rules
can be unit-tested without PostgreSQL/Redis and reused by the API layer, the
demo CLI and the monitor projection.

Scenario vocabulary
-------------------
An offline 听证单 (hearing sheet) comes back from the field with only:

* ``watch_second`` -- the time read on the duty officer's watch;
* ``condition``   -- the 铃况 recorded for that entry: ``ring`` (响),
  ``late`` (晚响) or ``quiet`` (未响/静默).

Two clues decide which scheduled bell (铃位) each hearing belongs to:

1. **Clock offset (钟差)** of the *same watch*.  Define
   ``delta = watch_time - true_time`` for one instant (a fast watch has
   ``delta > 0``).  The corrected true time of a sheet row is therefore
   ``t = watch_second - delta``.  Calibration records are immutable; a
   late-arriving correction raises the knowledge revision and the unsigned
   rows are recomputed with it.
2. **Same-day-type historical ringing order (同日型历史响铃次序)**.  Bell
   slots are the canonical ordered sequence of the campus timetable for the
   day kind (standard/short).  History additionally gives per-slot condition
   frequencies (e.g. the break bell ringing late on two earlier days).

Hard rules (from the duty office)
---------------------------------
* One hearing matches at most one bell; one bell slot is occupied by at most
  one hearing (injective, no 重占铃位).
* Pairing is order preserving: along the sheet's time order the matched slot
  indices never decrease (配对不倒序); injectivity makes them strict.
* A 签认 (signed-off) attribution is frozen: its slot stays occupied under
  its original ownership.  A late clock correction recomputes only the
  unsigned (suggested/pending) rows; signed slots are fixed anchors.
* Only signed attributions are projected into the day monitor feed.

When the time clue and the order/history clue fight, :func:`reconcile`
either returns a recommended slot with an explicit Chinese rationale or
marks the row ``pending`` (待查) with the competing candidates and the
reason the tie cannot be broken from the available evidence.  The policy is
biased against the feared error -- signing a *late* ring onto the adjacent
(next) bell -- by explaining late rows against the late-ring history of the
earlier bell first.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Time and condition helpers
# ---------------------------------------------------------------------------

CONDITIONS = ("ring", "late", "quiet")
CONDITION_ALIASES = {
    "ring": "ring",
    "heard": "ring",
    "响": "ring",
    "铃响": "ring",
    "响铃": "ring",
    "正常响": "ring",
    "late": "late",
    "lateness": "late",
    "晚响": "late",
    "迟响": "late",
    "延迟响": "late",
    "延后响": "late",
    "quiet": "quiet",
    "silent": "quiet",
    "silence": "quiet",
    "未响": "quiet",
    "没响": "quiet",
    "静默": "quiet",
    "静音": "quiet",
    "无声": "quiet",
    "无响": "quiet",
}
CONDITION_LABEL = {"ring": "响铃", "late": "晚响", "quiet": "未响"}


def parse_clock(value: Any) -> int:
    """Parse ``HH:MM`` / ``HH:MM:SS`` (or an integer second count) to seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    text = str(value).strip()
    if not text:
        raise ValueError("empty clock time")
    if ":" not in text:
        return int(float(text))
    parts = text.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"bad clock time: {value!r}")
    hour = int(parts[0])
    minute = int(parts[1])
    second = int(float(parts[2])) if len(parts) == 3 else 0
    if not (0 <= hour < 24 and 0 <= minute < 60 and 0 <= second < 60):
        raise ValueError(f"clock time out of range: {value!r}")
    return hour * 3600 + minute * 60 + second


def fmt_clock(seconds: int | float | None) -> str:
    if seconds is None:
        return "--:--:--"
    seconds = int(round(seconds)) % 86400
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def normalize_condition(value: str) -> str:
    key = str(value).strip().lower()
    if key in CONDITIONS:
        return key
    mapped = CONDITION_ALIASES.get(str(value).strip())
    if mapped is None:
        raise ValueError(f"unknown bell condition (铃况): {value!r}")
    return mapped


# ---------------------------------------------------------------------------
# Input data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BellSlot:
    """A canonical bell position of one same-day-type timetable."""

    slot: str
    index: int
    scheduled_second: int
    purpose: str = ""
    #: Historical median delay (seconds) of this slot's late rings; None if
    #: the slot has no observed late-ring history.
    late_delay_seconds: int | None = None
    #: Smoothed historical condition counts for this slot, e.g.
    #: ``{"ring": 12, "late": 2, "quiet": 0}`` over 14 same-day-type days.
    condition_counts: dict[str, int] = field(default_factory=dict)

    @property
    def scheduled_label(self) -> str:
        return fmt_clock(self.scheduled_second)

    def late_center(self) -> int | None:
        if self.late_delay_seconds is None:
            return None
        return self.scheduled_second + self.late_delay_seconds

    def condition_probability(self, condition: str, alpha: float = 1.0) -> float:
        counts = {c: int(self.condition_counts.get(c, 0)) for c in CONDITIONS}
        total = sum(counts.values())
        return (counts[condition] + alpha) / (total + alpha * len(CONDITIONS))


@dataclass(frozen=True)
class ClockCorrection:
    """One watch calibration (校时记录).

    ``offset_seconds`` is ``watch_reading - reference_time`` for the calibrated
    instant (watch fast => positive).  ``applies_from_watch`` optionally gives
    the watch reading from which this calibration governs; when None the
    correction is watch-wide (the offset version in force for the whole sheet).
    ``revision`` orders knowledge arrivals: a record with a larger revision is
    the later-arriving 校时记录.
    """

    ref: str
    offset_seconds: int
    revision: int = 1
    applies_from_watch: int | None = None
    arrived_at: str = ""
    note: str = ""

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "ClockCorrection":
        applies = data.get("applies_from_watch")
        return ClockCorrection(
            ref=str(data["ref"]),
            offset_seconds=int(data["offset_seconds"]),
            revision=int(data.get("revision", 1)),
            applies_from_watch=parse_clock(applies) if applies is not None else None,
            arrived_at=str(data.get("arrived_at", "")),
            note=str(data.get("note", "")),
        )


@dataclass
class SheetHearing:
    """One row of the offline hearing sheet."""

    hid: str
    seq: int
    watch_second: int
    condition: str
    raw_condition: str = ""
    note: str = ""

    @staticmethod
    def from_dict(data: dict[str, Any], seq: int | None = None) -> "SheetHearing":
        watch = data.get("watch_time", data.get("watch_second"))
        return SheetHearing(
            hid=str(data["hid"]),
            seq=int(data.get("seq", seq if seq is not None else 0)),
            watch_second=parse_clock(watch),
            condition=normalize_condition(data["condition"]),
            raw_condition=str(data.get("raw_condition", data.get("condition", ""))),
            note=str(data.get("note", "")),
        )


@dataclass(frozen=True)
class SignedLock:
    """A signed-off hearing fixed to one bell slot."""

    hid: str
    slot: str
    actor: str = ""
    signed_at: str = ""

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "SignedLock":
        return SignedLock(
            hid=str(data["hid"]),
            slot=str(data["slot"]),
            actor=str(data.get("actor", "")),
            signed_at=str(data.get("signed_at", "")),
        )


@dataclass(frozen=True)
class ReconcileOptions:
    """Tunable policy thresholds.  Defaults are sized for a school morning
    whose tightest adjacent bells are 20 minutes apart."""

    #: Top-two time-candidate gap (seconds) at/under which the time clue alone
    #: cannot separate two adjacent bells.
    ambiguous_gap_seconds: int = 240
    #: Half-width (seconds) of the plausible late-ring window around a slot's
    #: historical late center.
    late_spread_seconds: int = 300
    #: A pair farther than this from its condition-aware anchor is treated as
    #: implausible (large penalty, but never overrides a signed lock).
    plausible_seconds: int = 1500
    time_weight: float = 1.0          # cost unit per minute of time distance
    condition_weight: float = 1.0    # weight of the historical condition clue
    out_of_window_penalty: float = 50.0
    #: Dominant reward per assigned free row: the DP first maximises the number
    #: of attributed hearings (the sheet should be fully归铃 where evidence
    #: allows), and only then minimises clue cost.  The reliability gate later
    #: downgrades genuinely unresolved rows to 待查.
    cardinality_reward: float = 10000.0
    #: Confidence scale: margin (seconds) maps around 0.5.
    confidence_scale_seconds: int = 900


# ---------------------------------------------------------------------------
# Result structures
# ---------------------------------------------------------------------------


@dataclass
class Attribution:
    hid: str
    seq: int
    condition: str
    watch_second: int
    corrected_second: int
    status: str = "pending"          # assigned | pending | signed
    slot: str | None = None
    slot_index: int | None = None
    confidence: float = 0.0
    time_best_slot: str | None = None
    clue_conflict: bool = False
    time_ambiguous: bool = False
    forced_by_order: bool = False
    locked: bool = False
    candidates: list[dict[str, Any]] = field(default_factory=list)
    ranking: list[dict[str, Any]] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "hid": self.hid,
            "seq": self.seq,
            "condition": self.condition,
            "condition_label": CONDITION_LABEL.get(self.condition, self.condition),
            "watch_time": fmt_clock(self.watch_second),
            "corrected_time": fmt_clock(self.corrected_second),
            "status": self.status,
            "slot": self.slot,
            "slot_index": self.slot_index,
            "confidence": round(self.confidence, 3),
            "time_best_slot": self.time_best_slot,
            "clue_conflict": self.clue_conflict,
            "time_ambiguous": self.time_ambiguous,
            "forced_by_order": self.forced_by_order,
            "locked": self.locked,
            "candidates": self.candidates,
            "ranking": self.ranking,
            "reasons": self.reasons,
        }


@dataclass
class ReconcilePlan:
    day_code: str | None
    watch_ref: str | None
    offset_seconds: int
    correction_revision: int
    attributions: list[Attribution]
    options: dict[str, Any] = field(default_factory=dict)

    def by_hid(self) -> dict[str, Attribution]:
        return {a.hid: a for a in self.attributions}

    def occupancy(self) -> dict[str, str]:
        """slot code -> hearing id for every occupied (assigned/signed) slot."""
        return {a.slot: a.hid for a in self.attributions if a.slot and a.status in ("assigned", "signed")}

    def summary(self) -> dict[str, Any]:
        counts = {"signed": 0, "assigned": 0, "pending": 0}
        for a in self.attributions:
            counts[a.status] = counts.get(a.status, 0) + 1
        return {
            "hearings": len(self.attributions),
            **counts,
            "occupied_slots": len(self.occupancy()),
            "pending_hids": [a.hid for a in self.attributions if a.status == "pending"],
            "signed_slots": {a.slot: a.hid for a in self.attributions if a.status == "signed"},
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "day_code": self.day_code,
            "watch_ref": self.watch_ref,
            "offset_seconds": self.offset_seconds,
            "offset_label": (
                f"手表比标准时间快 {self.offset_seconds} 秒" if self.offset_seconds >= 0
                else f"手表比标准时间慢 {-self.offset_seconds} 秒"
            ),
            "correction_revision": self.correction_revision,
            "summary": self.summary(),
            "attributions": [a.to_dict() for a in self.attributions],
            "options": self.options,
        }


@dataclass
class RecomputeChange:
    hid: str
    seq: int
    condition: str
    old_slot: str | None
    new_slot: str | None
    old_status: str
    new_status: str
    changed: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


@dataclass
class RecomputeResult:
    plan: ReconcilePlan
    changes: list[RecomputeChange]
    locked_slots: dict[str, str]
    warnings: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan.to_dict(),
            "changes": [c.to_dict() for c in self.changes],
            "locked_slots": self.locked_slots,
            "warnings": self.warnings,
        }


# ---------------------------------------------------------------------------
# Clock offset resolution
# ---------------------------------------------------------------------------


def active_corrections(
    corrections: Iterable[ClockCorrection],
    knowledge_revision: int | None = None,
) -> list[ClockCorrection]:
    """Corrections known at a given knowledge revision (late records excluded)."""
    items = list(corrections)
    if knowledge_revision is not None:
        items = [c for c in items if c.revision <= knowledge_revision]
    return sorted(items, key=lambda c: (c.revision, c.ref))


def resolve_offset(
    watch_second: int,
    corrections: Iterable[ClockCorrection],
    knowledge_revision: int | None = None,
    fallback_offset: int = 0,
) -> tuple[int, ClockCorrection | None]:
    """Resolve the watch offset governing one sheet row.

    A calibration with ``applies_from_watch`` chooses the latest calibration on
    the watch's own timeline at or before the reading; watch-wide corrections
    (``applies_from_watch is None``) act as the revision's offset version.
    """
    known = active_corrections(corrections, knowledge_revision)
    if not known:
        return fallback_offset, None
    point = [c for c in known if c.applies_from_watch is not None
             and c.applies_from_watch <= watch_second]
    if point:
        chosen = max(point, key=lambda c: (c.applies_from_watch or 0, c.revision))
        return chosen.offset_seconds, chosen
    wide = [c for c in known if c.applies_from_watch is None]
    if wide:
        chosen = max(wide, key=lambda c: (c.revision, c.offset_seconds, c.ref))
        return chosen.offset_seconds, chosen
    chosen = min(known, key=lambda c: (c.applies_from_watch or 0, c.revision))
    return chosen.offset_seconds, chosen


# ---------------------------------------------------------------------------
# Clue scoring
# ---------------------------------------------------------------------------


def condition_aware_distance(
    hearing: SheetHearing, slot: BellSlot, corrected_second: int
) -> tuple[int, str]:
    """Distance (seconds) from the corrected time to the slot anchor that the
    hearing's 铃况 should be judged against."""
    if hearing.condition == "late" and slot.late_delay_seconds is not None:
        return abs(corrected_second - slot.late_center()), "late_center"
    return abs(corrected_second - slot.scheduled_second), "scheduled"


def pair_cost(
    hearing: SheetHearing,
    slot: BellSlot,
    corrected_second: int,
    options: ReconcileOptions,
) -> tuple[float, int, str, float]:
    """Fused cost of pairing one hearing with one slot."""
    distance, anchor = condition_aware_distance(hearing, slot, corrected_second)
    cond_cost = -math.log(slot.condition_probability(hearing.condition))
    cost = (
        options.time_weight * distance / 60.0
        + options.condition_weight * cond_cost
    )
    if distance > options.plausible_seconds:
        cost += options.out_of_window_penalty
    return cost, distance, anchor, cond_cost


def time_ranking(
    hearing: SheetHearing,
    slots: list[BellSlot],
    corrected_second: int,
) -> list[dict[str, Any]]:
    """Condition-aware ranking used by the matcher (late rows judge against the
    slot's historical late center).  Each row also carries the raw distance to
    the *scheduled* time -- the literal time clue a duty officer reads first,
    which is exactly what can push a late ring toward the adjacent bell."""
    rows = []
    for slot in slots:
        distance, anchor = condition_aware_distance(hearing, slot, corrected_second)
        rows.append({
            "slot": slot.slot,
            "slot_index": slot.index,
            "distance_seconds": distance,
            "distance_label": fmt_clock(distance),
            "scheduled_distance_seconds": abs(corrected_second - slot.scheduled_second),
            "anchor": anchor,
            "scheduled_time": slot.scheduled_label,
            "late_center_time": fmt_clock(slot.late_center()) if slot.late_center() is not None else None,
        })
    rows.sort(key=lambda r: (r["distance_seconds"], r["slot_index"]))
    return rows


def raw_time_ranking(slots: list[BellSlot], corrected_second: int) -> list[dict[str, Any]]:
    """Rank slots purely by corrected time vs the published schedule."""
    rows = [
        {"slot": s.slot, "slot_index": s.index,
         "scheduled_distance_seconds": abs(corrected_second - s.scheduled_second),
         "scheduled_time": s.scheduled_label}
        for s in slots
    ]
    rows.sort(key=lambda r: (r["scheduled_distance_seconds"], r["slot_index"]))
    return rows


# ---------------------------------------------------------------------------
# Validation and global order-preserving injective matching (DP)
# ---------------------------------------------------------------------------


def validate_locks(
    hearings: list[SheetHearing], slots: list[BellSlot], signed: list[SignedLock]
) -> dict[str, int]:
    """Validate signed locks against the sheet/timetable and return slot->index."""
    slot_index = {s.slot: s.index for s in slots}
    hearing_pos = {h.hid: i for i, h in enumerate(hearings)}
    seen_h: set[str] = set()
    seen_s: dict[str, str] = {}
    ordered: list[tuple[int, int]] = []
    for lock in signed:
        if lock.hid not in hearing_pos:
            raise ValueError(f"signed hearing {lock.hid} is not on the sheet")
        if lock.slot not in slot_index:
            raise ValueError(f"signed slot {lock.slot} does not belong to this timetable")
        if lock.hid in seen_h:
            raise ValueError(f"hearing {lock.hid} has more than one signed lock")
        if lock.slot in seen_s:
            raise ValueError(
                f"slot {lock.slot} signed by both {seen_s[lock.slot]} and {lock.hid}"
            )
        seen_h.add(lock.hid)
        seen_s[lock.slot] = lock.hid
        ordered.append((hearing_pos[lock.hid], slot_index[lock.slot]))
    ordered.sort()
    for (_, qi), (_, qj) in zip(ordered, ordered[1:]):
        if qi >= qj:
            raise ValueError(
                "signed locks violate order preservation: "
                f"slot indices {qi} then {qj} along sheet order"
            )
    return slot_index


def dp_match(
    hearings: list[SheetHearing],
    slots: list[BellSlot],
    signed: list[SignedLock],
    offset_by_hid: dict[str, int],
    options: ReconcileOptions,
) -> dict[str, int]:
    """Return ``hid -> slot index`` for every hearing the DP keeps.

    Free hearings may be skipped (they become 待查).  Assigned slot indices are
    strictly increasing along sheet order; signed locks are fixed, block their
    slots and bound neighbouring free choices.
    """
    m = len(slots)
    slot_index = validate_locks(hearings, slots, signed)
    lock_slot = {lk.hid: slot_index[lk.slot] for lk in signed}
    blocked = set(lock_slot.values())

    # Upper bound for a free hearing: the slot of the nearest signed hearing
    # later in sheet order (a free assignment must stay strictly before it).
    next_signed_upper = [m] * len(hearings)
    later = m
    for i in range(len(hearings) - 1, -1, -1):
        next_signed_upper[i] = later
        if hearings[i].hid in lock_slot:
            later = min(later, lock_slot[hearings[i].hid])

    # dp[i] maps last-assigned slot index p (-1 = none yet) -> min cost after
    # processing hearings[0:i].
    dp: list[dict[int, float]] = [{-1: 0.0}]
    back: list[dict[int, tuple[int, str, int | None]]] = []

    for i, hearing in enumerate(hearings):
        cur: dict[int, float] = {}
        bk: dict[int, tuple[int, str, int | None]] = {}
        is_signed = hearing.hid in lock_slot
        forced = lock_slot.get(hearing.hid)
        corrected = hearing.watch_second - offset_by_hid.get(hearing.hid, 0)

        def relax(state: int, value: float, prev_state: int, kind: str, q: int | None) -> None:
            old = cur.get(state)
            if old is None or value < old:
                cur[state] = value
                bk[state] = (prev_state, kind, q)

        for prev_p, prev_val in dp[i].items():
            # Option 1: leave this hearing unmatched (pending). Signed rows
            # can never be skipped.
            if not is_signed:
                relax(prev_p, prev_val, prev_p, "skip", None)
            # Option 2: pair with a slot.
            candidates = [forced] if is_signed else range(m)
            for q in candidates:
                if q is None or q <= prev_p:
                    continue  # order preservation / no shared slot
                if not is_signed:
                    if q in blocked:
                        continue  # a signed bell position stays occupied
                    if q >= next_signed_upper[i]:
                        continue  # would reverse against a later signed lock
                    cost, _, _, _ = pair_cost(hearing, slots[q], corrected, options)
                    cost -= options.cardinality_reward
                else:
                    cost = 0.0  # signed ownership is fixed; clue cost is diagnostic
                relax(q, prev_val + cost, prev_p, "assign", q)

        dp.append(cur)
        back.append(bk)

    if not dp[-1]:  # pragma: no cover - skips always exist for free rows
        return dict(lock_slot)

    best_state = min(dp[-1], key=lambda p: (dp[-1][p], -p))
    assignment: dict[str, int] = {}
    state = best_state
    for i in range(len(hearings) - 1, -1, -1):
        prev_state, kind, q = back[i][state]
        if kind == "assign" and q is not None:
            assignment[hearings[i].hid] = q
        state = prev_state
    assignment.update(lock_slot)  # signed locks are always present
    return assignment


def legal_slots_for_row(
    hearing_pos: int,
    hearings: list[SheetHearing],
    slots: list[BellSlot],
    signed: list[SignedLock],
) -> list[int]:
    """Slot indices satisfying order/injectivity/lock bounds for one row."""
    slot_index = validate_locks(hearings, slots, signed)
    lock_slot = {lk.hid: slot_index[lk.slot] for lk in signed}
    blocked = set(lock_slot.values())
    hearing = hearings[hearing_pos]
    prev_q = -1
    for h in hearings[:hearing_pos]:
        if h.hid in lock_slot:
            prev_q = max(prev_q, lock_slot[h.hid])
    upper = len(slots)
    for h in hearings[hearing_pos + 1:]:
        if h.hid in lock_slot:
            upper = min(upper, lock_slot[h.hid])
    legal = []
    for q in range(len(slots)):
        if q <= prev_q or q >= upper:
            continue
        if hearing.hid not in lock_slot and q in blocked:
            continue
        legal.append(q)
    return legal


# ---------------------------------------------------------------------------
# History narrative and late-ring conflict policy
# ---------------------------------------------------------------------------


def history_note(slot: BellSlot, condition: str) -> str:
    counts = slot.condition_counts
    if not counts:
        return ""
    total = sum(counts.get(c, 0) for c in CONDITIONS)
    late = counts.get("late", 0)
    if condition == "late" and late > 0 and slot.late_delay_seconds is not None:
        return (
            f"同日型 {total} 个历史日中 {slot.slot} 铃位有 {late} 次晚响记录，"
            f"历史晚响中位延后约 {slot.late_delay_seconds // 60} 分钟"
            f"（晚响中心 {fmt_clock(slot.scheduled_second + slot.late_delay_seconds)}），"
            "该铃位的晚响次序与本行铃况一致。"
        )
    if late > 0:
        return f"同日型历史中 {slot.slot} 铃位曾出现 {late} 次晚响，次序上本铃位可容纳晚响。"
    if total:
        return f"同日型 {total} 个历史日中 {slot.slot} 铃位均按序响铃（无晚响/未响记录）。"
    return ""


def late_conflict_decision(
    *,
    corrected: int,
    q: int,
    ranking: list[dict[str, Any]],
    raw_best_index: int,
    slots: list[BellSlot],
    prev_assigned: int,
    next_assigned: int,
    blocked: set[int],
    options: ReconcileOptions,
) -> dict[str, Any]:
    """Resolve a late-ring row near an adjacent-bell boundary.

    ``ranking`` is the condition-aware ranking (late centers); ``raw_best_index``
    is the slot the naive corrected-time-vs-schedule clue points at.
    Returns ``{"action": "keep"|"override"|"pending", "reason": ...,
    "q"?: int, "candidates"?: list}``.  ``override`` moves the row to the
    earlier late-history bell when time evidence and order constraints allow;
    ``pending`` leaves it for the duty officer.
    """
    q_slot = slots[q]

    def late_fit(s: BellSlot) -> int | None:
        center = s.late_center()
        if center is None or s.condition_counts.get("late", 0) <= 0:
            return None
        return abs(corrected - center)

    # Case A: the DP put a late row on a later bell q immediately after an
    # earlier bell whose historical late window covers the corrected time.
    if q > 0:
        earlier = slots[q - 1]
        fit = late_fit(earlier)
        if fit is not None and fit <= options.late_spread_seconds:
            home_q = earlier.index
            feasible = (
                home_q > prev_assigned
                and home_q < next_assigned
                and home_q not in blocked
            )
            if feasible:
                return {
                    "action": "override", "q": home_q,
                    "reason": (
                        f"本行铃况为「晚响」，校正时刻 {fmt_clock(corrected)} 落在前一铃 "
                        f"{earlier.slot}（计划 {earlier.scheduled_label}，历史晚响中心 "
                        f"{fmt_clock(earlier.late_center())}）的晚响窗口内（偏差 "
                        f"{fmt_clock(fit)}）；同日型历史中该铃位有晚响次序。"
                        f"为避免把晚响签给隔壁的 {q_slot.slot}，按晚响归本铃 "
                        f"{earlier.slot} 处理，且不破坏不倒序/不重占。"
                    ),
                }
            return {
                "action": "pending",
                "candidates": [
                    {"slot": earlier.slot, "clue": "late_history",
                     "reason": f"晚响时间与 {earlier.slot} 的历史晚响窗吻合，但该铃位已被签认/次序占用"},
                    {"slot": q_slot.slot, "clue": "order",
                     "reason": "全局次序约束下本行当前合法铃位"},
                ],
                "reason": (
                    f"晚响线索指向相邻前铃 {earlier.slot}，但其铃位受已签归属或配对次序"
                    f"锁定无法改配；现配 {q_slot.slot} 又有把晚响签给隔壁铃的风险，"
                    "按规则留待查，需值班员核对现场签条后定夺。"
                ),
            }

    # Case B: the row stays on its earlier late-home while the raw schedule
    # time clue leans to another slot (often the adjacent next bell).
    q_fit = late_fit(q_slot)
    raw_other = slots[raw_best_index]
    if q_fit is not None and q_fit <= options.late_spread_seconds and raw_best_index != q:
        return {
            "action": "keep",
            "reason": (
                f"按校正时刻对计划钟面的裸距，时间线索偏向 {raw_other.slot}"
                f"（计划 {raw_other.scheduled_label}，裸距 {fmt_clock(abs(corrected - raw_other.scheduled_second))}）；"
                f"但本行铃况是晚响：校正时刻 {fmt_clock(corrected)} 与本铃 {q_slot.slot} 的历史晚响中心 "
                f"{fmt_clock(q_slot.late_center())} 仅差 {fmt_clock(q_fit)}，"
                "同日型晚响次序支持仍归本铃，不把晚响签给隔壁一铃。"
            ),
        }
    return {"action": "keep", "reason": ""}


def confidence_for(margin_seconds: float, options: ReconcileOptions) -> float:
    return max(0.05, min(0.99, 0.5 + margin_seconds / (2 * options.confidence_scale_seconds)))


# ---------------------------------------------------------------------------
# Main reconciliation entry point
# ---------------------------------------------------------------------------


def reconcile(
    hearings: list[SheetHearing | dict[str, Any]],
    slots: list[BellSlot | dict[str, Any]],
    corrections: Iterable[ClockCorrection | dict[str, Any]] = (),
    *,
    signed: list[SignedLock | dict[str, Any]] = (),
    knowledge_revision: int | None = None,
    offset_seconds: int | None = None,
    day_code: str | None = None,
    watch_ref: str | None = None,
    options: ReconcileOptions | None = None,
) -> ReconcilePlan:
    """Run the full 归铃 reconciliation for one synced sheet state."""
    opts = options or ReconcileOptions()
    hs = [h if isinstance(h, SheetHearing) else SheetHearing.from_dict(h) for h in hearings]
    ss = [s if isinstance(s, BellSlot) else BellSlot(**s) for s in slots]
    cc = [c if isinstance(c, ClockCorrection) else ClockCorrection.from_dict(c) for c in corrections]
    locks = [lock if isinstance(lock, SignedLock) else SignedLock.from_dict(lock) for lock in signed]

    hs.sort(key=lambda h: (h.seq, h.watch_second, h.hid))
    ss.sort(key=lambda s: s.index)
    slot_index = validate_locks(hs, ss, locks)
    lock_by_hid = {lock.hid: lock for lock in locks}
    blocked_indices = {slot_index[lock.slot] for lock in locks}

    revision = knowledge_revision
    if revision is None:
        revision = max((c.revision for c in cc), default=1 if offset_seconds is not None else 0)

    offset_by_hid: dict[str, int] = {}
    for h in hs:
        if offset_seconds is not None:
            off = offset_seconds
        else:
            off, _ = resolve_offset(h.watch_second, cc, knowledge_revision)
        offset_by_hid[h.hid] = off
    header_offset = offset_seconds if offset_seconds is not None else (
        resolve_offset(min(h.watch_second for h in hs), cc, knowledge_revision)[0] if hs else 0
    )

    dp_assignment = dp_match(hs, ss, locks, offset_by_hid, opts)

    # Nearest DP-assigned slot indices around each row (for late-override
    # feasibility checks that must preserve monotone pairing).
    dp_ordered = [(i, h.hid, dp_assignment[h.hid]) for i, h in enumerate(hs) if h.hid in dp_assignment]
    prev_assigned: dict[str, int] = {}
    next_assigned: dict[str, int] = {}
    for pos, (_, hid, q) in enumerate(dp_ordered):
        prev_assigned[hid] = dp_ordered[pos - 1][2] if pos > 0 else -1
        next_assigned[hid] = dp_ordered[pos + 1][2] if pos + 1 < len(dp_ordered) else len(ss)

    attributions: list[Attribution] = []

    for row_pos, h in enumerate(hs):
        corrected = h.watch_second - offset_by_hid[h.hid]
        ranking = time_ranking(h, ss, corrected)          # condition-aware (matcher)
        raw_ranking = raw_time_ranking(ss, corrected)     # clock-time vs schedule (clue 1)
        rank_by_slot = {r["slot_index"]: r for r in ranking}
        raw_best = raw_ranking[0]
        raw_runner = raw_ranking[1] if len(raw_ranking) > 1 else None
        raw_gap = (raw_runner["scheduled_distance_seconds"]
                   - raw_best["scheduled_distance_seconds"]) if raw_runner else 10**9
        is_signed = h.hid in lock_by_hid
        final_q = dp_assignment.get(h.hid)

        attr = Attribution(
            hid=h.hid, seq=h.seq, condition=h.condition,
            watch_second=h.watch_second, corrected_second=corrected,
            time_best_slot=raw_best["slot"],
            ranking=ranking,
        )

        # ---- Signed rows: frozen, never recomputed -----------------------
        if is_signed:
            lock = lock_by_hid[h.hid]
            q = slot_index[lock.slot]
            q_slot = ss[q]
            attr.status = "signed"
            attr.locked = True
            attr.slot = lock.slot
            attr.slot_index = q
            attr.confidence = 1.0
            attr.clue_conflict = raw_best["slot_index"] != q
            attr.reasons.append(
                f"手表 {fmt_clock(h.watch_second)}（铃况「{CONDITION_LABEL[h.condition]}」）"
                f"按签认时钟差校正为 {fmt_clock(corrected)}；已签认归属 {lock.slot} "
                f"（计划 {q_slot.scheduled_label}），铃位锁定。"
            )
            note = history_note(q_slot, h.condition)
            if note:
                attr.reasons.append(note)
            attr.reasons.append("晚到校时记录只重算未签部分，本行原归属继续占用该铃位。")
            attributions.append(attr)
            continue

        # ---- DP skipped the row: no legal global pairing ----------------
        if final_q is None:
            attr.status = "pending"
            attr.candidates = [
                {"slot": r["slot"], "distance_seconds": r["scheduled_distance_seconds"],
                 "reason": f"校正后时刻距 {r['slot']} 计划时刻 {fmt_clock(r['scheduled_distance_seconds'])}"}
                for r in raw_ranking[:2]
            ]
            attr.reasons.append(
                f"手表 {fmt_clock(h.watch_second)} 校正为 {fmt_clock(corrected)}；"
                "在不倒序、不重占且已签铃位锁定的全局最优配对中，本行未获得铃位"
                "（同一铃区可能有证据更吻合的听证，或铃位已被单内更早/已签听证占用），"
                "按规则留待查，需核对现场签条与校时记录。"
            )
            attributions.append(attr)
            continue

        q = final_q
        q_slot = ss[q]
        q_row = rank_by_slot[q]
        q_is_raw_best = raw_best["slot_index"] == q
        # The time clue is "ambiguous" when the two nearest *scheduled* bells
        # are adjacent and their raw gaps are within the policy band.
        time_ambiguous = bool(raw_runner) and raw_gap <= opts.ambiguous_gap_seconds and (
            abs(raw_best["slot_index"] - raw_runner["slot_index"]) == 1
        )
        clue_conflict = not q_is_raw_best

        attr.clue_conflict = clue_conflict
        attr.time_ambiguous = time_ambiguous
        q_raw_dist = abs(corrected - q_slot.scheduled_second)
        if q_is_raw_best:
            margin = (raw_runner["scheduled_distance_seconds"] - q_raw_dist) if raw_runner else 10**9
        else:
            margin = raw_best["scheduled_distance_seconds"] - q_raw_dist
        attr.confidence = confidence_for(margin, opts)

        reasons: list[str] = [
            f"手表 {fmt_clock(h.watch_second)}（铃况「{CONDITION_LABEL[h.condition]}」）"
            f"按钟差 δ={offset_by_hid[h.hid]:+d}s 校正为 {fmt_clock(corrected)}；"
            f"拟配 {q_slot.slot} 计划时刻 {q_slot.scheduled_label}，"
            f"对计划钟面裸距 {fmt_clock(q_raw_dist)}，按{q_row['anchor']}锚点距离 "
            f"{fmt_clock(q_row['distance_seconds'])}。"
        ]
        note = history_note(q_slot, h.condition)
        if note:
            reasons.append(note)

        downgrade_pending = False
        pending_candidates: list[dict[str, Any]] = []
        conflict_note = ""

        # ---- Constraint-forced recognition (checked before pending) ------
        legal = legal_slots_for_row(row_pos, hs, ss, locks)
        forced = q in legal and len(legal) == 1 and clue_conflict
        if forced:
            attr.forced_by_order = True

        # ---- Late-ring safety policy -------------------------------------
        if h.condition == "late":
            decision = late_conflict_decision(
                corrected=corrected, q=q, ranking=ranking,
                raw_best_index=raw_best["slot_index"], slots=ss,
                prev_assigned=prev_assigned.get(h.hid, -1),
                next_assigned=next_assigned.get(h.hid, len(ss)),
                blocked=blocked_indices, options=opts,
            )
            if decision["action"] == "override":
                q = decision["q"]
                q_slot = ss[q]
                q_row = rank_by_slot[q]
                attr.slot_index = q
                attr.confidence = max(attr.confidence, 0.85)
                conflict_note = decision["reason"]
                note2 = history_note(q_slot, h.condition)
                if note2 and note2 not in reasons:
                    reasons.append(note2)
            elif decision["action"] == "pending":
                downgrade_pending = True
                pending_candidates = decision.get("candidates", [])
                reasons.append(decision["reason"])
            elif decision.get("reason"):
                conflict_note = decision["reason"]

        # ---- Generic clue fight at an adjacent boundary ------------------
        # A uniquely order/lock-forced slot is *recommended* with rationale
        # rather than parked as 待查 (the duty officer wants fewer pending).
        if (not downgrade_pending and clue_conflict and time_ambiguous
                and not conflict_note and not forced):
            downgrade_pending = True
            pending_candidates = [
                {"slot": raw_best["slot"], "clue": "time",
                 "distance_seconds": raw_best["scheduled_distance_seconds"],
                 "reason": f"钟差校正后时间 {fmt_clock(corrected)} 距 {raw_best['slot']} "
                          f"计划时刻仅 {fmt_clock(raw_best['scheduled_distance_seconds'])}（时间线索）"},
                {"slot": q_slot.slot, "clue": "order",
                 "distance_seconds": q_raw_dist,
                 "reason": "次序/历史全局配对所选，满足不倒序、不重占与同日型响铃次序"},
            ]
            reasons.append(
                f"两条线索打架：钟差后的时间线索偏向 {raw_best['slot']}"
                f"（裸距 {fmt_clock(raw_best['scheduled_distance_seconds'])}），"
                f"历史响铃次序与全局配对支持 {q_slot.slot}"
                f"（裸距 {fmt_clock(q_raw_dist)}）；两候选为相邻铃位、裸距差仅 "
                f"{fmt_clock(raw_gap)}，现有记录无法定死，留待查并建议复核现场铃况签条。"
            )

        if forced and not conflict_note and not downgrade_pending:
            conflict_note = (
                f"时间线索虽略偏 {attr.time_best_slot}，但受配对不倒序、铃位不重占及"
                "已签铃位锁定约束，本行在全局次序中只有 "
                f"{q_slot.slot} 一个合法铃位，建议签该铃并在监查备注时间偏差。"
            )
        if conflict_note:
            reasons.append(conflict_note)

        # ---- Plausibility gate: no bell window explains this row --------
        if not downgrade_pending:
            final_anchor_dist = q_row["distance_seconds"]
            final_sched_dist = abs(corrected - q_slot.scheduled_second)
            if (final_anchor_dist > opts.plausible_seconds
                    and final_sched_dist > opts.plausible_seconds):
                downgrade_pending = True
                pending_candidates = [
                    {"slot": r["slot"], "distance_seconds": r["scheduled_distance_seconds"]}
                    for r in raw_ranking[:2]
                ]
                reasons.append(
                    f"校正时刻 {fmt_clock(corrected)} 距拟配 {q_slot.slot} 锚点 "
                    f"{fmt_clock(final_anchor_dist)}、距计划钟面 {fmt_clock(final_sched_dist)}，"
                    "均超出铃位合理偏差窗；可能是表差未覆盖或单上时间/铃况抄录有误，留待查。"
                )

        if downgrade_pending:
            attr.status = "pending"
            attr.slot = None
            attr.slot_index = None
            attr.candidates = pending_candidates or [
                {"slot": q_slot.slot, "distance_seconds": q_row["distance_seconds"]}
            ]
            attr.reasons = reasons
        else:
            attr.status = "assigned"
            attr.slot = q_slot.slot
            attr.slot_index = q
            attr.candidates = [
                {"slot": r["slot"], "distance_seconds": r["distance_seconds"],
                 "scheduled_time": r["scheduled_time"]}
                for r in ranking[:2]
            ]
            if not clue_conflict and not conflict_note:
                reasons.append("时间线索与同日型历史响铃次序线索一致，建议签给该铃。")
            elif clue_conflict and not conflict_note:
                tb_idx = raw_best["slot_index"]
                occupancy = ""
                if prev_assigned.get(h.hid) == tb_idx:
                    occupancy = f"时间线索首选的 {attr.time_best_slot} 已被单内更早的听证按序占用；"
                elif next_assigned.get(h.hid) == tb_idx:
                    occupancy = f"时间线索首选的 {attr.time_best_slot} 在配对次序上属于更晚的听证；"
                reasons.append(
                    f"两条线索存在偏差：{occupancy}"
                    f"按一条听证至多配一铃、配对不倒序、铃位不重占，本行建议归 {q_slot.slot}"
                    "（时间偏差已列明，签认前可结合现场签条复核）。"
                )
            attr.reasons = reasons

        attributions.append(attr)

    return ReconcilePlan(
        day_code=day_code, watch_ref=watch_ref,
        offset_seconds=header_offset, correction_revision=revision or 0,
        attributions=attributions,
        options={
            "ambiguous_gap_seconds": opts.ambiguous_gap_seconds,
            "late_spread_seconds": opts.late_spread_seconds,
            "plausible_seconds": opts.plausible_seconds,
        },
    )


def best_slot_code(slots: list[BellSlot], index: int) -> str:
    return slots[index].slot


# ---------------------------------------------------------------------------
# Recompute after a late clock correction
# ---------------------------------------------------------------------------


def signed_locks_from_plan(plan: ReconcilePlan) -> list[SignedLock]:
    return [
        SignedLock(hid=a.hid, slot=a.slot or "")
        for a in plan.attributions if a.status == "signed" and a.slot
    ]


def _as_slots(slots: list[BellSlot | dict[str, Any]]) -> list[BellSlot]:
    return [s if isinstance(s, BellSlot) else BellSlot(**s) for s in slots]


def recompute_after_correction(
    previous: ReconcilePlan,
    hearings: list[SheetHearing | dict[str, Any]],
    slots: list[BellSlot | dict[str, Any]],
    corrections: Iterable[ClockCorrection | dict[str, Any]],
    *,
    new_revision: int,
    options: ReconcileOptions | None = None,
    watch_ref: str | None = None,
) -> RecomputeResult:
    """Re-run attribution with a late-arriving correction.

    Signed rows from ``previous`` are carried forward as immutable locks; all
    other rows are recomputed under ``new_revision``.
    """
    opts = options or ReconcileOptions()
    slot_objs = _as_slots(slots)
    locks = signed_locks_from_plan(previous)
    new_plan = reconcile(
        hearings, slot_objs, corrections,
        signed=locks, knowledge_revision=new_revision,
        day_code=previous.day_code, watch_ref=watch_ref or previous.watch_ref,
        options=opts,
    )
    old_by_hid = previous.by_hid()
    slot_by_code = {s.slot: s for s in slot_objs}
    changes: list[RecomputeChange] = []
    warnings: list[str] = []

    for attr in new_plan.attributions:
        old = old_by_hid.get(attr.hid)
        if old is None:
            continue
        if attr.status == "signed":
            # Signed slots keep original ownership even if the new offset shifts
            # the corrected time away from the anchor: report drift only.
            slot = slot_by_code.get(attr.slot or "")
            if slot is not None:
                probe = SheetHearing(attr.hid, attr.seq, attr.watch_second, attr.condition)
                dist, _ = condition_aware_distance(probe, slot, attr.corrected_second)
                if dist > opts.plausible_seconds:
                    warnings.append(
                        f"已签听证 {attr.hid} 仍按原归属占用 {attr.slot} 铃位；"
                        f"新钟差下校正时刻 {fmt_clock(attr.corrected_second)} 距该铃锚点 "
                        f"{fmt_clock(dist)}，仅作漂移提示，不改签。"
                    )
            continue

        changed = (old.slot != attr.slot) or (old.status != attr.status)
        if not changed:
            continue
        if attr.status == "pending":
            reason = "重算后在锁定约束下无法稳定归属，转为待查"
        elif old.status == "pending" and attr.status == "assigned":
            reason = f"新钟差下可明确归铃 {attr.slot}"
        elif attr.slot != old.slot:
            reason = f"晚到校时改变校正时刻，未签配对由 {old.slot or '待查'} 改配 {attr.slot}"
        else:
            reason = "重算后状态更新"
        changes.append(RecomputeChange(
            hid=attr.hid, seq=attr.seq, condition=attr.condition,
            old_slot=old.slot, new_slot=attr.slot,
            old_status=old.status, new_status=attr.status,
            changed=True, reason=reason,
        ))

    locked_slots = {a.slot: a.hid for a in new_plan.attributions if a.status == "signed"}
    return RecomputeResult(plan=new_plan, changes=changes, locked_slots=locked_slots, warnings=warnings)


def monitor_feed(plan: ReconcilePlan, *, witness_prefix: str = "OFFLINE") -> list[dict[str, Any]]:
    """Project only signed attributions into the day-monitor observation shape.

    Unsigned suggestions and pending rows never enter 当天监查.
    """
    feed = []
    for a in plan.attributions:
        if a.status != "signed" or not a.slot:
            continue
        feed.append({
            "slot": a.slot,
            "heard": a.condition,
            "witness_ref": f"{witness_prefix}-{a.hid}",
            "hearing_hid": a.hid,
            "watch_time": fmt_clock(a.watch_second),
            "corrected_time": fmt_clock(a.corrected_second),
        })
    return feed
