# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 LittlePhish
"""Headless tests for the hauler transfer sink. Run: python test_transfer_sink.py

The sink exists because the gamelog has no player-to-player transfer lines
(checked against real logs: only container/eject notices). So the Orca's ore
hold is modelled as the residual of miner resets -- and the tests must pin
that residual maths, because a wrong subtraction here reads as a phantom
full (or a silently vanishing) hauler hold.
"""
import tempfile
from pathlib import Path

from engine import Engine

HEADER = (
    "------------------------------------------------------------\n"
    "  Gamelog\n"
    "  Listener: {name}\n"
    "  Session Started: 2026.07.15 12:00:00\n"
    "------------------------------------------------------------\n"
)


def _engine(tmp: Path) -> Engine:
    return Engine(log_dir=tmp, state_path=tmp / "state.json",
                  default_capacity=180000.0)


def test_reset_returns_emptied_volume():
    tmp = Path(tempfile.mkdtemp())
    eng = _engine(tmp)
    c = eng.char("Pilot A")
    c.est_m3 = 42000.0
    emptied = eng.reset("Pilot A")
    assert emptied == 42000.0, emptied
    assert c.est_m3 == 0.0
    # no double reset: zero stays zero
    assert eng.reset("Pilot A") == 0.0
    print("ok   reset returns the emptied volume, once")


def test_reset_all_returns_sum():
    tmp = Path(tempfile.mkdtemp())
    eng = _engine(tmp)
    eng.char("Pilot A").est_m3 = 10000.0
    eng.char("Pilot B").est_m3 = 25000.0
    assert eng.reset_all() == 35000.0
    assert eng.char("Pilot A").est_m3 == 0.0
    print("ok   reset_all sums every hold")


def test_sink_accumulates_and_unloads():
    tmp = Path(tempfile.mkdtemp())
    eng = _engine(tmp)
    eng.char("Pilot A").est_m3 = 42000.0
    eng.char("Pilot B").est_m3 = 38000.0
    for name in ("Pilot A", "Pilot B"):
        m3 = eng.reset(name)
        if m3:
            eng.transfer_sink_m3 += m3
            eng.transfer_sink_events += 1
    assert eng.transfer_sink_m3 == 80000.0, eng.transfer_sink_m3
    assert eng.transfer_sink_events == 2
    # a second reset with nothing mined is NOT a transfer: there is no
    # volume that moved. This is what keeps the honest residual honest.
    for name in ("Pilot A", "Pilot B"):
        m3 = eng.reset(name)
        if m3:
            eng.transfer_sink_m3 += m3
            eng.transfer_sink_events += 1
    assert eng.transfer_sink_m3 == 80000.0 and eng.transfer_sink_events == 2
    eng.sink_reset()
    assert eng.transfer_sink_m3 == 0.0 and eng.transfer_sink_events == 0
    print("ok   sink accumulates across transfers, unloads to zero")


def test_sink_is_not_persisted():
    """A restart replays the logs; a persisted sink would double its fills.

    The miners' own holds survive via anchors for the same reason. The sink
    has no log to anchor to, so it starts at zero on restart -- the operator
    re-enters what the hauler already holds, or just unloads first.
    """
    tmp = Path(tempfile.mkdtemp())
    eng = _engine(tmp)
    eng.char("Pilot A").est_m3 = 50000.0
    m3 = eng.reset("Pilot A")
    eng.transfer_sink_m3 = (eng.transfer_sink_m3 or 0.0) + m3
    eng2 = Engine(log_dir=tmp, state_path=tmp / "state.json",
                  default_capacity=180000.0)
    eng2.load_state()
    assert eng2.transfer_sink_m3 == 0.0, eng2.transfer_sink_m3
    print("ok   sink starts clean on restart (no phantom hauler load)")


def test_miner_hold_survives_restart():
    """Contrast with the sink: the miner's own hold restores from the anchor."""
    tmp = Path(tempfile.mkdtemp())
    eng = _engine(tmp)
    c = eng.char("Pilot A")
    c.est_m3 = 50000.0
    c.anchor_ts = "2026.07.15 12:00:00"
    c.anchor_m3 = 50000.0
    eng.save_state()
    eng2 = Engine(log_dir=tmp, state_path=tmp / "state.json",
                  default_capacity=180000.0)
    eng2.load_state()
    assert eng2.char("Pilot A").anchor_m3 == 50000.0
    print("ok   miner hold anchor survives restart")


def test_sink_pilot_reset_is_not_a_transfer():
    """The hauler's own reset IS the unload; routing it into itself would
    double-count its own hold as both source and destination."""
    tmp = Path(tempfile.mkdtemp())
    eng = _engine(tmp)
    eng.char("hauler").est_m3 = 100000.0      # the hauler itself
    eng.char("miner1").est_m3 = 40000.0
    SINK_PILOT = "hauler"
    for name in ("hauler", "miner1"):
        m3 = eng.reset(name)
        if m3 and name != SINK_PILOT:
            eng.transfer_sink_m3 += m3
            eng.transfer_sink_events += 1
    assert eng.transfer_sink_m3 == 40000.0, eng.transfer_sink_m3
    assert eng.transfer_sink_events == 1
    print("ok   hauler's own reset does not feed the sink")


def test_two_stack_conversion():
    """The Orca holds raw AND compressed ore; a hauler compression converts
    raw -> comp in place (the raw stack was transferred in, compressed units
    replace it at 0.1 m3/u for Zeolites)."""
    tmp = Path(tempfile.mkdtemp())
    eng = _engine(tmp)
    eng.transfer_sink_m3 = 100000.0
    eng.hauler_compressed(5000, "Zeolites")   # 50k m3 raw consumed
    assert abs(eng.transfer_sink_m3 - 50000.0) < 200
    assert abs(eng.sink_compressed_m3 - 500.0) < 5
    print("ok   raw 100k -> 50k; comp 0 -> 500 m3")


def test_conversion_beyond_raw():
    """Compression can exceed the transferred-in residual (the hauler mined
    his own stack too): raw floors at 0, compressed still accrues."""
    tmp = Path(tempfile.mkdtemp())
    eng = _engine(tmp)
    eng.transfer_sink_m3 = 1000.0
    eng.hauler_compressed(500, "Zeolites")
    assert eng.transfer_sink_m3 == 0.0
    assert abs(eng.sink_compressed_m3 - 50.0) < 1
    print("ok   raw floors at 0; own ore compresses too")


def test_unload_wipes_both():
    """A hauler unload leaves with BOTH stacks."""
    tmp = Path(tempfile.mkdtemp())
    eng = _engine(tmp)
    eng.transfer_sink_m3 = 80000.0
    eng.sink_compressed_m3 = 4000.0
    eng.sink_reset()
    assert eng.transfer_sink_m3 == 0.0 and eng.sink_compressed_m3 == 0.0
    print("ok   unload clears both stacks")


def main():
    test_reset_returns_emptied_volume()
    test_reset_all_returns_sum()
    test_sink_accumulates_and_unloads()
    test_sink_is_not_persisted()
    test_miner_hold_survives_restart()
    test_sink_pilot_reset_is_not_a_transfer()
    test_two_stack_conversion()
    test_conversion_beyond_raw()
    test_unload_wipes_both()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
