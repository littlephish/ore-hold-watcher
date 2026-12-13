# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 LittlePhish
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. It is distributed WITHOUT ANY WARRANTY; see the GNU
# General Public License (the LICENSE file, or <https://www.gnu.org/licenses/>)
# for details.
"""Ore Hold Watcher - local EVE Online ore hold tracker.

Sits in the system tray, tails your EVE gamelogs, estimates each character's
ore hold fill, and pops a Windows notification when a hold crosses the alert
threshold. No Discord, no ESI, fully local.

Run:      pythonw app.py         (or use run.bat)
Package:  build.bat              (Nuitka onefile exe)
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("orewatcher.app")

from PySide6.QtCore import Qt, QTimer, QSize, QRect
from PySide6.QtGui import (QAction, QBrush, QColor, QIcon, QPainter, QPen,
                           QPixmap, QFont)
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QFrame,
                               QDialogButtonBox, QDoubleSpinBox, QFileDialog,
                               QFormLayout, QHBoxLayout, QInputDialog, QLabel,
                               QLineEdit, QMainWindow, QMenu, QMessageBox,
                               QPlainTextEdit, QProgressBar, QPushButton,
                               QScrollArea, QSpinBox, QSystemTrayIcon,
                               QVBoxLayout, QWidget, QCheckBox)

from engine import (Engine, MiningEvent, HoldFullEvent, UnknownOreEvent,
                    BoostEvent,
                   PLAYER_ATTACKER_RE,
                    CombatEvent, DroneStopEvent, CrystalBrokenEvent,
                    fastest_rock, ts_to_epoch)
from critstats import CritCounter
from scan import parse_scan
from sde import update_catalog

APP_NAME = "Ore Hold Watcher"
# The hauler pseudo-row: not a gamelog character, the residual of the fleet's
# miner resets. Name is display-only and never collides with a real pilot.
ORCA_SINK_NAME = "❚ Orca ore hold (transfers)"
ORCA_SINK_M3 = 187500.0   # Orca ore hold at Industrial Command Ships V


def sink_label(settings) -> str:
    """The sink row's name, told by who flies the hauler.

    "<pilot>'s Orca (transfers)" beats "Orca" because the fleet knows
    the pilot. Falls back to the generic name when unset.
    """
    pilot = str(settings.data.get("sink_pilot") or "").strip()
    return (f"❚ {pilot}'s Orca (transfers)" if pilot
            else ORCA_SINK_NAME)
ORCA_SINK_M3 = 187500.0   # Orca ore hold at Industrial Command Ships V
ORG_DIR = "OreHoldWatcher"
# Stable Windows identity for the taskbar button and toast notifications, so
# both behave the same however the app is launched (see set_app_user_model_id).
APP_USER_MODEL_ID = "LittlePhish.OreHoldWatcher"
DEFAULT_UPDATE_REPO = "littlephish/ore-hold-watcher"
# Fallback version for source runs. The built exe carries the real version
# stamped from the git tag by release.yml; that wins when available.
APP_VERSION = "1.0.0"

try:
    from winotify import Notification, audio  # Windows toasts
    HAVE_WINOTIFY = sys.platform == "win32"
except Exception:
    HAVE_WINOTIFY = False


def _appdata_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home()))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / ORG_DIR


def app_base_dir() -> Path:
    """Folder the exe lives in (Nuitka/frozen) or the source folder."""
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


def _writable(d: Path) -> bool:
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / ".write_test"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


_CONFIG_DIR: Path | None = None
# every file kept in the config dir - used for one-time migration when the
# config location moves between the portable (beside-exe) and AppData layouts
_CONFIG_FILES = ("settings.json", "state.json", "ores_override.json",
                 "ledger.json", "prices.json", "sde_volumes.json")


def _migrate_config(src: Path, dst: Path) -> None:
    """Copy any config files present in `src` into `dst`, never overwriting."""
    if not src.is_dir() or src.resolve() == dst.resolve():
        return
    import shutil
    for f in _CONFIG_FILES:
        s = src / f
        if s.exists() and not (dst / f).exists():
            try:
                shutil.copy2(s, dst / f)
            except OSError:
                pass


def config_dir() -> Path:
    """Where settings / state / ledger live.

    Installed and packaged builds keep config in %APPDATA%\\OreHoldWatcher,
    OUTSIDE the program folder, so the folder-swap updater and the uninstaller
    never touch user data. Source runs stay portable (beside the source tree)
    for convenient dev. A one-time migration copies any config found in the
    other location, so nothing is lost when the layout changes."""
    global _CONFIG_DIR
    if _CONFIG_DIR is not None:
        return _CONFIG_DIR
    appdata = _appdata_dir()
    beside = app_base_dir()
    if is_frozen() or is_packaged():
        appdata.mkdir(parents=True, exist_ok=True)
        d = appdata
        _migrate_config(beside, d)      # honor a portable config placed by hand
    elif _writable(beside):
        d = beside
        _migrate_config(appdata, d)     # pick up any prior AppData config once
    else:
        appdata.mkdir(parents=True, exist_ok=True)
        d = appdata
    _CONFIG_DIR = d
    return d


def sde_catalog_paths() -> list[Path]:
    """Downloaded catalog wins over the catalog bundled with the build."""
    paths = [config_dir() / "sde_volumes.json",
             app_base_dir() / "sde_volumes.json"]
    return [p for p in paths if p.exists()]


_LOG_FMT = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
_FILE_HANDLER: logging.Handler | None = None


def set_file_logging(enabled: bool):
    """Attach/detach the debug.log file handler. When debug logging is
    disabled, nothing is written to disk at all."""
    global _FILE_HANDLER
    root = logging.getLogger("orewatcher")
    if enabled and _FILE_HANDLER is None:
        fh = logging.handlers.RotatingFileHandler(
            config_dir() / "debug.log", maxBytes=1_000_000, backupCount=3,
            encoding="utf-8")
        fh.setFormatter(_LOG_FMT)
        root.addHandler(fh)
        _FILE_HANDLER = fh
    elif not enabled and _FILE_HANDLER is not None:
        root.removeHandler(_FILE_HANDLER)
        _FILE_HANDLER.close()
        _FILE_HANDLER = None


def setup_logging(verbose: bool):
    """stderr always; debug.log only while debug logging is enabled."""
    root = logging.getLogger("orewatcher")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(_LOG_FMT)
    root.addHandler(sh)
    set_file_logging(verbose)


def _documents_candidates() -> list[Path]:
    """Possible Documents folders, best first. No vendor paths hardcoded:
    the Windows known-folder API already follows OneDrive/redirected
    Documents; the %OneDrive% env var covers odd setups; plain
    ~/Documents is the final fallback."""
    cands: list[Path] = []
    if sys.platform == "win32":
        try:  # authoritative: SHGetKnownFolderPath(FOLDERID_Documents)
            import ctypes
            from ctypes import wintypes
            # FOLDERID_Documents {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
            class GUID(ctypes.Structure):
                _fields_ = [("D1", ctypes.c_uint32), ("D2", ctypes.c_uint16),
                            ("D3", ctypes.c_uint16), ("D4", ctypes.c_ubyte * 8)]
            g = GUID(0xFDD39AD0, 0x238F, 0x46AF,
                     (ctypes.c_ubyte * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7))
            out = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(
                    ctypes.byref(g), 0, None, ctypes.byref(out)) == 0:
                cands.append(Path(out.value))
                ctypes.windll.ole32.CoTaskMemFree(out)
        except Exception as e:
            log.debug("known-folder lookup failed: %s", e)
        onedrive = os.environ.get("OneDrive")
        if onedrive:
            cands.append(Path(onedrive) / "Documents")
    cands.append(Path.home() / "Documents")
    return cands


def detect_log_dir() -> Path:
    """First candidate whose EVE/logs/Gamelogs exists; else the default."""
    seen = set()
    for docs in _documents_candidates():
        d = docs / "EVE" / "logs" / "Gamelogs"
        if str(d) in seen:
            continue
        seen.add(str(d))
        if d.is_dir():
            log.info("auto-detected gamelogs folder: %s", d)
            return d
        log.info("no gamelogs at candidate: %s", d)
    return Path.home() / "Documents" / "EVE" / "logs" / "Gamelogs"


DEFAULT_SETTINGS = {
    "log_dir": "",   # "" = auto-detect the active user's Documents/EVE/logs/Gamelogs
    "debug_verbose": False,
    # The hauler pilot: the character whose ore hold RECEIVES the fleet's
    # transfers (the hauler pilot, typically in an Orca). Resetting this
    # pilot's hold does NOT feed the sink -- it IS the sink. Empty = the
    # sink feature is off (every reset is treated as a real unload).
    "sink_pilot": "",
    "sink_capacity_m3": 187500.0,   # Orca ore hold, ICS V
    "threshold_pct": 90.0,
    "rearm_margin_pct": 5.0,
    "default_capacity": 180000.0,
    "poll_seconds": 2,
    # Optional wire to a collector (eve-strait). Empty means the watcher stays
    # entirely local, which is its default promise.
    "forward_url": "",
    "forward_token": "",
    # Optional MQTT bridge for a small screen (kiln panel, ESP32...). Empty host
    # means no bridge: the watcher stays entirely local.
    "mqtt_host": "",
    "mqtt_port": 1883,
    "mqtt_user": "",
    "mqtt_pass": "",
    "mqtt_prefix": "eve/hold",
    "lookback_hours": 24,
    "always_on_top": False,
    "privacy_mode": False,   # hide folder path + anonymize names (for sharing)
    "compressed_leaves_hold": True,  # you drag compressed ore to fleet hangar
    "alert_interval_min": 5.0,  # at most one alert per X minutes (0 = every alert)
    "idle_alert_enabled": True,  # alert when a pilot stops receiving ore ticks
    "idle_alert_min": 5.0,       # ... for this many minutes
    "allclear_enabled": False,   # green "resolved" note when an issue clears
    "combat_alert_enabled": False,  # scan/alert on PLAYER aggression (never NPC)
    "combat_alert_cooldown_s": 120,  # per-pilot cooldown between combat alerts
    "drone_alert_enabled": False,   # alert when mining drones stop (rock depleted)
    "boost_alert_enabled": True,    # alert when fleet boost rings go silent/out
    "drone_alert_cooldown_s": 30,   # debounce a whole flight stopping at once
    "ledger_enabled": True,        # daily per-character mined-ore ledger
    "ledger_fetch_prices": True,   # Jita prices via Fuzzwork for ISK (on)
    "ledger_backfill_prices": True,  # value unpriced past days at today's price
    "client_watch_enabled": True,  # read window titles ("EVE - Name") to know
                                   # which characters are actually logged in
    # --- auto-close before EVE daily downtime (cluster shutdown 11:00 UTC) ---
    "close_before_downtime": False,       # OFF by default
    "close_minutes_before": 5.0,          # force-close X min before shutdown
    "downtime_utc": "11:00",              # daily cluster shutdown, UTC
    "eve_process_names": ["exefile.exe"],  # EVE client process name(s)
    # --- alert methods (each independently toggleable) ---
    "notify_popup": True,      # Windows toast (or tray balloon fallback)
    "notify_overlay": False,   # always-on-top banner in the screen corner
    "notify_sound": True,      # built-in system ding
    "notify_webhook": False,   # HTTP POST (Discord webhook URLs auto-detected)
    "webhook_url": "",
    "discord_mention": "everyone",  # "everyone" | "custom" | "none"
    "discord_mention_id": "",       # user ID, @here, or <@&roleID> when custom
    "notify_ntfy": False,      # push to your phone via ntfy.sh
    "ntfy_topic": "",
    "notify_ha": False,        # spoken announcement via Home Assistant TTS
    "ha_url": "",
    "ha_token": "",            # long-lived access token
    "ha_tts_entity": "tts.google_translate_fr_fr",
    "ha_speaker": "media_player.audio_kit_voix_audio_kit",
    "hide_idle_hours": 12,   # hide chars with no activity for this long (0 = never hide)
    "update_check": True,    # check GitHub releases for a newer exe
    "update_repo": "littlephish/ore-hold-watcher",  # GitHub owner/repo
    "update_skip_version": "",  # a version the user chose to skip permanently
    "window_size": [560, 500],  # remembered across runs
    "mining_patterns": [],    # optional custom regexes; empty = built-in defaults
}


class Settings:
    def __init__(self):
        self.path = config_dir() / "settings.json"
        self.data = dict(DEFAULT_SETTINGS)
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self.data.update(raw)
                # migrate pre-methods "notifications" master switch
                if "notify_popup" not in raw and "notifications" in raw:
                    self.data["notify_popup"] = bool(raw["notifications"])
            except Exception:
                pass
        else:
            self.save()

    def save(self):
        self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")

    def __getitem__(self, k):
        return self.data.get(k, DEFAULT_SETTINGS.get(k))

    def __setitem__(self, k, v):
        self.data[k] = v


# ---------------------------------------------------------------------------
# Styling
# ---------------------------------------------------------------------------

DARK_QSS = """
QMainWindow, QDialog { background: #2b2d31; }
QWidget { color: #dbdee1; font-size: 13px; }
QLabel#charName { font-weight: 600; font-size: 13px; }
QLabel#amount { color: #949ba4; font-size: 12px; }
QLabel#pctChip {
    background: #1e1f22; color: #dbdee1; border-radius: 4px;
    padding: 1px 6px; font-weight: 700; font-size: 12px;
}
QFrame#row { background: #313338; border-radius: 8px; }
QProgressBar {
    background: #1e1f22; border: none; border-radius: 4px;
    height: 8px; text-align: center;
}
QProgressBar::chunk { border-radius: 4px; }
QPushButton {
    background: #4e5058; border: none; border-radius: 4px;
    padding: 5px 12px; color: #fff;
}
QLineEdit, QDoubleSpinBox, QSpinBox, QComboBox, QPlainTextEdit {
    background: #ffffff; color: #000000;
    border: 1px solid #1e1f22; border-radius: 4px; padding: 3px 6px;
    selection-background-color: #5865f2; selection-color: #ffffff;
}
QLineEdit::placeholder { color: #6d6f78; }
QComboBox QAbstractItemView {
    background: #1e1f22; color: #dbdee1;
    border: 1px solid #404249; border-radius: 4px; outline: none;
    selection-background-color: #5865f2; selection-color: #ffffff;
}
QComboBox QAbstractItemView::item {
    color: #dbdee1; background: #1e1f22; padding: 5px 8px;
}
QComboBox QAbstractItemView::item:hover,
QComboBox QAbstractItemView::item:selected {
    color: #ffffff; background: #5865f2;
}
QComboBox::drop-down { border: none; width: 22px; }
QCheckBox { spacing: 8px; }
QTabWidget::pane { border: 1px solid #1e1f22; border-radius: 4px; }
QTabBar::tab {
    background: #2b2d31; color: #949ba4; padding: 6px 14px;
    border-top-left-radius: 4px; border-top-right-radius: 4px;
}
QTabBar::tab:selected { background: #404249; color: #ffffff; }
QLabel#combatLine { color: #e6c07b; font-size: 11px; }
QLabel#combatLine.fired { color: #f2757b; font-size: 12px; font-weight: 600; }
QTreeWidget {
    background: #1e1f22; alternate-background-color: #232428;
    border: 1px solid #1e1f22; border-radius: 4px;
}
QTreeWidget::item { padding: 3px 6px; }
QTreeWidget::item:selected { background: #5865f2; color: #ffffff; }
QHeaderView::section {
    background: #2b2d31; color: #949ba4; border: none;
    padding: 4px 6px; font-weight: 700;
}
QPushButton:hover { background: #6d6f78; }
QScrollArea { border: none; background: transparent; }
QScrollArea > QWidget > QWidget { background: #2b2d31; }
QScrollBar:vertical, QScrollBar:horizontal {
    background: #2b2d31; border: none; width: 10px; height: 10px;
}
QScrollBar::handle {
    background: #4e5058; border-radius: 5px; min-height: 24px; min-width: 24px;
}
QScrollBar::handle:hover { background: #6d6f78; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0; width: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QMenu { background: #2b2d31; border: 1px solid #1e1f22; }
QMenu::item:selected { background: #404249; }
"""


def style_titlebar(win):
    """Match the native Windows title bar to the app's dark theme.
    Win11: exact caption/text colors; Win10 (1809+): dark mode fallback."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        hwnd = int(win.winId())
        dwm = ctypes.windll.dwmapi
        dark = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (20; 19 pre-20H1)
            if dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(dark), 4) == 0:
                break
        # Win11 22000+: precise colors (harmlessly rejected on Win10)
        caption = ctypes.c_uint(0x00312D2B)  # #2b2d31 as COLORREF (BGR)
        text = ctypes.c_uint(0x00E1DEDB)     # #dbdee1
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption), 4)
        dwm.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(text), 4)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Logged-in client detection (window titles, read-only)
# ---------------------------------------------------------------------------

class ClientWatcher:
    """Enumerates top-level windows belonging to EVE client processes and
    reads their titles ("EVE - CharacterName" when logged in, "EVE" at
    character select). Pure read-only Win32 window-manager calls; the EVE
    process itself is never touched."""

    def __init__(self, process_names: list[str]):
        self.process_names = {str(n).lower() for n in (process_names or
                                                       ["exefile.exe"])}
        self.online: set[str] = set()   # character names with a live window
        self.clients = 0                # EVE windows seen (incl. char select)
        self.ready = False              # at least one successful refresh
        self.last_focused: str | None = None   # most recent foreground pilot

    def refresh(self):
        if sys.platform != "win32":
            return
        try:
            import ctypes
            from ctypes import wintypes
            user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
            found: set[str] = set()
            count = [0]
            fg = user32.GetForegroundWindow()

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def enum_cb(hwnd, _):
                if not user32.IsWindowVisible(hwnd):
                    return True
                n = user32.GetWindowTextLengthW(hwnd)
                if not n:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                title = buf.value
                if not title.lower().startswith("eve"):
                    return True
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                h = kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED
                if not h:
                    return True
                try:
                    size = wintypes.DWORD(1024)
                    pbuf = ctypes.create_unicode_buffer(size.value)
                    if kernel32.QueryFullProcessImageNameW(
                            h, 0, pbuf, ctypes.byref(size)):
                        exe = pbuf.value.rsplit("\\", 1)[-1].lower()
                        if exe in self.process_names:
                            count[0] += 1
                            if " - " in title:
                                who = title.split(" - ", 1)[1].strip()
                                found.add(who)
                                # remember which client you were last looking
                                # at, so a scan pasted after alt-tabbing still
                                # attributes to the right pilot (spec D3)
                                if hwnd == fg:
                                    self.last_focused = who
                finally:
                    kernel32.CloseHandle(h)
                return True

            user32.EnumWindows(enum_cb, 0)
            self.online = found
            self.clients = count[0]
            self.ready = True
        except Exception as e:
            log.warning("client watch failed: %s", e)


# ---------------------------------------------------------------------------
# Jita prices (Fuzzwork, opt-in)
# ---------------------------------------------------------------------------

class PriceService:
    """Resolves ore names to Jita buy.max ISK via Fuzzwork's public APIs.
    Everything is cached to prices.json; network only runs when the user
    has opted in, and only when the cache is older than 12 hours."""

    REGION = 10000002  # The Forge (Jita)

    def __init__(self):
        self.path = config_dir() / "prices.json"
        # "ts" = last time ANY refresh attempt got fresh data (drives the
        # 12 h refresh cadence). "ok_ts" = last FULLY successful refresh
        # (drives the staleness label). "prices" is never cleared on a
        # failure - a known price is kept until a newer one replaces it.
        self.data = {"ts": 0.0, "ok_ts": 0.0, "ids": {}, "prices": {}}
        self.busy = False
        self.error: str | None = None
        try:
            if self.path.exists():
                self.data.update(json.loads(self.path.read_text(encoding="utf-8")))
        except Exception:
            pass

    def cached(self) -> dict:
        return dict(self.data.get("prices", {}))

    def stale(self) -> bool:
        return time.time() - float(self.data.get("ts", 0)) > 12 * 3600

    def age_seconds(self) -> float | None:
        """How old the last successfully fetched price is, or None if we've
        never fetched one."""
        ok = float(self.data.get("ok_ts", 0))
        return (time.time() - ok) if ok else None

    def _save(self):
        try:
            self.path.write_text(json.dumps(self.data, indent=1),
                                 encoding="utf-8")
        except OSError as e:
            log.warning("prices.json save failed (keeping in memory): %s", e)

    def fetch_async(self, names: list[str]):
        if self.busy:
            return
        self.busy = True
        self.error = None
        threading.Thread(target=self._fetch, args=(list(names),),
                         daemon=True).start()

    def _fetch(self, names: list[str]):
        """Best-effort refresh. Every failure mode keeps the last known
        prices: a bad type-ID lookup skips that one ore, a dead market API
        leaves ALL prices untouched, and a disk error keeps them in memory.
        We never zero or delete a price we already have."""
        import urllib.parse
        updated = 0
        try:
            ids = self.data.setdefault("ids", {})
            # resolve missing type IDs, one ore at a time so a single bad
            # name or blip can't abort the batch
            for name in names:
                if name in ids:
                    continue
                try:
                    url = ("https://www.fuzzwork.co.uk/api/typeid.php?typename="
                           + urllib.parse.quote(name))
                    req = urllib.request.Request(
                        url, headers={"User-Agent": APP_NAME})
                    with urllib.request.urlopen(req, timeout=15) as r:
                        d = json.loads(r.read().decode("utf-8"))
                    tid = int(d.get("typeID", 0) or 0)
                    if tid:
                        ids[name] = tid
                    else:
                        log.warning("no typeID for ore %r", name)
                except Exception as e:
                    log.warning("typeID lookup for %r failed (keeping any "
                                "known price): %s", name, e)

            wanted = {n: ids[n] for n in names if n in ids}
            got_market = False
            if wanted:
                try:
                    url = (f"https://market.fuzzwork.co.uk/aggregates/?region="
                           f"{self.REGION}&types="
                           + ",".join(str(t) for t in wanted.values()))
                    req = urllib.request.Request(
                        url, headers={"User-Agent": APP_NAME})
                    with urllib.request.urlopen(req, timeout=20) as r:
                        agg = json.loads(r.read().decode("utf-8"))
                    got_market = True
                    for name, tid in wanted.items():
                        entry = agg.get(str(tid), {})
                        buy = float(entry.get("buy", {}).get("max", 0) or 0)
                        if buy > 0:          # only overwrite with a real price
                            self.data["prices"][name] = buy
                            updated += 1
                except Exception as e:
                    log.warning("market fetch failed - keeping %d cached "
                                "prices: %s", len(self.data["prices"]), e)
                    self.error = str(e)

            if got_market:
                now = time.time()
                self.data["ts"] = now
                self.data["ok_ts"] = now
                self.error = None
                self._save()
                log.info("prices refreshed: %d updated, %d total cached",
                         updated, len(self.data["prices"]))
            elif updated == 0 and not self.data["prices"]:
                self.error = self.error or "no price data available yet"
        except Exception as e:   # never let the price thread crash the app
            log.warning("price fetch aborted (cache preserved): %s", e)
            self.error = str(e)
        finally:
            self.busy = False


# ---------------------------------------------------------------------------
# Auto-update (GitHub releases)
# ---------------------------------------------------------------------------

def parse_ver(s: str) -> tuple:
    nums = re.findall(r"\d+", s or "")
    return tuple(int(n) for n in nums[:4]) if nums else (0,)


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def is_packaged() -> bool:
    """True when running inside an MSIX/AppX package. The package install dir
    is read-only and tamper-protected, so the in-place exe self-updater must
    stay off - MSIX updates come from App Installer / a reinstall instead."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        length = ctypes.c_uint32(0)
        # GetCurrentPackageFullName: APPMODEL_ERROR_NO_PACKAGE (15700) when
        # unpackaged; ERROR_INSUFFICIENT_BUFFER (122) when packaged.
        rc = ctypes.windll.kernel32.GetCurrentPackageFullName(
            ctypes.byref(length), None)
        return rc != 15700
    except Exception:
        return False


def current_exe_version() -> str | None:
    """Version stamped into the running exe by the release build.
    None when running from source (auto-update is disabled then)."""
    if not (is_frozen() and sys.platform == "win32"):
        return None
    try:
        import ctypes
        path = sys.executable
        size = ctypes.windll.version.GetFileVersionInfoSizeW(path, None)
        if not size:
            return None
        buf = ctypes.create_string_buffer(size)
        ctypes.windll.version.GetFileVersionInfoW(path, 0, size, buf)
        val = ctypes.c_void_p()
        vlen = ctypes.c_uint()
        if not ctypes.windll.version.VerQueryValueW(
                buf, "\\", ctypes.byref(val), ctypes.byref(vlen)):
            return None

        class VSFixed(ctypes.Structure):
            _fields_ = [("sig", ctypes.c_uint32), ("strucver", ctypes.c_uint32),
                        ("ms", ctypes.c_uint32), ("ls", ctypes.c_uint32),
                        ("pms", ctypes.c_uint32), ("pls", ctypes.c_uint32),
                        ("rest", ctypes.c_uint32 * 7)]
        ffi = ctypes.cast(val, ctypes.POINTER(VSFixed)).contents
        return f"{ffi.ms >> 16}.{ffi.ms & 0xFFFF}.{ffi.ls >> 16}"
    except Exception as e:
        log.debug("exe version lookup failed: %s", e)
        return None


def app_version_str() -> str:
    """Displayable version: the exe's stamped version when built, else the
    source fallback marked as such."""
    v = current_exe_version()
    return f"v{v}" if v else f"v{APP_VERSION} (source)"


_EXE_NAME = "OreHoldWatcher.exe"


def install_dir() -> Path:
    """Folder holding the running executable - the thing an update replaces."""
    return Path(sys.executable).resolve().parent


def can_write_install_dir() -> bool:
    """False when the program folder needs elevation we never request (e.g. a
    machine-wide Program Files install). Then an in-place update is impossible
    and we point the user at a reinstall instead of failing silently."""
    try:
        probe = install_dir() / ".upd_write_test"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


# Written to a NO-SPACES temp folder and run by cmd.exe to finish an update
# after we exit. Deliberately cmd + robocopy, NOT PowerShell: a machine
# ExecutionPolicy of AllSigned/Restricted (locked-down or corporate machines)
# overrides -ExecutionPolicy Bypass and silently refuses to run an unsigned
# .ps1 - the swap simply never happens and no log is written. Batch has no such
# gate. robocopy /MIR mirrors the new program folder over the install dir and
# removes files an older version left behind; the excludes protect the Inno
# uninstaller, this log, and any stale staging folder. The install path (which
# contains spaces - "Ore Hold Watcher") is passed as a quoted arg and read via
# %~2, so spaces are safe. Args: %1=src folder  %2=install dir  %3=exe name.
# It ALWAYS relaunches the exe at the end, even if robocopy reported problems,
# so the app never fails to come back up.
_SWAP_BAT = r"""@echo off
setlocal enableextensions
cd /d "%TEMP%"
set "SRC=%~1"
set "DST=%~2"
set "EXE=%~3"
set "LOG=%DST%\update-log.txt"
echo [%date% %time%] updater started: "%SRC%" to "%DST%" > "%LOG%"
rem give the app a moment to exit so its files unlock (robocopy also retries)
ping -n 3 127.0.0.1 >nul
rem mirror the new build over the install; /R:60 /W:1 retries files still held
rem by a slow exit; excludes protect the uninstaller, this log and old staging
robocopy "%SRC%" "%DST%" /MIR /XD "%DST%\update" /XF unins000.exe unins000.dat update-log.txt /R:60 /W:1 >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
echo [%date% %time%] robocopy exit %RC% >> "%LOG%"
if %RC% GEQ 8 echo [%date% %time%] WARNING: robocopy reported errors (see above) >> "%LOG%"
echo [%date% %time%] starting "%DST%\%EXE%" >> "%LOG%"
start "" "%DST%\%EXE%"
echo [%date% %time%] done >> "%LOG%"
"""


class Updater:
    """Checks GitHub releases for a newer -win64.zip, downloads it, and swaps
    the whole program folder in place via a detached PowerShell helper. Network
    work runs in daemon threads; the UI polls the fields.

    Folder swap, not exe swap: the shipped artifact is a Nuitka --standalone
    program folder (onefile tripped AV dropper heuristics), so an update is
    'download the new folder, mirror it over the old one, relaunch'."""

    def __init__(self, settings: Settings):
        self.s = settings
        self.busy = False
        self.available: dict | None = None   # {"version", "url", "current"}
        self.up_to_date: str | None = None   # latest tag when already current
        self.error: str | None = None
        self.downloaded: str | None = None   # path of the fetched update .zip
        self.manual = False

    def repo(self) -> str:
        # hardcoded default so updates work out of the box; a non-empty
        # setting can still override it
        return (str(self.s["update_repo"]).strip().strip("/")
                or DEFAULT_UPDATE_REPO)

    def can_update(self) -> bool:
        return (bool(self.repo()) and is_frozen() and sys.platform == "win32"
                and not is_packaged() and can_write_install_dir())

    # -- phase 1: check ------------------------------------------------------
    def check_async(self, manual: bool = False):
        if self.busy or not self.repo():
            return
        self.busy = True
        self.manual = manual
        threading.Thread(target=self._check, daemon=True).start()

    def _check(self):
        try:
            url = f"https://api.github.com/repos/{self.repo()}/releases/latest"
            req = urllib.request.Request(url, headers={
                "User-Agent": APP_NAME,
                "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read().decode("utf-8"))
            tag = str(data.get("tag_name", ""))
            # the portable program-folder zip; keep "win" in the asset name
            asset = next((a for a in data.get("assets", [])
                          if a.get("name", "").lower().endswith(".zip")
                          and "win" in a.get("name", "").lower()), None)
            cur = current_exe_version() or "0"
            log.info("update check: current=%s latest=%s", cur, tag)
            if asset and parse_ver(tag) > parse_ver(cur):
                self.available = {"version": tag,
                                  "url": asset["browser_download_url"],
                                  "current": cur}
            else:
                self.up_to_date = tag or "unknown"
        except Exception as e:
            log.warning("update check failed: %s", e)
            self.error = str(e)
        finally:
            self.busy = False

    # -- phase 2: download ---------------------------------------------------
    def download_async(self, url: str):
        if self.busy:
            return
        self.busy = True
        threading.Thread(target=self._download, args=(url,),
                         daemon=True).start()

    def _download(self, url: str):
        import tempfile
        try:
            base = Path(tempfile.mkdtemp(prefix="orewatcher-update-"))
            dest = base / "update.zip"
            req = urllib.request.Request(url, headers={"User-Agent": APP_NAME})
            with urllib.request.urlopen(req, timeout=300) as r, \
                    open(dest, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
            if dest.stat().st_size < 1_000_000:  # sanity: the folder zip is big
                raise ValueError("downloaded file suspiciously small")
            self.downloaded = str(dest)
            log.info("update downloaded: %s (%d bytes)", dest,
                     dest.stat().st_size)
        except Exception as e:
            log.warning("update download failed: %s", e)
            self.error = str(e)
        finally:
            self.busy = False

    # -- phase 3: swap + restart ---------------------------------------------
    def _extract(self, zip_path: Path) -> Path:
        """Unpack the zip and return the folder that holds the executable
        (the zip usually nests the program folder one level deep)."""
        import zipfile
        out = zip_path.parent / "unpacked"
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(out)
        if (out / _EXE_NAME).exists():
            return out
        for child in out.rglob(_EXE_NAME):
            return child.parent
        raise RuntimeError(f"{_EXE_NAME} not found in the downloaded archive")

    @staticmethod
    def _spawn_detached(args: list[str]) -> bool:
        """Launch a helper fully detached so it survives our exit."""
        import subprocess
        DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0x8)
        NEWGROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
        BREAKAWAY = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x1000000)
        for flags in (DETACHED | NEWGROUP | BREAKAWAY, DETACHED | NEWGROUP):
            try:
                subprocess.Popen(args, creationflags=flags, close_fds=True)
                log.info("update helper launched: %s (flags=0x%x)",
                         args[0], flags)
                return True
            except OSError as e:
                log.warning("update launch failed (flags=0x%x): %s", flags, e)
        return False

    def apply(self) -> bool:
        """Unpack the new build and launch the detached swap helper, returning
        True so the caller can quit. The helper waits for our exe to unlock,
        mirrors the new folder over the install dir, and relaunches.

        Preferred helper is the Rust update.exe, run from a temp COPY so it can
        overwrite the whole install (including update.exe itself) with no
        interpreter and no self-replace problem. We take it from the NEWLY
        DOWNLOADED build first, so a fix to the updater ships and takes effect
        on the very same update; the currently-installed update.exe is the next
        choice, and a cmd/robocopy batch the last resort. Either way the helper
        runs from the no-spaces temp dir and the install path is passed as a
        quoted arg, so 'Ore Hold Watcher' spaces are safe."""
        if not self.downloaded:
            return False
        import shutil
        try:
            new_dir = self._extract(Path(self.downloaded))
        except Exception as e:
            log.warning("update extract failed: %s", e)
            self.error = str(e)
            return False
        target = install_dir()
        tmp = Path(self.downloaded).parent

        # prefer the update.exe shipped INSIDE the new build (self-fixing), then
        # the installed one; run from a temp copy so it can replace its own
        # installed copy during the swap
        for source in (new_dir / "update.exe", target / "update.exe"):
            if not source.exists():
                continue
            try:
                tmp_exe = tmp / "update.exe"
                shutil.copy2(source, tmp_exe)
                if self._spawn_detached(
                        [str(tmp_exe), str(new_dir), str(target), _EXE_NAME]):
                    return True
            except OSError as e:
                log.warning("update.exe helper (%s) failed, trying next: %s",
                            source, e)

        # last resort: cmd/robocopy (no PowerShell -> immune to execution policy)
        bat = tmp / "apply_update.bat"
        try:
            bat.write_text(_SWAP_BAT, encoding="ascii")
        except OSError as e:
            log.warning("could not write fallback update script: %s", e)
            self.error = str(e)
            return False
        return self._spawn_detached(
            ["cmd", "/c", str(bat), str(new_dir), str(target), _EXE_NAME])


class DarkDialog(QDialog):
    """QDialog with the themed native title bar."""

    def showEvent(self, ev):
        super().showEvent(ev)
        style_titlebar(self)
        # Reappearing from the tray: the periodic visual refresh was skipped
        # while hidden (see refresh's isVisible gate), so the rows, the sink
        # row and the combat strip can be stale right now. Zero the refresh
        # timestamp: the next tick repaints everything immediately.
        self._last_refresh = 0.0


def fmt_eta(seconds: float) -> str:
    s = int(seconds)
    if s <= 0:
        return "FULL"
    h, rem = divmod(s, 3600)
    m = rem // 60
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m"
    return "<1m"


def fmt_dur(seconds: float) -> str:
    """Human duration for time-in-state cells: '2h 05m', '37m', '48s'."""
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m:02d}m"
    return f"{m}m"


def fill_color(pct: float) -> str:
    if pct >= 90:
        return "#f23f43"   # red
    if pct >= 75:
        return "#f0b232"   # amber
    return "#23a55a"       # green


# Scanned-rock countdown ring. Blue is a channel the fill ring never uses
# (green/amber/red), so "how full am I" and "how long has this rock got" stay
# readable as two separate things at 16 px.
ROCK_RING = "#3987e5"
ROCK_TRACK = "#1e3a5c"


def make_gauge_pixmap(pct: float, rock_frac: float | None = None) -> QPixmap:
    """Donut gauge colored by the fullest character.

    `rock_frac` (0..1) adds an inner blue countdown ring for the scanned rock
    that will run dry first. It is the inverse of the fill ring: it starts
    FULL the moment a scan is pasted and unwinds counter-clockwise back to 12
    o'clock as the rock is chewed through. None (no rock tracked) draws no
    inner ring at all, so the icon stays quiet when the feature isn't in use.
    """
    size = 64
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    rect = pm.rect().adjusted(6, 6, -6, -6)
    p.setPen(QPen(QColor("#3f4147"), 10))
    p.drawArc(rect, 0, 360 * 16)
    if pct > 0:
        p.setPen(QPen(QColor(fill_color(pct)), 10, Qt.SolidLine, Qt.RoundCap))
        p.drawArc(rect, 90 * 16, -int(360 * 16 * min(pct, 100) / 100))
    num_px = 22
    if rock_frac is not None:
        # Geometry picked by eye at both sizes: 3 px of clear canvas between
        # the rings (at 16 px that is the difference between two rings and one
        # fat smudge) and enough middle left over that "99" never touches it.
        inner = pm.rect().adjusted(16, 16, -16, -16)
        p.setPen(QPen(QColor(ROCK_TRACK), 4))
        p.drawArc(inner, 0, 360 * 16)   # track: "a rock IS being tracked"
        if rock_frac > 0:
            p.setPen(QPen(QColor(ROCK_RING), 4, Qt.SolidLine, Qt.RoundCap))
            # positive sweep = counter-clockwise = the mirror of the fill ring
            p.drawArc(inner, 90 * 16, int(360 * 16 * min(rock_frac, 1.0)))
        num_px = 18                     # shrink to clear the inner ring
    p.setPen(QColor("#dbdee1"))
    f = QFont()
    f.setPixelSize(num_px)
    f.setBold(True)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignCenter, f"{int(round(min(pct, 99)))}")
    p.end()
    return pm


def make_tray_icon(pct: float, rock_frac: float | None = None) -> QIcon:
    return QIcon(make_gauge_pixmap(pct, rock_frac))


# ---------------------------------------------------------------------------
# Alerting
# ---------------------------------------------------------------------------

class OverlayBanner(QWidget):
    """Frameless always-on-top banner in the top-right screen corner."""

    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                         | Qt.Tool)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.label = QLabel("", self)
        self.label.setWordWrap(True)
        self.label.setStyleSheet(
            "background: #f23f43; color: white; font-size: 16px; "
            "font-weight: 700; border-radius: 10px; padding: 16px 22px;")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.label)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

    def mousePressEvent(self, ev):  # click to dismiss
        self.hide()

    def show_alert(self, text: str, msec: int = 10000):
        self.label.setText(text)
        self.adjustSize()
        screen = QApplication.primaryScreen().availableGeometry()
        self.move(screen.right() - self.width() - 24, screen.top() + 24)
        self.show()
        self.raise_()
        self._timer.start(msec)


def _post_json(url: str, payload: dict, timeout: float = 10.0):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json",
                                 "User-Agent": APP_NAME})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


class Notifier:
    """Fans one alert out to every enabled method. Network sends run in
    daemon threads so the UI never blocks; failures only hit debug.log."""

    def __init__(self, settings: Settings, tray: QSystemTrayIcon):
        self.s = settings
        self.tray = tray
        self.overlay = OverlayBanner()

    def alert(self, title: str, body: str, payload: dict | None = None):
        log.info("ALERT: %s | %s", title, body)
        if self.s["notify_popup"]:
            self._popup(title, body)
        if self.s["notify_overlay"]:
            self.overlay.show_alert(f"{title}\n{body}")
        if self.s["notify_sound"]:
            self._ding()
        if self.s["notify_webhook"] and str(self.s["webhook_url"]).strip():
            threading.Thread(target=self._webhook,
                             args=(title, body, payload or {}),
                             daemon=True).start()
        if self.s["notify_ntfy"] and str(self.s["ntfy_topic"]).strip():
            threading.Thread(target=self._ntfy, args=(title, body),
                             daemon=True).start()
        if self.s["notify_ha"] and str(self.s["ha_url"]).strip():
            threading.Thread(target=self._ha_speak, args=(title, body),
                             daemon=True).start()

    # -- methods -------------------------------------------------------------
    def _popup(self, title: str, body: str):
        if HAVE_WINOTIFY:
            try:
                t = Notification(app_id=APP_USER_MODEL_ID, title=title, msg=body)
                t.show()
                return
            except Exception as e:
                log.warning("toast failed: %s", e)
        self.tray.showMessage(title, body, QSystemTrayIcon.Warning, 8000)

    def _ding(self):
        try:
            if sys.platform == "win32":
                import winsound
                winsound.PlaySound("SystemExclamation",
                                   winsound.SND_ALIAS | winsound.SND_ASYNC)
                return
        except Exception as e:
            log.warning("sound failed: %s", e)
        QApplication.beep()

    def _webhook(self, title: str, body: str, payload: dict):
        url = str(self.s["webhook_url"]).strip()
        try:
            if "discord.com/api/webhooks" in url or "discordapp.com/api/webhooks" in url:
                data = self._discord_body(title, body, payload,
                                          mention=self._mention_string())
            elif "maker.ifttt.com/trigger/" in url and "/json/" not in url:
                # IFTTT classic trigger: only value1/value2/value3 map to
                # applet ingredients. (An IFTTT URL WITH /json/ takes the
                # generic payload below and parses it with filter code.)
                fullest = ""
                chars = (payload or {}).get("characters")
                if chars:
                    c = chars[0]
                    fullest = f"{c['character']} {c['pct']}% ({c['est_m3']:,} m³)"
                data = {"value1": title, "value2": body, "value3": fullest}
            else:
                data = {"title": title, "message": body, **payload}
            status = _post_json(url, data)
            log.info("webhook sent (%s)", status)
        except Exception as e:
            log.warning("webhook failed: %s", e)

    def _mention_string(self) -> str:
        """Build the Discord mention from settings. '' = no ping."""
        mode = str(self.s["discord_mention"]).lower()
        if mode == "none":
            return ""
        if mode == "custom":
            raw = str(self.s["discord_mention_id"]).strip()
            if not raw:
                return ""
            if raw.isdigit():
                return f"<@{raw}>"          # numeric user ID -> real ping
            return raw                       # @here, <@&roleID>, etc. as-is
        return "@everyone"

    @staticmethod
    def _discord_body(title: str, body: str, payload: dict,
                      mention: str = "@everyone") -> dict:
        """Discord embed: one line per character with a status dot,
        embed color = worst character's state."""
        chars = (payload or {}).get("characters")
        if chars:
            def dot(p):
                return "🔴" if p >= 90 else ("🟡" if p >= 75 else "🟢")
            def eta_txt(c):
                m = c.get("eta_min")
                if m is None:
                    return ""
                if m <= 0:
                    return " · **FULL**"
                return f" · full in {m//60}h {m%60:02d}m" if m >= 60 else f" · full in {m}m"
            lines = [f"{dot(c['pct'])} `{c['pct']:5.1f}%` **{c['character']}** - "
                     f"~{c['est_m3']:,} / {c['capacity_m3']:,} m³{eta_txt(c)}"
                     for c in chars]
            desc = "\n".join(lines)
            max_pct = max(c["pct"] for c in chars)
            color = 0xF23F43 if max_pct >= 90 else (
                0xF0B232 if max_pct >= 75 else 0x23A55A)
        else:
            desc = body
            color = 0xF0B232
        if (payload or {}).get("allclear"):   # green regardless of fill
            color = 0x23A55A
        data = {"embeds": [{"title": title, "description": desc[:4000],
                            "color": color,
                            "footer": {"text": "Ore Hold Watcher"}}]}
        if mention:
            data["content"] = mention
        return data

    def _ha_speak(self, title: str, body: str):
        """Announce the alert aloud through Home Assistant TTS.

        The title is what gets spoken (short, fleet-legible); the body only
        feeds the message when it adds one line. HA 2026.12 moved tts.say to
        tts.speak with the TTS source entity in entity_id and the speaker in
        media_player_entity_id - the older form 400s.
        """
        base = str(self.s["ha_url"]).rstrip("/")
        token = str(self.s["ha_token"]).strip()
        if not token:
            log.warning("ha_tts: no token configured")
            return
        say = title
        first = (body or "").splitlines()[0] if body else ""
        if first and len(first) < 120 and first.strip() != title:
            say = f"{title}. {first}"
        payload = json.dumps({
            "entity_id": str(self.s["ha_tts_entity"]),
            "media_player_entity_id": str(self.s["ha_speaker"]),
            "message": say.replace("\\", " ").strip()[:300],
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/services/tts/speak", data=payload,
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json",
                     "User-Agent": APP_NAME})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                log.info("ha_tts spoken (%s)", r.status)
        except Exception as e:
            log.warning("ha_tts failed: %s", e)

    def _ntfy(self, title: str, body: str):
        topic = str(self.s["ntfy_topic"]).strip().lstrip("/")
        url = topic if topic.startswith("http") else f"https://ntfy.sh/{topic}"
        try:
            req = urllib.request.Request(
                url, data=body.encode("utf-8"),
                headers={"Title": title, "Priority": "high",
                         "Tags": "warning", "User-Agent": APP_NAME})
            with urllib.request.urlopen(req, timeout=10) as r:
                log.info("ntfy sent (%s)", r.status)
        except Exception as e:
            log.warning("ntfy failed: %s", e)


# ---------------------------------------------------------------------------
# Character row widget
# ---------------------------------------------------------------------------

def fmt_dmg(value: float) -> str:
    """Damage as a human reads it: 950 / 12.4k / 1.28M."""
    v = float(value or 0)
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}k"
    return f"{v:.0f}"


class CharRow(QWidget):
    def __init__(self, main: "MainWindow", name: str):
        super().__init__()
        self.main = main
        self.name = name
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self.menu)

        self.dot = QLabel("●")
        self.chip = QLabel("0.0%")
        self.chip.setObjectName("pctChip")
        self.lbl = QLabel(name)
        self.lbl.setObjectName("charName")
        self.arm = QLabel("")
        self.arm.setObjectName("pctChip")
        self.arm.setToolTip("Idle-alert status: armed = watching for a stop "
                            "in ore ticks; idle = ticks stopped (alert "
                            "sent); standby = no live ticks yet")
        # Crit rate: critical successes / laser cycles, today, this pilot.
        # Sits next to the armed chip because both answer "is the session
        # actually working" - one for the hull, one for the crystals.
        self.crit = QLabel("")
        self.crit.setStyleSheet("color: #949ba4; font-size: 11px;")
        self.crit.setToolTip("Today: critical mining successes / laser "
                             "cycles, drone ticks excluded")
        self.crit.setVisible(False)
        # Fleet boost chip: the Orca's command bursts reaching the fleet.
        # Green while bursts cycle, orange when the charges ran out - the
        # pilot should re-run the burst.
        self.boost = QLabel("")
        self.boost.setObjectName("boostChip")
        self.boost.setVisible(False)
        # Residue: ore that left the asteroid and never reached the hold. Same
        # source as the crit rate, so the row answers "what am I actually
        # getting paid for" in two numbers instead of one.
        self.waste = QLabel("")
        self.waste.setStyleSheet("color: #949ba4; font-size: 11px;")
        self.waste.setToolTip("Today: residue as a share of everything "
                              "extracted (volume, not line count)")
        self.waste.setVisible(False)
        # Crystal state: the gamelog only ever reports a crystal BREAKING -
        # there is no line for a reload (checked: no 'loaded', no 'activate'
        # event, ever). So the only honest indicator is "N dead until you
        # say otherwise": it appears on the break and clears on a click.
        self.crystal = QLabel("")
        self.crystal.setOpenExternalLinks(False)
        self.crystal.setVisible(False)
        self.crystal.linkActivated.connect(
            lambda *_: self.main.clear_crystal(self.name))
        self.bump = QLabel('<a href="#" style="color:#f0b232;">⤴ resize</a>')
        self.bump.setToolTip("This hold ran past its configured capacity - "
                             "click to bump it to a larger ship size")
        self.bump.setVisible(False)
        self.bump.linkActivated.connect(
            lambda *_: self.main.suggest_bump(self.name))
        self.amount = QLabel("")
        self.amount.setObjectName("amount")
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(8)
        # Reset button, right of the fill bar. The engine can only detect a
        # hold emptying when the pilot compresses or the client closes; ore
        # traded to an Orca leaves no volume anywhere in the gamelog, so the
        # one-click reset has to live next to the gauge it zeroes.
        self.btn_reset = QPushButton("\u21ba")
        self.btn_reset.setFixedSize(18, 18)
        self.btn_reset.setFlat(True)
        self.btn_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset.setToolTip(
            "Hold 0.8 s to reset (hold emptied) \u2014 zero this pilot's "
            "estimated fill, without touching the others. A short click is "
            "deliberately ignored: Qt replayed ghost presses on row "
            "rebuilds.")
        self.btn_reset.setStyleSheet(
            "QPushButton { border: none; padding: 0; color: #949ba4; "
            "font-size: 13px; background: transparent; } "
            "QPushButton:hover { color: #ffffff; }")
        # `pressed`, not `clicked`: Qt delivered a synthetic click on this
        # button whenever the row was rebuilt (every few minutes, and once at
        # startup), which silently zeroed the pilot's gauge. A press comes from
        # the finger; a click can come from a rebuild.
        # Long press, not a click. Qt replayed a press on this button every
        # time the row was rebuilt -- about ten seconds after startup, then
        # every few minutes -- and each replay zeroed the pilot's gauge. A
        # synthetic press lasts microseconds; a finger lasts. Eight hundred
        # milliseconds is the difference between the two.
        # A REAL click between ghost clicks. Qt replays a synthetic press on
        # every row rebuild (see the history above) -- but a synthetic press
        # lasts microseconds while a human click is 80-200 ms. Measuring the
        # press->release duration keeps the guard and drops the gesture tax:
        # a normal click resets, a ghost does not.
        self._pressed_at = 0.0
        self.btn_reset.pressed.connect(self._reset_press)
        self.btn_reset.released.connect(self._reset_release)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addWidget(self.dot)
        top.addWidget(self.chip)
        top.addWidget(self.lbl)
        top.addWidget(self.arm)
        top.addWidget(self.crit)
        top.addWidget(self.waste)
        top.addWidget(self.boost)
        top.addWidget(self.crystal)
        top.addStretch(1)
        top.addWidget(self.bump)
        top.addWidget(self.amount)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(4)
        lay.addLayout(top)
        bar_row = QHBoxLayout()
        bar_row.setContentsMargins(0, 0, 0, 0)
        bar_row.setSpacing(4)
        bar_row.addWidget(self.bar, 1)
        bar_row.addWidget(self.btn_reset, 0)
        lay.addLayout(bar_row)

        # Rock countdown: the row's answer to the tray gauge's inner ring.
        # Same blue, same anchor as the fill bar above it, opposite direction -
        # it starts full when the scan lands and drains back to the left edge.
        # Thinner (5 px vs 8) so it reads as subordinate to the hold bar, and
        # both it and the line below only exist while a rock is tracked
        # (spec D5) - the window grows only when the feature is in use.
        self.rockbar = QProgressBar()
        self.rockbar.setRange(0, 1000)
        self.rockbar.setTextVisible(False)
        self.rockbar.setFixedHeight(5)
        self.rockbar.setStyleSheet(
            f"QProgressBar {{ background: {ROCK_TRACK}; border: none; "
            f"border-radius: 2px; }} "
            f"QProgressBar::chunk {{ background: {ROCK_RING}; "
            f"border-radius: 2px; }}")
        self.rockbar.setVisible(False)
        lay.addWidget(self.rockbar)
        self.rock = QLabel("")
        self.rock.setObjectName("rockLine")
        self.rock.setVisible(False)
        lay.addWidget(self.rock)
        # Combat line: exists only while a fight happens (spec-wise the same
        # as the rock line -- a feature that appears on use), because a quiet
        # pilot should look quiet, not armed.
        self.combat = QLabel("")
        self.combat.setObjectName("combatLine")
        self.combat.setWordWrap(True)
        self.combat.setVisible(False)
        lay.addWidget(self.combat)
        # COMBAT-MODE widgets: a DPS bar (out) with a small incoming bar.
        # Hidden unless the window's view_mode is "combat" - same row real
        # estate, two different answers.
        self.cb_bar = QProgressBar()
        self.cb_bar.setRange(0, 1000)
        self.cb_bar.setTextVisible(False)
        self.cb_bar.setFixedHeight(10)
        self.cb_bar.setStyleSheet(
            "QProgressBar { background: #313338; border: none; "
            "border-radius: 3px; } QProgressBar::chunk { background: "
            "#f2757b; border-radius: 3px; }")
        self.cb_bar.setVisible(False)
        self.cb_in_bar = QProgressBar()
        self.cb_in_bar.setRange(0, 1000)
        self.cb_in_bar.setTextVisible(False)
        self.cb_in_bar.setFixedHeight(5)
        self.cb_in_bar.setStyleSheet(
            "QProgressBar { background: #313338; border: none; "
            "border-radius: 2px; } QProgressBar::chunk { background: "
            "#f0b232; border-radius: 2px; }")
        self.cb_in_bar.setVisible(False)
        self.cb_label = QLabel("")
        self.cb_label.setObjectName("combatLine")
        self.cb_label.setWordWrap(True)
        self.cb_label.setVisible(False)
        lay.addWidget(self.cb_bar)
        lay.addWidget(self.cb_in_bar)
        lay.addWidget(self.cb_label)
        # the window drives the mode switch; the row follows
        self.combat_widgets = [self.cb_bar, self.cb_in_bar, self.cb_label]
        self.mining_widgets = [self.bar, self.rockbar, self.rock, self.combat]

    def _reset_press(self):
        self._pressed_at = time.time()

    def _reset_release(self):
        held = time.time() - self._pressed_at if self._pressed_at else 0.0
        self._pressed_at = 0.0
        if held < 0.05:
            # ghost press from a row rebuild, not a finger
            return
        self.main.reset_char(self.name)


    def update_combat(self, dps_fn, top_fn, under_fire_fn):
        """Read the engine's combat ring and show it -- or hide the line.

        Everything is pulled through callables on purpose: the row must not
        reach into time.time() itself, or tests of a frozen clock become
        impossible. A pilot with no damage in the window stays silent.
        """
        dps_in = dps_fn("in", 60)
        dps_out = dps_fn("out", 60)
        if dps_in <= 0 and dps_out <= 0:
            self.combat.setVisible(False)
            return
        who, amt = top_fn("in", 60)
        # Fired-but-quiet outranks quiet-but-hit: the interesting question for
        # a row is "is my pilot shooting or being shot", and NPC taps read
        # smaller than the pilot's own guns.
        parts = []
        if dps_in > 0:
            parts.append(f"← {dps_in:.0f} dps")
        if dps_out > 0:
            parts.append(f"→ {dps_out:.0f} dps")
        line = " · ".join(parts)
        if who and amt:
            line += f" — top {who} ({amt:,})"
        under = under_fire_fn()
        self.combat.setText(line)
        self.combat.setProperty("fired", "true" if under else "false")
        self.combat.style().unpolish(self.combat)
        self.combat.style().polish(self.combat)
        self.combat.setToolTip(
            "Damage over the last 60 s, from the gamelog's (combat) lines. "
            "Arrow directions: ← incoming, → outgoing. Live only "
            "while the fight is on the screen's side.")
        self.combat.setVisible(True)

    def mine_visible(self, visible: bool):
        """Overwrite the mining widgets' visibility for combat mode."""
        if visible:
            return          # combat never re-enables them
        for w in self.mining_widgets:
            w.setVisible(False)

    def set_mode(self, mode: str, fleet_dps: float = 0.0):
        """Combat vs mining: each mode hides the other's widgets. The
        miningwidgets' own setVisible calls (update_state / update_rock)
        re-enable them when the data says so; the mode only sets the base.
        """
        combat = (mode == "combat")
        for w in self.combat_widgets:
            w.setVisible(False)
        if combat:
            self.cb_bar.setVisible(True)
            self.cb_in_bar.setVisible(True)
            self.btn_reset.setVisible(False)
        else:
            self.btn_reset.setVisible(True)

    def update_boost(self, state: str, recipients: int):
        """Fleet boost chip: green 'boosting N', orange 'charges out'."""
        if state == "boosting":
            self.boost.setText(f"⚡ {recipients}")
            self.boost.setStyleSheet(
                "background: #1e3a2a; color: #23a55a; border-radius: 4px; "
                "padding: 1px 6px; font-size: 11px; font-weight: 700;")
            self.boost.setToolTip(
                f"Fleet boost live: this burst reached {recipients} "
                "fleet member(s) (incl. the booster). Green = the Orca's "
                "command bursts are cycling normally.")
            self.boost.setVisible(True)
        elif state == "expired":
            self.boost.setText("⚡ out")
            self.boost.setStyleSheet(
                "background: #3d3220; color: #f0b232; border-radius: 4px; "
                "padding: 1px 6px; font-size: 11px; font-weight: 700;")
            self.boost.setToolTip(
                "Fleet boost DOWN: the command burst ran out of charges "
                "and has not re-applied. Reload/re-run the burst.")
            self.boost.setVisible(True)
        else:
            self.boost.setVisible(False)

    ROCK_WARN_S = 60.0    # soft alert threshold (spec D6)
    ROCK_CRIT_S = 20.0

    def update_rock(self, target, remaining, eta_s, pilot_name,
                    status=None, other_ore=None):
        """Second line: what rock, how much left, how long, how stale."""
        if not target:
            self.rock.setVisible(False)
            self.rockbar.setVisible(False)
            return
        # Units left / units at scan - the same figure the tray ring uses, and
        # deliberately not a time ratio: it exists from the moment the scan is
        # pasted and only ever moves down (see engine.fastest_rock).
        left = max(0, remaining or 0)
        self.rockbar.setValue(int(1000 * left / max(1, target.scan_units)))
        self.rockbar.setToolTip(
            f"{target.ore}: {left:,} of {target.scan_units:,} units left")
        self.rockbar.setVisible(True)
        age = time.time() - ts_to_epoch(target.scan_ts)
        # Mining a different ore is the one state that looks fine and is not:
        # the count cannot move, so "dry in ..." would be a countdown frozen
        # forever. Say which ore is actually being mined - the log names it on
        # every tick - so the wrong rock is obvious instead of silent.
        if status == "mismatch" and other_ore:
            middle = f"stalled: mining {other_ore}"
        else:
            # No ETA yet -> say so. A bare dash reads as a broken feature.
            middle = f"dry in {fmt_eta(eta_s) if eta_s else 'measuring…'}"
        # Anchor age and pilot are always shown: a stale number must look
        # stale (spec D4), and misattribution must be visible (spec D3).
        self.rock.setText(
            f"⛏ {target.ore} · {remaining:,} left · {middle}"
            f" · as of {fmt_dur(age)} · {pilot_name}")
        colour = "#949ba4"
        if status == "mismatch":
            colour = "#f0b232"
        elif eta_s is not None:
            if eta_s <= self.ROCK_CRIT_S:
                colour = "#f23f43"
            elif eta_s <= self.ROCK_WARN_S:
                colour = "#f0b232"
        self.rock.setStyleSheet(f"color: {colour}; font-size: 11px;")
        self.rock.setVisible(True)

    ARM_STYLES = {
        "armed":   ("⛏ armed",   "#23a55a"),
        "idle":    ("⏸ idle",    "#f0b232"),
        "closed":  ("🔌 closed", "#949ba4"),
        "standby": ("standby",   "#6d6f78"),
    }

    def update_state(self, est: float, cap: float, eta_s: float | None = None,
                     arm_state: str | None = None,
                     crit: dict | None = None,
                     crystal: dict | None = None):
        pct = 100.0 * est / cap if cap else 0.0
        col = fill_color(pct)
        self.dot.setStyleSheet(f"color: {col}; font-size: 14px;")
        self.chip.setText(f"{pct:.1f}%")
        if arm_state in self.ARM_STYLES:
            txt, acol = self.ARM_STYLES[arm_state]
            self.arm.setText(txt)
            self.arm.setStyleSheet(
                f"background: #1e1f22; color: {acol}; border-radius: 4px; "
                f"padding: 1px 6px; font-size: 11px; font-weight: 700;")
            self.arm.setVisible(True)
        else:
            self.arm.setVisible(False)
        if crit and crit.get("cycles"):
            self.crit.setText(f"✦{crit['rate']:.1f}%")
            self.crit.setToolTip(
                f"{crit['crits']} critical successes / {crit['cycles']} "
                f"laser cycles ({crit['day']})\n"
                f"{crit['drones']} drone ticks excluded")
            self.crit.setVisible(True)
        else:
            self.crit.setVisible(False)
        if crit and crit.get("res_ticks"):
            self.waste.setText(f"🪨{crit['waste']:.1f}%")
            self.waste.setToolTip(
                f"Residue today: {crit['res_ticks']} ticks, "
                f"{crit['res_units']:,} units lost\n"
                f"{crit['waste']:.1f}% of everything extracted\n"
                f"lasers alone: {crit['waste_laser']:.1f}%")
            self.waste.setVisible(True)
        else:
            self.waste.setVisible(False)
        if crystal and crystal.get("n"):
            n = crystal["n"]
            self.crystal.setText(
                f'<a href="#" style="color: #f0b232; '
                f'text-decoration: none;">💎 {n} dead</a>')
            self.crystal.setToolTip(
                f"{n} crystal(s) destroyed since you last cleared this\n"
                f"last: {crystal.get('ts','')} - {crystal.get('crystal','')}\n"
                "Click to clear (reload done)")
            self.crystal.setVisible(True)
        else:
            self.crystal.setVisible(False)
        # The volume is shown as the number it is. The tilde marked it as an
        # estimate, but every number in this window is one: the anchor is
        # always a measurement, and the ore since is counted from the log. A
        # tilde on one of them and not the others read as doubt, not honesty.
        txt = f"{est:,.0f}/{cap:,.0f} m³"
        if eta_s is not None:
            txt += f" · {fmt_eta(eta_s)}"
        self.amount.setText(txt)
        # nudge: show "resize" only while the hold is over capacity BUT still
        # within the ship class's max-skill size - past that it's estimate
        # drift, not a too-small capacity, so stop nudging
        smax = ship_max_hold(cap)
        self.bump.setVisible(cap * 1.005 < est <= smax + 1)
        self.bar.setValue(int(min(pct, 100) * 10))
        self.bar.setStyleSheet(
            f"QProgressBar::chunk {{ background: {col}; border-radius: 4px; }}")

    def menu(self, pos):
        m = QMenu(self)
        m.addAction("Reset (hold emptied)", lambda: self.main.reset_char(self.name))
        m.addAction("Set current m³…", lambda: self.main.calibrate_char(self.name))
        m.addAction("Set capacity…", lambda: self.main.capacity_char(self.name))
        m.addAction("Set ship…", lambda: self.main.ship_char(self.name))
        m.addSeparator()
        m.addAction("Paste survey scan…",
                    lambda: ScanPasteDialog(self.main, self.name).exec())
        m.addSeparator()
        m.addAction("Remove from list", lambda: self.main.remove_char(self.name))
        m.exec(self.mapToGlobal(pos))


# ---------------------------------------------------------------------------
# Daily ledger dialog + trend chart
# ---------------------------------------------------------------------------

# Validated categorical palette (dark mode, checked against this app's row
# surface #313338 with the dataviz validator: CVD dE 8.4, normal dE 19.3,
# all-pass; green sits at 2.56:1 so the chart ships direct labels, tooltips
# and the Day-detail table as relief). Assignment is by fixed slot order.
CHART_SERIES = ["#3987e5", "#008300", "#d55181", "#c98500",
                "#199e70", "#d95926", "#9085e9", "#e66767"]
CHART_OTHER = "#6d6f78"
# Time-in-state buckets (engine key, display label, color). Colors match the
# app's fill palette: mining green, idle amber, full red, offline grey.
ACTIVITY_STATES = [
    ("mining",  "Mining",  "#23a55a"),
    ("idle",    "Idle",    "#f0b232"),
    ("full",    "Full",    "#f23f43"),
    ("offline", "Offline", "#6d6f78"),
]
CHART_SURFACE = "#313338"
CHART_GRID = "#3f4147"
CHART_TEXT = "#dbdee1"
CHART_MUTED = "#949ba4"


def bold_font(base) -> "QFont":
    """A bold copy of a base font with a guaranteed-valid size. The app font
    is pixel-sized (QSS 'font-size: 13px'), so pointSize() is -1 on it;
    copying that and letting Qt re-derive a point size triggers a harmless
    'setPointSize <= 0' warning. Rebuilding with the pixel size avoids it."""
    f = QFont(base)
    px, pt = base.pixelSize(), base.pointSize()
    if px > 0:
        f.setPixelSize(px)
    elif pt > 0:
        f.setPointSize(pt)
    else:
        f.setPixelSize(13)
    f.setBold(True)
    return f


def knum(v: float) -> str:
    if v >= 1e9:
        return f"{v/1e9:.1f}B"
    if v >= 1e6:
        return f"{v/1e6:.1f}M"
    if v >= 1e3:
        return f"{v/1e3:.0f}k"
    return f"{v:.0f}"


class LedgerChart(QWidget):
    """Stacked bars, one per day, split by character. Custom QPainter -
    no extra dependency, Nuitka-safe, dark-theme native."""

    def __init__(self):
        super().__init__()
        self.days: list[str] = []
        self.series: list[str] = []        # legend order == stack order
        self.values: dict = {}             # day -> {char: value}
        self.labels: list[str] = []
        self.unit = "m³"
        self.color_map: dict = {}          # optional fixed series -> color
        self.setMouseTracking(True)
        self.setMinimumHeight(260)
        self._hit: list[tuple] = []        # (QRect, char, day, value)

    def set_data(self, days, series, values, unit, labels=None, color_map=None):
        self.days, self.series, self.values, self.unit = days, series, values, unit
        self.labels = labels or [d[5:] for d in days]  # default MM.DD
        self.color_map = color_map or {}
        self.update()

    def color_for(self, char: str) -> str:
        if char in self.color_map:
            return self.color_map[char]
        try:
            i = self.series.index(char)
        except ValueError:
            return CHART_OTHER
        return CHART_SERIES[i] if i < len(CHART_SERIES) else CHART_OTHER

    def paintEvent(self, ev):
        from PySide6.QtGui import QPainterPath
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), QColor(CHART_SURFACE))
        self._hit = []
        W, H = self.width(), self.height()
        pad_l, pad_r, pad_t, pad_b = 56, 12, 34, 26
        plot_w, plot_h = W - pad_l - pad_r, H - pad_t - pad_b
        f = QFont()
        f.setPixelSize(11)
        p.setFont(f)

        # legend (always present; identity never color-alone: tooltips +
        # the Day-detail table carry names too)
        x = pad_l
        for ch in self.series:
            p.setBrush(QColor(self.color_for(ch)))
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(x, 10, 10, 10, 2, 2)
            p.setPen(QColor(CHART_TEXT))
            w = p.fontMetrics().horizontalAdvance(ch)
            p.drawText(x + 14, 19, ch)
            x += 14 + w + 16
        if not self.days:
            p.setPen(QColor(CHART_MUTED))
            p.drawText(self.rect(), Qt.AlignCenter, "No ledger data yet")
            p.end()
            return

        totals = {d: sum(self.values.get(d, {}).values()) for d in self.days}
        vmax = max(totals.values()) or 1.0

        # recessive grid: 3 lines + muted y labels
        p.setPen(QColor(CHART_GRID))
        for i in (1, 2, 3):
            y = pad_t + plot_h - plot_h * i / 3
            p.drawLine(pad_l, int(y), W - pad_r, int(y))
            p.setPen(QColor(CHART_MUTED))
            p.drawText(4, int(y) + 4, knum(vmax * i / 3))
            p.setPen(QColor(CHART_GRID))
        p.drawLine(pad_l, pad_t + plot_h, W - pad_r, pad_t + plot_h)  # baseline

        n = len(self.days)
        slot = plot_w / n
        bar_w = max(6, min(48, int(slot) - 4))
        xstep = max(1, n // 10)  # label every k-th day to avoid collisions
        for i, day in enumerate(self.days):
            bx = int(pad_l + i * slot + (slot - bar_w) / 2)
            y = pad_t + plot_h
            per = self.values.get(day, {})
            segs = [(ch, per.get(ch, 0.0)) for ch in self.series]
            top_y = y
            for ch, v in segs:
                if v <= 0:
                    continue
                h = plot_h * v / vmax
                seg_top = y - h
                r = QRect(bx, int(seg_top), bar_w, max(1, int(h)))
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(self.color_for(ch)))
                p.drawRect(r)
                # 2px surface gap between stacked segments
                p.fillRect(bx, int(seg_top), bar_w, 2, QColor(CHART_SURFACE))
                self._hit.append((r, ch, day, v))
                y = seg_top
                top_y = seg_top
            # 4px rounded cap on the top segment, anchored stack
            if totals[day] > 0:
                p.setBrush(QColor(self.color_for(
                    next((c for c, v in reversed(segs) if v > 0),
                         self.series[0]))))
                path = QPainterPath()
                path.addRoundedRect(bx, int(top_y), bar_w, 6, 3, 3)
                p.drawPath(path)
                # selective direct label: bar total, only when it fits
                if bar_w >= 26:
                    p.setPen(QColor(CHART_MUTED))
                    p.drawText(QRect(bx - 20, int(top_y) - 16, bar_w + 40, 14),
                               Qt.AlignCenter, knum(totals[day]))
            if i % xstep == 0:
                p.setPen(QColor(CHART_MUTED))
                lbl = self.labels[i] if i < len(self.labels) else day[5:]
                p.drawText(QRect(bx - 24, pad_t + plot_h + 4, bar_w + 48, 16),
                           Qt.AlignCenter, lbl)
        p.end()

    def mouseMoveEvent(self, ev):
        from PySide6.QtWidgets import QToolTip
        pos = ev.position().toPoint()
        for r, ch, day, v in self._hit:
            if r.contains(pos):
                QToolTip.showText(ev.globalPosition().toPoint(),
                                  f"{ch}\n{day}: {v:,.0f} {self.unit}", self)
                return
        QToolTip.hideText()

class LedgerDialog(DarkDialog):
    """Per-day, per-character mined ore: units, m³, and ISK (when priced)."""

    def __init__(self, main: "MainWindow"):
        super().__init__(main)
        self.main = main
        self.setWindowTitle("Daily mining ledger")
        if main.settings["privacy_mode"]:   # stable aliases across all history
            main.seed_aliases(c for day in main.engine.ledger["days"].values()
                              for c in day)
            main.seed_aliases(
                c for day in main.engine.ledger.get("activity", {}).values()
                for c in day)
        from PySide6.QtWidgets import QComboBox, QTreeWidget

        self.day_combo = QComboBox()
        days = sorted(main.engine.ledger["days"], reverse=True)
        for d in days:
            self.day_combo.addItem(d)
        self.day_combo.currentTextChanged.connect(lambda *_: self.populate())

        self.tree = QTreeWidget()
        self.tree.setColumnCount(6)
        self.tree.setHeaderLabels(["Character / Ore", "Units", "m³",
                                   "ISK (compressed, Jita buy)",
                                   "m³+u/h while mining", "ISK/h while mining"])
        self.tree.setRootIsDecorated(True)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color: #949ba4;")

        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)

        # Day detail tab
        day_tab = QWidget()
        dlay = QVBoxLayout(day_tab)
        top = QHBoxLayout()
        top.addWidget(QLabel("Day (EVE/UTC):"))
        top.addWidget(self.day_combo, 1)
        dlay.addLayout(top)
        dlay.addWidget(self.tree, 1)

        # Trend tab: stacked bars over every day in the ledger
        trend_tab = QWidget()
        tlay = QVBoxLayout(trend_tab)
        mrow = QHBoxLayout()
        mrow.addWidget(QLabel("Metric:"))
        self.metric_combo = QComboBox()
        for m in ("m³", "units", "ISK"):
            self.metric_combo.addItem(m)
        self.metric_combo.currentTextChanged.connect(lambda *_: self.update_chart())
        mrow.addWidget(self.metric_combo)
        mrow.addWidget(QLabel("Range:"))
        self.range_combo = QComboBox()
        for lbl, days in (("7 days", 7), ("30 days", 30), ("90 days", 90),
                          ("1 year", 365), ("All", 0)):
            self.range_combo.addItem(lbl, days)
        self.range_combo.setCurrentIndex(1)   # 30 days
        self.range_combo.currentTextChanged.connect(lambda *_: self.update_chart())
        mrow.addWidget(self.range_combo)
        mrow.addWidget(QLabel("Group:"))
        self.group_combo = QComboBox()
        for g in ("Auto", "Day", "Week", "Month"):
            self.group_combo.addItem(g)
        self.group_combo.currentTextChanged.connect(lambda *_: self.update_chart())
        mrow.addWidget(self.group_combo)
        self.trend_note = QLabel("")
        self.trend_note.setStyleSheet("color: #949ba4;")
        mrow.addWidget(self.trend_note, 1)
        tlay.addLayout(mrow)
        self.chart = LedgerChart()
        tlay.addWidget(self.chart, 1)

        # Activity tab: per-day time-in-state, plus a stacked-hours trend
        act_tab = QWidget()
        aclay = QVBoxLayout(act_tab)
        adrow = QHBoxLayout()
        adrow.addWidget(QLabel("Day (EVE/UTC):"))
        self.act_day_combo = QComboBox()
        for d in sorted(main.engine.ledger.get("activity", {}), reverse=True):
            self.act_day_combo.addItem(d)
        self.act_day_combo.currentTextChanged.connect(
            lambda *_: self.populate_activity())
        adrow.addWidget(self.act_day_combo, 1)
        aclay.addLayout(adrow)

        self.act_tree = QTreeWidget()
        self.act_tree.setColumnCount(6)
        self.act_tree.setHeaderLabels(
            ["Character"] + [lbl for _, lbl, _ in ACTIVITY_STATES]
            + ["Total", "Rate while mining", "Mined (day)"])
        self.act_tree.setRootIsDecorated(False)
        aclay.addWidget(self.act_tree, 1)

        acrow = QHBoxLayout()
        acrow.addWidget(QLabel("Trend range:"))
        self.act_range_combo = QComboBox()
        for lbl, days in (("7 days", 7), ("30 days", 30), ("90 days", 90),
                          ("1 year", 365), ("All", 0)):
            self.act_range_combo.addItem(lbl, days)
        self.act_range_combo.setCurrentIndex(1)   # 30 days
        self.act_range_combo.currentTextChanged.connect(
            lambda *_: self.update_activity_chart())
        acrow.addWidget(self.act_range_combo)
        acrow.addStretch(1)
        aclay.addLayout(acrow)
        self.act_chart = LedgerChart()
        aclay.addWidget(self.act_chart, 1)
        act_note = QLabel(
            "Time each pilot spent Mining / Idle / Full / Offline, measured "
            "while the watcher was running (not reconstructed from old logs). "
            "Offline needs client detection on; otherwise a logged-off pilot "
            "counts as Idle.")
        act_note.setWordWrap(True)
        act_note.setStyleSheet("color: #949ba4;")
        aclay.addWidget(act_note)

        # Crit & waste tab: the only numbers in this dialog that are NOT
        # banked in ledger.json - they are recomputed from that day's logs,
        # so they only exist for as long as the files do.
        cw_tab = QWidget()
        cl = QVBoxLayout(cw_tab)
        crow = QHBoxLayout()
        crow.addWidget(QLabel("Day (EVE/UTC):"))
        self.cw_day = QComboBox()
        for d in sorted(main.engine.ledger["days"], reverse=True):
            self.cw_day.addItem(d)
        crow.addWidget(self.cw_day, 1)
        cl.addLayout(crow)
        self.cw_tree = QTreeWidget()
        self.cw_tree.setColumnCount(6)
        self.cw_tree.setHeaderLabels(["Character", "Laser cycles", "Crits",
                                      "Crit %", "Residue units", "Waste %"])
        self.cw_tree.setRootIsDecorated(False)
        cl.addWidget(self.cw_tree, 1)
        cw_note = QLabel(
            "Recomputed from the gamelogs of that day, so these columns "
            "disappear once the log files age out. Drone ticks are excluded "
            "from the crit rate; waste is residue as a share of everything "
            "extracted (volume).")
        cw_note.setWordWrap(True)
        cw_note.setStyleSheet("color: #949ba4;")
        cl.addWidget(cw_note)
        self.cw_day.currentTextChanged.connect(
            lambda *_: self.populate_crit_waste())


        # Combat tab: damage dealt and taken, per day, per module. The same
        # shape as the ore tab above, because it answers the same question --
        # how much did my gear produce today -- for a different kind of work.
        cb_tab = QWidget()
        cblay = QVBoxLayout(cb_tab)
        cbrow = QHBoxLayout()
        cbrow.addWidget(QLabel("Day (EVE/UTC):"))
        self.cb_day = QComboBox()
        for d in sorted(main.engine.ledger.get("combat", {}), reverse=True):
            self.cb_day.addItem(d)
        cbrow.addWidget(self.cb_day, 1)
        cblay.addLayout(cbrow)
        self.cb_tree = QTreeWidget()
        self.cb_tree.setColumnCount(5)
        self.cb_tree.setHeaderLabels(["Pilot / Module", "Shots", "Damage",
                                      "Average", "Best"])
        self.cb_tree.setRootIsDecorated(True)
        cblay.addWidget(self.cb_tree, 1)
        cb_note = QLabel(
            "Counted from every (combat) line the client writes: a shot that "
            "missed is a shot that was fired. 'In' is what hit you, keyed by "
            "the attacker or the module that caused it.")
        cb_note.setWordWrap(True)
        cb_note.setStyleSheet("color: #949ba4;")
        cblay.addWidget(cb_note)
        self.cb_day.currentTextChanged.connect(lambda *_: self.populate_combat())

        from PySide6.QtWidgets import QTabWidget
        tabs = QTabWidget()
        tabs.addTab(day_tab, "Day detail")
        tabs.addTab(trend_tab, "Trend")
        tabs.addTab(act_tab, "Activity")
        tabs.addTab(cw_tab, "Crit & waste")
        tabs.addTab(cb_tab, "Combat")

        lay = QVBoxLayout(self)
        lay.addWidget(tabs, 1)
        lay.addWidget(self.status)
        lay.addWidget(bb)
        # taller by default: the Activity tab stacks a table AND a chart, so
        # 520 clipped the chart. This fits both without scrolling.
        self.resize(680, 720)

        # ISK uses each day's FROZEN price snapshot (the "Compressed <ore>"
        # market price, since raw ore isn't sold) so priced days keep their
        # worth-when-mined. Unpriced past days are backfilled at today's
        # price - which means we need a current price for EVERY ore that
        # appears anywhere in the ledger, not just today's. Fetch whatever's
        # missing from the cache so backfill can value all of them.
        self.frozen = main.engine.ledger.get("prices", {})
        self.populate_crit_waste()
        if main.settings["ledger_fetch_prices"]:
            all_ores = {o for day in main.engine.ledger["days"].values()
                        for chars in day.values() for o in chars}
            want = sorted({"Compressed " + o for o in all_ores})
            have = set(main.prices.cached())
            if want and any(n not in have for n in want):
                main.prices.fetch_async(want)
                self.status.setText("Fetching Jita prices from Fuzzwork…")
                self._poll = QTimer(self)
                self._poll.timeout.connect(self._check_fetch)
                self._poll.start(500)
        self.populate()
        self.update_chart()
        self.populate_activity()
        self.update_activity_chart()

    def _today_price(self, ore: str):
        key = "Compressed " + ore
        today = time.strftime("%Y.%m.%d", time.gmtime())
        dp = self.frozen.get(today)
        if dp and key in dp:
            return dp[key]
        return self.main.prices.cached().get(key)

    def price_for(self, day: str, ore: str):
        """(price, exact) COMPRESSED Jita buy for (day, ore). exact=True is
        the frozen worth-when-mined; exact=False means the day wasn't priced
        and we backfilled with today's price (if that option is on).
        price is None when we have nothing at all."""
        key = "Compressed " + ore
        dp = self.frozen.get(day)
        if dp and key in dp:
            return dp[key], True
        if day == time.strftime("%Y.%m.%d", time.gmtime()):
            p = self.main.prices.cached().get(key)
            return (p, True) if p else (None, True)
        # past day with no snapshot: backfill at today's price if allowed
        if self.main.settings["ledger_backfill_prices"]:
            p = self._today_price(ore)
            if p:
                return p, False
        return None, True

    @staticmethod
    def _bucket(day: str, mode: str) -> tuple[str, str]:
        """Return (bucket_key, x_label) for a 'YYYY.MM.DD' day."""
        from datetime import date, timedelta
        y, m, d = (int(x) for x in day.split("."))
        if mode == "month":
            return f"{y:04d}.{m:02d}", f"{y % 100:02d}.{m:02d}"
        if mode == "week":
            dt = date(y, m, d)
            start = dt - timedelta(days=dt.weekday())  # Monday
            key = start.isoformat()
            return key, start.strftime("%m.%d")
        return day, day[5:]

    def update_chart(self):
        days_all = sorted(self.main.engine.ledger["days"])
        span_days = int(self.range_combo.currentData())
        if span_days and days_all:
            from datetime import date, timedelta
            y, m, d = (int(x) for x in days_all[-1].split("."))
            cutoff = (date(y, m, d) - timedelta(days=span_days - 1)).strftime(
                "%Y.%m.%d")
            day_keys = [d for d in days_all if d >= cutoff]
        else:
            day_keys = days_all

        grp = self.group_combo.currentText().lower()
        if grp == "auto":
            n = len(day_keys)
            grp = "day" if n <= 31 else ("week" if n <= 183 else "month")

        metric = self.metric_combo.currentText()
        table = self.main.engine.table
        partial = False
        estimated = False

        def value(ore, qty, day):
            nonlocal partial, estimated
            if metric == "units":
                return float(qty)
            if metric == "m³":
                return (table.unit_volume(ore) or 0.0) * qty
            p, exact = self.price_for(day, ore)
            if not p:
                partial = True
                return 0.0
            if not exact:
                estimated = True   # backfilled at today's price
            return p * qty

        # aggregate day -> bucket, summing per character
        raw: dict = {}          # bucket_key -> {char: value}
        labels: dict = {}       # bucket_key -> x label
        order: list = []        # bucket keys in time order
        char_totals: dict = {}
        for day in day_keys:
            bkey, blab = self._bucket(day, grp)
            if bkey not in raw:
                raw[bkey] = {}
                labels[bkey] = blab
                order.append(bkey)
            per = raw[bkey]
            for char, ores_d in self.main.engine.ledger["days"][day].items():
                v = sum(value(o, q, day) for o, q in ores_d.items())
                per[char] = per.get(char, 0.0) + v
                char_totals[char] = char_totals.get(char, 0.0) + v

        # fixed identity: top 8 characters keep their own slot (sorted by
        # name for stability); everyone else folds into "Other"
        top = sorted(sorted(char_totals, key=char_totals.get, reverse=True)[:8],
                     key=str.lower)
        # display names (aliased in privacy mode); "Other" stays "Other"
        dn = self.main.disp
        series = [dn(c) for c in top] + (
            ["Other"] if len(char_totals) > len(top) else [])
        values = {}
        for bkey in order:
            per = raw[bkey]
            dd = {dn(ch): per.get(ch, 0.0) for ch in top}
            other = sum(v for ch, v in per.items() if ch not in top)
            if other:
                dd["Other"] = other
            values[bkey] = dd
        self.chart.set_data(order, series, values,
                            "ISK" if metric == "ISK" else metric,
                            labels=[labels[k] for k in order])
        grp_note = {"day": "daily", "week": "weekly", "month": "monthly"}[grp]
        note = f"{grp_note} · {len(order)} bars"
        if metric == "ISK":
            note += "  ·  compressed Jita buy"
            if estimated:
                note += "  ·  incl. days at today's price"
            if partial:
                note += "  ·  some days unpriced"
            age = self.main.prices.age_seconds()
            if age is not None and age > 13 * 3600:   # older than the cadence
                hrs = age / 3600
                note += (f"  ·  prices {hrs/24:.0f}d old"
                         if hrs >= 48 else f"  ·  prices {hrs:.0f}h old")
        self.trend_note.setText(note)

    def _check_fetch(self):
        if self.main.prices.busy:
            return
        self._poll.stop()
        # freeze today's snapshot from what we just fetched (compressed keys)
        today = time.strftime("%Y.%m.%d", time.gmtime())
        cached = self.main.prices.cached()
        want = {"Compressed " + o for chars in
                self.main.engine.ledger["days"].get(today, {}).values()
                for o in chars}
        snap = {n: cached[n] for n in want if n in cached}
        if self.main.engine.snapshot_prices(today, snap):
            self.main.engine.save_ledger()
        self.frozen = self.main.engine.ledger.get("prices", {})
        self.status.setText("Price fetch failed: " + self.main.prices.error
                            if self.main.prices.error else "")
        self.populate()
        self.update_chart()

    def populate(self):
        from PySide6.QtWidgets import QTreeWidgetItem
        self.tree.clear()
        day = self.day_combo.currentText()
        data = self.main.engine.ledger["days"].get(day, {})
        table = self.main.engine.table

        est_used = [False]

        def isk(ore, qty):
            p, exact = self.price_for(day, ore)
            if not p:
                return None
            if not exact:
                est_used[0] = True   # backfilled at today's price
            return p * qty

        def fmt_isk(v):
            return f"{v:,.0f}" if v is not None else "-"

        # Mined-hours for the day: the activity ledger's "mining" bucket is
        # wall-clock spent in the mining state, which is exactly the
        # denominator a rate over this day's totals needs. A pilot with no
        # activity entry gets no rate rather than a divide-by-guess.
        act_day = self.main.engine.ledger.get("activity", {}).get(day, {})

        def mined_hours(char):
            return float(act_day.get(char, {}).get("mining", 0.0)) / 3600.0

        def rate_cell(units, m3, hours):
            if hours <= 0:
                return "-"
            return f"{(m3 / hours):,.0f} m³/h · {(units / hours):,.0f} u/h"

        def isk_rate(isk_v, hours):
            if hours <= 0 or isk_v is None:
                return "-"
            return f"{isk_v / hours:,.0f}"

        g_units = g_m3 = 0
        g_isk, g_isk_partial = 0.0, False
        g_seconds = 0.0
        for char in sorted(data, key=lambda c: c.lower()):
            ores_d = data[char]
            c_units = sum(ores_d.values())
            c_m3 = sum((table.unit_volume(o) or 0) * q
                       for o, q in ores_d.items())
            vals = [isk(o, q) for o, q in ores_d.items()]
            c_isk = sum(v for v in vals if v is not None)
            partial = any(v is None for v in vals)
            hours = mined_hours(char)
            g_seconds += hours * 3600.0
            c_isk_show = (c_isk if not partial or c_isk else None)
            parent = QTreeWidgetItem(
                [self.main.disp(char), f"{c_units:,}", f"{c_m3:,.0f}",
                 fmt_isk(c_isk_show) + (" (partial)" if partial and c_isk else ""),
                 rate_cell(c_units, c_m3, hours),
                 isk_rate(c_isk_show, hours)])
            f = bold_font(parent.font(0))
            for col in range(6):
                parent.setFont(col, f)
            for ore in sorted(ores_d):
                q = ores_d[ore]
                m3 = (table.unit_volume(ore) or 0) * q
                parent.addChild(QTreeWidgetItem(
                    ["    " + ore, f"{q:,}", f"{m3:,.0f}",
                     fmt_isk(isk(ore, q)), "-", "-"]))
            self.tree.addTopLevelItem(parent)
            parent.setExpanded(True)
            g_units += c_units
            g_m3 += c_m3
            g_isk += c_isk
            g_isk_partial = g_isk_partial or partial
        g_hours = g_seconds / 3600.0
        total = QTreeWidgetItem(
            ["TOTAL", f"{g_units:,}", f"{g_m3:,.0f}",
             (f"{g_isk:,.0f}" + (" (partial)" if g_isk_partial else ""))
             if g_isk else "-",
             rate_cell(g_units, g_m3, g_hours), isk_rate(g_isk, g_hours)
             if g_isk else "-"])
        f = bold_font(total.font(0))
        for col in range(6):
            total.setFont(col, f)
        self.tree.addTopLevelItem(total)
        for col in range(6):
            self.tree.resizeColumnToContents(col)
        if not data:
            self.status.setText("No mining recorded for this day yet."
                                if day else "No ledger data yet - it fills "
                                "in as your pilots mine.")
        elif est_used[0]:
            self.status.setText("ISK for this day is estimated at today's "
                                "compressed price - it wasn't priced when "
                                "mined.")
        elif not self.main.prices.error:
            self.status.setText("")

    def populate_crit_waste(self):
        """Per-pilot crit rate and residue for the day picked above."""
        from PySide6.QtWidgets import QTreeWidgetItem
        self.cw_tree.clear()
        day = self.cw_day.currentText()
        if not day:
            return
        names = sorted(self.main.engine.ledger["days"].get(day, {}))
        if not names:
            names = sorted(self.main.engine.chars)
        for name in names:
            d = self.main.crit_counter.scan_day(self.main._log_id(name), day)
            if not d["cycles"] and not d["res_units"]:
                continue
            self.cw_tree.addTopLevelItem(QTreeWidgetItem([
                self.main.disp(name),
                f"{d['cycles']:,}",
                f"{d['crits']:,}",
                f"{d['rate']:.2f} %" if d["cycles"] else "\u2014",
                f"{d['res_units']:,}",
                f"{d['waste']:.1f} %" if d["res_units"] else "\u2014",
            ]))


    def populate_combat(self):
        from PySide6.QtWidgets import QTreeWidgetItem
        self.cb_tree.clear()
        day = self.cb_day.currentText()
        data = self.main.engine.ledger.get("combat", {}).get(day, {})
        for char in sorted(data, key=lambda c: c.lower()):
            sides = data[char]
            dealt = sum(s["dmg"] for s in (sides.get("out") or {}).values())
            taken = sum(s["dmg"] for s in (sides.get("in") or {}).values())
            head = QTreeWidgetItem(
                [self.main.disp(char), "", f"{dealt:,} dealt / {taken:,} taken",
                 "", ""])
            head.setFont(0, bold_font(head.font(0)))
            self.cb_tree.addTopLevelItem(head)
            for side, label in (("out", "Dealt"), ("in", "Taken")):
                items = sorted((sides.get(side) or {}).items(),
                               key=lambda kv: -kv[1]["dmg"])
                if not items:
                    continue
                group = QTreeWidgetItem(
                    [label, str(sum(s["n"] for _, s in items)),
                     f"{sum(s['dmg'] for _, s in items):,}", "", ""])
                head.addChild(group)
                for name, slot in items:
                    n = max(slot["n"], 1)
                    group.addChild(QTreeWidgetItem(
                        [name, str(slot["n"]), f"{slot['dmg']:,}",
                         f"{slot['dmg'] // n:,}", f"{slot['best']:,}"]))
            head.setExpanded(True)
        for col in range(5):
            self.cb_tree.resizeColumnToContents(col)

    def populate_activity(self):
        from PySide6.QtWidgets import QTreeWidgetItem
        self.act_tree.clear()
        day = self.act_day_combo.currentText()
        data = self.main.engine.ledger.get("activity", {}).get(day, {})
        keys = [k for k, _, _ in ACTIVITY_STATES]
        totals = {k: 0.0 for k in keys}
        # Rate while mining: m³/h at which each pilot actually mined today.
        # Numerator = the day's mined m³ from the ore ledger; denominator =
        # this activity row's own mining bucket. No mining time -> no rate
        # rather than a divide-by-guess.
        table = self.main.engine.table
        day_ores = self.main.engine.ledger["days"].get(day, {})
        for char in sorted(data, key=lambda c: c.lower()):
            st = data[char]
            row_total = 0.0
            cells = [self.main.disp(char)]
            for k in keys:
                v = float(st.get(k, 0.0))
                row_total += v
                totals[k] += v
                cells.append(fmt_dur(v) if v else "-")
            cells.append(fmt_dur(row_total))
            hours = float(st.get("mining", 0.0)) / 3600.0
            ores_d = day_ores.get(char, {})
            m3 = sum((table.unit_volume(o) or 0) * q for o, q in ores_d.items())
            cells.append(f"{(m3 / hours):,.0f} m³/h" if hours > 0 else "-")
            cells.append(f"{m3:,.0f} m³" if m3 else "-")
            item = QTreeWidgetItem(cells)
            item.setFont(0, bold_font(item.font(0)))
            self.act_tree.addTopLevelItem(item)
        grand = sum(totals.values())
        hours_g = sum(float(data.get(c, {}).get("mining", 0.0)) for c in data) / 3600.0
        m3_g = sum((table.unit_volume(o) or 0) * q
                   for ores_d in day_ores.values() for o, q in ores_d.items())
        tot = QTreeWidgetItem(
            ["TOTAL"] + [fmt_dur(totals[k]) if totals[k] else "-" for k in keys]
            + [fmt_dur(grand) if grand else "-",
               f"{(m3_g / hours_g):,.0f} m³/h" if hours_g > 0 else "-",
               f"{m3_g:,.0f} m³" if m3_g else "-"])
        f = bold_font(tot.font(0))
        for col in range(8):
            tot.setFont(col, f)
        self.act_tree.addTopLevelItem(tot)
        for col in range(8):
            self.act_tree.resizeColumnToContents(col)

    def update_activity_chart(self):
        act = self.main.engine.ledger.get("activity", {})
        days_all = sorted(act)
        span_days = int(self.act_range_combo.currentData())
        if span_days and days_all:
            from datetime import date, timedelta
            y, m, d = (int(x) for x in days_all[-1].split("."))
            cutoff = (date(y, m, d) - timedelta(days=span_days - 1)).strftime(
                "%Y.%m.%d")
            day_keys = [d for d in days_all if d >= cutoff]
        else:
            day_keys = days_all

        n = len(day_keys)
        grp = "day" if n <= 31 else ("week" if n <= 183 else "month")
        series = [lbl for _, lbl, _ in ACTIVITY_STATES]
        color_map = {lbl: col for _, lbl, col in ACTIVITY_STATES}

        values: dict = {}
        labels: dict = {}
        order: list = []
        for day in day_keys:
            bkey, blab = self._bucket(day, grp)
            if bkey not in values:
                values[bkey] = {lbl: 0.0 for lbl in series}
                labels[bkey] = blab
                order.append(bkey)
            per = values[bkey]
            for st in act[day].values():
                for key, lbl, _ in ACTIVITY_STATES:
                    per[lbl] += float(st.get(key, 0.0)) / 3600.0  # -> hours
        self.act_chart.set_data(order, series, values, "h",
                                labels=[labels[k] for k in order],
                                color_map=color_map)


