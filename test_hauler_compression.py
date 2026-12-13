# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 LittlePhish
"""Headless tests for hauler in-hold compression. Run: python test_hauler_compression.py

The hauler (Orca) compresses INTO his own ore hold: the raw stack leaves the
hold, the compressed stack takes its place as cargo. A miner compresses for
an unload; the hauler compresses for density. The tests pin that the
hauler's hold keeps the compressed volume while a miner's hold empties per
compressed_leaves_hold -- and that compressed ore in the hauler's hold is NOT
a 'transfer' the counter double-counts.
"""
import tempfile
import time
import calendar
from pathlib import Path

from engine import Engine

HEADER = (
    "------------------------------------------------------------\n"
    "  Gamelog\n"
    "  Listener: {name}\n"
    "  Session Started: 2026.07.15 12:00:00\n"
    "------------------------------------------------------------\n"
)

# Zeolites: 10.0 m3/u, Compressed Zeolites: 0.1 m3/u (engine table).
def _log_for(name: str, lines: list[str], stamp: str) -> bytes:
    body = (HEADER.format(name=name) + "\n".join(lines) + "\n")
    return b"\xef\xbb\xbf" + body.encode("utf-8")


def _engine(tmp, sink_pilot):
    eng = Engine(log_dir=tmp, state_path=tmp / "state.json",
                 default_capacity=180000.0)
    eng.sink_pilot = sink_pilot
    return eng


def test_hauler_keeps_compressed_cargo():
    """Hauler compresses 100 Zeolites in his ore hold: 1000 m3 raw leaves,
    0.1 m3 compressed cargo remains. The hold is nearly empty but not zero,
    and the delta went through, not a blank."""
    tmp = Path(tempfile.mkdtemp())
    stamp = time.strftime("%Y.%m.%d %H:%M:%S", time.gmtime())
    if stamp.startswith("2026."):
        pass
    lines = ["[ 2026.12.11 12:00:00 ] (mining) You mined 1000 units of Zeolites",
             "[ 2026.12.11 12:01:00 ] (notify) Successfully compressed Zeolites "
             "into 1000 Compressed Zeolites."]
    (tmp / "20261211_120000_1933467808.txt").write_bytes(
        _log_for("hauler", lines, stamp))
    eng = _engine(tmp, sink_pilot="hauler")
    eng.poll()
    c = eng.char("hauler")
    raw = 1000 * 10.0
    comp = 1000 * 0.1
    est_after_raw = c.est_m3
    # after both lines: est = raw mined - (raw - comp) = comp
    assert abs(est_after_raw - comp) < 5.0, (est_after_raw, comp)
    assert eng.chars["hauler"].est_m3 > 0
    print("ok   hauler hold keeps compressed cargo:", round(est_after_raw, 2), "m3")


def test_miner_hold_empties_on_compress():
    """A miner compresses to UNLOAD: with compressed_leaves_hold the hold
    goes to zero and the volume is not retained."""
    tmp = Path(tempfile.mkdtemp())
    lines = ["[ 2026.12.11 12:00:00 ] (mining) You mined 1000 units of Zeolites",
             "[ 2026.12.11 12:01:00 ] (notify) Successfully compressed Zeolites "
             "into 1000 Compressed Zeolites."]
    (tmp / "20261211_120000_90291142.txt").write_bytes(
        _log_for("miner1", lines, "2026.12.11"))
    eng = _engine(tmp, sink_pilot="hauler")
    eng.poll()
    c = eng.char("miner1")
    assert c.est_m3 < 1.0, c.est_m3  # fully unloaded
    print("ok   miner hold empties on compression:", round(c.est_m3, 2), "m3")


def test_compressed_stays_not_a_transfer():
    """The in-hold compression must not be counted as a fleet transfer: the
    sink counts only miner resets, not the hauler's own compression."""
    # (the sink is fed by reset_char/reset path in app.py, not by compression
    # events -- here we assert the engine doesn't misroute compression into
    # transfer accounting, which it never did; the guard lives in app.py.)
    tmp = Path(tempfile.mkdtemp())
    lines = ["[ 2026.12.11 12:00:00 ] (mining) You mined 1000 units of Zeolites",
             "[ 2026.12.11 12:01:00 ] (notify) Successfully compressed Zeolites "
             "into 1000 Compressed Zeolites."]
    (tmp / "20261211_120000_1933467808.txt").write_bytes(
        _log_for("hauler", lines, "2026.12.11"))
    eng = _engine(tmp, sink_pilot="hauler")
    eng.poll()
    assert eng.transfer_sink_m3 == 0.0
    print("ok   in-hold compression is not a transfer")


def test_no_sink_pilot_falls_back():
    """With sink_pilot empty, nobody compresses in-hold: every compression
    follows compressed_leaves_hold."""
    tmp = Path(tempfile.mkdtemp())
    lines = ["[ 2026.12.11 12:00:00 ] (mining) You mined 1000 units of Zeolites",
             "[ 2026.12.11 12:01:00 ] (notify) Successfully compressed Zeolites "
             "into 1000 Compressed Zeolites."]
    (tmp / "20261211_120000_1933467808.txt").write_bytes(
        _log_for("hauler", lines, "2026.12.11"))
    eng = _engine(tmp, sink_pilot="")
    eng.poll()
    assert eng.char("hauler").est_m3 < 1.0
    print("ok   no hauler set: compression unloads like a miner's")


def main():
    test_hauler_keeps_compressed_cargo()
    test_miner_hold_empties_on_compress()
    test_compressed_stays_not_a_transfer()
    test_no_sink_pilot_falls_back()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
