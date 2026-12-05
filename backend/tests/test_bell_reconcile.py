"""Rule tests for the offline hearing-sheet -> bell-slot reconciliation engine.

These encode the duty-office contract from the task brief:
one hearing <= one bell, order-preserving pairing, no slot re-occupation,
signed slots frozen, late corrections recompute only unsigned rows, and
explicit recommend/pending reasoning when the two clues conflict.
"""
import random

import pytest

from domain.bell_reconcile import (
    BellSlot,
    ClockCorrection,
    ReconcileOptions,
    SheetHearing,
    SignedLock,
    fmt_clock,
    monitor_feed,
    normalize_condition,
    parse_clock,
    reconcile,
    recompute_after_correction,
)

# QW-STD standard-day profile as seeded for 青梧学校东校区:
# FIRST 08:00, BREAK 08:40 (late on 2/14 history days, median +7min),
# RETURN 09:00, FINISH 11:20.
SLOTS = [
    BellSlot("FIRST", 0, 8 * 3600, "class_start", None, {"ring": 14}),
    BellSlot("BREAK", 1, 8 * 3600 + 40 * 60, "break_start", 420,
             {"ring": 12, "late": 2}),
    BellSlot("RETURN", 2, 9 * 3600, "class_start", None, {"ring": 14}),
    BellSlot("FINISH", 3, 11 * 3600 + 20 * 60, "dismissal", None, {"ring": 14}),
]
SLOT_BY_CODE = {s.slot: s for s in SLOTS}


def H(hid, seq, watch, condition, **kw):
    return SheetHearing(hid=hid, seq=seq, watch_second=parse_clock(watch),
                        condition=normalize_condition(condition), **kw)


def plan_map(plan):
    return {a.hid: a for a in plan.attributions}


# ---------------------------------------------------------------------------
# Basic helpers
# ---------------------------------------------------------------------------

def test_clock_and_condition_parsing():
    assert parse_clock("08:00") == 8 * 3600
    assert parse_clock("08:00:05") == 8 * 3600 + 5
    assert fmt_clock(8 * 3600 + 5) == "08:00:05"
    assert normalize_condition("晚响") == "late"
    assert normalize_condition("没响") == "quiet"
    assert normalize_condition("RING") == "ring"
    with pytest.raises(ValueError):
        normalize_condition("嘟嘟嘟")


# ---------------------------------------------------------------------------
# Happy path: clock correction + history order agree
# ---------------------------------------------------------------------------

def test_clean_sheet_attributes_each_bell_once():
    hearings = [
        H("h1", 1, "08:01:05", "ring"),    # watch +60s fast -> 08:00:05 FIRST
        H("h2", 2, "08:47:30", "晚响"),      # -> 08:46:30, late BREAK window
        H("h3", 3, "09:01:10", "ring"),    # -> 09:00:10 RETURN
        H("h4", 4, "11:21:00", "ring"),    # -> 11:20:00 FINISH
    ]
    plan = reconcile(hearings, SLOTS, offset_seconds=60, day_code="QW-STD-D1",
                     watch_ref="W-07")
    got = {a.hid: (a.status, a.slot) for a in plan.attributions}
    assert got == {
        "h1": ("assigned", "FIRST"),
        "h2": ("assigned", "BREAK"),
        "h3": ("assigned", "RETURN"),
        "h4": ("assigned", "FINISH"),
    }
    assert plan.summary()["pending"] == 0
    # The late BREAK row carries the history-based rationale.
    h2 = plan_map(plan)["h2"]
    assert not h2.clue_conflict
    assert any("BREAK" in r and "晚响" in r for r in h2.reasons)


# ---------------------------------------------------------------------------
# Hard constraints: injectivity + order preservation
# ---------------------------------------------------------------------------

def test_pairing_is_injective_and_order_preserving():
    # Two hearings clustered around BREAK; naive nearest-time would collapse
    # both onto BREAK.  The global pairing must spread them in sheet order.
    hearings = [
        H("r1", 1, "08:00:05", "ring"),
        H("r2", 2, "08:40:20", "ring"),
        H("r3", 3, "08:41:00", "ring"),
        H("r4", 4, "09:00:10", "ring"),
    ]
    plan = reconcile(hearings, SLOTS, offset_seconds=0)
    assigned = [(a.seq, a.slot_index) for a in plan.attributions if a.status == "assigned"]
    slots_used = [idx for _, idx in assigned]
    assert len(slots_used) == len(set(slots_used))          # no slot re-occupation
    assert slots_used == sorted(slots_used)                 # no reversal
    by_hid = plan_map(plan)
    assert by_hid["r1"].slot == "FIRST"
    assert by_hid["r2"].slot == "BREAK"
    # r3 is time-tempted toward BREAK but BREAK is taken by the earlier row;
    # order constraint pushes it to the next bell with an explicit note.
    assert by_hid["r3"].slot == "RETURN"
    assert by_hid["r3"].clue_conflict is True
    assert any("不倒序" in r or "次序" in r for r in by_hid["r3"].reasons)


