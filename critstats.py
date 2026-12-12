"""Critical-success statistics, read straight from the gamelogs.

The engine already tails those files for the hold estimate, but it keeps no
per-pilot crit history: `stats["crit_events"]` is a single global counter and
mixes every pilot and every day. This module adds a second, independent
cursor over the same directory, so the crit rate can be shown per pilot
without disturbing the hold accounting (and without being disturbed by its
replays).

Two behaviours matter and are pinned by the tests:

* Incremental. Each file keeps its byte offset and any trailing partial
  line, so a 1 Hz refresh only reads what was appended since the last tick.
* Rebuilt on restart. The offset starts at zero, so a fresh process re-reads
  today's files and lands on the same numbers as the previous one. Nothing is
  persisted, so nothing can drift.

Drone ticks are excluded from the denominator: a mining drone yields 6-7
units per cycle and cannot score a critical success, so counting them halves
the apparent rate (measured 1.32 % instead of 2.4 % on a real fleet's logs).
"""

from __future__ import annotations

import re
import time
from pathlib import Path

# "[ 2026.12.09 13:43:05 ] (mining) ..."
TS_RE = re.compile(r"^\[\s*(\d{4})\.(\d\d)\.(\d\d) \d\d:\d\d:\d\d\s*\]")

# <color=#ff8dc169>46<color  - the units of a mining tick
QTY_RE = re.compile(r"You mined <font size=12><color=#ff8dc169>(\d+)<color")

CRIT_MARK = "Critical mining success"

# "Additional 46 units depleted from asteroid as residue" - the ore that
# never reaches the hold. Tags sit inside the number, so strip them first.
TAG_RE = re.compile(r"<[^>]*>")
RESIDUE_RE = re.compile(
    r"Additional\s+(\d+)\s+units?\s+depleted\s+from\s+asteroid",
    re.IGNORECASE)

# A drone tick yields 6-7 units of moon ore, a strip miner 37-47. Twenty
# units sits in the empty space between the two populations.
LASER_MIN_UNITS = 20

# How much appended text to read per refresh. A 1 Hz refresh appends at most
# a few kilobytes; this only caps a pathological first read of a huge file.
READ_CHUNK = 8 * 1024 * 1024


