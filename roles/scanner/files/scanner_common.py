"""What the three scans share: which findings are open, and the metrics about it.

Each scan keeps a ledger, known.json in its state directory. A finding is open
from the scan that first sees it until a scan that looked at the same place no
longer does. Open findings nobody accepted (see scan-review) are what Prometheus
alerts on, so an alert ends when the problem is gone or was accepted, and not
because a day has passed.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path

KINDS = {
    "nuclei": ("critical", "high", "medium", "low", "info", "unknown"),
    "nmap": ("device", "port"),
    "openvas": ("critical", "high", "medium", "low"),
}
# A finding not seen for this long is dropped, and with it that it was accepted.
FORGET_AFTER = 90 * 86400

HELP = {
    "success": "Whether the last scan was complete (1) or not (0).",
    "last_run_timestamp_seconds": "When the last scan ended.",
    "last_success_timestamp_seconds": "When the last complete scan ended, 0 for never.",
    "duration_seconds": "How long the last scan took.",
}


def write_atomic(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    temporary.replace(path)


def update_ledger(ledger: dict, found: dict[str, dict], covered: Callable[[str], bool], now: int) -> None:
    """Bring the ledger up to date with a complete scan.

    found maps a key to its kind and text. covered says whether this scan looked
    at the place a key is about: a laptop that was asleep has not been fixed.
    """
    for key, finding in found.items():
        entry = ledger.setdefault(key, {"first_seen": now, "accepted": False})
        entry.update(finding, last_seen=now, open=True)
    for key, entry in list(ledger.items()):
        # Ledgers from before 2026-12-25 only hold first results that were reviewed.
        entry.setdefault("accepted", True)
        if key not in found and covered(key):
            entry["open"] = False
        if now - entry["last_seen"] > FORGET_AFTER:
            del ledger[key]


def to_review(ledger: dict) -> dict[str, dict]:
    return {key: entry for key, entry in ledger.items() if entry.get("open") and not entry.get("accepted", True)}


class Store:
    """The state directory of one scan."""

    def __init__(self, scan: str, state_dir: Path) -> None:
        self.scan, self.dir = scan, state_dir
        self.ledger: dict = self._read("known.json")
        self.state: dict = self._read("state.json")
        if "gauges" not in self.state:
            self.state = {"gauges": {}}

    def _read(self, name: str) -> dict:
        path = self.dir / name
        return json.loads(path.read_text()) if path.exists() else {}

    def save_ledger(self) -> None:
        write_atomic(self.dir / "known.json", json.dumps(self.ledger, indent=1, sort_keys=True))

    def finish(self, metrics_file: str, started: int, success: bool, gauges: dict[str, dict[str, int] | int]) -> int:
        """Record how a run ended. Returns its exit code."""
        now = int(time.time())
        self.state["metrics_file"] = metrics_file
        self.state["gauges"].update(gauges, success=int(success), duration_seconds=now - started,
                                    last_run_timestamp_seconds=now)
        self.state["gauges"].setdefault("last_success_timestamp_seconds", 0)
        if success:
            self.state["gauges"]["last_success_timestamp_seconds"] = now
        write_atomic(self.dir / "state.json", json.dumps(self.state))
        self.write_metrics()
        print(json.dumps({"success": success, "seconds": now - started, "to_review": self.count()}))
        return 0 if success else 1

    def count(self) -> dict[str, int]:
        totals = dict.fromkeys(KINDS[self.scan], 0)
        for entry in to_review(self.ledger).values():
            totals[entry["kind"]] += 1
        return totals

    def write_metrics(self) -> None:
        """Counts only, never a finding: the list of weak spots stays on this host."""
        if "metrics_file" not in self.state:
            return
        lines = []
        for name, value in sorted(self.state["gauges"].items()):
            full = f"scanner_{self.scan}_{name}"
            lines += [f"# HELP {full} {HELP.get(name, name.replace('_', ' ').capitalize() + '.')}", f"# TYPE {full} gauge"]
            lines += [f"{full}{labels} {v}" for labels, v in sorted(value.items())] if isinstance(value, dict) else [
                f"{full} {value}"]
        lines += ["# HELP scanner_open_findings Findings that are still there and that nobody accepted.",
                  "# TYPE scanner_open_findings gauge"]
        lines += [f'scanner_open_findings{{scan="{self.scan}",kind="{k}"}} {n}' for k, n in self.count().items()]
        # The directory belongs to root, so this file is filled in place.
        Path(self.state["metrics_file"]).write_text("\n".join(lines) + "\n")
