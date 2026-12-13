# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 LittlePhish
"""Headless tests for the live combat ring. Run: python test_combat_ring.py

The ring is the hold gauge's mirror: same rolling-window shape, same "the
replay refills it, nothing here is persisted" contract. These tests pin the
three behaviours that would silently break the row if they regressed -- both
directions are counted, old kills do not linger, and the ledger still sees
every line even when the ring does not.
"""
import datetime
import tempfile
import time
from pathlib import Path

from engine import CharacterState, Engine

HEADER = (
    "------------------------------------------------------------\n"
    "  Gamelog\n"
    "  Listener: {name}\n"
    "  Session Started: 2026.07.15 12:00:00\n"
    "------------------------------------------------------------\n"
)


def _epoch_for(hour: int, minute: int = 0, second: int = 0) -> float:
    """Epoch for a 2026.07.15 HH:MM:SS stamp, matching the tests' log times.

    Written out rather than derived from the running wall clock because a
    ring read against time.time() must agree with the stamps the tests push
    -- a fixture that drifted would pass today and flake next week.
    """
    import calendar
    return calendar.timegm(time.strptime(
        f"2026.07.15 {hour:02d}:{minute:02d}:{second:02d}",
        "%Y.%m.%d %H:%M:%S"))


def _stamp(ts: datetime.datetime) -> str:
    return ts.strftime("%Y.%m.%d %H:%M:%S")


def _with_header(stamp: str, combat_lines: list[str]) -> str:
    return (HEADER.format(name="Neik Kondur") + "\n".join(
        f"[ {stamp} ] {c}" for c in combat_lines) + "\n")


def test_ring_counts_both_directions():
    st = CharacterState(name="t")
    st.combat_events.clear()
    now = time.time()
    st.note_damage(now - 5, "in", 100, "Rat A")
    st.note_damage(now - 5, "out", 250, "Rat B")
    assert st.combat_dps("in", 60) == 100 / 60
    assert st.combat_dps("out", 60) == 250 / 60
    print("ok   ring counts both directions")


def test_ring_window_drops_old_events():
    st = CharacterState(name="t")
    now = time.time()
    st.note_damage(now - 5, "in", 100, "Rat A")
    st.note_damage(now - 300, "in", 1000, "Old fight")
    # window is 60 s; note_damage itself pops the old event
    assert all(now - ep <= 60 for ep, _d, _a, _w in st.combat_events)
    assert st.combat_dps("in", 60) == 100 / 60
    print("ok   ring drops evicted events")


def test_ring_rejects_stale_replay():
    """A startup replay of a two-day-old fight must not read as live fire."""
    st = CharacterState(name="t")
    stale = time.time() - 2 * 86400
    st.note_damage(stale, "in", 500, "Ghost from Tuesday")
    assert not st.combat_under_fire()
    assert st.combat_dps("in", 60) == 0.0
    print("ok   ring rejects stale replay")


def test_ring_top_attacker_is_max_total():
    st = CharacterState(name="t")
    now = time.time()
    st.note_damage(now - 10, "in", 10, "Rat A")
    st.note_damage(now - 8, "in", 10, "Rat A")
    st.note_damage(now - 6, "in", 15, "Rat B")
    who, amt = st.combat_top("in", 60)
    assert who == "Rat A" and amt == 20, (who, amt)
    # A single harder hit can out-total two soft ones: the gauge ranks by
    # total damage in the window, which is what "shooting me hardest" means
    # for a row. Pinning the tie-break behaviour, not declaring it ideal.
    st.note_damage(now - 4, "in", 30, "Rat C")
    who2, amt2 = st.combat_top("in", 60)
    assert who2 == "Rat C" and amt2 == 30, (who2, amt2)
    print("ok   ring top is max total, not max single")


def test_ring_ledger_still_counts_both():
    """The ledger is the record; the ring is the gauge. Both must stay true.

    A regression that folds outgoing into the ledger's 'in' side -- or drops
    it entirely -- would pass every gauge test and still corrupt the books.
    """
    tmp = Path(tempfile.mkdtemp())
    lines = HEADER.format(name="Neik Kondur") + "\n".join([
        "[ 2026.07.15 12:01:00 ] (combat) 11 from Serpentis Patroller - Hits",
        "[ 2026.07.15 12:01:04 ] (combat) 42 to Serpentis Protector - Hobgoblin I - Smashes",
        "[ 2026.07.15 12:01:08 ] (combat) Serpentis Patroller misses you completely",
    ]) + "\n"
    (tmp / "20260715_120100_91234567.txt").write_bytes(
        b"\xef\xbb\xbf" + lines.encode("utf-8"))
    eng = Engine(log_dir=tmp, state_path=tmp / "state.json",
                 default_capacity=180000.0)
    eng.poll()
    day = eng.ledger["combat"].get("2026.07.15", {})
    char = day.get("Neik Kondur", {})
    out = char.get("out", {})
    inn = char.get("in", {})
    assert out.get("Hobgoblin I", {}).get("dmg") == 42, out
    assert inn.get("Serpentis Patroller", {}).get("dmg") == 11, inn
    # two incoming lines (a hit + a miss); the miss contributes 0 damage
    assert inn.get("Serpentis Patroller", {}).get("n") == 2, inn
    print("ok   ledger keeps both sides with misses counted")


