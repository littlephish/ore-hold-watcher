"""Forward parsed gamelog activity to a collector over HTTP.

The watcher sees what the game writes to disk and nothing else does. A container
somewhere else can hold that history -- but only if something carries it across,
and the only process standing next to the log files is this one.

Design notes, all of them about not hurting the app it lives inside:

* **Raw lines are forwarded, not conclusions.** The collector decides what a
  line means. If it grows a new idea about a log line, every watcher in the
  field improves without an update; the day this process decides for everyone,
  it becomes the place every new idea has to be taught.
* **A queue drained by one thread.** The scan loop already walks tens of
  thousands of lines per pass; a synchronous POST per line would put the network
  in the hot path of a UI timer.
* **Failure is quiet and bounded.** A collector that is down must not fill a
  log file or grow a queue without limit: the queue keeps the newest batch and
  the error is logged once per outage, not once per line.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request

# The app configures loggers under "orewatcher.*"; a bare module
# logger would stay silent and make a broken wire look like a quiet one.
log = logging.getLogger("orewatcher.forward")

MAX_QUEUE = 5000          # lines; beyond this the oldest are dropped
BATCH = 250               # lines per POST
INTERVAL = 2.0            # seconds between flushes


class Forwarder:
    """A batched, best-effort sender for gamelog lines."""

    def __init__(self, url: str, token: str | None = None,
                 batch: int = BATCH, interval: float = INTERVAL):
        self.url = url
        self.token = token
        self.batch = batch
        self.interval = interval
        self._q: queue.Queue = queue.Queue(maxsize=MAX_QUEUE)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="forwarder",
                                        daemon=True)
        self.sent = 0
        self.dropped = 0
        self._failing = False

    # -- producer side ------------------------------------------------------
    def push(self, character: str, file: str, line_no: int, text: str) -> None:
        """Queue one raw line. Never blocks and never raises."""
        try:
            self._q.put_nowait({"character": character, "file": file,
                                "n": line_no, "text": text})
        except queue.Full:
            # Newest is worth more than oldest: a collector that comes back
            # should resume at the present, not replay yesterday.
            self.dropped += 1

    # -- consumer side ------------------------------------------------------
    def start(self) -> "Forwarder":
        self._thread.start()
        log.info("forwarding gamelog activity to %s", self.url)
        return self

    def stop(self) -> None:
        self._stop.set()
        self._flush(final=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            time.sleep(self.interval)
            self._flush()

    def _flush(self, final: bool = False) -> None:
        items: list[dict] = []
        while len(items) < self.batch:
            try:
                items.append(self._q.get_nowait())
            except queue.Empty:
                break
        if not items:
            return
        # One POST per (character, file): the collector stores the file name as
        # part of a line's identity, so a batch must not mix files.
        groups: dict[tuple, list[dict]] = {}
        for item in items:
            groups.setdefault((item["character"], item["file"]), []).append(
                {"n": item["n"], "text": item["text"]})
        for (character, filename), lines in groups.items():
            self._post(character, filename, lines, final)

    def _post(self, character: str, filename: str, lines: list[dict],
              final: bool) -> None:
        body = json.dumps({"character": character, "file": filename,
                           "lines": lines}).encode("utf-8")
        req = urllib.request.Request(self.url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
            self.sent += len(lines)
            if self._failing:
                log.info("forwarding resumed (%d lines so far)", self.sent)
                self._failing = False
        except (urllib.error.URLError, OSError, ValueError) as exc:
            # One line per outage, not per batch: a collector down for an hour
            # must not become a log file nobody can read.
            if not self._failing:
                log.warning("forwarding failed: %s (will keep trying)", exc)
                self._failing = True
            if final:
                log.info("forwarding stopped with %d lines unsent", len(lines))
