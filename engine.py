# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 LittlePhish
"""Log-watching / ore-hold-estimation engine for Ore Hold Watcher.

Pure Python (no Qt) so it can be unit-tested headless. The GUI drives it by
calling Engine.poll() periodically and consuming the returned events.

How it works
------------
EVE Online writes one gamelog file per client session to
  %USERPROFILE%/Documents/EVE/logs/Gamelogs/YYYYMMDD_HHMMSS(_charid).txt
Each file starts with a header block containing "Listener: <Character Name>".
We tail every file modified within `lookback_hours`, parse mining result
lines, convert mined units -> m3 via the ore table, and accumulate an
estimated ore hold fill per character. The estimate is reset manually by the
user (when they unload) or calibrated to a known m3 value.
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import ores

log = logging.getLogger("orewatcher.engine")

# ---------------------------------------------------------------------------
# Line parsing
# ---------------------------------------------------------------------------

# [ 2026.07.15 12:34:56 ] (mining) message...
LINE_RE = re.compile(
    r"^\[\s*(?P<ts>\d{4}\.\d{2}\.\d{2}\s+\d{2}:\d{2}:\d{2})\s*\]\s*"
    r"\((?P<channel>[^)]+)\)\s*(?P<msg>.*)$"
)

LISTENER_RE = re.compile(r"Listener:\s*(?P<name>.+?)\s*$")

TAG_RE = re.compile(r"<[^>]+>")  # strip <color=...>, <b>, etc.
GRADE_SUFFIX_RE = re.compile(r"\s+[ivx]+-grade$", re.IGNORECASE)

# Number like 1,244 or 1 244 or 1'244 or 1244
_NUM = r"[\d][\d,.  '\s]*"

# Default mining patterns; overridable via settings.json ("mining_patterns").
# Tried in order against the tag-stripped message of (mining)/(notify)/(info)
# channel lines. Must expose named groups 'qty' and 'ore'.
DEFAULT_MINING_PATTERNS = [
    # "You have successfully mined 1,244 units of Veldspar" (and variants).
    # "an additional" catches the critical-mining-success bonus line, which
    # is otherwise identical - see CRIT_RE.
    rf"You\s+(?:have\s+)?(?:successfully\s+)?min(?:ed|e)\s+(?:an\s+additional\s+)?(?P<qty>{_NUM})\s+units?\s+of\s+(?P<ore>.+?)\s*[.!]*\s*$",
    # "Your mining laser/harvester ... extracted 1,244 units of Blue Ice"
    rf"(?:extract(?:ed|s)|harvest(?:ed|s)|acquir(?:ed|es))\s+(?P<qty>{_NUM})\s+units?\s+of\s+(?P<ore>.+?)\s*[.!]*\s*$",
    # "1,244 units of Veldspar was mined / transferred to your ore hold"
    rf"^(?P<qty>{_NUM})\s+units?\s+of\s+(?P<ore>.+?)\s+(?:was|were|has been|have been)\s+(?:mined|extracted|transferred|deposited)",
]

MINING_CHANNELS = {"mining", "notify", "info"}

# "(mining) Critical mining success! You mined an additional 2 units of
#  White Glaze" - verified in a real gamelog (ice, 2026.08.21).
#
# This is BONUS yield on top of the cycle's normal tick, and that normal tick
# is logged as its own line at the same timestamp. So the crit line is extra
# units, never a restatement of the tick - it must be counted, or the hold
# estimate silently runs low. Flagged rather than merely counted so crits can
# be reported: nothing else in the log says the ship rolled well.
CRIT_RE = re.compile(r"critical\s+mining\s+success", re.IGNORECASE)

# "(mining) Additional 13 units depleted from asteroid as residue"
# Verified in real gamelogs. These units leave the ASTEROID but never enter
# the ore hold, so they must not touch est_m3 - but they do count against a
# scanned rock. The line carries no ore name; it is paired to the character's
# most recent mining tick (see RESIDUE_PAIR_S).
RESIDUE_RE = re.compile(
    rf"Additional\s+(?P<qty>{_NUM})\s+units?\s+depleted\s+from\s+asteroid",
    re.IGNORECASE,
)

# Max gap between a mining tick and the residue line belonging to it. In real
# logs the pair lands within the same timestamp second.
RESIDUE_PAIR_S = 2.0

# "[ ts ] (None) Jumping from AK-LNZ to NV-ZHM" - verified in real gamelogs.
# Note the channel is "None", not a mining channel, so this is matched before
# the MINING_CHANNELS filter. A gate jump always changes system, and asteroids
# are grid-local, so it always invalidates a tracked rock.
# "(notify) Your Mining Foreman Burst II has applied bonuses to 2 fleet
#  members." - the Orca's boost cycle, one line per module per ~60 s.
BOOST_RE = re.compile(
    r"Your\s+(?P<module>[^<]+?Burst\s+(?:II|I))\b.*?"
    r"applied bonuses to\s+(?P<recips>\d+)\s+fleet members?",
    re.IGNORECASE,
)
# charges ran out: the boost went DARK until reloaded (~36 s)
BOOST_OUT_RE = re.compile(r"(?P<module>[^<]+?Burst\s+(?:II|I))\s+has run out of charges", re.IGNORECASE)

SYSTEM_CHANGE_RE = re.compile(
    r"Jumping from\s+(?P<from_sys>.+?)\s+to\s+(?P<to_sys>.+?)\s*$",
    re.IGNORECASE,
)

# "(notify) Successfully compressed Glistening Zeolites into 794 Compressed
#  Glistening Zeolites."  Compression is 1:1 by units (verified against real
# logs), so N compressed units consumed N raw units; the hold shrinks by
# N * (raw_vol - compressed_vol).
COMPRESS_RE = re.compile(
    rf"Successfully compressed\s+(?P<ore>.+?)\s+into\s+(?P<qty>{_NUM})\s+"
    rf"(?:units?\s+of\s+)?(?:Batch\s+)?Compressed\s+",
    re.IGNORECASE,
)

def now_ts() -> str:
    """Current time in EVE log-timestamp format (EVE time == UTC).
    The zero-padded format compares correctly as a plain string."""
    return time.strftime("%Y.%m.%d %H:%M:%S", time.gmtime())


def ts_to_epoch(ts: str) -> float:
    """Log timestamp ('2026.07.16 11:15:33', UTC) -> unix epoch."""
    try:
        return calendar.timegm(time.strptime(ts, "%Y.%m.%d %H:%M:%S"))
    except ValueError:
        return 0.0


RATE_WINDOW_S = 600   # mining rate = volume over the last 10 minutes
COMBAT_WINDOW_S = 60  # combat ring: dps gauges over the last minute
EWAR_WINDOW_S = 45    # an ewar cycle repeats ~every 10-20 s; a quiet 45 s
                      # window means the module stopped cycling on us
FIGHT_GAP_S = 120      # no combat line for 2 min ends the engagement: the
                      # damage counters reset, so the numbers describe THIS
                      # fight and not a whole evening of shooting
BOOST_RING_S = 120    # boost ring: bursts re-apply every ~60 s; after 2x
                      # that with nothing, the boost is presumed down
RATE_IDLE_S = 300     # no cycle for 5 min -> treat as not mining (no ETA)
# A pilot is "on screen" while his client writes log lines. A strip miner
# lands a tick every ~180 s, so the window must clear that with margin or a
# working miner would blink out between cycles.
ACTIVE_WINDOW_S = 300

# Ticks arrive in BURSTS, not one at a time: several lasers on one ship land
# within a few seconds of each other, and a residue line lands within 2 s of
# the tick it belongs to. Anything closer together than this is the same
# cycle, so counting raw lines badly overstates how much evidence we have.
# Measured against real logs: 3-laser bursts land inside ~3 s, cycles repeat
# every 30-60 s.
BURST_GAP_S = 10.0

# A rock rate needs one full cycle between bursts before it means anything -
# the residue share varies by crystal and ship, so it is measured, never
# assumed. The span floor only rejects gaps too short to be a real cycle;
# two lasers firing 2 s apart must never read as 780 units/min.
ROCK_WARMUP_BURSTS = 2
ROCK_WARMUP_S = 30.0


HOLD_FULL_MARKERS = (
    "ore hold is full",
    "mining hold is full",
    "cargo hold is full",
    "is full and cannot accept",
)

# lines that look like mining but must NOT be counted
EXCLUDE_MARKERS = ("residue", "wasted", "lost")

# "(notify) Mining Drone I deactivates as it finds the resource it was
# harvesting a pale shadow of its former glory."  Verified in real logs: the
# harvester shut off because its rock ran out.
#
# The sentence is NOT drone-specific - an ORE Ice Harvester emits it verbatim
# (2026.08.21 sample), and so do strip miners. Matching on "Mining Drone" made
# this invisible to every ice and barge pilot, who are exactly the people with
# a rock worth tracking. Match the sentence and capture whatever said it: this
# is the only OBSERVED rock-pop signal in the log, and an observed pop
# outranks arithmetic (spec D4).
DRONE_STOP_RE = re.compile(
    r"^(?P<module>.+?)\s+deactivates as it finds the resource",
    re.IGNORECASE)

# --- crystal destroyed (volatility) ---
# "Modulated Strip Miner II deactivates due to the destruction of the
#  Ubiquitous Moon Mining Crystal Type A II it was fitted with."
# The only observed signal that a crystal is gone: the client shows no wear
# and no warning, and the module stays offline until a crystal is reloaded
# and the module reactivated. Verified against 2026.12.08-09 logs.
CRYSTAL_BROKEN_RE = re.compile(
    r"^(?P<module>.+?)\s+deactivates due to the destruction of the\s+"
    r"(?P<crystal>.+?)\s+it was fitted with",
    re.IGNORECASE)


# --- damage, both directions ------------------------------------------------
# Real lines carry colour markup around every token, and the tail is not
# fixed-width, so the quality is read from the END after stripping tags:
#   <b>7</b> ... from <b>Serpentis Safeguard</b> - Hits
#   45 to Serpentis Patroller - Hobgoblin I - Smashes
#   1587 to Raeghoscon - asd[.D1CK](Tatara) - Caldari Navy Inferno HML - Hits
COMBAT_QUALITIES = {"wrecks", "smashes", "penetrates", "hits", "grazes",
                    "glances off", "glances", "scratches", "misses"}
COMBAT_DAMAGE_RE = re.compile(
    r"^(?P<dmg>\d[\d,\s.]*)\s+(?P<dir>from|to)\s+(?P<rest>.+)$",
    re.IGNORECASE)
COMBAT_MISS_RE = re.compile(r"^(?P<who>.+?)\s+misses\s+", re.IGNORECASE)


def parse_damage_line(line: str):
    """(dir, who, damage, weapon) for one damage line, else None.

    Returned even when the line is incoming damage from an NPC: a ledger wants
    everything the client saw, not only the hostile-player subset the alerts
    act on.
    """
    plain = TAG_RE.sub("", line)
    m = re.search(r"\(combat\)\s*(?P<body>.+)$", plain)
    if not m:
        return None
    body = m.group("body").strip()
    miss = COMBAT_MISS_RE.match(body)
    if miss:
        return ("in", miss.group("who").strip(), 0, "")
    d = COMBAT_DAMAGE_RE.match(body)
    if not d:
        return None                        # EWAR, notifications: not damage
    amount = re.sub(r"[^\d]", "", d.group("dmg"))
    if not amount:
        return None
    rest = d.group("rest").strip().rstrip("-").strip()
    parts = [x.strip() for x in rest.split(" - ")]
    if parts and parts[-1].lower() in COMBAT_QUALITIES:
        parts.pop()
    weapon = parts.pop() if len(parts) > 1 else ""
    who = " - ".join(parts) if parts else rest
    return ("out" if d.group("dir").lower() == "to" else "in",
            who.strip(), int(amount), weapon.strip())


# --- combat (being attacked) ---
# Incoming damage after tag-strip: "287 from Attacker - Smashes"
COMBAT_DMG_RE = re.compile(
    rf"^(?P<dmg>{_NUM})\s+from\s+(?P<who>.+?)(?:\s+-\s+.*)?$")
# EWAR aimed at you: "Warp scramble attempt from Attacker to you"
COMBAT_EWAR_RE = re.compile(
    r"^(?P<kind>Warp (?:scramble|disruption) attempt|"
    r"Remote sensor dampener|Sensor jam attempt)\s+from\s+(?P<who>.+?)\s+"
    r"(?:to you|against you)", re.IGNORECASE)
# Player attackers render as "Name[CORP](Ship)"; NPCs are plain names.
PLAYER_ATTACKER_RE = re.compile(r"\[[^\]]{1,10}\]|\([^)]+\)\s*$")


def parse_qty(raw: str) -> int:
    digits = re.sub(r"[^\d]", "", raw)
    return int(digits) if digits else 0


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

@dataclass
class MiningEvent:
    character: str
    qty: int
    ore: str
    m3: float
    ts: str
    crit: bool = False       # critical mining success: bonus units, see CRIT_RE


@dataclass
class HoldFullEvent:
    character: str
    ts: str


@dataclass
class UnknownOreEvent:
    character: str
    ore: str
    qty: int


@dataclass
class DroneStopEvent:
    character: str
    ts: str
    module: str = ""         # what shut off: "Mining Drone I", "ORE Ice Harvester"


@dataclass
class CrystalBrokenEvent:
    character: str
    ts: str
    module: str = ""         # "Modulated Strip Miner II"
    crystal: str = ""        # "Ubiquitous Moon Mining Crystal Type A II"


@dataclass
class CombatEvent:
    character: str
    attacker: str
    kind: str          # "damage" or the ewar kind
    is_player: bool    # True when the attacker looks like a capsuleer
    ts: str


@dataclass
class CompressionEvent:
    character: str
    qty: int          # compressed units produced == raw units consumed (1:1)
    ore: str          # raw ore name
    delta_m3: float   # negative: how much the hold shrank
    ts: str
    # True when the pilot compresses INTO his own ore hold (the hauler): the
    # compressed stack stays in the hold as cargo, so the hold keeps the
    # compressed volume instead of emptying. Set by the parser from
    # Engine.sink_pilot (app.py's settings "sink_pilot").
    keeps_compressed_in_hold: bool = False


@dataclass
class ResidueEvent:
    character: str
    qty: int          # units removed from the asteroid, NOT added to the hold
    ore: str          # inferred from the preceding mining tick
    ts: str


@dataclass
class BoostEvent:
    """A fleet boost burst fired (Mining Foreman / Shield Command / ...).

    Signals 'the Orca IS boosting right now' - the desk gauge only needs the
    last-seen time, not a ledger entry: bursts re-apply every ~60 s while the
    module cycles, and two members receiving it is the healthy state.
    """
    character: str
    module: str        # e.g. "Mining Foreman Burst II"
    recipients: int    # fleet members reached (1 = alone, 2 = healthy pair)
    ts: str


@dataclass
class SystemChangeEvent:
    character: str
    to_system: str
    ts: str


@dataclass
class TargetRock:
    """The asteroid a pilot is currently mining, from a survey-scan paste.

    Anchored exactly like CharacterState.anchor_ts/anchor_m3: scan_ts is the
    moment the snapshot was taken, and only ticks newer than it count against
    it, so replaying the logs on restart cannot double-count.
    """
    ore: str
    scan_units: int
    scan_ts: str             # log format "YYYY.MM.DD HH:MM:SS", UTC
    distance_m: float
    depleted_units: int = 0  # mined + residue since scan_ts


# ---------------------------------------------------------------------------
# Ore volume lookup
# ---------------------------------------------------------------------------

class OreTable:
    def __init__(self, override_path: Path | None = None,
                 sde_paths: list[Path] | None = None):
        self.base = {k.lower(): v for k, v in ores.ORE_VOLUMES.items()}
        self.compressed = {k.lower(): v for k, v in ores.COMPRESSED_VOLUMES.items()}
        self.overrides: dict[str, float] = {}
        self.sde: dict[str, float] = {}
        if override_path and override_path.exists():
            try:
                data = json.loads(override_path.read_text(encoding="utf-8"))
                self.overrides = {str(k).lower(): float(v) for k, v in data.items()}
            except Exception:
                pass  # a broken override file should never kill the app
        self.load_sde(sde_paths or [])

    def load_sde(self, paths: list[Path] | None) -> None:
        """Load SDE catalogs in priority order, ignoring broken files."""
        self.sde = {}
        for path in paths or []:
            try:
                data = json.loads(Path(path).read_text(encoding="utf-8"))
                for name, volume in data.items():
                    self.sde.setdefault(str(name).lower(), float(volume))
            except (OSError, TypeError, ValueError):
                continue

    def unit_volume(self, name: str) -> float | None:
        n = " ".join(name.split()).strip().strip(".*").lower()
        if not n:
            return None
        if n in self.overrides:
            return self.overrides[n]
        if n in self.sde:
            return self.sde[n]
        if n in self.base:
            return self.base[n]
        graded = GRADE_SUFFIX_RE.sub("", n)
        if graded != n:
            n = graded
            if n in self.overrides:
                return self.overrides[n]
            if n in self.sde:
                return self.sde[n]
            if n in self.base:
                return self.base[n]
        for prefix in ("batch compressed ", "compressed "):
            if n.startswith(prefix):
                rest = n[len(prefix):]
                vol = self._suffix_lookup(rest, self.compressed)
                if vol is not None:
                    return vol
                base = self._suffix_lookup(rest, self.base)
                if base is not None:
                    return base / 100.0
                return None
        volume = self._suffix_lookup(n, self.sde)
        return volume if volume is not None else self._suffix_lookup(n, self.base)

    @staticmethod
    def _suffix_lookup(n: str, table: dict[str, float]) -> float | None:
        if n in table:
            return table[n]
        best = None
        for key, vol in table.items():
            if n.endswith(" " + key) and (best is None or len(key) > best[0]):
                best = (len(key), vol)
        return best[1] if best else None


# ---------------------------------------------------------------------------
# Per-file tailer
# ---------------------------------------------------------------------------

class LogFile:
    def __init__(self, path: Path):
        self.path = path
        self.offset = 0
        self.encoding: str | None = None
        self.character: str | None = None
        self.remainder = ""
        self.header_scanned = False
        # Absolute line numbering from byte 0. Replay re-reads the same
        # append-only file in the same order, so line N is always line N -
        # a real identity for a log line, unlike its text or its
        # second-resolution timestamp.
        self.lines_seen = 0      # complete lines returned so far this run
        self.first_line_no = 0   # index of lines[0] from the latest read

    def _detect_encoding(self, head: bytes) -> str:
        if head.startswith(b"\xff\xfe"):
            return "utf-16-le"
        if head.startswith(b"\xfe\xff"):
            return "utf-16-be"
        if head.startswith(b"\xef\xbb\xbf"):
            return "utf-8-sig"
        return "utf-8"

    def read_new_lines(self) -> list[str]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self.offset:  # rotated/truncated
            self.offset = 0
            self.remainder = ""
        if size == self.offset:
            return []
        try:
            with open(self.path, "rb") as f:
                if self.encoding is None:
                    head = f.read(4)
                    self.encoding = self._detect_encoding(head)
                f.seek(self.offset)
                chunk = f.read(size - self.offset)
                self.offset = size
        except OSError:
            return []
        text = self.remainder + chunk.decode(self.encoding, errors="ignore")
        lines = text.split("\n")
        self.remainder = lines.pop()  # possibly-partial last line
        out = [ln.rstrip("\r").lstrip("﻿") for ln in lines]
        self.first_line_no = self.lines_seen
        self.lines_seen += len(out)
        if not self.header_scanned:
            for ln in out:
                m = LISTENER_RE.search(ln)
                if m:
                    self.character = m.group("name").strip()
                    self.header_scanned = True
                    log.info("listener '%s' -> %s (%s)",
                             self.character, self.path.name, self.encoding)
                    break
            # give up on header after ~40 lines; fall back to filename
            if not self.header_scanned and self.offset > 4096:
                self.header_scanned = True
        return out


# ---------------------------------------------------------------------------
# Character state
# ---------------------------------------------------------------------------

@dataclass
class CharacterState:
    name: str
    est_m3: float = 0.0
    capacity: float = 180000.0
    last_event: float = 0.0          # wall-clock of last mining event
    notified: bool = False           # threshold toast already sent
    unknown_ores: dict = field(default_factory=dict)
    # Anchor: the point in (EVE/UTC log-)time the estimate is measured from.
    # est_m3 is always anchor_m3 + volume of log events NEWER than anchor_ts.
    # Only the anchor is persisted; on startup the estimate is recalculated
    # by replaying the logs, so restarts never double-count.
    anchor_ts: str = ""              # "YYYY.MM.DD HH:MM:SS" (log format, UTC)
    anchor_m3: float = 0.0
    # rolling (epoch, m3) mining events for rate/ETA; not persisted
    rate_events: deque = field(default_factory=deque)
    # Wall clock of the newest log line this pilot wrote, any channel:
    # mining, combat, notify. Not persisted -- a restart replays the logs
    # and refills it, and a stale value would read as "still flying".
    last_active_wall: float = 0.0
    # idle alert arming: starts True (disarmed) so startup replay of old
    # logs can't fire it; a recent live mining tick arms it (False), going
    # idle fires once and disarms again until mining resumes
    idle_notified: bool = True
    # scanned-rock countdown (see TargetRock); persisted via save_state
    target: "TargetRock | None" = None
    # The ship this pilot flies: selects the ore-hold profile (capacity and
    # semantics: a hauler compresses in hold, a miner compresses to unload).
    # Persisted via save_state; empty = no profile set yet.
    ship: str = ""
    # Unknown keys from newer state files survive a read-modify-write cycle:
    # an older process must not erase fields it doesn't know about.
    extra_state: dict = field(default_factory=dict)
    # Boost ring: (epoch, recipients) for recent fleet-boost bursts this
    # pilot fired. Not persisted; the replay refills it like combat_events.
    boost_events: deque = field(default_factory=deque)

    def note_boost(self, epoch: float, recipients: int):
        if not epoch:
            return
        if time.time() - epoch > BOOST_RING_S:
            return
        self.boost_events.append((epoch, recipients))
        while (self.boost_events and
               time.time() - self.boost_events[0][0] > BOOST_RING_S):
            self.boost_events.popleft()

    def boost_state(self) -> tuple[str, int]:
        """(state, recipients): 'boosting' / 'expired' / '-'.

        'boosting' only while the last burst (within the ring) actually
        reached someone; an out-of-charges line (recipients 0) is read as
        'expired' even though the event itself is fresh.
        """
        if not self.boost_events:
            return "-", 0
        ep, recips = self.boost_events[-1]
        fresh = time.time() - ep <= BOOST_RING_S
        if fresh and recips > 0:
            return "boosting", recips
        if recips == 0:
            return "expired", 0
        return "expired", recips
    # rolling (epoch, ore, units) for EVERY ore this pilot ticked - mined AND
    # residue. Rate history is a property of the ship, not of the rock, so it
    # is kept per ore and independent of any scan anchor: that is what lets a
    # freshly pasted scan have an ETA immediately instead of measuring from
    # scratch. Not persisted; the startup replay refills it.
    ore_ticks: deque = field(default_factory=deque)
    # Combat ring, the mining ledger's twin: (epoch, dir, amount, attacker)
    # for every damage line the client wrote, in and out. Not persisted for
    # the same reason rate/ore_ticks are not -- the replay refills it, and a
    # persisted total would double on every restart (the anchor rule again).
    combat_events: deque = field(default_factory=deque)

    # Damage totals for the current engagement. The ring answers "how hard
    # right now"; these answer "how much in this fight", which is the number
    # a FOB wave is judged on. Fed only by fresh lines (the ring's own gate),
    # so a replay cannot double them, and reset by a FIGHT_GAP_S silence.
    dmg_out_total: float = 0.0
    dmg_in_total: float = 0.0
    dmg_out_by: dict = field(default_factory=dict)
    dmg_in_by: dict = field(default_factory=dict)
    fight_start_ep: float = 0.0
    last_combat_ep: float = 0.0

    def reset_fight(self):
        self.dmg_out_total = 0.0
        self.dmg_in_total = 0.0
        self.dmg_out_by.clear()
        self.dmg_in_by.clear()
        self.fight_start_ep = 0.0
        self.last_combat_ep = 0.0

    def fight_summary(self) -> dict:
        """(out, in, seconds, top_target, top_attacker) for this engagement."""
        top_t = max(self.dmg_out_by.items(), key=lambda kv: kv[1]) \
            if self.dmg_out_by else ("", 0.0)
        top_a = max(self.dmg_in_by.items(), key=lambda kv: kv[1]) \
            if self.dmg_in_by else ("", 0.0)
        dur = (self.last_combat_ep - self.fight_start_ep
               if self.fight_start_ep and self.last_combat_ep else 0.0)
        return {"out": self.dmg_out_total, "in": self.dmg_in_total,
                "seconds": max(0.0, dur),
                "top_target": top_t[0], "top_target_dmg": top_t[1],
                "top_attacker": top_a[0], "top_attacker_dmg": top_a[1]}
    # Electronic warfare ring: (epoch, kind, attacker) per ewar line the
    # client writes. Never persisted, same replay logic as combat_events:
    # the panel wants "what is on me right now", not a lifetime total.
    ewar_events: deque = field(default_factory=deque)

    def note_tick(self, epoch: float, ore: str, units: int):
        """Record one mining/residue tick for the rolling rate window."""
        if not epoch:
            return
        self.ore_ticks.append((epoch, ore, int(units)))
        while (self.ore_ticks and
               epoch - self.ore_ticks[0][0] > RATE_WINDOW_S):
            self.ore_ticks.popleft()

    def note_damage(self, epoch: float, direction: str, amount: int,
                    who: str):
        """One damage line for the combat ring. Same rolling-window shape as
        note_tick: the replay refills it, so nothing here is persisted."""
        if not epoch:
            return
        if time.time() - epoch > COMBAT_WINDOW_S:
            return                # old replay; the gauge would read "under fire"
        self.combat_events.append((epoch, direction, int(amount), who))
        # Engagement totals. A silence longer than FIGHT_GAP_S means a new
        # fight: reset before adding, so the counters never blend two waves.
        if (self.last_combat_ep and
                epoch - self.last_combat_ep > FIGHT_GAP_S):
            self.reset_fight()
        if not self.fight_start_ep:
            self.fight_start_ep = epoch
        self.last_combat_ep = max(self.last_combat_ep, epoch)
        if direction == "out":
            self.dmg_out_total += int(amount)
            self.dmg_out_by[who] = self.dmg_out_by.get(who, 0.0) + int(amount)
        else:
            self.dmg_in_total += int(amount)
            self.dmg_in_by[who] = self.dmg_in_by.get(who, 0.0) + int(amount)
        # Evict on WALL CLOCK, not on the inserted event's own timestamp:
        # a replay pushes old lines after new ones, so popping from the head
        # against an old epoch would drop everything -- including events
        # that are current.
        now = time.time()
        while (self.combat_events and
               now - self.combat_events[0][0] > COMBAT_WINDOW_S):
            self.combat_events.popleft()

    def combat_dps(self, direction: str, seconds: float) -> float:
        """Damage per second over the trailing `seconds`, one direction."""
        now = time.time()
        total = 0
        for ep, d, amt, _who in self.combat_events:
            if d != direction:
                continue
            if now - ep <= seconds:
                total += amt
        return total / seconds

    def combat_top(self, direction: str, seconds: float) -> tuple[str, int]:
        """(who, total damage) over the trailing window, or ("", 0)."""
        now = time.time()
        acc: dict[str, int] = {}
        for ep, d, amt, who in self.combat_events:
            if d != direction or now - ep > seconds:
                continue
            acc[who] = acc.get(who, 0) + amt
        if not acc:
            return "", 0
        top = max(acc.items(), key=lambda kv: kv[1])
        return top

    def combat_under_fire(self, seconds: float = 30.0) -> bool:
        """True while damage is still arriving (or just stopped)."""
        if not self.combat_events:
            return False
        return time.time() - self.combat_events[-1][0] <= seconds

    def is_active(self, seconds: float = ACTIVE_WINDOW_S) -> bool:
        """True while this pilot's client is still writing log lines.

        The screen uses it to drop a name that went quiet: a client closed or
        a pilot docked writes nothing at all, and a row that keeps claiming
        0 m3/min forever is worse than no row.
        """
        if not self.last_active_wall:
            return False
        return time.time() - self.last_active_wall <= seconds

    def note_ewar(self, epoch: float, kind: str, who: str):
        """One electronic-warfare line. Wall-clock window like the damage
        ring: a replay line older than EWAR_WINDOW_S is dropped so a
        restart never shows a jam that is long over."""
        if not epoch:
            return
        if time.time() - epoch > EWAR_WINDOW_S:
            return
        self.ewar_events.append((epoch, kind, who))
        now = time.time()
        while (self.ewar_events and
               now - self.ewar_events[0][0] > EWAR_WINDOW_S):
            self.ewar_events.popleft()

    def ewar_active(self) -> list[tuple[str, str]]:
        """[(kind, latest attacker)] still inside the window, most recent
        first, one entry per kind (the newest attacker of that kind)."""
        now = time.time()
        acc: dict[str, tuple[float, str]] = {}
        for ep, kind, who in self.ewar_events:
            if now - ep > EWAR_WINDOW_S:
                continue
            if kind not in acc or ep > acc[kind][0]:
                acc[kind] = (ep, who)
        return sorted(((k, w) for k, (_ep, w) in acc.items()),
                      key=lambda kv: -acc[kv[0]][0])

    def ore_tick_times(self, ore: str) -> list[tuple[float, int]]:
        """[(epoch, units)] for one ore, oldest first."""
        return [(ep, u) for ep, o, u in self.ore_ticks if o == ore]

    def mining_ore(self, now_epoch: float | None = None) -> str | None:
        """The ore this pilot is ticking RIGHT NOW, straight from the log.

        Every mining line names its ore ("You mined 13 units of Zeolites"), so
        this is read, never inferred.
        """
        if not self.ore_ticks:
            return None
        now_epoch = now_epoch if now_epoch is not None else time.time()
        if now_epoch - self.ore_ticks[-1][0] > RATE_IDLE_S:
            return None
        return self.ore_ticks[-1][1]

    def rock_remaining(self) -> int | None:
        """Units left in the scanned rock, or None when no rock is targeted."""
        if not self.target:
            return None
        return max(0, self.target.scan_units - self.target.depleted_units)

    def rock_depletion_rate(self, now_epoch: float | None = None) -> float:
        """Units per minute coming off the rock (mined + residue); 0 when idle
        or still warming up.

        Measured over CYCLES, not log lines, and the first burst's units are
        deliberately left out of the numerator: they were removed before the
        window opened. Counting them would inflate the rate by
        bursts/(bursts-1) - a 50% overshoot at three bursts - which reads as a
        countdown that is confidently too short.
        """
        if not self.target:
            return 0.0
        ticks = self.ore_tick_times(self.target.ore)
        if not ticks:
            return 0.0
        now_epoch = now_epoch if now_epoch is not None else time.time()
        if now_epoch - ticks[-1][0] > RATE_IDLE_S:
            return 0.0
        bursts = tick_bursts(ticks)
        span = bursts[-1][0] - bursts[0][0]
        # Below the warm-up threshold the rate is noise, not a number.
        if len(bursts) < ROCK_WARMUP_BURSTS or span < ROCK_WARMUP_S:
            return 0.0
        return sum(u for _, u in bursts[1:]) / (span / 60.0)

    def rock_status(self, now_epoch: float | None = None) -> str:
        """Why there is (or isn't) a rock ETA: 'ready', 'warmup', or 'idle'.

        The UI needs to tell these apart. A bare "-" during warm-up reads as a
        broken feature; saying so costs nothing and buys trust.
        """
        if not self.target:
            return "idle"
        now_epoch = now_epoch if now_epoch is not None else time.time()
        ticks = self.ore_tick_times(self.target.ore)
        if not ticks or now_epoch - ticks[-1][0] > RATE_IDLE_S:
            # Mining something else is not the same as not mining: a tracked
            # rock nobody is touching would otherwise sit at a frozen count
            # forever, looking live. Name it so the UI can say so.
            other = self.mining_ore(now_epoch)
            return "mismatch" if other else "idle"
        bursts = tick_bursts(ticks)
        span = bursts[-1][0] - bursts[0][0]
        if len(bursts) < ROCK_WARMUP_BURSTS or span < ROCK_WARMUP_S:
            return "warmup"
        return "ready"

    def rock_active(self, now_epoch: float | None = None) -> bool:
        """Is this rock demonstrably being mined RIGHT NOW?

        True only when a tick naming this rock's own ore landed within
        RATE_IDLE_S. Every mining line names its ore, so this is evidence read
        from the log - not an assumption that the ship never moved. A pilot
        busily mining a DIFFERENT ore is not on this rock and reads False.
        """
        if not self.target:
            return False
        ticks = self.ore_tick_times(self.target.ore)
        if not ticks:
            return False
        now_epoch = now_epoch if now_epoch is not None else time.time()
        return now_epoch - ticks[-1][0] <= RATE_IDLE_S

    def rock_eta_s(self, now_epoch: float | None = None) -> float | None:
        """Seconds until the scanned rock is dry; None when unknown."""
        remaining = self.rock_remaining()
        if not remaining:
            return None
        rate = self.rock_depletion_rate(now_epoch)
        if rate <= 0:
            return None
        return remaining / rate * 60.0

    def mining_rate_m3_min(self, now_epoch: float | None = None) -> float:
        """Current mining speed in m3/min over the rolling window;
        0 when idle for RATE_IDLE_S or no data."""
        if not self.rate_events:
            return 0.0
        now_epoch = now_epoch if now_epoch is not None else time.time()
        newest = self.rate_events[-1][0]
        if now_epoch - newest > RATE_IDLE_S:
            return 0.0
        oldest = self.rate_events[0][0]
        span = max(60.0, newest - oldest)   # floor: one cycle ≠ infinite rate
        total = sum(m for _, m in self.rate_events)
        return total / (span / 60.0)

    def eta_full_s(self, now_epoch: float | None = None) -> float | None:
        """Seconds until this hold hits capacity at the current rate;
        None when not actively mining, 0 when already full."""
        if self.est_m3 >= self.capacity:
            return 0.0
        rate = self.mining_rate_m3_min(now_epoch)
        if rate <= 0:
            return None
        return (self.capacity - self.est_m3) / rate * 60.0

    @property
    def pct(self) -> float:
        return 100.0 * self.est_m3 / self.capacity if self.capacity else 0.0


def tick_bursts(ticks: list[tuple[float, int]]) -> list[tuple[float, int]]:
    """[(epoch, units)] -> one (burst_start, units_in_burst) entry per cycle.

    Collapses a multi-laser volley (and the residue line trailing it) into the
    single mining cycle it really is, so a rate is measured per cycle rather
    than per log line.
    """
    bursts: list[tuple[float, int]] = []
    for ep, units in ticks:
        if bursts and ep - bursts[-1][0] <= BURST_GAP_S:
            start, total = bursts[-1]
            bursts[-1] = (start, total + units)
        else:
            bursts.append((ep, units))
    return bursts


# ---------------------------------------------------------------------------
# Scanned-rock countdown (gauge inner ring)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RockCountdown:
    """The tracked rock that will run dry first, across all characters."""
    character: str
    ore: str
    remaining: int
    fraction: float          # units left / units at scan: 1.0 -> 0.0
    eta_s: float | None      # None while warming up or idle


def fastest_rock(chars, now_epoch: float | None = None) -> "RockCountdown | None":
    """Pick the rock the fleet will exhaust soonest; None when none tracked.

    Ranked by ETA (soonest first) because that is the thing a miner has to
    react to. Characters with no ETA yet (warm-up or idle) sort last, broken
    by how little of their rock is left.

    `fraction` is deliberately units-based, not time-based: it is defined the
    instant a scan is pasted (no warm-up dead zone), and it only ever moves
    down, because depleted_units only goes up. A time-based ratio would jump
    backwards every time the rate estimate wobbled. At a steady rate the two
    are the same curve anyway - units left IS time left.
    """
    best = None
    best_key = None
    for c in chars:
        remaining = c.rock_remaining()
        if not remaining:            # no rock targeted, or already dry
            continue
        fraction = min(1.0, remaining / max(1, c.target.scan_units))
        eta_s = c.rock_eta_s(now_epoch)
        key = (eta_s if eta_s is not None else float("inf"), fraction)
        if best_key is None or key < best_key:
            best_key = key
            best = RockCountdown(character=c.name, ore=c.target.ore,
                                 remaining=remaining, fraction=fraction,
                                 eta_s=eta_s)
    return best


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

class Engine:
    def __init__(self, log_dir: Path, state_path: Path,
                 ore_override_path: Path | None = None,
                 mining_patterns: list[str] | None = None,
                 lookback_hours: float = 24.0,
                 default_capacity: float = 180000.0,
                 compressed_leaves_hold: bool = True,
                 combat_enabled: bool = True,
                 ledger_path: Path | None = None,
                 ledger_enabled: bool = False,
                 sde_paths: list[Path] | None = None):
        self.log_dir = Path(log_dir)
        self.state_path = Path(state_path)
        # Set by app.py when a collector is configured: every line that parses
        # into an event is also queued for forwarding, raw. None by default, so
        # the engine keeps working with no network at all.
        self.forwarder = None
        self.lookback_hours = lookback_hours
        self.default_capacity = default_capacity
        # True = user moves compressed ore out of the ore hold (fleet hangar,
        # etc.) right after compressing, so a compression frees the FULL raw
        # volume. False = compressed stacks stay in the ore hold at their
        # (tiny) compressed volume.
        self.compressed_leaves_hold = compressed_leaves_hold
        # when False, (combat) lines are skipped at the parser level -
        # no combat scanning happens at all
        self.combat_enabled = combat_enabled
        # The hauler pilot (flies the Orca): compresses INTO his own ore
        # hold, so his compression keeps the compressed stack as cargo.
        # app.py sets this from settings "sink_pilot".
        self.sink_pilot: str = ""
        # Fleet ore sink: a hold reset on a miner usually means "the pilot
        # emptied the hold into the hauler" (an Orca, in this fleet). The
        # gamelog has NO line for a player-to-player transfer (checked: only
        # container-proximity and eject notices exist), so the Orca hold
        # cannot observe itself - it is the residual of every miner reset.
        # Not persisted in save_state (the anchor rule applies: a restart
        # replays the logs, and the fills would be re-derived); a manual
        # sink-reset button clears it at unload time.
        self.transfer_sink_m3 = 0.0
        self.transfer_sink_events = 0
        # The Orca carries TWO stacks: the raw ore transferred in (above),
        # and the compressed ore produced by compressing in place. A hauler
        # compression converts raw volume into compressed volume: the raw
        # residual shrinks by the stack consumed and the compressed stack
        # grows by its (tiny) replacement volume. Attribution is best-effort
        # - the log never says WHICH raw stack was compressed, so raw is
        # consumed first and the hold's own mining covers the rest.
        self.sink_compressed_m3 = 0.0
        self.drone_enabled = False   # scan (notify) for mining-drone stops
        # daily mining ledger: per UTC day, per character, units by ore.
        # "marks" holds a per-character high-water log timestamp so replays
        # (restart, Recalculate) never double-count into the ledger.
        self.ledger_enabled = ledger_enabled
        self.ledger_path = Path(ledger_path) if ledger_path else None
        # days:   day -> char -> ore -> units mined (ground truth)
        # prices: day -> ore -> Jita buy price FROZEN for that day (a value
        #         snapshot; quantities stay exact, only the ISK basis is
        #         stored so past days keep their worth-when-mined)
        # marks:  char -> high-water log ts (replay-safe accrual)
        # activity: day -> char -> state -> seconds spent in that state
        #         (mining / idle / full / offline). Forward-accumulated from
        #         live ticks by the GUI; not derived from logs on replay.
        # combat:  day -> char -> {"out": {module: {n, dmg, best}},
        #                          "in":  {source: {n, dmg, best}}}
        # combat_reads: file -> high-water line, the same replay-safe position
        #          the mining ledger keeps in "reads" (separate because a
        #          combat line must not advance the mining cursor).
        self.ledger = {"marks": {}, "mark_counts": {}, "reads": {},
                       "days": {}, "prices": {}, "activity": {},
                       "combat": {}, "combat_reads": {}}
        # per-run, per-character (ts, ticks seen in that second) - see
        # _tick_ordinal
        self._seen_at: dict[str, tuple[str, int]] = {}
        self._load_ledger()
        self._sde_paths = list(sde_paths or [])
        self.table = OreTable(ore_override_path, self._sde_paths)
        pats = mining_patterns or DEFAULT_MINING_PATTERNS
        self.patterns = [re.compile(p, re.IGNORECASE) for p in pats]
        self.files: dict[str, LogFile] = {}
        self.chars: dict[str, CharacterState] = {}
        # character -> (ts, ore) of the most recent mining tick, used to give
        # the ore-less residue line an ore name
        self._last_tick: dict[str, tuple[str, str]] = {}
        self._last_scan = 0.0
        self._warned_missing_dir = False
        self._unmatched_logged = 0
        self.stats = {"lines": 0, "mining_events": 0, "compress_events": 0,
                      "unmatched_mining": 0, "last_event_wall": 0.0}
        log.info("engine start: log_dir=%s exists=%s lookback=%.0fh "
                 "compressed_leaves_hold=%s patterns=%d",
                 self.log_dir, self.log_dir.is_dir(), lookback_hours,
                 compressed_leaves_hold, len(self.patterns))
        self.load_state()

    def reload_sde(self, paths: list[Path]) -> None:
        """Reload SDE volumes after a catalog update."""
        self._sde_paths = list(paths)
        self.table.load_sde(self._sde_paths)

    # -- persistence --------------------------------------------------------
    def load_state(self):
        if not self.state_path.exists():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return
        # Older state files may carry the hauler's pseudo-row as a real
        # character (a name-mismatch once leaked it into engine.chars, where
        # it accrued activity time and was published as a pilot page). The
        # pseudo-row is display-only: anything starting with the sink glyph
        # is dropped on load, and must never be re-saved.
        sink_names = [n for n in list(data.get("characters", {}))
                      if n.startswith("\u275a")]
        for n in sink_names:
            log.warning("load_state: dropping pseudo-pilot sink character %s", n)
            data["characters"].pop(n, None)
        for name, d in data.get("characters", {}).items():
            anchor_m3 = float(d.get("anchor_m3", 0.0))
            rock_breaks = int(d.get("rock_breaks", 0))
            crystal_breaks = int(d.get("crystal_breaks", 0))
            # appliqués après création, dans extra
            d.pop("rock_breaks", None)
            d.pop("crystal_breaks", None)
            self.chars[name] = CharacterState(
                name=name,
                est_m3=anchor_m3,  # replaying the logs adds post-anchor events
                capacity=float(d.get("capacity", self.default_capacity)),
                last_event=float(d.get("last_event", 0.0)),
                notified=bool(d.get("notified", False)),
                anchor_ts=str(d.get("anchor_ts", "")),
                anchor_m3=anchor_m3,
                ship=str(d.get("ship", "")),
            )
            KNOWN = {"capacity", "last_event", "notified", "anchor_ts",
                     "anchor_m3", "ship", "target"}
            extra = {k: v for k, v in d.items() if k not in KNOWN}
            self.chars[name].rock_breaks = rock_breaks
            self.chars[name].crystal_breaks = crystal_breaks
            if extra:
                self.chars[name].extra_state = extra
            td = d.get("target")
            if isinstance(td, dict) and td.get("ore"):
                self.chars[name].target = TargetRock(
                    ore=str(td["ore"]),
                    scan_units=int(td.get("scan_units", 0)),
                    scan_ts=str(td.get("scan_ts", "")),
                    distance_m=float(td.get("distance_m", 0.0)),
                    # always 0: the replay below rebuilds it (see save_state).
                    # Older state files carry a depleted_units key; ignoring
                    # it is what makes the restart idempotent.
                    depleted_units=0,
                )

    def save_state(self):
        chars = {}
        for c in self.chars.values():
            d = {"capacity": c.capacity, "last_event": c.last_event,
                 "notified": c.notified, "anchor_ts": c.anchor_ts,
                 "anchor_m3": c.anchor_m3, "ship": getattr(c, "ship", ""),
                 # evidence-based counters: the log line is the proof
                 }
            d.update(getattr(c, "extra_state", {}))
            d["rock_breaks"] = getattr(c, "rock_breaks", 0)
            d["crystal_breaks"] = getattr(c, "crystal_breaks", 0)
            if c.target:
                # Only the ANCHOR is persisted, exactly like anchor_ts /
                # anchor_m3 for the hold. depleted_units is a running total of
                # replayed ticks, so writing it down and then replaying the
                # same ticks on the next start counts them twice - the rock
                # reads half-empty and can even vanish as "exhausted". It is
                # recomputed from scan_ts on every startup instead.
                d["target"] = {"ore": c.target.ore,
                               "scan_units": c.target.scan_units,
                               "scan_ts": c.target.scan_ts,
                               "distance_m": c.target.distance_m}
            chars[c.name] = d
        data = {"characters": chars}
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            # Write-then-rename: a kill during the write left a zero-byte file,
            # and the next start then had no anchors at all -- which is how a
            # display ends up showing 0 % on a hold that was full. Rename is
            # atomic, so the old file stays valid until the new one is complete.
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    # -- ledger ---------------------------------------------------------------
    def _load_ledger(self):
        if not (self.ledger_path and self.ledger_path.exists()):
            return
        try:
            data = json.loads(self.ledger_path.read_text(encoding="utf-8"))
            if isinstance(data.get("days"), dict):
                self.ledger = {"marks": dict(data.get("marks", {})),
                               "mark_counts": dict(data.get("mark_counts", {})),
                               "reads": dict(data.get("reads", {})),
                               "days": data["days"],
                               "prices": dict(data.get("prices", {})),
                               "activity": dict(data.get("activity", {})),
                               "combat": dict(data.get("combat", {})),
                               "combat_reads": dict(data.get("combat_reads", {}))}
        except Exception as e:
            log.warning("ledger load failed: %s", e)
        self._prune_reads()

    def _prune_reads(self):
        """Forget read positions for gamelogs that no longer exist.

        Bounded growth: EVE writes one file per client session and never
        deletes them, so this dict would otherwise accumulate an entry per
        session forever. Deliberately conservative - if the folder cannot be
        listed, or lists empty, nothing is dropped. Wrongly dropping an entry
        re-banks a whole file, so "do nothing" is always the safer failure.
        """
        reads = self.ledger.get("reads")
        if not reads:
            return
        try:
            present = {p.name for p in self.log_dir.iterdir()
                       if p.suffix.lower() == ".txt"}
        except OSError:
            return
        if not present:
            return
        for gone in [k for k in reads if k not in present]:
            reads.pop(gone, None)

    def snapshot_prices(self, day: str, price_map: dict) -> bool:
        """Freeze the given day's ISK price basis. Overwrites only the day
        passed (callers pass today), so past days stay frozen. Returns True
        if anything changed."""
        if not price_map:
            return False
        clean = {o: float(p) for o, p in price_map.items() if p}
        if self.ledger["prices"].get(day) == clean:
            return False
        self.ledger["prices"][day] = clean
        return True

    def save_ledger(self):
        if not self.ledger_path:
            return
        days = self.ledger["days"]
        activity = self.ledger.setdefault("activity", {})
        # keep window spans BOTH mined-ore days and activity days: a day can
        # have logged time-in-state without a single mining event (all idle)
        # Combat days count too: a day can have fought without a single ore
        # mined, and pruning it as "not a mining day" would erase the record.
        all_days = set(days) | set(activity) | set(self.ledger.get("combat", {}))
        keep = set(sorted(all_days)[-400:])   # ~13 months of history
        for old in [d for d in days if d not in keep]:
            days.pop(old, None)
        for old in [d for d in self.ledger["prices"] if d not in keep]:
            self.ledger["prices"].pop(old, None)
        for old in [d for d in activity if d not in keep]:
            activity.pop(old, None)
        combat = self.ledger.setdefault("combat", {})
        for old in [d for d in combat if d not in keep]:
            combat.pop(old, None)
        try:
            self.ledger_path.write_text(
                json.dumps(self.ledger, indent=1), encoding="utf-8")
        except OSError as e:
            log.warning("ledger save failed: %s", e)


    def _ledger_combat(self, character: str, line: str, fname: str,
                       line_no: int) -> None:
        """Accrue one damage line into the daily combat ledger, once ever.

        Same contract as _ledger_add: the position (file, line) is the
        identity, because a timestamp is second-resolution and a volley
        reports many lines inside one second. Positions are kept separate
        from the mining cursor so neither ledger can skip the other's lines.
        """
        parsed = parse_damage_line(line)
        if parsed is None:
            return
        direction, who, damage, weapon = parsed
        pos = self.ledger["combat_reads"].get(fname)
        if pos is not None and line_no < int(pos):
            return
        ts = LINE_RE.match(line)
        day = "unknown"
        if ts:
            # Same key format as the mining ledger ("2026.12.10"), or save_ledger
            # prunes every combat day as if it were ancient history.
            day = ts.group("ts")[:10]
        per_day = self.ledger["combat"].setdefault(day, {})
        per_char = per_day.setdefault(character, {"out": {}, "in": {}})
        side = per_char.setdefault(direction, {})
        key = weapon or who or "unattributed"
        slot = side.setdefault(key, {"n": 0, "dmg": 0, "best": 0})
        slot["n"] += 1
        slot["dmg"] += damage
        slot["best"] = max(slot["best"], damage)
        self.ledger["combat_reads"][fname] = line_no + 1

    def _ledger_add(self, ev: MiningEvent, fname: str, line_no: int) -> bool:
        """Accrue one tick into the daily ledger, exactly once ever.

        The ledger is the only consumer that cannot rebuild itself: it
        accumulates across days, and its source lines eventually age out of
        the lookback window. So unlike est_m3 and depleted_units - which are
        thrown away and recomputed from an anchor on every start - it has to
        remember its own position and resume.

        That position is (gamelog filename, line number). It is the identity
        the reader already uses, and it is exact: EVE writes one append-only
        file per client session and never rotates or truncates one, so line N
        of a file is always line N.

        Timestamps cannot do this job. They are second-resolution, and a
        mining second is rarely one tick - every laser reports separately and
        a critical success always shares the second of the tick it bonuses.
        The old "ts <= mark" test threw away every tick after the first in
        each second: 45% of a real ice-mining session, and 100% of its crits.
        """
        ordinal = self._tick_ordinal(ev)
        reads = self.ledger["reads"]
        pos = reads.get(fname)
        if pos is not None:
            if line_no < int(pos.get("lines", 0)):
                return False        # this exact line is already banked
        elif self._legacy_banked(ev, ordinal):
            # Upgrade path: this file predates per-file positions, so fall
            # back to the old per-character timestamp mark to decide. From
            # here on the file gets a real position and never needs it again.
            return False
        day = ev.ts[:10]                # "YYYY.MM.DD" (UTC == EVE time)
        per_char = self.ledger["days"].setdefault(day, {})
        ores_d = per_char.setdefault(ev.character, {})
        ores_d[ev.ore] = ores_d.get(ev.ore, 0) + ev.qty
        entry = reads.setdefault(fname, {"lines": 0, "bytes": 0})
        entry["lines"] = line_no + 1
        # Keep the old marks current too, so rolling the build back (this ships
        # as a folder swap) resumes correctly instead of re-banking the day.
        self.ledger["marks"][ev.character] = ev.ts
        self.ledger["mark_counts"][ev.character] = ordinal
        return True

    def _tick_ordinal(self, ev: MiningEvent) -> int:
        """1-based index of this tick among that character's ticks in its
        second. Counted for EVERY tick, banked or skipped, so it stays aligned
        with what a replay sees."""
        last_ts, n = self._seen_at.get(ev.character, ("", 0))
        n = n + 1 if last_ts == ev.ts else 1
        self._seen_at[ev.character] = (ev.ts, n)
        return n

    def _legacy_banked(self, ev: MiningEvent, ordinal: int) -> bool:
        """Pre-position ledgers marked progress as (timestamp, ticks banked in
        that second). Only consulted for files with no recorded position."""
        mark = self.ledger["marks"].get(ev.character, "")
        if not mark:
            return False
        if ev.ts < mark:
            return True
        if ev.ts == mark:
            # ledgers written before mark_counts existed banked exactly one
            # tick for the mark second, so assume 1
            return ordinal <= self.ledger["mark_counts"].get(ev.character, 1)
        return False

    def activity_add(self, character: str, state: str, seconds: float,
                     day: str | None = None) -> bool:
        """Add `seconds` of wall-clock time to (day, character, state).
        State is one of mining/idle/full/offline. Returns True if anything
        was recorded (so the caller can mark the ledger dirty)."""
        if not state or seconds <= 0:
            return False
        day = day or now_ts()[:10]      # "YYYY.MM.DD" (UTC == EVE time)
        per_char = self.ledger.setdefault("activity", {}).setdefault(day, {})
        states = per_char.setdefault(character, {})
        states[state] = states.get(state, 0.0) + float(seconds)
        return True

    # -- character helpers ---------------------------------------------------
    def char(self, name: str) -> CharacterState:
        if name not in self.chars:
            self.chars[name] = CharacterState(name=name, capacity=self.default_capacity)
        return self.chars[name]

    def reset(self, name: str):   # ORIGIN instrumentation
        import logging, traceback
        logging.getLogger("orewatcher.engine").info(
            "RESET %s from:\n%s", name, "".join(traceback.format_stack()[-4:-1]))
        c = self.char(name)
        emptied = max(0.0, c.est_m3)
        c.est_m3 = 0.0
        c.anchor_ts = now_ts()
        c.anchor_m3 = 0.0
        c.notified = False
        self.save_state()
        return emptied

    def reset_all(self):
        ts = now_ts()
        emptied = 0.0
        for c in self.chars.values():
            emptied += max(0.0, c.est_m3)
            c.est_m3 = 0.0
            c.anchor_ts = ts
            c.anchor_m3 = 0.0
            c.notified = False
        self.save_state()
        return emptied

    def reset_combat(self) -> int:
        """The fight is over: zero every combat counter and clear the
        live rings, so a reused window starts from a clean page. The hold
        numbers stay untouched -- a reset on the combat page asks for the
        fight to be forgotten, not the cargo."""
        cleared = 0
        now = time.time()
        for c in self.chars.values():
            c.combat_events.clear()
            c.ewar_events.clear()
            for attr in ("rock_breaks", "crystal_breaks"):
                if getattr(c, attr, 0):
                    cleared += 1
                setattr(c, attr, 0)
        self.stats["crit_events"] = 0
        self.stats["crit_units"] = 0
        self.save_state()
        return cleared

    def sink_reset(self):
        """The hauler unloaded: raw and compressed stacks both left."""
        self.transfer_sink_m3 = 0.0
        self.transfer_sink_events = 0
        self.sink_compressed_m3 = 0.0
        self.save_state()

    def hauler_compressed(self, qty: int, ore: str) -> None:
        """A hauler in-hold compression: raw -> compressed, in place."""
        raw_vol = self.table.unit_volume(ore) or 0.0
        raw_consumed = qty * raw_vol
        # consume the transfer residual first; a pilot compressing his own
        # mined ore (still in his est_m3) needs no conversion here
        converted = min(raw_consumed, max(0.0, self.transfer_sink_m3))
        self.transfer_sink_m3 -= converted
        comp_vol = (self.table.unit_volume("Compressed " + ore))
        if comp_vol is None:
            comp_vol = raw_vol / 100.0
        self.sink_compressed_m3 += qty * comp_vol

    def recalculate(self):
        """Rebuild every estimate from the logs alone: drop all anchors and
        replay the whole lookback window from the top of each file."""
        log.info("recalculating all characters from logs")
        for c in self.chars.values():
            c.est_m3 = 0.0
            c.anchor_ts = ""
            c.anchor_m3 = 0.0
            c.notified = False
            c.rate_events.clear()  # replay refills these; keeping them would
                                   # double-count the rate and wreck the ETA
            c.ore_ticks.clear()    # same for the per-ore rock rate history
            c.reset_fight()        # replay rebuilds the engagement totals
            if c.target:           # and for the rock's own depletion total
                c.target.depleted_units = 0
        self.files.clear()      # forget offsets -> re-read from byte 0
        self._last_scan = 0.0   # force immediate rediscovery
        self.save_state()
        return self.poll()      # replay now so the UI updates immediately

    def calibrate(self, name: str, m3: float):
        c = self.char(name)
        c.est_m3 = max(0.0, float(m3))
        c.anchor_ts = now_ts()
        c.anchor_m3 = c.est_m3
        if c.est_m3 < c.capacity:
            c.notified = False
        self.save_state()

    # -- scanned rock ---------------------------------------------------------
    def set_target(self, character: str, ore: str, units: int,
                   distance_m: float):
        """Anchor a scanned rock to a character. Re-pasting re-anchors."""
        c = self.char(character)
        c.target = TargetRock(ore=ore, scan_units=int(units), scan_ts=now_ts(),
                              distance_m=float(distance_m))
        # NOTE: ore_ticks is deliberately NOT cleared. The pilot was already
        # mining when they pasted the scan, and how fast they chew this ore is
        # measured from that history - so the countdown starts with a real
        # rate instead of waiting a cycle to rediscover what we already knew.
        log.info("target: %s -> %s %d units @ %.0f m",
                 character, ore, units, distance_m)
        self.save_state()

    def clear_target(self, character: str):
        c = self.chars.get(character)
        if not c:
            return
        c.target = None
        self.save_state()

    def abandon_target(self, character: str, reason: str) -> bool:
        """Drop a tracked rock, saying why. No-op when nothing is tracked.

        Every path that invalidates a rock funnels through here so the reason
        is always in the log - a countdown that vanishes without explanation
        looks like a bug.
        """
        c = self.chars.get(character)
        if not c or not c.target:
            return False
        log.info("target: %s dropping %s rock (%s)",
                 character, c.target.ore, reason)
        self.clear_target(character)
        return True

    def rock_popped(self, character: str):
        """An observed pop (drone stop) outranks arithmetic - spec D4."""
        self.abandon_target(character, "popped (observed)")

    def left_system(self, character: str):
        """Abandon the tracked rock: asteroids are grid-local, and scanner
        distances are measured from the ship, so a rock scanned in the system
        you just left can never be the one you are mining now."""
        self.abandon_target(character, "left the system")

    def client_closed(self, character: str) -> bool:
        """The EVE client went away. Docking, ship swaps and belt changes all
        happen unobserved while it is shut, so whatever is mined next is not
        provably this rock - and a countdown nobody is watching keeps ticking
        down to a "dry" that never happened."""
        return self.abandon_target(character, "client closed")

    def drop_stale_targets(self, now_epoch: float | None = None) -> list[str]:
        """Startup sweep: keep only rocks the logs show still being mined.

        The target survives a restart (that is the point of persisting it),
        but surviving is conditional: after the replay, a rock with no tick of
        its own ore in the last RATE_IDLE_S is a rock the pilot has already
        walked away from. Restoring that would show a confident countdown for
        an asteroid that may not exist any more.
        """
        dropped = []
        for name, c in list(self.chars.items()):
            if c.target and not c.rock_active(now_epoch):
                if self.abandon_target(name, "not mining it at startup"):
                    dropped.append(name)
        return dropped

    def _apply_depletion(self, ev):
        """Count a mining or residue event against the character's rock.

        Gated on the rock's own scan_ts, independent of the hold anchor, so a
        calibration newer than the scan cannot silently stop depletion.
        """
        c = self.chars.get(ev.character)
        if not c:
            return
        # Rate history first, and for EVERY ore: it is how fast this ship
        # chews rock, which is true whether or not the tick matches the
        # tracked one - and knowing what else they are mining is what lets a
        # frozen countdown be reported instead of just sitting there.
        c.note_tick(ts_to_epoch(ev.ts), ev.ore, ev.qty)
        if not c.target or ev.ore != c.target.ore:
            return
        if ev.ts <= c.target.scan_ts:   # log timestamps sort lexicographically
            return
        c.target.depleted_units += ev.qty
        if c.rock_remaining() <= 0:
            self.abandon_target(ev.character, "exhausted by count")

    def set_capacity(self, name: str, m3: float):
        c = self.char(name)
        c.capacity = max(1.0, float(m3))
        self.save_state()

    def set_ship(self, name: str, ship: str, capacity: float) -> None:
        """Bind a ship profile: stores the name and applies its hold size."""
        c = self.char(name)
        c.ship = str(ship)
        c.capacity = max(1.0, float(capacity))
        self.save_state()
        log.info("ship profile: %s -> %s (hold %.0f m3)", name, ship,
                 c.capacity)

    def remove(self, name: str):
        self.chars.pop(name, None)
        self.save_state()

    # -- polling -------------------------------------------------------------
    def _discover(self):
        if not self.log_dir.is_dir():
            if not self._warned_missing_dir:
                self._warned_missing_dir = True
                log.warning("gamelogs folder does not exist: %s", self.log_dir)
            return
        self._warned_missing_dir = False
        cutoff = time.time() - self.lookback_hours * 3600
        try:
            entries = list(self.log_dir.iterdir())
        except OSError as e:
            log.warning("cannot list %s: %s", self.log_dir, e)
            return
        for p in entries:
            if p.suffix.lower() != ".txt":
                continue
            key = str(p)
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                self.files.pop(key, None)
                continue
            if key not in self.files:
                self.files[key] = LogFile(p)
                log.info("watching %s (mtime %s)", p.name,
                         time.strftime("%H:%M:%S", time.localtime(mtime)))

    def poll(self) -> list:
        """Read new log data; return a list of events."""
        now = time.time()
        if now - self._last_scan > 10:  # rescan dir for new files every 10 s
            self._discover()
            self._last_scan = now
        events: list = []
        dirty = False
        ledger_dirty = False
        # filenames start with the session timestamp; sorted order keeps a
        # character's events chronological so the ledger high-water mark
        # can't skip an older file ingested after a newer one
        for lf in sorted(self.files.values(), key=lambda f: f.path.name):
            lines = lf.read_new_lines()
            if not lines:
                continue
            self.stats["lines"] += len(lines)
            fname = lf.path.name
            if lf.first_line_no == 0:
                self._check_truncated(fname, lf.offset)
            name = lf.character or lf.path.stem
            for i, ln in enumerate(lines):
                line_no = lf.first_line_no + i
                # Damage is ledger material whether or not alerts are on, and
                # whether or not the line produced an event. BOTH sides feed
                # the live combat ring: incoming for the dps gauge, outgoing
                # because "what did my guns do" is the row's other half.
                if "(combat)" in ln:
                    self._ledger_combat(name, ln, fname, line_no)
                    self._ring_combat(name, ln)
                ev = self._parse_line(name, ln)
                if ev is None:
                    # Damage lines are data, not alerts: they must travel even
                    # when combat alerts are switched off, because the collector
                    # builds a ledger from them. Everything else unparsed stays
                    # local.
                    if self.forwarder is not None and "(combat)" in ln:
                        self.forwarder.push(name, fname, line_no, ln)
                    continue
                if self.forwarder is not None:
                    # The raw line, not the parsed event: the collector owns
                    # what a line means, and it may know more than we do.
                    self.forwarder.push(name, fname, line_no, ln)
                # Rock depletion runs BEFORE the hold anchor filter below:
                # the anchor is about cargo, and a calibration newer than the
                # scan must not silently freeze the countdown. _apply_depletion
                # gates on the rock's own scan_ts instead.
                if isinstance(ev, (MiningEvent, ResidueEvent)):
                    self._apply_depletion(ev)
                elif isinstance(ev, DroneStopEvent):
                    self.rock_popped(ev.character)
                elif isinstance(ev, SystemChangeEvent):
                    self.left_system(ev.character)
                # anchor filter: log events at/before a character's last
                # reset/calibration are already baked into anchor_m3 -
                # skipping them makes startup replay idempotent.
                # CombatEvents skip this: they must not create character
                # rows (a non-mining alt getting shot is not fleet cargo)
                # CombatEvent and DroneStopEvent are transient signals, not
                # cargo - they never create rows or pass the anchor filter
                ev_ts = getattr(ev, "ts", None)
                if (ev_ts is not None and
                        not isinstance(ev, (CombatEvent, DroneStopEvent,
                                            SystemChangeEvent))):
                    c = self.char(ev.character)
                    if c.anchor_ts and ev_ts <= c.anchor_ts:
                        continue
                events.append(ev)
                self.stats["last_event_wall"] = now
                # .get, not .char: a non-mining alt taking a hit must not
                # grow a row (and a screen page) just to be timestamped.
                # And only a FRESH line counts: the startup replay walks
                # yesterday's logs, and stamping those would park every
                # pilot as active for five minutes after a restart.
                _c = self.chars.get(ev.character)
                _ep = ts_to_epoch(ev_ts) if ev_ts else 0.0
                if _c is not None and _ep and now - _ep <= ACTIVE_WINDOW_S:
                    _c.last_active_wall = now
                if isinstance(ev, MiningEvent):
                    self.stats["mining_events"] += 1
                    log.debug("mining: %s +%d %s = %.1f m3",
                              ev.character, ev.qty, ev.ore, ev.m3)
                    if (self.ledger_enabled and
                            self._ledger_add(ev, fname, line_no)):
                        ledger_dirty = True
                    c = self.char(ev.character)
                    c.est_m3 += ev.m3
                    c.last_event = now
                    ep = ts_to_epoch(ev.ts)
                    if ep:
                        c.rate_events.append((ep, ev.m3))
                        while (c.rate_events and
                               ep - c.rate_events[0][0] > RATE_WINDOW_S):
                            c.rate_events.popleft()
                    dirty = True
                elif isinstance(ev, HoldFullEvent):
                    c = self.char(ev.character)
                    c.est_m3 = c.capacity
                    c.last_event = now
                    # The laser stopped on its own: the rock broke, the belt
                    # emptied or a hold filled. A counter, not a guess -- the
                    # log line is the evidence, one per incident.
                    c.rock_breaks = getattr(c, "rock_breaks", 0) + 1
                    dirty = True
                elif isinstance(ev, BoostEvent):
                    ep = ts_to_epoch(ev.ts)
                    c = self.char(ev.character)
                    c.note_boost(ep, ev.recipients)
                    dirty = True   # the boost chip lives on the visual row
                elif isinstance(ev, CompressionEvent):
                    self.stats["compress_events"] += 1
                    log.info("compress: %s %d %s -> delta %.1f m3%s",
                             ev.character, ev.qty, ev.ore, ev.delta_m3,
                             " (compressed stays in hold)" if
                             ev.keeps_compressed_in_hold else "")
                    c = self.char(ev.character)
                    c.est_m3 = max(0.0, c.est_m3 + ev.delta_m3)
                    if ev.keeps_compressed_in_hold:
                        # Hauler's stack conversion: the transferred-in raw
                        # residual loses the consumed part; the compressed
                        # stack takes its replacement volume in the sink.
                        self.hauler_compressed(ev.qty, ev.ore)
                    if c.est_m3 < c.capacity:
                        c.notified = False  # re-arm alert after compressing
                    c.last_event = now
                    dirty = True
                elif isinstance(ev, UnknownOreEvent):
                    c = self.char(ev.character)
                    c.unknown_ores[ev.ore] = c.unknown_ores.get(ev.ore, 0) + ev.qty
                elif isinstance(ev, ResidueEvent):
                    self.stats["residue_events"] = (
                        self.stats.get("residue_events", 0) + 1)
                    # NOTE: no est_m3 change - residue never enters the hold.
            entry = self.ledger.get("reads", {}).get(fname)
            if entry is not None:
                # The gate is the line number; the byte offset rides along as
                # the truncation sentinel and as a human-readable "how far did
                # we get" when reading ledger.json by hand.
                entry["bytes"] = lf.offset
        if dirty:
            self.save_state()
        if ledger_dirty:
            self.save_ledger()
        return events

    def _check_truncated(self, fname: str, size: int):
        """A gamelog that shrank is not the file we recorded a position in.

        EVE never rewrites or rotates a gamelog, so this should never fire -
        but a stale position on replaced content would silently skip real
        mining, which is worse than re-banking it.
        """
        entry = self.ledger.get("reads", {}).get(fname)
        if entry and size < int(entry.get("bytes", 0)):
            log.warning("gamelog %s shrank (%d < %d) - re-reading it",
                        fname, size, entry.get("bytes", 0))
            # Rewound, NOT removed: an absent position falls back to the old
            # per-character timestamp mark, which would skip the replacement
            # content instead of reading it.
            entry["lines"] = 0
            entry["bytes"] = 0

    def _ring_combat(self, character: str, line: str):
        """Feed the per-pilot combat ring from one raw (combat) line.

        The ring is the live counterpart of the combat ledger: same parse,
        same both-sides coverage, but a rolling 60 s window instead of a
        daily total. It must not raise alerts and must not fail a line the
        ledger is happy with -- the gauge is a convenience, the ledger is
        the record.
        """
        parsed = parse_damage_line(line)
        if parsed is None:
            return
        m = LINE_RE.match(line)
        ep = ts_to_epoch(m.group("ts")) if m else 0.0
        # Old lines from a startup replay must not sit in a ring that is read
        # against the wall clock: gauge code treats the newest event's age as
        # liveness, and a two-day-old fight would read as "under fire".
        if ep and time.time() - ep > COMBAT_WINDOW_S:
            return
        self.char(character).note_damage(ep, parsed[0], parsed[2], parsed[1])

    def _parse_line(self, character: str, line: str):
        m = LINE_RE.match(line)
        if not m:
            return None
        channel = m.group("channel").strip().lower()
        if channel == "combat":
            return self._parse_combat(character, m) if self.combat_enabled else None
        # Jump lines arrive on the "(None)" channel, so this must come before
        # the MINING_CHANNELS filter below.
        jm = SYSTEM_CHANGE_RE.search(TAG_RE.sub("", m.group("msg")).strip())
        if jm:
            return SystemChangeEvent(character=character,
                                     to_system=jm.group("to_sys").strip(),
                                     ts=m.group("ts"))
        if channel not in MINING_CHANNELS:
            return None
        msg = TAG_RE.sub("", m.group("msg")).strip()
        low = msg.lower()
        if channel == "notify" and any(k in low for k in HOLD_FULL_MARKERS):
            return HoldFullEvent(character=character, ts=m.group("ts"))
        # Before the drone branch: a crystal break matters even when drone
        # alerts are switched off.
        if channel == "notify":
            xm = CRYSTAL_BROKEN_RE.search(msg)
            if xm:
                return CrystalBrokenEvent(
                    character=character, ts=m.group("ts"),
                    module=xm.group("module").strip(),
                    crystal=xm.group("crystal").strip())
        bm = BOOST_RE.search(msg)
        if bm:
            return BoostEvent(character=character,
                              module=bm.group("module").strip(),
                              recipients=int(bm.group("recips")),
                              ts=m.group("ts"))
        if BOOST_OUT_RE.search(msg):
            return BoostEvent(character=character,
                              module=BOOST_OUT_RE.search(msg).group("module").strip(),
                              recipients=0,
                              ts=m.group("ts"))
        if channel == "notify" and self.drone_enabled:
            dm = DRONE_STOP_RE.search(msg)
            if dm:
                return DroneStopEvent(character=character, ts=m.group("ts"),
                                      module=dm.group("module").strip())
        cm = COMPRESS_RE.search(msg)
        if cm:
            qty = parse_qty(cm.group("qty"))
            ore = cm.group("ore").strip()
            raw_vol = self.table.unit_volume(ore)
            if qty <= 0 or raw_vol is None:
                return None
            hauler = (character == self.sink_pilot)
            if hauler:
                # The hauler compresses in place: hold shrinks by the raw
                # stack and refills with the compressed stack, which stays.
                comp_vol = self.table.unit_volume("Compressed " + ore)
                if comp_vol is None:
                    comp_vol = raw_vol / 100.0
                delta = qty * (comp_vol - raw_vol)
                return CompressionEvent(character=character, qty=qty, ore=ore,
                                        delta_m3=delta, ts=m.group("ts"),
                                        keeps_compressed_in_hold=True)
            if self.compressed_leaves_hold:
                delta = -qty * raw_vol
            else:
                comp_vol = self.table.unit_volume("Compressed " + ore)
                if comp_vol is None:
                    comp_vol = raw_vol / 100.0
                delta = qty * (comp_vol - raw_vol)
            return CompressionEvent(character=character, qty=qty, ore=ore,
                                    delta_m3=delta, ts=m.group("ts"))
        # Must come BEFORE the EXCLUDE_MARKERS check: "residue" is in that
        # list (correctly - these units never enter the hold), but they do
        # deplete the asteroid, so a scanned rock has to see them.
        rm = RESIDUE_RE.search(msg)
        if rm:
            qty = parse_qty(rm.group("qty"))
            last = self._last_tick.get(character)
            if qty <= 0 or not last:
                return None
            last_ts, last_ore = last
            gap = ts_to_epoch(m.group("ts")) - ts_to_epoch(last_ts)
            if not (0 <= gap <= RESIDUE_PAIR_S):
                return None
            return ResidueEvent(character=character, qty=qty, ore=last_ore,
                                ts=m.group("ts"))
        if any(k in low for k in EXCLUDE_MARKERS):
            return None
        for pat in self.patterns:
            pm = pat.search(msg)
            if not pm:
                continue
            qty = parse_qty(pm.group("qty"))
            ore = pm.group("ore").strip()
            if qty <= 0 or not ore:
                return None
            vol = self.table.unit_volume(ore)
            if vol is None:
                log.warning("unknown ore '%s' (qty %d) from %s", ore, qty, character)
                return UnknownOreEvent(character=character, ore=ore, qty=qty)
            self._last_tick[character] = (m.group("ts"), ore)
            crit = bool(CRIT_RE.search(msg))
            if crit:
                self.stats["crit_events"] = self.stats.get("crit_events", 0) + 1
                self.stats["crit_units"] = self.stats.get("crit_units", 0) + qty
            return MiningEvent(character=character, qty=qty, ore=ore,
                               m3=qty * vol, ts=m.group("ts"), crit=crit)
        if channel == "mining":
            # a (mining) line none of our patterns matched - the one thing
            # we most need to see when diagnosing "nothing is changing"
            self.stats["unmatched_mining"] += 1
            if self._unmatched_logged < 25:
                self._unmatched_logged += 1
                log.warning("UNMATCHED mining line from %s: %r", character, msg)
        return None

    def _parse_combat(self, character: str, m):
        """Aggression against you, plus the outgoing line the same second.

        Outgoing damage says 'N to Target - weapon - result'; it is ledger
        material and the row wants it, but it must never count as aggression
        against the pilot, which is why only the incoming half can become an
        alert-bearing CombatEvent. Routed through parse_damage_line so the
        ledger and the live ring share one reader, not two half-readers.
        """
        msg = TAG_RE.sub("", m.group("msg")).strip()
        dm = COMBAT_DMG_RE.match(msg)
        who, kind = None, None
        if dm:
            who, kind = dm.group("who").strip(), "damage"
        else:
            em = COMBAT_EWAR_RE.match(msg)
            if em:
                who, kind = em.group("who").strip(), em.group("kind").lower()
        if not who:
            return None
        is_player = bool(PLAYER_ATTACKER_RE.search(who))
        if is_player:
            log.info("combat: %s <- %s (%s)", character, who, kind)
        if kind != "damage":
            ep = ts_to_epoch(m.group("ts")) if m else 0.0
            self.char(character).note_ewar(ep, kind, who)
        return CombatEvent(character=character, attacker=who, kind=kind,
                           is_player=is_player, ts=m.group("ts"))