def test_signed_locks_reject_reversal_and_double_occupation():
    hearings = [H("a", 1, "08:00:05", "ring"), H("b", 2, "08:40:05", "ring")]
    with pytest.raises(ValueError):
        reconcile(hearings, SLOTS, signed=[SignedLock("a", "BREAK"),
                                          SignedLock("b", "FIRST")])
    with pytest.raises(ValueError):
        reconcile(hearings, SLOTS, signed=[SignedLock("a", "FIRST"),
                                          SignedLock("b", "FIRST")])
    with pytest.raises(ValueError):
        reconcile(hearings, SLOTS, signed=[SignedLock("ghost", "FIRST")])


# ---------------------------------------------------------------------------
# The duty officer's fear: a late ring must not be signed to the adjacent bell
# ---------------------------------------------------------------------------

def test_late_ring_with_raw_time_leaning_next_bell_is_recommended_to_own_late_bell():
    # Corrected 08:51:00: raw schedule distance is smaller to RETURN (09:00,
    # 9 min) than BREAK (08:40, 11 min), but the condition is 晚响 and
    # BREAK's historical late center is 08:47 (+7 min, 2/14 days).
    hearings = [H("L1", 1, "08:51:00", "late")]
    plan = reconcile(hearings, SLOTS, offset_seconds=0)
    a = plan_map(plan)["L1"]
    assert a.status == "assigned"
    assert a.slot == "BREAK"                      # not the adjacent RETURN
    assert a.time_best_slot == "RETURN"           # raw time clue did lean next
    assert a.clue_conflict is True
    joined = "\n".join(a.reasons)
    assert "RETURN" in joined and "隔壁" in joined
    assert "晚响" in joined and "BREAK" in joined


def test_late_row_blocked_by_signed_late_bell_goes_pending_with_both_candidates():
    # Earlier sheet row already signed to BREAK (the genuine late BREAK ring).
    # A second late observation at 08:51 fits BREAK's late window but BREAK is
    # locked; moving it to RETURN would be the feared adjacent mis-signing.
    hearings = [
        H("sB", 1, "08:47:30", "late"),
        H("L2", 2, "08:51:00", "late"),
    ]
    locks = [SignedLock("sB", "BREAK", actor="operator")]
    plan = reconcile(hearings, SLOTS, offset_seconds=0, signed=locks)
    by = plan_map(plan)
    assert by["sB"].status == "signed" and by["sB"].slot == "BREAK"
    assert by["L2"].status == "pending"
    cand_slots = {c["slot"] for c in by["L2"].candidates}
    assert {"BREAK", "RETURN"} <= cand_slots
    assert any("隔壁" in r or "签条" in r for r in by["L2"].reasons)


# ---------------------------------------------------------------------------
# Sign-off enters monitoring; unsigned never does
# ---------------------------------------------------------------------------

def test_monitor_feed_contains_only_signed_attributions():
    hearings = [
        H("h1", 1, "08:01:05", "ring"),
        H("h2", 2, "08:47:30", "late"),
        H("h3", 3, "09:01:10", "ring"),
    ]
    locks = [SignedLock("h1", "FIRST"), SignedLock("h2", "BREAK")]
    plan = reconcile(hearings, SLOTS, offset_seconds=60, signed=locks)
    feed = monitor_feed(plan)
    assert {(f["slot"], f["heard"]) for f in feed} == {
        ("FIRST", "ring"), ("BREAK", "late")
    }
    assert all(f["witness_ref"].startswith("OFFLINE-") for f in feed)


# ---------------------------------------------------------------------------
# Late clock correction: recompute unsigned; signed slots stay occupied
# ---------------------------------------------------------------------------