class CritCounter:
    """Per-pilot crit counts over the most recent day present in the logs."""

    def __init__(self, log_dir: Path | str | None):
        self.log_dir = Path(log_dir) if log_dir else None
        # path -> {off, rem, day, crits, cycles, drones}
        self._files: dict[str, dict] = {}
        # (log_id, day) -> (stamp, result), for the ledger's history tab
        self._day_cache: dict[tuple, tuple] = {}

    # -- internals ---------------------------------------------------------
    def _state(self, path: Path) -> dict:
        return self._files.setdefault(
            str(path), {"off": 0, "rem": "", "day": "", "crits": 0,
                        "cycles": 0, "drones": 0, "units": 0,
                        "drone_units": 0, "res_units": 0, "res_ticks": 0,
                        "res_laser": 0})

    def _consume(self, st: dict, text: str) -> None:
        lines = text.split("\n")
        st["rem"] = lines.pop()          # keep the unfinished tail
        for line in lines:
            m = TS_RE.match(line)
            if not m:
                continue
            day = "-".join(m.groups())
            if day != st["day"]:
                # Day rollover inside one file: the counters are for the day
                # being displayed, not for the file's whole lifetime.
                st["day"] = day
                st["crits"] = st["cycles"] = st["drones"] = 0
                st["units"] = st["drone_units"] = 0
                st["res_units"] = st["res_ticks"] = st["res_laser"] = 0
            if CRIT_MARK in line:
                st["crits"] += 1
                continue
            self._count(st, line)

    def _count(self, st: dict, line: str) -> None:
        """Accrue one already-day-filtered log line into a counter dict."""
        if CRIT_MARK in line:
            st["crits"] += 1
            return
        rm = RESIDUE_RE.search(TAG_RE.sub("", line))
        if rm:
            n = int(rm.group(1))
            st["res_ticks"] += 1
            st["res_units"] += n
            if n >= LASER_MIN_UNITS:
                st["res_laser"] += n
            return
        q = QTY_RE.search(line)
        if not q:
            return
        n = int(q.group(1))
        if n >= LASER_MIN_UNITS:
            st["cycles"] += 1
            st["units"] += n
        else:
            st["drones"] += 1
            st["drone_units"] += n

    def _derive(self, st: dict, day: str) -> dict:
        cycles, crits = st["cycles"], st["crits"]
        extracted = st["res_units"] + st["units"] + st["drone_units"]
        return {"day": day, "crits": crits, "cycles": cycles,
                "drones": st["drones"],
                "rate": (100.0 * crits / cycles) if cycles else 0.0,
                "res_units": st["res_units"], "res_ticks": st["res_ticks"],
                "waste": (100.0 * st["res_units"] / extracted) if extracted else 0.0,
                "waste_laser": (100.0 * st["res_laser"]
                                / (st["res_laser"] + st["units"])
                                if (st["res_laser"] + st["units"]) else 0.0)}

    def scan_day(self, log_id: str, day: str) -> dict:
        """Counters for one specific logged day, for the historical ledger.

        A full scan of that day's files, memoised for a minute: the ledger is
        opened rarely, and today's files keep growing underneath.
        """
        key = (log_id, day)
        now = time.time()
        hit = self._day_cache.get(key)
        if hit and now - hit[0] < 60:
            return hit[1]
        # The ledger keys days as "YYYY.MM.DD" (log format); accept the dashed
        # spelling too so callers can't silently match nothing.
        want = day.replace("-", ".")
        st = {"crits": 0, "cycles": 0, "drones": 0, "units": 0,
              "drone_units": 0, "res_units": 0, "res_ticks": 0,
              "res_laser": 0}
        if log_id and self.log_dir is not None and self.log_dir.is_dir():
            for path in sorted(self.log_dir.glob(f"*_{log_id}.txt")):
                try:
                    fh = open(path, encoding="utf-8", errors="replace")
                except OSError:
                    continue
                with fh:
                    for line in fh:
                        m = TS_RE.match(line)
                        if not m or ".".join(m.groups()) != want:
                            continue
                        self._count(st, line)
        out = self._derive(st, day)
        self._day_cache[key] = (now, out)
        return out

    # -- public ------------------------------------------------------------
    def scan(self, log_id: str) -> dict:
        """Count crits for the pilot whose log files end in `_<log_id>.txt`."""
        empty = {"day": "", "crits": 0, "cycles": 0, "drones": 0,
                 "rate": 0.0, "res_units": 0, "res_ticks": 0,
                 "waste": 0.0, "waste_laser": 0.0}
        if not log_id or self.log_dir is None or not self.log_dir.is_dir():
            return empty
        mine = []
        for path in sorted(self.log_dir.glob(f"*_{log_id}.txt")):
            st = self._state(path)
            mine.append(st)
            try:
                with open(path, "rb") as fh:
                    fh.seek(st["off"])
                    chunk = fh.read(READ_CHUNK)
                    st["off"] = fh.tell()
            except OSError:
                continue
            if chunk:
                self._consume(st, st["rem"] + chunk.decode("utf-8", "replace"))

        # Sum only this pilot's files, and only those on the most recent day:
        # a session that started yesterday is not part of today's rate.
        day = max((st["day"] for st in mine if st["day"]), default="")
        live = [st for st in mine if st["day"] == day]
        if not live:
            return empty
        crits = sum(st["crits"] for st in live)
        cycles = sum(st["cycles"] for st in live)
        crits_st = {"crits": crits, "cycles": cycles,
                    "drones": sum(st["drones"] for st in live),
                    "units": sum(st["units"] for st in live),
                    "drone_units": sum(st["drone_units"] for st in live),
                    "res_units": sum(st["res_units"] for st in live),
                    "res_ticks": sum(st["res_ticks"] for st in live),
                    "res_laser": sum(st["res_laser"] for st in live)}
        return self._derive(crits_st, day)