# ---------------------------------------------------------------------------
# Settings dialog
# ---------------------------------------------------------------------------

# (ship, base ore hold m3, bonus skills as (name, % per level))
#
# The numbers are the game's own, read from generalMiningHoldCapacity and the
# per-ship bonus attributes in the static data export -- not from a wiki
# table. That distinction matters: a wiki row said the Mackinaw held 28,000
# and ignored the Exhumers half of its bonus, so the app showed 35,000 while
# the ship in space held 42,525.
#
# The hold is base * (1 + sum(rate * level)): retriever +5%/Mining Barge;
# Mackinaw +5%/Mining Barge AND +2.5%/Exhumers; Porpoise/Orca +5%/Industrial
# Command Ships; Rorqual has no bonus at all (its 300,000 is flat).
SHIP_ORE_HOLDS = [
    ("Venture",   5000,   []),
    ("Covetor",   9000,   []),
    ("Hulk",      11500,  []),
    ("Prospect",  12500,  []),
    ("Procurer",  16000,  []),
    ("Skiff",     18500,  []),
    ("Endurance", 19000,  []),
    ("Retriever", 27500,  [("Mining Barge", 5.0)]),
    ("Mackinaw",  31500,  [("Mining Barge", 5.0), ("Exhumers", 2.5)]),
    ("Porpoise",  50000,  [("Industrial Command Ships", 5.0)]),
    ("Orca",      150000, [("Industrial Command Ships", 5.0)]),
    ("Rorqual",   300000, []),
]