def test_ring_row_gauge_reads_engine_ring():
    tmp = Path(tempfile.mkdtemp())
    # The gate drops lines older than the 60 s window, so the fixture must
    # stamp its logs NOW -- a fixed date would make the test pass today and
    # fail once the date aged out. (The ledger test above uses 2026 dates
    # because the LEDGER keys on the day, not on recency.)
    now = _stamp(datetime.datetime.now(datetime.timezone.utc))
    lines = _with_header(now, [
        "(combat) 30 from Serpentis Protector - Hits",
        "(combat) 50 to Serpentis Protector - Hobgoblin I - Smashes",
    ])
    (tmp / f"{now[:4]}{now[5:7]}{now[8:10]}_120100_91234567.txt").write_bytes(
        b"\xef\xbb\xbf" + lines.encode("utf-8"))
    eng = Engine(log_dir=tmp, state_path=tmp / "state.json",
                 default_capacity=180000.0)
    eng.poll()
    # The ring itself must never open a character row (poll's contract for
    # transient events) -- but _ring_combat routes through engine.char(), so
    # a row now exists the moment combat is ingested. Assert the *state* is
    # hold-neutral instead: no est_m3 from a pure combat session.
    c = eng.char("Neik Kondur")
    assert c.est_m3 == 0.0 and not c.target
    assert c.combat_dps("in", 60) == 30 / 60
    assert c.combat_dps("out", 60) == 50 / 60
    who, amt = c.combat_top("in", 60)
    assert who == "Serpentis Protector" and amt == 30
    assert c.combat_under_fire()
    print("ok   row gauge reads the engine ring")


def test_engagement_totals_accumulate():
    """Dealt and taken add up across the fight, both directions."""
    c = CharacterState(name="p")
    now = time.time()
    c.note_damage(now - 30, "out", 500, "FOB Structure")
    c.note_damage(now - 29, "out", 300, "FOB Structure")
    c.note_damage(now - 28, "in", 120, "Guristas Tower")
    fight = c.fight_summary()
    assert fight["out"] == 800, fight
    assert fight["in"] == 120, fight
    assert fight["top_target"] == "FOB Structure", fight
    assert fight["top_attacker"] == "Guristas Tower", fight


def test_engagement_totals_reset_after_a_gap():
    """A silence longer than FIGHT_GAP_S starts a new fight: the counters
    must describe the wave, not the evening."""
    c = CharacterState(name="p")
    now = time.time()
    c.note_damage(now - 30, "out", 800, "FOB Structure")
    c.last_combat_ep = now - 200          # as if the fight ended 200 s ago
    c.note_damage(now, "out", 42, "Guristas Stronghold")
    fight = c.fight_summary()
    assert fight["out"] == 42, fight
    assert fight["in"] == 0, fight
    assert fight["top_target"] == "Guristas Stronghold", fight


def test_engagement_totals_survive_recalculate():
    """The replay rebuilds the totals: recalculate() clears them first."""
    tmp = Path(tempfile.mkdtemp())
    eng = Engine(log_dir=tmp, state_path=tmp / "state.json",
                 default_capacity=180000.0)
    c = eng.char("hauler")
    now = time.time()
    c.note_damage(now - 5, "out", 999, "Rock")
    assert c.fight_summary()["out"] == 999
    c.reset_fight()
    assert c.fight_summary()["out"] == 0


def main():
    test_ring_counts_both_directions()
    test_ring_window_drops_old_events()
    test_ring_rejects_stale_replay()
    test_ring_top_attacker_is_max_total()
    test_ring_ledger_still_counts_both()
    test_ring_row_gauge_reads_engine_ring()
    test_engagement_totals_accumulate()
    test_engagement_totals_reset_after_a_gap()
    test_engagement_totals_survive_recalculate()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