def test_late_correction_recomputes_unsigned_but_keeps_signed_ownership():
    hearings = [
        H("s1", 1, "08:01:05", "ring"),   # signed FIRST
        H("f1", 2, "08:52:00", "ring"),   # boundary row, flips with offset
    ]
    c1 = ClockCorrection(ref="CAL-0740", offset_seconds=60, revision=1)
    c2 = ClockCorrection(ref="CAL-LATE-0912", offset_seconds=420, revision=2,
                         arrived_at="2026-12-05T12:10:00+08:00",
                         note="晚到校时：同表快 7 分钟")
    # Stage 1: only the original +60s record is known.
    plan1 = reconcile(hearings, SLOTS, corrections=[c1], knowledge_revision=1,
                      signed=[SignedLock("s1", "FIRST")])
    p1 = plan_map(plan1)
    assert p1["s1"].status == "signed" and p1["s1"].slot == "FIRST"
    assert p1["f1"].slot == "RETURN"          # corrected 08:51 -> RETURN side

    # Stage 2: the late correction arrives (+420s); unsigned f1 recomputes.
    result = recompute_after_correction(
        plan1, hearings, SLOTS, [c1, c2], new_revision=2)
    p2 = plan_map(result.plan)
    assert p2["s1"].status == "signed"
    assert p2["s1"].slot == "FIRST"           # signed ownership unchanged
    assert result.locked_slots == {"FIRST": "s1"}
    assert p2["f1"].slot == "BREAK"            # corrected 08:45 -> BREAK side
    changes = {c.hid: c for c in result.changes}
    assert "f1" in changes
    assert changes["f1"].old_slot == "RETURN"
    assert changes["f1"].new_slot == "BREAK"
    assert not any(c.hid == "s1" for c in result.changes)  # signed not recomputed
    # The monitor still only carries the signed row.
    assert [f["slot"] for f in monitor_feed(result.plan)] == ["FIRST"]


def test_late_correction_does_not_move_signed_slot_even_if_drift_warns():
    hearings = [H("s1", 1, "08:01:05", "ring"), H("f1", 2, "09:01:10", "ring")]
    c1 = ClockCorrection("c1", 60, revision=1)
    c2 = ClockCorrection("c2", 1800, revision=2)   # watch 30 min fast
    plan1 = reconcile(hearings, SLOTS, corrections=[c1], knowledge_revision=1,
                      signed=[SignedLock("s1", "FIRST"), SignedLock("f1", "RETURN")])
    result = recompute_after_correction(plan1, hearings, SLOTS, [c1, c2],
                                        new_revision=2)
    p2 = plan_map(result.plan)
    assert p2["s1"].slot == "FIRST" and p2["f1"].slot == "RETURN"
    assert result.changes == []
    assert result.warnings  # drift is reported but ownership frozen


# ---------------------------------------------------------------------------
# Randomised invariant checks
# ---------------------------------------------------------------------------

def test_random_sheets_always_satisfy_hard_invariants():
    rng = random.Random(20261205)
    conditions = ["ring", "late", "quiet"]
    for trial in range(200):
        n = rng.randint(1, 8)
        hearings = []
        base = 8 * 3600 + rng.randint(-600, 6000)
        for i in range(n):
            hearings.append(SheetHearing(
                hid=f"t{trial}-{i}", seq=i + 1,
                watch_second=base + i * rng.randint(60, 900),
                condition=rng.choice(conditions)))
        locks = []
        if rng.random() < 0.5 and hearings:
            # Sign a random order-consistent prefix subset of distinct slots.
            k = rng.randint(1, min(3, n, len(SLOTS)))
            chosen_h = rng.sample(range(n), k)
            chosen_h = sorted(chosen_h)
            chosen_s = sorted(rng.sample(range(len(SLOTS)), k))
            # Enforce order consistency between chosen hearing positions and
            # slot indices by pairing ranks.
            for hp, si in zip(chosen_h, chosen_s):
                locks.append(SignedLock(hearings[hp].hid, SLOTS[si].slot))
        opts = ReconcileOptions()
        plan = reconcile(hearings, SLOTS, offset_seconds=rng.choice([0, 60, 300, -120]),
                         signed=locks, options=opts)
        assigned = [a for a in plan.attributions if a.status in ("assigned", "signed")]
        slot_ids = [a.slot for a in assigned]
        assert len(slot_ids) == len(set(slot_ids))
        idx_pairs = [(a.seq, a.slot_index) for a in assigned]
        assert idx_pairs == sorted(idx_pairs, key=lambda x: (x[0], x[1]))
        for lock in locks:
            a = plan_map(plan)[lock.hid]
            assert a.status == "signed" and a.slot == lock.slot
        # Every attribution has a non-empty rationale or pending reason.
        assert all(a.reasons for a in plan.attributions)
        # JSON serialisable for the API/artifact path.
        import json
        json.dumps(plan.to_dict(), ensure_ascii=False)