def ship_hold(base: float, bonus: list, levels: dict | None = None) -> float:
    """The ore hold at the given skill levels (default: every skill at V).

    One function so the settings table, the profile binding and the nudge
    all agree on what "max skill" means -- the old hard-coded second column
    is what let the Mackinaw drift.
    """
    mult = 1.0
    for name, rate in bonus:
        level = 5 if not levels else int(levels.get(name, 5))
        mult += rate * level / 100.0
    return base * mult


def ship_hold_at_v(base: float, bonus: list) -> float:
    return ship_hold(base, bonus, None)


def ship_skill_label(bonus: list) -> str:
    """'Mining Barge V + Exhumers V' for the tooltip; '' when the hold is fixed."""
    return " + ".join(f"{n} V" for n, _ in bonus)



def ship_max_hold(capacity: float) -> float:
    """The max-skill hold size of the ship class a configured capacity most
    likely belongs to: the smallest max-skill (level-V) value >= capacity.
    Used to bound the 'resize' nudge - a hold over its own ship's max is
    estimate drift, not a too-small capacity, so we stop nudging there."""
    at_vs = sorted(ship_hold_at_v(base, bonus) for _, base, bonus in SHIP_ORE_HOLDS)
    return next((a for a in at_vs if a >= capacity - 1), at_vs[-1])


class OreHoldInfoDialog(DarkDialog):
    """Reference table of standard ore hold sizes; pick one to use it."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Standard ore hold sizes")
        self.chosen: float | None = None
        from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem
        self.tree = QTreeWidget()
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["Ship", "Base m³", "Max-skill m³"])
        self.tree.setRootIsDecorated(False)
        orca_item = None
        for ship, base, bonus in SHIP_ORE_HOLDS:
            at_v = ship_hold_at_v(base, bonus)
            it = QTreeWidgetItem([ship, f"{base:,}", f"{at_v:,.0f}"])
            label = ship_skill_label(bonus)
            if label:
                it.setToolTip(2, f"with {label}")
            self.tree.addTopLevelItem(it)
            if ship == "Orca":
                orca_item = it
        for col in range(3):
            self.tree.resizeColumnToContents(col)
        if orca_item:
            self.tree.setCurrentItem(orca_item)  # Orca is the default pick
        self.tree.itemDoubleClicked.connect(lambda *_: self.use_selected())

        note = QLabel("Hold sizes grow +5%/level from Mining Barge "
                      "(Retriever, Mackinaw), Industrial Command Ships "
                      "(Porpoise, Orca) or Capital Industrial Ships "
                      "(Rorqual). Max-skill column assumes level V - an "
                      "Orca at ICS IV is 180,000 m³.")
        note.setWordWrap(True)
        note.setStyleSheet("color: #949ba4;")

        bb = QDialogButtonBox(QDialogButtonBox.Cancel)
        use = bb.addButton("Use max-skill size", QDialogButtonBox.AcceptRole)
        use_base = bb.addButton("Use base size", QDialogButtonBox.ActionRole)
        bb.rejected.connect(self.reject)
        use.clicked.connect(self.use_selected)
        use_base.clicked.connect(lambda: self.use_selected(base=True))

        lay = QVBoxLayout(self)
        lay.addWidget(self.tree, 1)
        lay.addWidget(note)
        lay.addWidget(bb)
        self.resize(430, 420)

    def use_selected(self, base: bool = False):
        it = self.tree.currentItem()
        if it:
            self.chosen = float(it.text(1 if base else 2).replace(",", ""))
            self.accept()


class ScanPasteDialog(DarkDialog):
    """Paste survey-scanner output, pick the rock being mined, arm a countdown.

    The rock is auto-proposed as the nearest one whose ore matches what the
    pilot is mining (spec D2) and the pilot from the last-focused client
    (spec D3). Both are dropdowns: the guess is visible, so being wrong is
    cheap.
    """

    def __init__(self, main: "MainWindow", preselect_pilot: str | None = None):
        super().__init__(main)
        self.main = main
        self.rows: list = []
        self.setWindowTitle("Paste survey scan")
        self.resize(560, 520)

        self.paste = QPlainTextEdit()
        self.paste.setPlaceholderText(
            "Select all rows in the survey scanner window, copy, paste here.")
        self.paste.textChanged.connect(self.reparse)

        self.pilot = QComboBox()
        self.pilot.addItem("- select pilot -", None)
        for name in sorted(main.engine.chars):
            self.pilot.addItem(name, name)
        guess = preselect_pilot or main.guess_scan_pilot()
        if guess:
            i = self.pilot.findData(guess)
            if i >= 0:
                self.pilot.setCurrentIndex(i)
        self.pilot.currentIndexChanged.connect(lambda *_: self.preselect_rock())

        self.rock = QComboBox()
        self.rock.currentIndexChanged.connect(lambda *_: self.check_match())
        self.mismatch = QLabel("")
        self.mismatch.setWordWrap(True)
        self.mismatch.setStyleSheet("color: #f0b232; font-size: 12px;")
        self.mismatch.setVisible(False)
        self.warn = QLabel("")
        self.warn.setWordWrap(True)
        self.warn.setStyleSheet("color: #f0b232;")

        self.ok = QPushButton("Track this rock")
        self.ok.clicked.connect(self.accept_target)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(cancel)
        buttons.addWidget(self.ok)

        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Survey scanner results:"))
        lay.addWidget(self.paste, 1)
        lay.addWidget(self.warn)
        lay.addWidget(QLabel("Pilot:"))
        lay.addWidget(self.pilot)
        lay.addWidget(QLabel("Rock being mined:"))
        lay.addWidget(self.rock)
        lay.addWidget(self.mismatch)
        lay.addLayout(buttons)
        self.reparse()

    def reparse(self):
        text = self.paste.toPlainText()
        self.rows, warnings = parse_scan(text, self.main.engine.table)
        self.rock.clear()
        # nearest first: the locked rock is the close one (spec F5)
        for r in sorted(self.rows, key=lambda r: r.distance_m):
            dist = (f"{r.distance_m:,.0f} m" if r.distance_m < 1000
                    else f"{r.distance_m / 1000:,.0f} km")
            self.rock.addItem(f"{r.ore} · {r.units:,} units · {dist}", r)
        self.preselect_rock()
        if warnings:
            shown = warnings[:3]
            more = (f" (+{len(warnings) - 3} more)" if len(warnings) > 3 else "")
            self.warn.setText(" ".join(shown) + more)
        else:
            self.warn.setText("")
        self.ok.setEnabled(bool(self.rows))

    def mining_ore(self) -> str | None:
        """What the selected pilot is ticking right now, per the gamelog."""
        who = self.pilot.currentData()
        c = self.main.engine.chars.get(who) if who else None
        return c.mining_ore() if c else None

    def preselect_rock(self):
        """Nearest rock whose ore matches what this pilot is mining."""
        ore = self.mining_ore()
        if ore and self.rows:
            for i in range(self.rock.count()):
                row = self.rock.itemData(i)
                if row is not None and row.ore == ore:
                    self.rock.setCurrentIndex(i)   # list is nearest-first
                    break
        self.check_match()

    def check_match(self):
        """Flag a rock whose ore is not the one this pilot is mining.

        Tracking the wrong rock fails silently - no tick ever matches it, so
        the countdown just sits at its scanned figure looking healthy. The
        gamelog names the ore on every tick, so this is checkable, and the
        moment to say so is before the rock is armed, not an hour later.
        """
        row = self.rock.currentData()
        ore = self.mining_ore()
        if row is None or not ore or row.ore == ore:
            self.mismatch.setVisible(False)
            return
        self.mismatch.setText(
            f"⚠ This pilot is mining {ore}, not {row.ore}. Tracking a rock "
            f"they are not shooting will never count down - pick the "
            f"{ore} rock they have locked, unless you are about to switch.")
        self.mismatch.setVisible(True)

    def accept_target(self):
        who = self.pilot.currentData()
        row = self.rock.currentData()
        if not who:
            self.warn.setText("Pick which pilot this scan came from.")
            return
        if row is None:
            self.warn.setText("Pick the rock being mined.")
            return
        self.main.engine.set_target(who, ore=row.ore, units=row.units,
                                    distance_m=row.distance_m)
        self.main.refresh()
        self.accept()


class SettingsDialog(DarkDialog):
    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.s = settings

        self.log_dir = QLineEdit(str(settings["log_dir"] or ""))
        self.log_dir.setPlaceholderText("(auto-detect)")
        browse = QPushButton("…")
        browse.setFixedWidth(30)
        browse.clicked.connect(self.pick_dir)
        row = QHBoxLayout()
        row.addWidget(self.log_dir)
        row.addWidget(browse)

        self.threshold = QDoubleSpinBox()
        self.threshold.setRange(1, 100)
        self.threshold.setSuffix(" %")
        self.threshold.setValue(float(settings["threshold_pct"]))

        self.capacity = QDoubleSpinBox()
        self.capacity.setRange(1, 10_000_000)
        self.capacity.setDecimals(0)
        self.capacity.setSuffix(" m³")
        self.capacity.setValue(float(settings["default_capacity"]))
        cap_info = QPushButton("ℹ")
        cap_info.setFixedWidth(30)
        cap_info.setToolTip("Standard ore hold sizes per ship")
        cap_info.clicked.connect(self.show_hold_sizes)
        cap_row = QHBoxLayout()
        cap_row.addWidget(self.capacity)
        cap_row.addWidget(cap_info)

        # alert methods
        self.interval = QDoubleSpinBox()
        self.interval.setRange(0, 1440)
        self.interval.setDecimals(1)
        self.interval.setSuffix(" min")
        self.interval.setToolTip("At most one alert per this many minutes "
                                 "(0 = alert on every crossing)")
        self.interval.setValue(float(settings["alert_interval_min"]))

        self.idle_on = QCheckBox("Alert when a pilot stops receiving ore ticks")
        self.idle_on.setChecked(bool(settings["idle_alert_enabled"]))
        self.idle_min = QDoubleSpinBox()
        self.idle_min.setRange(1, 240)
        self.idle_min.setDecimals(1)
        self.idle_min.setSuffix(" min")
        self.idle_min.setValue(float(settings["idle_alert_min"]))

        self.allclear = QCheckBox("Also send an all-clear (green) note when an "
                                  "issue resolves (mining resumes, hold back "
                                  "to safe)")
        self.allclear.setChecked(bool(settings["allclear_enabled"]))
        self.combat_on = QCheckBox("Alert when a pilot is attacked by a PLAYER "
                                   "(NPC rats never alert)")
        self.combat_on.setChecked(bool(settings["combat_alert_enabled"]))
        self.combat_cd = QDoubleSpinBox()
        self.combat_cd.setRange(10, 3600)
        self.combat_cd.setDecimals(0)
        self.combat_cd.setSuffix(" s cooldown / pilot")
        self.combat_cd.setValue(float(settings["combat_alert_cooldown_s"]))
        self.drone_on = QCheckBox("Alert when a mining drone stops "
                                  "(asteroid depleted)")
        self.drone_on.setChecked(bool(settings["drone_alert_enabled"]))

        self.m_popup = QCheckBox("Pop-up notification (Windows toast)")
        self.m_popup.setChecked(bool(settings["notify_popup"]))
        self.m_overlay = QCheckBox("On-screen overlay banner alert")
        self.m_overlay.setChecked(bool(settings["notify_overlay"]))
        self.m_sound = QCheckBox("Sound (system ding)")
        self.m_sound.setChecked(bool(settings["notify_sound"]))
        self.m_webhook = QCheckBox("Webhook (Discord webhook URL or any HTTP endpoint)")
        self.m_webhook.setChecked(bool(settings["notify_webhook"]))
        self.webhook_url = QLineEdit(str(settings["webhook_url"]))
        self.webhook_url.setPlaceholderText("https://discord.com/api/webhooks/…")
        from PySide6.QtWidgets import QComboBox
        self.mention = QComboBox()
        self.mention.addItem("@everyone", "everyone")
        self.mention.addItem("Specific user / role / @here", "custom")
        self.mention.addItem("No ping (embed only)", "none")
        from PySide6.QtGui import QBrush, QPalette
        from PySide6.QtWidgets import QStyledItemDelegate
        # the default combo delegate ignores QSS ::item rules; this one obeys
        self.mention.setItemDelegate(QStyledItemDelegate(self.mention))
        for i in range(self.mention.count()):  # some styles ignore popup QSS
            self.mention.setItemData(i, QBrush(QColor("#dbdee1")),
                                     Qt.ForegroundRole)
            self.mention.setItemData(i, QBrush(QColor("#1e1f22")),
                                     Qt.BackgroundRole)
        view = self.mention.view()
        pal = view.palette()
        pal.setColor(QPalette.Text, QColor("#dbdee1"))
        pal.setColor(QPalette.Base, QColor("#1e1f22"))
        pal.setColor(QPalette.Highlight, QColor("#5865f2"))
        pal.setColor(QPalette.HighlightedText, QColor("#ffffff"))
        view.setPalette(pal)
        idx = self.mention.findData(str(settings["discord_mention"]))
        self.mention.setCurrentIndex(max(0, idx))
        self.mention_id = QLineEdit(str(settings["discord_mention_id"]))
        self.mention_id.setPlaceholderText(
            "user ID (Developer Mode > Copy User ID), @here, or <@&roleID>")
        self.m_ha = QCheckBox("Home Assistant announcement (spoken on a speaker)")
        self.m_ha.setChecked(bool(settings["notify_ha"]))
        self.ha_url = QLineEdit(str(settings["ha_url"]))
        self.ha_url.setPlaceholderText("http://homeassistant.local:8123")
        self.ha_token = QLineEdit(str(settings["ha_token"]))
        self.ha_token.setEchoMode(QLineEdit.Password)
        self.ha_token.setPlaceholderText("long-lived access token (hidden)")
        self.ha_tts = QLineEdit(str(settings["ha_tts_entity"]))
        self.ha_speaker = QLineEdit(str(settings["ha_speaker"]))
        self.m_ntfy = QCheckBox("Phone push via ntfy.sh (free app, no account)")
        self.m_ntfy.setChecked(bool(settings["notify_ntfy"]))
        self.m_ha.setChecked(bool(settings["notify_ha"]))
        self.ha_url.setText(str(settings["ha_url"]))
        self.ha_token.setText(str(settings["ha_token"]))
        self.ha_tts.setText(str(settings["ha_tts_entity"]))
        self.ha_speaker.setText(str(settings["ha_speaker"]))

        self.ntfy_topic = QLineEdit(str(settings["ntfy_topic"]))
        self.ntfy_topic.setPlaceholderText("your-secret-topic-name")
        self.test_btn = QPushButton("Send test alert")

        # MQTT: the same idea as ntfy, but for a screen instead of a phone.
        # Empty host disables it, so an untouched profile keeps the watcher
        # entirely local.
        self.mqtt_host = QLineEdit(str(settings["mqtt_host"]))
        self.mqtt_host.setPlaceholderText("broker.example (empty = off)")
        self.mqtt_port = QSpinBox()
        self.mqtt_port.setRange(1, 65535)
        self.mqtt_port.setValue(int(settings["mqtt_port"] or 1883))
        self.mqtt_user = QLineEdit(str(settings["mqtt_user"]))
        self.mqtt_pass = QLineEdit(str(settings["mqtt_pass"]))
        self.mqtt_pass.setEchoMode(QLineEdit.Password)
        self.mqtt_prefix = QLineEdit(str(settings["mqtt_prefix"]))
        self.mqtt_prefix.setPlaceholderText("eve/hold")
        self.mqtt_test = QPushButton("Publish a test now")
        self.mqtt_test.clicked.connect(self._mqtt_test_clicked)
        self.mqtt_note = QLabel(
            "Publishes the fullest hold (fill %, volume, pilot, time to full) "
            "and listens for a reset from the screen. Announced to Home "
            "Assistant, so an EspControl panel finds the entities by itself.")
        self.mqtt_note.setWordWrap(True)
        self.mqtt_note.setStyleSheet("color: #949ba4;")

        # downtime auto-close
        self.dt_close = QCheckBox("Force-close all EVE clients before daily "
                                  "downtime (11:00 UTC cluster shutdown)")
        self.dt_close.setChecked(bool(settings["close_before_downtime"]))
        self.dt_lead = QDoubleSpinBox()
        self.dt_lead.setRange(0.5, 120)
        self.dt_lead.setDecimals(1)
        self.dt_lead.setSuffix(" min before")
        self.dt_lead.setValue(float(settings["close_minutes_before"]))

        self.ontop = QCheckBox("Keep main window always on top of other windows")
        self.ontop.setChecked(bool(settings["always_on_top"]))
        self.privacy = QCheckBox("Privacy mode for screenshots (hide folder "
                                 "path, alias names to Pilot 1/2/…)")
        self.privacy.setChecked(bool(settings["privacy_mode"]))
        self.comp_out = QCheckBox("Compressed ore is moved out of the ore hold\n"
                                  "(compression frees the full raw volume)")
        self.comp_out.setChecked(bool(settings["compressed_leaves_hold"]))
        self.cwatch = QCheckBox("Detect closed clients via window titles "
                                "('EVE - Name', read-only) - closed pilots "
                                "never fire the idle alert")
        self.cwatch.setChecked(bool(settings["client_watch_enabled"]))
        self.ledger_on = QCheckBox("Track daily mined ore per character (📒 ledger)")
        self.ledger_on.setChecked(bool(settings["ledger_enabled"]))
        self.ledger_prices = QCheckBox("Fetch Jita prices for ISK values "
                                       "(compressed, Fuzzwork.co.uk, cached 12 h)")
        self.ledger_prices.setChecked(bool(settings["ledger_fetch_prices"]))
        self.ledger_backfill = QCheckBox("Value unpriced past days at today's "
                                         "price (marked as estimated)")
        self.sde_update = QPushButton("Update ore data from SDE")
        self.sde_update.setToolTip(
            "Download the latest published ore, ice, gas, and variant volumes")
        self.sde_status = QLabel(
            f"Runtime catalog: {config_dir() / 'sde_volumes.json'}")
        self.sde_status.setWordWrap(True)
        self.sde_status.setStyleSheet("color: #949ba4; font-size: 11px;")
        self.ledger_backfill.setChecked(bool(settings["ledger_backfill_prices"]))
        self.upd_check = QCheckBox("Check GitHub for app updates (daily, from "
                                   + DEFAULT_UPDATE_REPO + ")")
        self.upd_check.setChecked(bool(settings["update_check"]))

        self.dbg = QCheckBox("Debug logging to debug.log (verbose; off = "
                             "no log file is written)")
        self.dbg.setChecked(bool(settings["debug_verbose"]))
        self.open_log = QPushButton("Open debug log")
        self.open_log.clicked.connect(
            lambda: os.startfile(config_dir() / "debug.log")
            if sys.platform == "win32" and (config_dir() / "debug.log").exists()
            else None)

        from PySide6.QtWidgets import QTabWidget
        tabs = QTabWidget()

        gen = QWidget()
        gf = QFormLayout(gen)
        gf.addRow("Gamelogs folder:", row)
        gf.addRow("Alert threshold:", self.threshold)
        gf.addRow("Default ore hold capacity:", cap_row)
        gf.addRow(self.ontop)
        gf.addRow(self.privacy)
        gf.addRow(self.comp_out)
        gf.addRow(self.cwatch)
        gf.addRow(self.ledger_on)
        gf.addRow(self.ledger_prices)
        gf.addRow(self.ledger_backfill)
        gf.addRow(self.sde_update)
        gf.addRow(self.sde_status)
        gf.addRow(self.upd_check)
        gf.addRow(self.dbg)
        gf.addRow(self.open_log)
        tabs.addTab(gen, "General")

        al = QWidget()
        af = QFormLayout(al)
        af.addRow("Min. time between alerts:", self.interval)
        af.addRow(self.idle_on)
        af.addRow("Idle after:", self.idle_min)
        af.addRow(self.allclear)
        af.addRow(self.combat_on)
        af.addRow("Combat re-alert:", self.combat_cd)
        af.addRow(self.drone_on)
        af.addRow(self.m_popup)
        af.addRow(self.m_overlay)
        af.addRow(self.m_sound)
        af.addRow(self.m_webhook)
        af.addRow("Webhook URL:", self.webhook_url)
        af.addRow("Discord ping:", self.mention)
        af.addRow("Ping target:", self.mention_id)
        af.addRow(self.m_ntfy)
        af.addRow(self.m_ha)
        af.addRow("HA URL", self.ha_url)
        af.addRow("HA token", self.ha_token)
        af.addRow("HA TTS source", self.ha_tts)
        af.addRow("HA speaker", self.ha_speaker)
        af.addRow("ntfy topic:", self.ntfy_topic)
        af.addRow(self.test_btn)

        af.addRow(QLabel("<b>MQTT (small screen)</b>"))
        af.addRow("Broker:", self.mqtt_host)
        af.addRow("Port:", self.mqtt_port)
        af.addRow("User:", self.mqtt_user)
        af.addRow("Password:", self.mqtt_pass)
        af.addRow("Topic prefix:", self.mqtt_prefix)
        af.addRow(self.mqtt_test)
        af.addRow(self.mqtt_note)
        tabs.addTab(al, "Alerts")

        dt = QWidget()
        df = QFormLayout(dt)
        df.addRow(self.dt_close)
        df.addRow("Close clients:", self.dt_lead)
        note = QLabel("EVE's daily cluster shutdown is 11:00 UTC. When "
                      "enabled, all EVE client processes are force-closed "
                      "this many minutes beforehand (once per day, only "
                      "while this app is running).")
        note.setWordWrap(True)
        note.setStyleSheet("color: #949ba4;")
        df.addRow(note)
        tabs.addTab(dt, "Downtime")

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)

        notice = QLabel(
            'Ore Hold Watcher © 2026 LittlePhish - free software under the GNU '
            'GPL v3 or later; comes with ABSOLUTELY NO WARRANTY. '
            '<a href="https://www.gnu.org/licenses/gpl-3.0.html" '
            'style="color:#6d6f78;">License</a> · '
            '<a href="https://github.com/littlephish/ore-hold-watcher" '
            'style="color:#6d6f78;">Source</a><br>'
            'EVE Online and the EVE logo are trademarks of CCP hf. This app '
            'is not affiliated with or endorsed by CCP. '
            '© CCP hf. All rights reserved.')
        notice.setOpenExternalLinks(True)
        notice.setWordWrap(True)
        notice.setStyleSheet("color: #6d6f78; font-size: 10px;")

        root = QVBoxLayout(self)
        root.addWidget(tabs)
        root.addWidget(bb)
        root.addWidget(notice)
        self.setMinimumWidth(550)

    def show_hold_sizes(self):
        dlg = OreHoldInfoDialog(self)
        if dlg.exec() == QDialog.Accepted and dlg.chosen:
            self.capacity.setValue(dlg.chosen)

    def pick_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Select Gamelogs folder",
                                             self.log_dir.text())
        if d:
            self.log_dir.setText(d)

    def _mqtt_test_clicked(self):
        """Publish one discovery + state message with the values in the form.

        Uses the dialog's own fields, not the saved settings: the point of a
        test button is to check what you just typed, before saving it.
        """
        try:
            import mqtt_bridge

            cfg = {
                "host": self.mqtt_host.text().strip(),
                "port": int(self.mqtt_port.value()),
                "username": self.mqtt_user.text().strip(),
                "password": self.mqtt_pass.text(),
                "prefix": self.mqtt_prefix.text().strip() or "eve/hold",
            }
            if not cfg["host"]:
                self.mqtt_note.setText("No broker set: nothing to test.")
                return
            ok, err = mqtt_bridge.publish_discovery(cfg)
            if not ok:
                self.mqtt_note.setText(f"Discovery failed: {err}")
                return
            ok, err = mqtt_bridge.publish_hold(cfg, {
                "pct": "42", "m3": "18060", "cap": "43000",
                "pilot": "test", "eta": "7"})
            self.mqtt_note.setText(
                "Published a test (42 %) — check the screen or your MQTT client."
                if ok else f"Publish failed: {err}")
        except Exception as exc:                  # noqa: BLE001
            self.mqtt_note.setText(f"MQTT test error: {exc}")

    def apply(self):
        self.s["log_dir"] = self.log_dir.text()
        self.s["threshold_pct"] = self.threshold.value()
        self.s["default_capacity"] = self.capacity.value()
        self.s["alert_interval_min"] = self.interval.value()
        self.s["idle_alert_enabled"] = self.idle_on.isChecked()
        self.s["idle_alert_min"] = self.idle_min.value()
        self.s["allclear_enabled"] = self.allclear.isChecked()
        self.s["combat_alert_enabled"] = self.combat_on.isChecked()
        self.s["combat_alert_cooldown_s"] = self.combat_cd.value()
        self.s["drone_alert_enabled"] = self.drone_on.isChecked()
        self.s["boost_alert_enabled"] = self.boost_on.isChecked()
        self.s["close_before_downtime"] = self.dt_close.isChecked()
        self.s["close_minutes_before"] = self.dt_lead.value()
        self.s["notify_popup"] = self.m_popup.isChecked()
        self.s["notify_overlay"] = self.m_overlay.isChecked()
        self.s["notify_sound"] = self.m_sound.isChecked()
        self.s["notify_webhook"] = self.m_webhook.isChecked()
        self.s["webhook_url"] = self.webhook_url.text().strip()
        self.s["discord_mention"] = self.mention.currentData()
        self.s["discord_mention_id"] = self.mention_id.text().strip()
        self.s["notify_ntfy"] = self.m_ntfy.isChecked()
        self.s["notify_ha"] = self.m_ha.isChecked()
        self.s["ha_url"] = self.ha_url.text().strip()
        self.s["ha_token"] = self.ha_token.text().strip()
        self.s["ha_tts_entity"] = self.ha_tts.text().strip()
        self.s["ha_speaker"] = self.ha_speaker.text().strip()

        self.s["ntfy_topic"] = self.ntfy_topic.text().strip()
        self.s["mqtt_host"] = self.mqtt_host.text().strip()
        self.s["mqtt_port"] = int(self.mqtt_port.value())
        self.s["mqtt_user"] = self.mqtt_user.text().strip()
        self.s["mqtt_pass"] = self.mqtt_pass.text()
        self.s["mqtt_prefix"] = self.mqtt_prefix.text().strip() or "eve/hold"
        self.s["always_on_top"] = self.ontop.isChecked()
        self.s["privacy_mode"] = self.privacy.isChecked()
        self.s["compressed_leaves_hold"] = self.comp_out.isChecked()
        self.s["client_watch_enabled"] = self.cwatch.isChecked()
        self.s["ledger_enabled"] = self.ledger_on.isChecked()
        self.s["ledger_fetch_prices"] = self.ledger_prices.isChecked()
        self.s["ledger_backfill_prices"] = self.ledger_backfill.isChecked()
        self.s["update_check"] = self.upd_check.isChecked()
        self.s["debug_verbose"] = self.dbg.isChecked()
        logging.getLogger("orewatcher").setLevel(
            logging.DEBUG if self.dbg.isChecked() else logging.INFO)
        set_file_logging(self.dbg.isChecked())
        self.s.save()
        log.info("settings saved to %s: always_on_top=%s overlay=%s popup=%s "
                 "sound=%s webhook=%s ntfy=%s interval=%.1fmin",
                 self.s.path, self.s["always_on_top"], self.s["notify_overlay"],
                 self.s["notify_popup"], self.s["notify_sound"],
                 self.s["notify_webhook"], self.s["notify_ntfy"],
                 float(self.s["alert_interval_min"]))


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.settings = Settings()
        self.warned_ores: set[str] = set()

        # resolve the watch folder: explicit setting if it exists,
        # otherwise auto-detect for the active user
        configured = str(self.settings["log_dir"] or "").strip()
        watch_dir = None
        if configured:
            p = Path(configured)
            if p.is_dir() and any(p.glob("*.txt")):
                watch_dir = p
            else:
                log.warning("configured log_dir missing or has no logs (%s); "
                            "auto-detecting", configured)
        if watch_dir is None:
            watch_dir = detect_log_dir()

        self.engine = Engine(
            log_dir=watch_dir,
            state_path=config_dir() / "state.json",
            ore_override_path=config_dir() / "ores_override.json",
            mining_patterns=self.settings["mining_patterns"] or None,
            lookback_hours=float(self.settings["lookback_hours"]),
            default_capacity=float(self.settings["default_capacity"]),
            compressed_leaves_hold=bool(self.settings["compressed_leaves_hold"]),
            combat_enabled=bool(self.settings["combat_alert_enabled"]),
            ledger_path=config_dir() / "ledger.json",
            ledger_enabled=bool(self.settings["ledger_enabled"]),
            sde_paths=sde_catalog_paths(),
        )
        self.engine.drone_enabled = bool(self.settings["drone_alert_enabled"])
        self.engine.sink_pilot = str(self.settings.data.get("sink_pilot") or "")
        # Optional wire to a collector: settings.json gets
        #   "forward_url": "http://<host>:6083/api/gamelog"
        #   "forward_token": ""            (only if the collector asks for one)
        # Absent or empty means the watcher stays entirely local, which is its
        # default and its promise in the README.
        self.forwarder = None
        forward_url = str(self.settings.data.get("forward_url") or "").strip()
        if forward_url:
            from forward import Forwarder

            self.forwarder = Forwarder(
                forward_url, str(self.settings.data.get("forward_token") or "") or None
            ).start()
            self.engine.forwarder = self.forwarder

        # MQTT bridge: publish the hold fill, listen for a reset from the screen.
        self.mqtt_cfg = None
        self.mqtt_reset = None
        self._mqtt_roster = ()
        self._mqtt_rates = {}
        self._started_at = time.time()
        self._mqtt_timer = QTimer(self)
        self._mqtt_timer.timeout.connect(self._mqtt_publish)
        self.start_mqtt_bridge()
        # Crit rate per pilot, from a second cursor over the same logs (the
        # engine only keeps one global crit counter, all pilots mixed).
        self.crit_counter = CritCounter(watch_dir)
        self.prices = PriceService()
        self.clients = ClientWatcher(self.settings["eve_process_names"])
        # character -> scan_ts already warned about; re-arms on re-anchor
        self._rock_warned: dict[str, str] = {}
        self._last_client_scan = 0.0
        # scanned rocks restored from disk are provisional until the first
        # poll has replayed the logs and we can see whether they are still
        # being mined (see Engine.drop_stale_targets)
        self._rock_startup_swept = False
        self._last_price_check = 0.0
        self._last_activity_ts = 0.0    # wall-clock of last time-in-state accrual
        self._last_activity_save = 0.0  # throttle ledger writes for activity

        self.setWindowTitle(APP_NAME)
        try:
            w_px, h_px = self.settings["window_size"]
            self.resize(max(460, int(w_px)), max(320, int(h_px)))
        except Exception:
            self.resize(560, 500)
        self.apply_on_top()

        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(10, 10, 10, 10)
        v.setSpacing(8)

        hdr = QHBoxLayout()
        title = QLabel("⛏  Fleet Ore Holds")
        title.setStyleSheet("font-size: 15px; font-weight: 700;")
        hdr.addWidget(title)
        ver = QLabel(app_version_str())
        ver.setStyleSheet("color: #6d6f78; font-size: 11px;")
        ver.setToolTip("Running version. Updates come from "
                       + DEFAULT_UPDATE_REPO)
        hdr.addWidget(ver)
        hdr.addStretch(1)
        b_ledger = QPushButton("📒")
        b_ledger.setFixedWidth(34)
        b_ledger.setToolTip("Daily mining ledger")
        b_ledger.clicked.connect(lambda: LedgerDialog(self).exec())
        b_reset = QPushButton("Recalculate")
        b_reset.setToolTip("Rebuild all estimates by replaying the logs "
                           "(last %d h)" % int(float(self.settings["lookback_hours"])))
        b_reset.clicked.connect(self.recalculate)
        b_cfg = QPushButton("⚙")
        b_cfg.setFixedWidth(34)
        b_cfg.clicked.connect(self.open_settings)
        # Mode switch: the same rows become a combat monitor when the fleet
        # is shooting (FOB runs) and a hold monitor when it's mining. One
        # keystroke on the header - the fleet flips from DPS to cargo.
        self.mode_btn = QPushButton("⚔ Combat")   # shown: current OTHER mode
        self.mode_btn.setToolTip(
            "Switch between the mining view (holds, rates, compression) and "
            "the combat view (fleet DPS, targets, incoming). The underlying "
            "engine is unchanged - both read the same gamelog.")
        self.mode_btn.clicked.connect(self.toggle_mode)
        self.mode_btn.setFixedHeight(24)
        hdr.addWidget(self.mode_btn)
        hdr.addWidget(b_ledger)
        hdr.addWidget(b_reset)
        hdr.addWidget(b_cfg)
        v.addLayout(hdr)

        self.status = QLabel("")
        self.status.setObjectName("amount")
        self.status.setWordWrap(True)
        v.addWidget(self.status)

        # Fleet combat strip: one line for the whole window, quiet when the
        # fleet is quiet. Mirrors the header's role -- a summary, not data --
        # but for "are we in a fight" instead of "are the holds filling".
        self.combat_strip = QLabel("")
        self.combat_strip.setObjectName("combatLine")
        self.combat_strip.setWordWrap(True)
        self.combat_strip.setVisible(False)
        v.addWidget(self.combat_strip)

        # Hauler (Orca) sink row: the fleet holds drain INTO this one, so it
        # is the real bottleneck of a mining session - and the gamelog can
        # never observe it (no transfer lines exist). Tracked as the residual
        # of miner resets, cleared by its own button at unload time.
        sink = QFrame()
        sink.setObjectName("row")
        slay = QVBoxLayout(sink)
        slay.setContentsMargins(0, 0, 0, 0)
        self.sink_row = CharRow(self, sink_label(self.settings))
        self.sink_row.dot.setVisible(False)   # no client behind this row
        # the reset button here means "the hauler unloaded", not "reset me"
        self.sink_row.btn_reset.setToolTip(
            "The hauler unloaded in a station: zero the accumulated "
            "transfers. The miners' own resets feed this row.")
        self.sink_row.amount.setToolTip(
            "Sum of every miner hold reset since the last hauler unload. "
            "The gamelog has no transfer lines, so this is the residual "
            "of the pilots' resets - the Orca cannot observe its own hold.")
        slay.addWidget(self.sink_row)
        self.sink_frame = sink
        self.sink_row.update_state(0.0, float(
            self.settings.data.get("sink_capacity_m3") or ORCA_SINK_M3), None)
        self.sink_frame.setVisible(False)   # quiet until the first transfer
        v.addWidget(sink)

        self.rows_box = QVBoxLayout()
        self.rows_box.setSpacing(6)
        wrap = QWidget()
        outer = QVBoxLayout(wrap)
        outer.addLayout(self.rows_box)
        outer.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(wrap)
        v.addWidget(scroll, 1)

        self.setCentralWidget(central)
        self.rows: dict[str, tuple[QWidget, CharRow]] = {}
        self.view_mode = "mining"     # "mining" | "combat"

        # refresh throttling / repaint caches: the poll tick runs every
        # poll_seconds for alerting, but the (much heavier) visual refresh is
        # rate-limited and only repaints tray/rows when values actually change
        self._last_refresh = 0.0
        self._tray_icon_key = None    # last (pct, rock_frac) painted
        self._gauge_pixmap = None     # cached gauge; repainted only on pct change
        self._tray_tip = ""
        self._win_title = ""
        self._applied_order: list | None = None  # row order last laid out

        # Tray
        self.tray = QSystemTrayIcon(make_tray_icon(0), self)
        self.tray.setToolTip(APP_NAME)
        menu = QMenu()
        menu.addAction("Show / Hide", self.toggle_visible)
        menu.addAction("Recalculate from logs", self.recalculate)
        menu.addAction("Paste survey scan…",
                       lambda: ScanPasteDialog(self).exec())
        menu.addAction("Reset all holds to 0", self.reset_all)
        menu.addAction("Check for updates", self.manual_update_check)
        menu.addSeparator()
        if sys.platform == "win32":
            menu.addAction("Open debug log",
                           lambda: os.startfile(config_dir() / "debug.log")
                           if (config_dir() / "debug.log").exists() else None)
        menu.addAction("Quit", self.quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda r: self.toggle_visible() if r == QSystemTrayIcon.Trigger else None)
        self.tray.show()

        self.notifier = Notifier(self.settings, self.tray)
        self.updater = Updater(self.settings)
        self._update_prompted: set[str] = set()
        self._last_update_check = 0.0
        if self.settings["update_check"] and self.updater.can_update():
            QTimer.singleShot(20_000, lambda: self.updater.check_async())
            self._last_update_check = time.time()
        self._last_alert_ts = 0.0     # rate limiter for threshold alerts
        self._combat_alerted: dict[str, float] = {}  # per-pilot combat cooldown
        self._boost_alerted: dict[str, bool] = {}    # pilot -> boost currently flagged
        self._drone_alerted: dict[str, float] = {}   # per-pilot drone cooldown
        self._crystal_alerted: dict[str, float] = {}  # per-pilot crystal cooldown
        # per-pilot crystals destroyed and not yet acknowledged by a click
        self._crystal_down: dict[str, dict] = {}
        # pilots with an open problem, awaiting an all-clear:
        self._pending_resume: set[str] = set()  # idle/drone alerted; clears on mining
        self._pending_safe: set[str] = set()    # threshold/full; clears below re-arm
        self._alert_pending = False
        self._pending_title = ""

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(int(float(self.settings["poll_seconds"]) * 1000))
        self.tick()

    # -- privacy / display helpers -------------------------------------------
    _aliases: dict = {}

    def seed_aliases(self, names) -> None:
        """Assign an alias to any not-yet-seen character. Append-only so an
        existing alias never changes mid-render (which caused collisions);
        seeding the full roster in sorted order gives Pilot 1..N by name."""
        for n in sorted(set(names), key=str.lower):
            if n not in self._aliases:
                self._aliases[n] = f"Pilot {len(self._aliases) + 1}"

    def disp(self, name: str) -> str:
        """Character name for display. In privacy mode, a stable alias
        (Pilot 1, Pilot 2, …); alerts and webhooks still use real names."""
        if not self.settings["privacy_mode"]:
            return name
        if name not in self._aliases:
            self.seed_aliases([name])
        return self._aliases[name]

    def disp_path(self, path) -> str:
        """Watched-folder path for display; masked in privacy mode."""
        s = str(path)
        if not self.settings["privacy_mode"]:
            return s
        for marker in ("\\EVE\\", "/EVE/"):
            i = s.find(marker)
            if i >= 0:
                return "…" + s[i:]
        return "…\\Gamelogs"

    # -- helpers -------------------------------------------------------------
    def apply_on_top(self):
        want = bool(self.settings["always_on_top"])
        if bool(self.windowFlags() & Qt.WindowStaysOnTopHint) != want:
            was_visible = self.isVisible()
            self.setWindowFlag(Qt.WindowStaysOnTopHint, want)
            if was_visible:
                self.show()  # setWindowFlag hides the window; re-show it
        # belt & braces: force the native WS_EX_TOPMOST bit to match, in
        # case anything else (or a stale flag) left the window pinned
        if self.isVisible() and sys.platform == "win32":
            try:
                import ctypes
                HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
                SWP_NOMOVE_NOSIZE_NOACTIVATE = 0x0002 | 0x0001 | 0x0010
                ctypes.windll.user32.SetWindowPos(
                    int(self.winId()),
                    HWND_TOPMOST if want else HWND_NOTOPMOST,
                    0, 0, 0, 0, SWP_NOMOVE_NOSIZE_NOACTIVATE)
            except Exception as e:
                log.warning("native topmost enforce failed: %s", e)
        log.info("always_on_top=%s (qt flag=%s)", want,
                 bool(self.windowFlags() & Qt.WindowStaysOnTopHint))

    def showEvent(self, ev):
        super().showEvent(ev)
        style_titlebar(self)
        # re-assert whenever the window (re)appears, e.g. from the tray
        QTimer.singleShot(0, self.apply_on_top)
        # rows/status are skipped while hidden, so resync them now the window
        # is visible again
        self._applied_order = None       # force a re-layout on next refresh
        QTimer.singleShot(0, self.refresh)

    def toggle_visible(self):
        if self.isVisible():
            self.hide()
        else:
            self.show()
            self.raise_()
            self.activateWindow()

    def closeEvent(self, ev):  # close -> minimize to tray
        self.settings["window_size"] = [self.width(), self.height()]
        self.settings.save()
        ev.ignore()
        self.hide()
        self.tray.showMessage(APP_NAME, "Still watching in the tray. "
                              "Right-click the icon to quit.",
                              QSystemTrayIcon.Information, 2500)

    def quit(self):
        self.engine.save_state()
        if self.settings["ledger_enabled"]:
            self.engine.save_ledger()   # persist the last unsaved activity slice
        self.tray.hide()
        QApplication.quit()

    # -- notifications --------------------------------------------------------
    def notify(self, title: str, body: str, payload: dict | None = None):
        self.notifier.alert(title, body, payload)

    def send_allclear(self, title: str):
        """A green 'resolved' notification through every enabled method."""
        body, payload = self.fleet_summary()
        payload["allclear"] = True
        self.notifier.alert(title, body, payload)

    def fleet_summary(self) -> tuple[str, dict]:
        """All characters' current state, fullest first."""
        chars = sorted(self.engine.chars.values(),
                       key=lambda c: c.pct, reverse=True)
        lines, payload_chars = [], []
        for c in chars:
            eta = c.eta_full_s()
            eta_txt = f" · full in {fmt_eta(eta)}" if eta else ""
            lines.append(f"{c.name} - ~{c.est_m3:,.0f} / {c.capacity:,.0f} m³ "
                         f"({c.pct:.1f}%){eta_txt}")
            payload_chars.append(
                {"character": c.name, "est_m3": round(c.est_m3),
                 "capacity_m3": round(c.capacity), "pct": round(c.pct, 1),
                 "eta_min": round(eta / 60) if eta is not None else None})
        return ("\n".join(lines) or "No characters tracked yet.",
                {"characters": payload_chars})

    def request_alert(self, title: str):
        """Queue a threshold alert; sent as a full-fleet digest, at most one
        per alert_interval_min minutes (a suppressed alert is sent as soon
        as the interval expires)."""
        self._pending_title = title
        self._alert_pending = True
        self._flush_alert()

    def _flush_alert(self):
        if not self._alert_pending:
            return
        interval = max(0.0, float(self.settings["alert_interval_min"])) * 60.0
        now = time.time()
        if now - self._last_alert_ts < interval:
            return  # rate-limited; tick() retries until the window opens
        self._last_alert_ts = now
        self._alert_pending = False
        body, payload = self.fleet_summary()
        self.notifier.alert(self._pending_title, body, payload)

    # -- downtime auto-close ---------------------------------------------------
    def _check_downtime_close(self):
        if not self.settings["close_before_downtime"]:
            return
        try:
            hh, mm = str(self.settings["downtime_utc"]).split(":")
            from datetime import datetime, timedelta, timezone
            now = datetime.now(timezone.utc)
            dt_today = now.replace(hour=int(hh), minute=int(mm),
                                   second=0, microsecond=0)
            shutdown = dt_today if now <= dt_today else dt_today + timedelta(days=1)
            lead = timedelta(minutes=max(0.5, float(
                self.settings["close_minutes_before"])))
            in_window = shutdown - lead <= now < shutdown
        except Exception as e:
            log.warning("downtime check failed: %s", e)
            return
        today_key = shutdown.strftime("%Y-%m-%d")
        if not in_window or getattr(self, "_closed_for", None) == today_key:
            return
        self._closed_for = today_key
        killed = self._force_close_eve()
        self.notifier.alert(
            "⏻ EVE downtime in <" + f"{lead.seconds // 60} min - clients closed",
            f"Force-closed {killed} process(es) (EVE clients plus their "
            f"child processes) ahead of the {self.settings['downtime_utc']} "
            f"UTC cluster shutdown.",
            {"event": "downtime_close", "processes_killed": killed})

    def _force_close_eve(self) -> int:
        """taskkill /F every configured EVE client process. Returns count."""
        import subprocess
        names = self.settings["eve_process_names"] or ["exefile.exe"]
        killed = 0
        for name in names:
            try:
                if sys.platform == "win32":
                    # matches the community-standard downtime scheduled task:
                    # taskkill /f /t /im exefile.exe (/T kills child processes)
                    r = subprocess.run(
                        ["taskkill", "/f", "/t", "/im", name],
                        capture_output=True, text=True, timeout=30,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    out = (r.stdout or "") + (r.stderr or "")
                    killed += out.upper().count("SUCCESS")
                    log.info("taskkill %s -> rc=%s %s", name, r.returncode,
                             out.strip().replace("\n", " | "))
                else:
                    r = subprocess.run(["pkill", "-9", "-f", name],
                                       capture_output=True, timeout=30)
                    killed += 1 if r.returncode == 0 else 0
            except Exception as e:
                log.warning("force close %s failed: %s", name, e)
        return killed

    # -- actions ---------------------------------------------------------------
    def reset_all(self):
        self.engine.reset_all()
        self.refresh()

    def recalculate(self):
        self.engine.recalculate()
        self.refresh()

    def _log_id(self, name: str) -> str:
        """The numeric tail of a pilot's gamelog name (_91277813.txt)."""
        for lf in self.engine.files.values():
            if lf.character == name:
                return lf.path.stem.rsplit("_", 1)[-1]
        return ""

    def _crit_for(self, name: str) -> dict:
        return self.crit_counter.scan(self._log_id(name))

    def clear_crystal(self, name: str):
        """Acknowledge a reload: the app cannot see it, the pilot can."""
        self._crystal_down.pop(name, None)

    def sink_unloaded(self):
        """The hauler row's reset button: the Orca unloaded in a station."""
        self.engine.sink_reset()
        self.refresh()

    def reset_char(self, name: str):
        if name in (ORCA_SINK_NAME, sink_label(self.settings)):
            # The hauler row's reset means something different: the hauler
            # itself unloaded, so its accumulated counter zeroes -- and it
            # must NOT be re-routed into itself (a loop, and wrong). Both
            # name forms are checked because CharRow's menu passes whatever
            # string it was built with -- a mismatch once leaked the sink
            # into engine.chars as a live character.
            self.sink_unloaded()
            return
        warmup = getattr(self, "_started_at", None)
        if warmup is not None and (time.time() - warmup) < 8.0:
            log.warning("reset for %s ignored: startup grace window", name)
            return
        emptied = self.engine.reset(name)
        if emptied > 0 and name != str(self.settings.data.get("sink_pilot") or ""):
            # A miner hold reset is a transfer to the hauler in this fleet,
            # not a station unload: the volume does not vanish, it moves to
            # the hauler's ore hold, which cannot see it happen in its own
            # log. The hauler's OWN reset is different: that hold already
            # IS the sink, so emptying it is the unload itself. (Set
            # "sink_pilot": "" in settings.json if no one flies one.)
            self.engine.transfer_sink_m3 += emptied
            self.engine.transfer_sink_events += 1
        self.refresh()

    def start_mqtt_bridge(self):
        """Start (or restart) the bridge from the current settings.

        Called at startup and again when the settings dialog is accepted: a
        broker typed in a form must take effect without relaunching the app.
        """
        try:
            import mqtt_bridge
        except ImportError:
            return
        if self.mqtt_reset is not None:
            self.mqtt_reset.stop()
            self.mqtt_reset = None
        self._mqtt_timer.stop()
        self.mqtt_cfg = mqtt_bridge.load_config(self.settings.data)
        if not self.mqtt_cfg:
            self.mqtt_cfg = None
            log.info("mqtt: no broker configured, bridge idle")
            return
        try:
            self.mqtt_reset = mqtt_bridge.ResetListener(
                self.mqtt_cfg, self._mqtt_reset).start()
            self.mqtt_reset_combat = mqtt_bridge.ResetListener(
                self.mqtt_cfg, self._mqtt_reset_combat,
                topic="eve/hold/reset_combat").start()
            self._mqtt_timer.start(10000)
            self._mqtt_roster = ()
            ok, err = mqtt_bridge.publish_discovery(self.mqtt_cfg)
            if not ok:
                log.warning("mqtt discovery failed: %s", err)
            self._mqtt_publish()
            log.info("mqtt: bridge on %s (%s)",
                     self.mqtt_cfg["host"], self.mqtt_cfg["prefix"])
        except Exception as exc:                      # noqa: BLE001
            log.warning("mqtt bridge not started: %s", exc)

    # -- MQTT bridge to a small screen ---------------------------------------
    def _mqtt_publish(self):
        """Publish the fullest hold: the one that will block first.

        Several pilots mine at once, and a 4-inch screen shows one gauge.
        Publishing the maximum is a decision, not a simplification: the pilot
        about to be full is the only one that needs attention.
        """
        if not self.mqtt_cfg:
            return
        try:
            import mqtt_bridge
        except ImportError:
            return
        best = None
        for name, state in self.engine.chars.items():
            if best is None or state.pct > best[1].pct:
                best = (name, state)
        sink_cap = float(self.settings.data.get("sink_capacity_m3")
                         or ORCA_SINK_M3)
        sink_name = sink_label(self.settings)
        pilot_name = str(self.settings.data.get("sink_pilot") or "")
        sink_char = self.engine.chars.get(pilot_name)
        own_m3 = max(0.0, sink_char.est_m3) if sink_char else 0.0
        sink_total = (self.engine.transfer_sink_m3 +
                      self.engine.sink_compressed_m3 + own_m3)
        sink_pct = (sink_total / sink_cap * 100.0
                    if sink_cap > 0 else 0.0)
        # The Orca can be the real blocker before any single miner is: if
        # its residual total outranks every miner, the aggregate gauge shows
        # the sink, because that is the hold that will stop the fleet first.
        if best is None or sink_pct > best[1].pct:
            best = (sink_name,
                    type("S", (), {"pct": sink_pct})())
            values = {
                "pct": f"{sink_pct:.0f}",
                "m3": f"{sink_total:.0f}",
                "cap": f"{sink_cap:.0f}",
                "pilot": sink_name[:40],
                "eta": "",
            }
        else:
            if best is None:
                return
            name, state = best
            eta = state.eta_full_s()
            values = {
                "pct": f"{state.pct:.0f}",
                "m3": f"{state.est_m3:.0f}",
                "cap": f"{state.capacity:.0f}",
                "pilot": name[:40],
                "eta": "" if eta is None else f"{eta / 60.0:.0f}",
                # Mining speed: the second question after "how full", and the
                # one that explains the ETA. m3/min, measured over the recent
                # window, not since the session started.
                "rate": f"{state.mining_rate_m3_min():.0f}",
            }
        ok, error = mqtt_bridge.publish_hold(self.mqtt_cfg, values)
        if not ok:
            log.warning("mqtt publish failed: %s", error)

        # One page per miner: each pilot gets its own numbers, because the
        # aggregate answers "which hold blocks first", not "how is mine doing".
        per = {}
        # The hauler's accumulated transfers ride along as a pseudo-pilot:
        # the desk panel that shows every miner's fill should also show the
        # hold that actually blocks the fleet first.
        per[sink_name] = {
            "pct": f"{sink_pct:.0f}",
            "m3": f"{sink_total:.0f}",
            "cap": (f"{float(self.settings.data.get('sink_capacity_m3') or ORCA_SINK_M3):.0f}"),
            "pilot": sink_name[:40],
            "eta": "",
            "rate": "",
        }
        for name, state in self.engine.chars.items():
            if not name or name not in self.engine.chars:
                continue
            eta = state.eta_full_s()
            # The numbers the desk row shows, so the screen shows the same:
            # crit and waste from the laser analysis, a destroyed-crystal
            # count, and how much of the tracked rock is left. A crystal or a
            # rock that breaks is exactly the moment a miner looks up.
            crit = self._crit_for(name)
            crystal = self._crystal_down.get(name) or {}
            target = getattr(state, "target", None)
            status = state.rock_status()
            if target and status == "ready":
                rock = (f"{100.0 * state.rock_remaining() / max(1, target.scan_units):.1f}")
            else:
                rock = ""
            # A rock breaking, an empty belt, a dead crystal -- they all look
            # the same from the log: the rate that was running collapses to
            # nothing. No survey needed to catch that moment, so the screen
            # watches the collapse instead of a rock count it was never given.
            rate_now = state.mining_rate_m3_min()
            prev = self._mqtt_rates.get(name, 0.0)
            self._mqtt_rates[name] = rate_now
            stalled = "1" if (prev >= 3.0 and rate_now <= 0.5
                              and state.pct < 97) else ""
            per[name] = {
                "pct": f"{state.pct:.0f}",
                "m3": f"{state.est_m3:.0f}",
                "cap": f"{state.capacity:.0f}",
                "pilot": name[:40],
                "eta": "" if eta is None else f"{eta / 60.0:.0f}",
                "rate": f"{rate_now:.0f}",
                "crit": f"{crit.get('rate', 0):.1f}",
                "waste": f"{crit.get('waste', 0):.1f}",
                "crystal": f"{crystal.get('n', 0)}",
                "rock_broken": f"{getattr(state, 'rock_breaks', 0)}",
                "rock": rock,
                "stall": stalled,
                # On screen while the client is still writing lines; the
                # panel hides a name that went quiet and brings it back on
                # the next log line.
                "active": "1" if state.is_active() else "0",
                # Combat: who is shooting, who is being shot, how hard.
                "dps_out": f"{state.combat_dps('out', 60):.0f}",
                "dps_in": f"{state.combat_dps('in', 60):.0f}",
                # Engagement totals (this fight, reset after 2 min of
                # silence): the panel shows what a wave actually cost.
                "dmg_out": f"{state.dmg_out_total:.0f}",
                "dmg_in": f"{state.dmg_in_total:.0f}",
                "target": (state.combat_top("out", 60)[0] or "")[:40],
                # Electronic warfare on this pilot: the kinds still cycling
                # inside the window, joined with ';' for a single mqtt value.
                "ewar": ";".join(
                    k.replace("warp ", "").replace(" attempt", "")
                     .replace("remote sensor dampener", "damp")
                     .replace("sensor jam", "jam")
                    for k, _w in state.ewar_active())[:40],
            }
        if per:
            mqtt_bridge.publish_pilots(self.mqtt_cfg, per)
            roster = tuple(sorted((n, n) for n in per))
            if roster != self._mqtt_roster:
                mqtt_bridge.publish_discovery(self.mqtt_cfg, roster)
                self._mqtt_roster = roster
                log.info("mqtt: %d pilot page(s) announced", len(roster))

    def _mqtt_reset(self, payload: str):
        """A reset came from the screen. Runs on the listener thread."""
        target = (payload or "").strip()
        if target.lower() in ("all", "*"):
            emptied = self.engine.reset_all()
        elif target:
            emptied = self.engine.reset(target)
        else:
            return
        if (emptied and emptied > 0 and
                target != str(self.settings.data.get("sink_pilot") or "")):
            # Same fleet rule as the desktop button: an emptied miner hold
            # went somewhere, and in this fleet "somewhere" is the hauler.
            # The hauler's own reset is the unload, not a transfer in.
            self.engine.transfer_sink_m3 += emptied
            self.engine.transfer_sink_events += 1
        log.info("mqtt: hold reset for %s", target or "?")
        self._mqtt_publish()

    def _mqtt_reset_combat(self, payload: str):
        """The screen's RESET on the combat page: zero the fight. The live
        rings are already self-expiring, so this clears the counters that
        otherwise outlive the window: crit/waste and the break tallies.
        Runs on the listener thread."""
        cleared = self.engine.reset_combat()
        log.info("mqtt: combat reset (%d break counter(s))", cleared)
        self._mqtt_publish()

    def _rock_alert(self, c):
        """Soft, local-only warning that a rock is about to run dry (D6).

        Strip miners get no popped-rock line in the log at all (spec F3), so
        without this a minimised window means no warning. Deliberately NOT
        routed through Notifier.alert(), which fans out to popup, sound,
        webhook and ntfy - this alert never leaves the machine.
        """
        if not c.target:
            self._rock_warned.pop(c.name, None)
            return
        eta = c.rock_eta_s()
        if eta is None or eta > CharRow.ROCK_WARN_S:
            return
        if self._rock_warned.get(c.name) == c.target.scan_ts:
            return
        self._rock_warned[c.name] = c.target.scan_ts
        if self.settings["notify_overlay"]:
            self.notifier.overlay.show_alert(
                f"{self.disp(c.name)}: {c.target.ore} rock nearly dry")

    def guess_scan_pilot(self) -> str | None:
        """Best guess at which pilot a pasted scan belongs to (spec D3).

        Last-focused EVE client first; if that is unknown or stale, fall back
        to the only pilot currently mining. Ambiguity returns None and the
        dialog leaves its dropdown unselected rather than guessing wrong -
        misattribution corrupts two pilots' countdowns at once.
        """
        who = getattr(self.clients, "last_focused", None)
        if who and who in self.engine.chars:
            return who
        active = [c.name for c in self.engine.chars.values()
                  if c.mining_rate_m3_min() > 0]
        return active[0] if len(active) == 1 else None

    def calibrate_char(self, name: str):
        c = self.engine.char(name)
        val, ok = QInputDialog.getDouble(
            self, "Set current amount",
            f"Current ore in {name}'s hold (m³):", c.est_m3, 0,
            10_000_000, 0)
        if ok:
            self.engine.calibrate(name, val)
            self.refresh()

    HAULER_SHIPS = {"Orca", "Porpoise", "Rorqual", "Bowhead"}

    def toggle_mode(self):
        """Combat <-> mining: the same rows, re-labelled and re-fed. The
        engine keeps running in the background either way."""
        self.view_mode = "combat" if self.view_mode == "mining" else "mining"
        self.mode_btn.setText("⛏ Mining" if self.view_mode == "combat"
                              else "⚔ Combat")
        # force the rows to rebuild with the other mode's widgets
        for name in list(self.rows):
            frame, _ = self.rows.pop(name)
            frame.setParent(None)
            frame.deleteLater()
        self._applied_order = None
        self.refresh()

    def ship_char(self, name: str):
        """Bind a ship profile: its ore hold size becomes the capacity, and
        the ship kind decides the compression semantics (a hauler keeps
        compressed ore in hold; a miner unloads). Persisted per character."""
        c = self.engine.char(name)
        names = [ship for ship, *_ in SHIP_ORE_HOLDS] + ["(none)"]
        ship, ok = QInputDialog.getItem(
            self, "Set ship", f"Ship flown by {self.disp(name)}:",
            names, 0, False)
        if not ok or ship == "(none)":
            return
        entry = next((e for e in SHIP_ORE_HOLDS if e[0] == ship), None)
        if not entry:
            return
        _, base, bonus = entry
        levels = self._ask_bonus_levels(name, bonus)
        if levels is None:
            return
        self.engine.set_ship(name, ship, round(ship_hold(base, bonus, levels), 1))
        # The engine's hauler semantics key on sink_pilot; sync it when the
        # chosen ship IS a hauler (only one hauler per fleet makes sense).
        if ship in self.HAULER_SHIPS:
            self.settings.data["sink_pilot"] = name
            self.settings.save()
        self.engine.sink_pilot = str(self.settings.data.get("sink_pilot") or "")
        self.refresh()

    def _ask_bonus_levels(self, name: str, bonus: list) -> dict | None:
        """Ask the skill levels that grow this hold; None if cancelled.

        The ore hold is not a property of the hull alone -- the Mackinaw's
        is base * (1 + 5%/Mining Barge + 2.5%/Exhumers), so binding a profile
        without them would set a capacity the ship left dock with. Levels
        default to V, which is what the table used to assume silently.
        """
        levels: dict[str, int] = {}
        for skill, _rate in bonus:
            default = 5
            val, ok = QInputDialog.getInt(
                self, "Ore hold",
                f"{skill} level for {self.disp(name)}", default, 0, 5, 1)
            if not ok:
                return None
            levels[skill] = val
        return levels

    def capacity_char(self, name: str):
        c = self.engine.char(name)
        val, ok = QInputDialog.getDouble(
            self, "Set capacity",
            f"Ore hold capacity for {name} (m³):", c.capacity, 1,
            10_000_000, 0)
        if ok:
            self.engine.set_capacity(name, val)
            self.refresh()

    def suggest_bump(self, name: str):
        """The hold ran past its configured capacity. Offer to bump it to the
        next standard ship hold size at or above the current estimate, or to
        the estimate itself if it's already bigger than any standard size."""
        c = self.engine.char(name)
        # the max-skill size of this hold's ship class (what the nudge is
        # bounded to); offer that as the bump target
        target = ship_max_hold(c.capacity)
        est_round = int(round(c.est_m3 / 500.0) * 500)   # tidy number
        options = []
        if target > c.capacity + 1:
            ship = next((n for n, b, bonus in SHIP_ORE_HOLDS
                         if abs(ship_hold_at_v(b, bonus) - target) < 1), "")
            options.append((f"{target:,.0f} m³  ({ship} max skill)",
                            float(target)))
        options.append((f"{est_round:,} m³  (current estimate)",
                        float(est_round)))
        options.append(("Choose a value…", None))

        from PySide6.QtWidgets import QInputDialog
        labels = [o[0] for o in options]
        choice, ok = QInputDialog.getItem(
            self, "Bump capacity",
            f"{self.disp(name)}'s hold passed its {c.capacity:,.0f} m³ "
            f"capacity (now ~{c.est_m3:,.0f} m³).\n"
            "Set its capacity to:", labels, 0, False)
        if not ok:
            return
        val = dict((o[0], o[1]) for o in options)[choice]
        if val is None:
            val, ok2 = QInputDialog.getDouble(
                self, "Set capacity", f"Ore hold capacity for "
                f"{self.disp(name)} (m³):", c.capacity, 1, 10_000_000, 0)
            if not ok2:
                return
        self.engine.set_capacity(name, val)
        self.refresh()

    def update_sde_catalog(self, dialog: SettingsDialog):
        """Refresh the user catalog without blocking the Settings dialog."""
        if getattr(self, "_sde_busy", False):
            return
        self._sde_busy = True
        self._sde_error = None
        self._sde_count = 0
        dialog.sde_update.setEnabled(False)
        dialog.sde_update.setText("Updating SDE data...")

        def worker():
            try:
                self._sde_count = update_catalog(
                    config_dir() / "sde_volumes.json")
            except Exception as exc:
                self._sde_error = str(exc)
            finally:
                self._sde_busy = False

        threading.Thread(target=worker, daemon=True).start()
        timer = QTimer(dialog)
        dialog._sde_timer = timer

        def finish():
            if self._sde_busy:
                return
            timer.stop()
            dialog.sde_update.setEnabled(True)
            dialog.sde_update.setText("Update ore data from SDE")
            if self._sde_error:
                dialog.sde_status.setText(
                    f"SDE update failed; existing catalog kept:\n"
                    f"{config_dir() / 'sde_volumes.json'}")
                QMessageBox.warning(dialog, "SDE update failed",
                                    "The existing ore data was kept.\n\n" +
                                    self._sde_error)
                return
            self.engine.reload_sde(sde_catalog_paths())
            dialog.sde_update.setToolTip(
                f"Updated {self._sde_count:,} published resource volumes")
            dialog.sde_status.setText(
                f"Updated {self._sde_count:,} volumes; runtime catalog:\n"
                f"{config_dir() / 'sde_volumes.json'}")
            self.status.setText(
                f"SDE data updated: {self._sde_count:,} resource volumes")
            self.refresh()

        timer.timeout.connect(finish)
        timer.start(250)

    def remove_char(self, name: str):
        self.engine.remove(name)
        self.refresh()

    def open_settings(self):
        dlg = SettingsDialog(self.settings, self)

        def send_test():
            dlg.apply()  # so the test uses what's currently ticked/typed
            body, payload = self.fleet_summary()  # real current fleet state
            self.notifier.alert("⚠ Test alert - Ore Hold Watcher", body, payload)
        dlg.test_btn.clicked.connect(send_test)
        dlg.sde_update.clicked.connect(lambda: self.update_sde_catalog(dlg))

        if dlg.exec() == QDialog.Accepted:
            dlg.apply()
            configured = str(self.settings["log_dir"] or "").strip()
            self.engine.log_dir = (Path(configured) if configured and
                                   Path(configured).is_dir() else detect_log_dir())
            self.engine.default_capacity = float(self.settings["default_capacity"])
            self.engine.compressed_leaves_hold = bool(
                self.settings["compressed_leaves_hold"])
            self.engine.combat_enabled = bool(
                self.settings["combat_alert_enabled"])
            self.engine.sink_pilot = str(
                self.settings.data.get("sink_pilot") or "")
            self.engine.drone_enabled = bool(
                self.settings["drone_alert_enabled"])
            self.engine.ledger_enabled = bool(
                self.settings["ledger_enabled"])
            self.start_mqtt_bridge()
            self.apply_on_top()
            self.show()
            self.refresh()

    # -- daily ISK price snapshot ------------------------------------------------
    def _maintain_prices(self):
        """Keep today's frozen price basis fresh so each day's ISK is
        captured at the prices in effect while it was mined. Values ore at
        its COMPRESSED Jita price (raw ore isn't sold). Only runs when the
        ledger and price fetching are on."""
        if not (self.settings["ledger_enabled"] and
                self.settings["ledger_fetch_prices"]):
            return
        today = time.strftime("%Y.%m.%d", time.gmtime())
        ores = {o for chars in
                self.engine.ledger["days"].get(today, {}).values()
                for o in chars}
        if not ores:
            return
        # value compressed: mined units compress 1:1, so ISK uses the
        # "Compressed <ore>" market price
        want = sorted({"Compressed " + o for o in ores})
        cached = self.prices.cached()
        missing = [n for n in want if n not in cached]
        now = time.time()
        # fetch when prices are stale OR a mined ore has no price yet (e.g.
        # you switched to a new ore mid-day); short cooldown so a new ore's
        # ISK shows within minutes instead of waiting out the 12 h window
        if ((self.prices.stale() or missing) and
                now - self._last_price_check > 600):
            self._last_price_check = now
            self.prices.fetch_async(want)   # background; snapshot next tick
            cached = self.prices.cached()
        snap = {n: cached[n] for n in want if n in cached}
        if snap and self.engine.snapshot_prices(today, snap):
            self.engine.save_ledger()

    # -- updates -----------------------------------------------------------------
    def manual_update_check(self):
        if is_packaged():
            QMessageBox.information(
                self, "Updates", "This is the MSIX build - updates are managed "
                "by Windows (App Installer / reinstall the package), so the "
                "in-app updater is disabled.")
            return
        if not is_frozen():
            QMessageBox.information(
                self, "Updates", "Running from source - update by pulling "
                "the repo. Auto-update only applies to the built exe.")
            return
        if not can_write_install_dir():
            QMessageBox.information(
                self, "Updates", "This install lives in a folder that needs "
                "administrator rights to change, so the in-app updater can't "
                "apply updates here. Download the latest release and reinstall "
                "to update.")
            return
        self.updater.check_async(manual=True)

    def _pump_updates(self):
        u = self.updater
        if u.error:
            err, u.error = u.error, None
            if u.manual:
                QMessageBox.warning(self, "Update check failed", err)
        if u.up_to_date:
            tag, u.up_to_date = u.up_to_date, None
            if u.manual:
                QMessageBox.information(
                    self, "Updates",
                    f"You're on the latest version ({tag}).")
        if u.available:
            info, u.available = u.available, None
            ver = info["version"]
            skipped = str(self.settings["update_skip_version"])
            # a manual "Check for updates" always shows the dialog, even for
            # a version previously skipped or already prompted this session
            if u.manual or (ver not in self._update_prompted and ver != skipped):
                self._update_prompted.add(ver)
                box = QMessageBox(self)
                box.setWindowTitle("Update available")
                box.setText(f"Version {ver} is available "
                            f"(you have {info['current']}).")
                box.setInformativeText(
                    "Update now downloads it and restarts the app. Later asks "
                    "again next launch. Skip this version won't ask again "
                    "for it.")
                b_update = box.addButton("Update now", QMessageBox.AcceptRole)
                box.addButton("Later", QMessageBox.RejectRole)
                b_skip = box.addButton("Skip this version",
                                       QMessageBox.DestructiveRole)
                style_titlebar(box)
                box.exec()
                clicked = box.clickedButton()
                if clicked is b_update:
                    self.status.setText("")  # (main window status untouched)
                    u.download_async(info["url"])
                    self.tray.showMessage(
                        APP_NAME, f"Downloading {ver}… the app will restart "
                        "when it's ready.", QSystemTrayIcon.Information, 5000)
                elif clicked is b_skip:
                    self.settings["update_skip_version"] = ver
                    self.settings.save()
        if u.downloaded:
            # consented earlier; warn at the actual restart moment too
            self.tray.showMessage(APP_NAME, "Update downloaded - restarting "
                                  "now.", QSystemTrayIcon.Information, 3000)
            if u.apply():          # swap script waits for our exit
                self.quit()
            else:
                u.downloaded = None
        # daily re-check
        if (self.settings["update_check"] and u.can_update() and
                time.time() - self._last_update_check > 86_400):
            self._last_update_check = time.time()
            u.check_async()

    # -- time-in-state accounting -----------------------------------------------
    # pilot -> boost chip latched DOWN (cleared when bursts return)
    _boost_down: dict[str, bool] = {}

    def _check_boost_alert(self) -> None:
        """Watch the fleet boosters: a charge-run-out line or a silent ring
        is worth one alert, re-armed the moment bursts start flowing again.

        Only pilots with a boost ring count as boosters - a miner who never
        ran bursts can't go dark. Rate-limited by allclear re-arm, not a
        cooldown timer, so a flapping module can't spam.
        """
        if not self.settings.data.get("boost_alert_enabled", True):
            return
        active = [c for c in self.engine.chars.values() if c.boost_events]
        if not active:
            self._boost_alerted.clear()
            return
        for c in active:
            state, recips = c.boost_state()
            flagged = self._boost_alerted.get(c.name, False)
            if state == "expired" and not flagged:
                self._boost_alerted[c.name] = True
                self.request_alert(
                    f"⚡ {self.disp(c.name)} - fleet boost DOWN: burst "
                    f"charges ran out (reach was {recips})")
            elif state == "boosting" and flagged:
                # all-clear: bursts flow again; clears the flag silently
                self._boost_alerted[c.name] = False
        # Mirror the crystal chip's persistence: a pilot whose boost went
        # down keeps the orange chip on his row until bursts return -- the
        # ring alone fades in 2 minutes, which is easy to miss.
        for c in active:
            state, _ = c.boost_state()
            if state == "expired":
                self._boost_down[c.name] = True
            elif state == "boosting":
                self._boost_down.pop(c.name, None)

    def _accrue_activity(self, is_closed) -> None:
        """Add the elapsed wall-clock since the last tick to each tracked
        pilot's current-state bucket for today (UTC). State priority:
        offline (client closed) > full > mining > idle. Only counts normal
        tick gaps - a long gap (sleep/stall) is skipped rather than guessed,
        and the whole thing is off unless the ledger is enabled."""
        if not self.settings["ledger_enabled"]:
            self._last_activity_ts = 0.0     # so resume doesn't dump a big gap
            return
        now = time.time()
        dt = now - self._last_activity_ts
        self._last_activity_ts = now
        poll_s = max(1.0, float(self.settings["poll_seconds"]))
        if not (0 < dt <= poll_s * 3 + 1):   # first tick / abnormal gap
            return
        day = time.strftime("%Y.%m.%d", time.gmtime())
        recorded = False
        for c in self.engine.chars.values():
            if is_closed(c.name):
                state = "offline"
            elif c.est_m3 >= c.capacity * 0.999:
                state = "full"
            elif c.mining_rate_m3_min(now) > 0:
                state = "mining"
            else:
                state = "idle"
            if self.engine.activity_add(c.name, state, dt, day):
                recorded = True
        if recorded and now - self._last_activity_save > 60:
            self._last_activity_save = now
            self.engine.save_ledger()

    # -- main loop --------------------------------------------------------------
    def tick(self):
        events = self.engine.poll()
        threshold = float(self.settings["threshold_pct"])
        rearm = threshold - float(self.settings["rearm_margin_pct"])
        idle_after = max(60.0, float(self.settings["idle_alert_min"]) * 60.0)
        now_utc = time.time()
        # window-title scan every 10 s: which characters have a live client
        watch = bool(self.settings["client_watch_enabled"])
        if watch and now_utc - self._last_client_scan > 10:
            self._last_client_scan = now_utc
            self.clients.refresh()
        watch = watch and self.clients.ready

        def is_closed(name: str) -> bool:
            return watch and name not in self.clients.online
        for ev in events:
            # a LIVE mining tick (not startup replay of old lines) arms the
            # idle alert for that pilot
            if (isinstance(ev, MiningEvent) and
                    now_utc - ts_to_epoch(ev.ts) < idle_after):
                self.engine.char(ev.character).idle_notified = False
                # all-clear: this pilot was flagged idle/drone-stopped and is
                # now mining again
                if (self.settings["allclear_enabled"] and
                        ev.character in self._pending_resume):
                    self._pending_resume.discard(ev.character)
                    self.send_allclear(
                        f"✅ {self.disp(ev.character)} - mining resumed")
            # PLAYER aggression: urgent, bypasses the digest rate limiter.
            # NPC rats (is_player=False) never alert. The 2-minute liveness
            # guard keeps startup replay of old fights silent.
            if (isinstance(ev, CombatEvent) and ev.is_player and
                    self.settings["combat_alert_enabled"] and
                    ev.character in self.engine.chars and   # tracked miners only
                    now_utc - ts_to_epoch(ev.ts) < 120):
                cd = float(self.settings["combat_alert_cooldown_s"])
                last = self._combat_alerted.get(ev.character, 0.0)
                if now_utc - last >= cd:
                    self._combat_alerted[ev.character] = now_utc
                    body, payload = self.fleet_summary()
                    payload["event"] = "under_attack"
                    payload["attacker"] = ev.attacker
                    self.notifier.alert(
                        f"🚨 {ev.character} UNDER ATTACK - {ev.attacker}",
                        f"{ev.kind}\n{body}", payload)
            if (isinstance(ev, BoostEvent) and ev.recipients == 0 and
                    self.settings.data.get("boost_alert_enabled", True) and
                    not self._boost_alerted.get(ev.character, False) and
                    ev.character in self.engine.chars and
                    now_utc - ts_to_epoch(ev.ts) < 120):
                self._boost_alerted[ev.character] = True
                self.request_alert(
                    f"⚡ {self.disp(ev.character)} - boost burst out of "
                    f"charges ({ev.module})")
            # mining drone stopped (asteroid depleted); debounced so a whole
            # flight returning on a dry rock is one alert. Tracked miners only.
            if (isinstance(ev, DroneStopEvent) and
                    self.settings["drone_alert_enabled"] and
                    ev.character in self.engine.chars and
                    now_utc - ts_to_epoch(ev.ts) < 120):
                cd = float(self.settings["drone_alert_cooldown_s"])
                if now_utc - self._drone_alerted.get(ev.character, 0.0) >= cd:
                    self._drone_alerted[ev.character] = now_utc
                    self._pending_resume.add(ev.character)
                    what = ev.module or "mining drone(s)"
                    self.request_alert(
                        f"🛑 {ev.character} - {what} stopped "
                        f"(asteroid depleted)")
            # A crystal broke: the laser is offline until you reload one and
            # reactivate the module. 30 s per-pilot cooldown so both lasers
            # dying together is one ping, not two.
            if (isinstance(ev, CrystalBrokenEvent) and
                    ev.character in self.engine.chars and
                    now_utc - ts_to_epoch(ev.ts) < 120):
                # Remember it on the row: the log never says when the crystal
                # is loaded again, so the count stays up until the pilot
                # clicks it away (both lasers dying shows as 2).
                c = self.engine.char(ev.character)
                c.crystal_breaks = getattr(c, "crystal_breaks", 0) + 1
                d = self._crystal_down.setdefault(
                    ev.character, {"n": c.crystal_breaks, "ts": ev.ts,
                                   "crystal": ev.crystal})
                d["n"] = c.crystal_breaks
                d["ts"] = ev.ts
                d["crystal"] = ev.crystal
                if now_utc - self._crystal_alerted.get(ev.character, 0.0) >= 30:
                    self._crystal_alerted[ev.character] = now_utc
                    self.notify(
                        f"💎 {self.disp(ev.character)} - crystal destroyed",
                        f"{ev.module}: {ev.crystal}\n"
                        f"Reload a crystal and reactivate the module.")
            if isinstance(ev, HoldFullEvent):
                c = self.engine.char(ev.character)
                if not c.notified:
                    c.notified = True
                    self._pending_safe.add(ev.character)
                    self.request_alert(f"⚠ {ev.character} - ore hold FULL")
            elif isinstance(ev, UnknownOreEvent):
                if ev.ore not in self.warned_ores:
                    self.warned_ores.add(ev.ore)
                    self.notify("Unknown ore type",
                                f"'{ev.ore}' isn't in the volume table - add it to "
                                f"ores_override.json (Settings folder) so it counts.")
        # --- scanned-rock invalidation ------------------------------------
        # A closed client is a blind spot: docking, ship swaps and belt hops
        # all happen unseen, so the rock stops being provable the moment the
        # client goes away. Runs every tick, so it catches both a client that
        # closed while we watched and one already gone at startup.
        for c in list(self.engine.chars.values()):
            if c.target and is_closed(c.name):
                self.engine.client_closed(c.name)
        # First tick only: the state file restored these rocks, but the replay
        # above is what decides whether they are still real (spec D4).
        if not self._rock_startup_swept:
            self._rock_startup_swept = True
            for name in self.engine.drop_stale_targets(now_utc):
                log.info("startup: dropped stale rock for %s", name)
        # threshold crossings / re-arm
        for c in self.engine.chars.values():
            if c.pct >= threshold and not c.notified:
                c.notified = True
                self._pending_safe.add(c.name)
                self.request_alert(f"⚠ {c.name} - {c.pct:.1f}% full")
            elif c.pct < rearm and c.notified:
                c.notified = False
                # all-clear: hold dropped back to a safe level (unloaded,
                # compressed, or reset)
                if (self.settings["allclear_enabled"] and
                        c.name in self._pending_safe):
                    self._pending_safe.discard(c.name)
                    self.send_allclear(
                        f"✅ {self.disp(c.name)} - hold back to safe "
                        f"({c.pct:.1f}%)")
        # idle detection: armed pilots whose ticks stopped for idle_after.
        # A CLOSED client is not idle: it disarms silently and never fires
        # the idle alert (re-arms automatically on the next live tick).
        if self.settings["idle_alert_enabled"]:
            for c in self.engine.chars.values():
                if is_closed(c.name):
                    c.idle_notified = True
                    continue
                if c.idle_notified or not c.rate_events:
                    continue
                gap = now_utc - c.rate_events[-1][0]
                if gap >= idle_after:
                    c.idle_notified = True   # fire once until mining resumes
                    self._pending_resume.add(c.name)
                    self.request_alert(
                        f"⏸ {c.name} - no ore ticks for {int(gap // 60)} min")
        self._check_boost_alert()
        self._accrue_activity(is_closed)
        self._flush_alert()          # send any alert the rate limiter held back
        self._check_downtime_close()
        self._maintain_prices()
        self._pump_updates()
        # Decouple the visual refresh from the poll tick: repaint promptly when
        # something actually happened (mining events), otherwise only every few
        # seconds - and rarely while hidden in the tray, where nothing is shown.
        min_gap = 2.0 if self.isVisible() else 10.0
        if events or now_utc - self._last_refresh >= min_gap:
            self._last_refresh = now_utc
            self.refresh()

    def refresh(self):
        chars = sorted(self.engine.chars.values(),
                       key=lambda c: c.pct, reverse=True)
        if self.settings["privacy_mode"]:   # stable Pilot 1..N by real name
            self.seed_aliases(c.name for c in chars)

        # --- tray gauge / tooltip / title: this path runs even while hidden,
        # so only touch the shell when the displayed value actually changed.
        # Repainting the icon and calling setIcon (a Win32 shell notify) every
        # tick was the bulk of the idle CPU. ---
        max_pct = max((c.pct for c in chars), default=0.0)
        # inner ring: the rock that runs dry first, anywhere in the fleet
        rock = fastest_rock(chars)
        # Quantized to 2% steps and folded into the cache key, so the rock
        # ring costs at most ~50 repaints over a rock's whole life instead of
        # one per tick. Paint the QUANTIZED value so pixels match the key.
        rock_key = None if rock is None else round(rock.fraction * 50) / 50
        icon_key = (round(min(max_pct, 100.0), 1), rock_key)
        if icon_key != self._tray_icon_key:
            self._tray_icon_key = icon_key
            self._gauge_pixmap = make_gauge_pixmap(max_pct, rock_key)  # repaint
            self.tray.setIcon(QIcon(self._gauge_pixmap))     # tray: shell call
        # Windows 11's taskbar button ignores a repeated identical QIcon and
        # drops the icon when the native window is recreated (always-on-top
        # toggle). Push a FRESH QIcon from the cached pixmap every visible
        # refresh so the taskbar actually repaints - cheap (no re-paint), and
        # only while the window is shown.
        if self._gauge_pixmap is not None and self.isVisible():
            self.setWindowIcon(QIcon(self._gauge_pixmap))
        title = f"{APP_NAME} - {max_pct:.0f}%" if chars else APP_NAME
        if title != self._win_title:
            self._win_title = title
            self.setWindowTitle(title)

        def tip_line(c):
            eta = c.eta_full_s()
            return (f"{c.pct:.1f}%  {self.disp(c.name)}" +
                    (f"  ({fmt_eta(eta)})" if eta else ""))
        tip = "\n".join(tip_line(c) for c in chars[:8]) or APP_NAME
        # A blue ring on its own is a riddle; the tooltip says what it means.
        if rock:
            eta_txt = fmt_eta(rock.eta_s) if rock.eta_s else "measuring…"
            tip += (f"\n⛏ {rock.ore} · {rock.remaining:,} left · dry in "
                    f"{eta_txt} · {self.disp(rock.character)}")
        if tip != self._tray_tip:
            self._tray_tip = tip
            self.tray.setToolTip(tip)

        # --- everything below is visual detail that's pointless while the
        # window is hidden in the tray; skip it entirely. showEvent forces a
        # full refresh when the window reappears. ---
        if not self.isVisible():
            return

        wanted = [c.name for c in chars]
        # drop rows for removed chars
        for name in list(self.rows):
            if name not in wanted:
                frame, _ = self.rows.pop(name)
                frame.setParent(None)
                frame.deleteLater()
                self._applied_order = None   # layout changed -> force reorder
        # (re)build rows, only re-laying them out when the order actually changed
        reorder = wanted != self._applied_order
        for i, c in enumerate(chars):
            if c.name not in self.rows:
                from PySide6.QtWidgets import QFrame
                frame = QFrame()
                frame.setObjectName("row")
                lay = QVBoxLayout(frame)
                lay.setContentsMargins(0, 0, 0, 0)
                row = CharRow(self, c.name)
                lay.addWidget(row)
                self.rows[c.name] = (frame, row)
                reorder = True
            frame, row = self.rows[c.name]
            if reorder:
                self.rows_box.removeWidget(frame)
                self.rows_box.insertWidget(i, frame)
            closed = (bool(self.settings["client_watch_enabled"]) and
                      self.clients.ready and c.name not in self.clients.online)
            if closed:
                arm = "closed"
            elif not self.settings["idle_alert_enabled"]:
                arm = None
            elif not c.idle_notified:
                arm = "armed"
            elif c.rate_events:
                arm = "idle"
            else:
                arm = "standby"
            ship_tag = f" · {c.ship}" if getattr(c, "ship", "") else ""
            row.lbl.setText(self.disp(c.name) + ship_tag)
            if self.view_mode == "combat":
                row.chip.setText(f"{self._fleet_dps(c):,.0f}/s")
            row.update_state(c.est_m3, c.capacity, c.eta_full_s(), arm,
                             self._crit_for(c.name),
                             self._crystal_down.get(c.name))
            row.update_rock(c.target, c.rock_remaining(), c.rock_eta_s(),
                            self.disp(c.name), c.rock_status(),
                            c.mining_ore())
            row.update_combat(c.combat_dps, c.combat_top,
                              c.combat_under_fire)
            bstate, brecips = c.boost_state()
            if self._boost_down.get(c.name):
                # latched DOWN: keep the chip orange until bursts return
                bstate = "expired"
            row.update_boost(bstate, brecips)
            row.set_mode(self.view_mode)
            if self.view_mode == "combat":
                self._feed_combat_row(row, c)
                # update_state (mining feed) re-enables the mining widgets;
                # enforce combat visibility AFTER all feeds have run.
                row.mine_visible(False)
            self._rock_alert(c)
        self._update_sink_row()
        if reorder:
            self._applied_order = wanted
        self._update_combat_strip()

    def _update_sink_row(self):
        """The hauler row mirrors the engine's transfer total.

        Capacity comes from settings (fleet ships differ); pct reuses the
        hold gauge so the red-line meaning (this hold blocks the fleet)
        carries over unchanged.
        """
        cap = float(self.settings.data.get("sink_capacity_m3")
                    or ORCA_SINK_M3)
        raw = self.engine.transfer_sink_m3
        comp = self.engine.sink_compressed_m3
        # The Orca also MINES (drones/lasers): its own mined ore fills the
        # same physical hold as the transferred stacks. Three volumes, one
        # hold: own-mined (the pilot's CharacterState) + transferred raw +
        # in-place compressed.
        own_m3 = 0.0
        sink_char = self.engine.chars.get(str(self.settings.data.get(
            "sink_pilot") or ""))
        if sink_char:
            own_m3 = max(0.0, sink_char.est_m3)
        physical = raw + comp + own_m3
        pct = (physical / cap * 100.0) if cap > 0 else 0.0
        # gauge reads the physical hold: all three stacks share the space
        self.sink_row.update_state(physical, cap, None)
        # update_state writes the generic "~N/cap m³"; the stacked view is the
        # interesting one for the hauler, so it wins as the displayed text.
        self.sink_row.amount.setText(
            f"raw {raw:,.0f} + comp {comp:,.0f} + own {own_m3:,.0f} "
            f"/ {cap:,.0f} m³")
        sub = (f"{self.engine.transfer_sink_events} transfer"
               f"{'s' if self.engine.transfer_sink_events != 1 else ''}"
               f" · raw→comp by compression")
        self.sink_row.lbl.setText(f"{sink_label(self.settings)} · {sub}")
        self.sink_frame.setVisible(raw + comp > 0 or pct > 0)

    def _fleet_dps(self, c):
        """A pilot's outgoing dps over 60 s - the combat chip's body."""
        return c.combat_dps("out", 60)

    def _feed_combat_row(self, row, c):
        """Combat-view feed for one pilot's row.

        Same contract as the mining rows: read the ring, scale the bars.
        Bars scale against the FLEET's loudest output this tick so the
        loudest pilot's bar is full, not a fixed scale - relative bars are
        what makes 'who is slacking' legible.
        """
        dps_out = c.combat_dps("out", 60)
        dps_in = c.combat_dps("in", 60)
        now = time.time()
        # fleet max, this tick: the bar's 100 %
        maxes = [cc.combat_dps("out", 60) for cc in self.engine.chars.values()]
        top = max(maxes) or 1.0
        # out bar scaled vs the fleet's loudest; the incoming bar vs a fixed
        # 500 dps ceiling (an incoming spike over that is a real emergency)
        row.cb_bar.setValue(int(min(1.0, dps_out / top) * 1000))
        row.cb_in_bar.setValue(int(min(1.0, dps_in / 500.0) * 1000))
        who, amt = c.combat_top("out", 60)
        who_in, amt_in = c.combat_top("in", 60)
        t_out = f"{who} ({amt:,})" if who else "—"
        t_in = f"{who_in}" if who_in else "—"
        fight = c.fight_summary()
        dealt = fmt_dmg(fight["out"])
        taken = fmt_dmg(fight["in"])
        row.cb_label.setText(
            f"→ {dps_out:,.0f} dps to {t_out} · ← {dps_in:,.0f} dps from {t_in}"
            f"\n⚔ dealt {dealt} · taken {taken}"
            f"  ({int(fight['seconds'])} s)")
        row.cb_label.setVisible(True)

    def _update_combat_strip(self):
        """The header strip: what the fleet is shooting and being shot by.

        Aggregated across every tracked pilot so one line can answer "are we
        in a fight, and who started it" without scanning twelve rows. Hidden
        entirely when no pilot has combat inside the window -- an empty strip
        reads more honestly than a zeroed gauge.
        """
        now = time.time()
        in_dps = out_dps = 0.0
        attackers: dict[str, int] = {}
        pvp = False
        for c in self.engine.chars.values():
            in_dps += c.combat_dps("in", 60)
            out_dps += c.combat_dps("out", 60)
            for ep, d, amt, who in c.combat_events:
                if d != "in" or now - ep > 60:
                    continue
                attackers[who] = attackers.get(who, 0) + amt
                if PLAYER_ATTACKER_RE.search(who):
                    pvp = True
        if in_dps < 1 and out_dps < 1:
            if self.combat_strip.isVisible():
                self.combat_strip.setVisible(False)
            return
        top = max(attackers.items(), key=lambda kv: kv[1]) if attackers \
            else ("", 0)
        text = (f"⚔ fleet combat — in {in_dps:.0f} dps · "
                f"out {out_dps:.0f} dps")
        if top[0]:
            text += f" — top {top[0]} ({top[1]:,})"
        self.combat_strip.setText(text)
        prop = "pvp" if pvp else "npc"
        self.combat_strip.setProperty("fired", "true" if pvp else "false")
        self.combat_strip.setToolTip(
            "Fleet-wide combat over the last 60 s, from every character's "
            "gamelog. " + ("PLAYER FIRE -- check the rows and the log. "
                           if pvp else "NPC damage only."))
        f = self.combat_strip.font()
        f.setBold(pvp)
        self.combat_strip.setFont(f)
        self.combat_strip.setVisible(True)

        # who fills up first at current mining rates?
        etas = [(c.eta_full_s(), c) for c in self.engine.chars.values()]
        etas = [(e, c) for e, c in etas if e is not None and e > 0]
        first_full = min(etas, key=lambda t: t[0]) if etas else None

        s = self.engine.stats
        dir_ok = self.engine.log_dir.is_dir()
        parts = []
        if first_full:
            parts.append(f"⏳ First hold full: {self.disp(first_full[1].name)} "
                         f"in ~{fmt_eta(first_full[0])}")
        parts += [f"{'Watching' if dir_ok else '⚠ MISSING FOLDER'}: "
                 f"{self.disp_path(self.engine.log_dir)}",
                 f"{len(self.engine.files)} log files · "
                 f"{s['lines']:,} lines · {s['mining_events']:,} mining · "
                 f"{s['compress_events']} compressions"]
        if s["unmatched_mining"]:
            parts.append(f"⚠ {s['unmatched_mining']} unrecognized mining "
                         f"lines - see debug.log")
        if not self.engine.chars:
            parts.append("No mining activity seen yet - characters appear "
                         "automatically once their gamelogs show mining.")
        self.status.setText("\n".join(parts))
        self.status.setStyleSheet(
            "color: #f0b232;" if (not dir_ok or s["unmatched_mining"])
            else "color: #949ba4;")


def set_app_user_model_id() -> None:
    """Give the process a stable taskbar identity. Without this Windows guesses
    it from whoever launched us, so a build relaunched by the updater lands
    under a different identity than one started from the Start menu - and in
    that state Win11 shows the static exe icon on the taskbar instead of the
    live gauge. Must run before any window is created."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            ctypes.c_wchar_p(APP_USER_MODEL_ID))
    except Exception as e:
        log.debug("set AppUserModelID failed: %s", e)


def main():
    try:
        verbose = json.loads((config_dir() / "settings.json").read_text(
            encoding="utf-8")).get("debug_verbose", False)
    except Exception:
        verbose = False
    setup_logging(verbose)
    log.info("=== Ore Hold Watcher starting (user=%s) ===", os.environ.get(
        "USERNAME") or os.environ.get("USER") or "?")
    log.info("config dir: %s", config_dir())
    sde_paths = sde_catalog_paths()
    log.info("SDE volume catalog path(s): %s",
             ", ".join(str(p) for p in sde_paths)
             if sde_paths else "none; using built-in volumes")
    set_app_user_model_id()   # stable taskbar identity, before any window

    # Single instance: a second copy shows a second tray icon and a second
    # window reading the same gamelogs, and the two fight over the ledger.
    # Whatever respawns us (a watchdog, a session that lost count), the
    # second copy must defer to the first and exit quietly. QLocalServer's
    # socket path follows each session's TMPDIR, so two launches from
    # different shells never saw each other's lock -- an flock on a fixed
    # path is the same for everyone.
    import fcntl
    lock_file = open("/tmp/ore-hold-watcher.lock", "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log.info("another instance is running - exiting")
        sys.exit(0)
    log.info("instance lock acquired")

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName(APP_NAME)
    app.setStyleSheet(DARK_QSS)
    w = MainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
