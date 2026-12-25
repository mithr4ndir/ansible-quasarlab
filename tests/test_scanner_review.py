"""An alert about a finding ends when it is fixed or accepted, and at no other time."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

FILES = Path(__file__).resolve().parents[1] / "roles/scanner/files"
sys.path.insert(0, str(FILES))
import scanner_common as common  # noqa: E402

spec = importlib.util.spec_from_file_location("scan_review", FILES / "scan-review.py")
review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(review)

DAY = 86400
HOLE = {"hole": {"kind": "high", "text": "A hole at https://a.example"}}


def after(ledger: dict, found: dict, covered: bool = True, now: int = DAY) -> int:
    common.update_ledger(ledger, found, lambda key: covered, now)
    return len(common.to_review(ledger))


def test_a_finding_stays_open_for_as_long_as_it_is_there():
    ledger: dict = {}
    assert [after(ledger, HOLE, now=day * DAY) for day in range(1, 200)] == [1] * 199


def test_a_fixed_finding_closes_by_itself_and_opens_again_when_it_is_back():
    ledger: dict = {}
    assert (after(ledger, HOLE), after(ledger, {}), after(ledger, HOLE)) == (1, 0, 1)


def test_a_place_that_was_not_looked_at_is_not_fixed():
    ledger: dict = {}
    after(ledger, HOLE)
    assert after(ledger, {}, covered=False) == 1


def test_an_accepted_finding_stays_quiet_after_it_was_away():
    ledger: dict = {}
    after(ledger, HOLE)
    ledger["hole"]["accepted"] = True
    assert (after(ledger, HOLE), after(ledger, {}), after(ledger, HOLE)) == (0, 0, 0)


def test_what_was_away_for_three_months_has_to_be_accepted_again():
    ledger: dict = {}
    after(ledger, HOLE)
    ledger["hole"]["accepted"] = True
    after(ledger, {}, now=DAY + common.FORGET_AFTER + 1)
    assert ledger == {}
    assert after(ledger, HOLE, now=DAY + common.FORGET_AFTER + 2) == 1


def test_a_ledger_from_before_reviews_counts_as_accepted():
    ledger = {"hole": {"first_seen": 1, "last_seen": 1, "severity": "high"}}
    assert after(ledger, {**HOLE, "new": {"kind": "low", "text": "x"}}) == 1
    assert "new" in common.to_review(ledger)


@pytest.fixture
def root(tmp_path):
    for scan in common.KINDS:
        (tmp_path / scan).mkdir()
    for scan, key, kind, text in (("nuclei", "hole", "high", "A hole"), ("nmap", "device|aa", "device", "192.0.2.7 aa"),
                                  ("nmap", "port|aa|22/tcp", "port", "22/tcp on\x1b[2J 192.0.2.7")):
        store = common.Store(scan, tmp_path / scan)
        store.ledger[key] = {"first_seen": DAY, "last_seen": DAY, "accepted": False, "open": True, "kind": kind, "text": text}
        store.save_ledger()
        store.finish(str(tmp_path / f"{scan}.prom"), 0, True, {})
    return tmp_path


def open_count(root: Path, scan: str) -> int:
    return sum(int(line.rsplit(" ", 1)[1]) for line in (root / f"{scan}.prom").read_text().splitlines()
               if line.startswith("scanner_open_findings{"))


def ids(capsys) -> dict[str, str]:
    return {line.split(None, 4)[4]: line.split()[0] for line in capsys.readouterr().out.splitlines()
            if re.match(r"[0-9a-f]{8} ", line)}


def test_accepting_changes_the_metric_at_once_and_can_be_undone(root, capsys):
    capsys.readouterr()
    review.main([], root)
    hole = ids(capsys)["A hole"]
    assert review.main(["accept", hole], root) == 0
    assert (open_count(root, "nuclei"), open_count(root, "nmap")) == (0, 2)
    capsys.readouterr()
    review.main(["accepted"], root)
    assert ids(capsys) == {"A hole": hole}
    assert review.main(["undo", hole], root) == 0
    assert open_count(root, "nuclei") == 1


def test_accept_all_takes_one_scan(root):
    assert review.main(["accept", "--all", "nmap"], root) == 0
    assert (open_count(root, "nuclei"), open_count(root, "nmap")) == (1, 0)


def test_accepting_a_device_takes_its_ports_along(root, capsys):
    capsys.readouterr()
    review.main([], root)
    assert review.main(["accept", ids(capsys)["192.0.2.7 aa"]], root) == 0
    assert (open_count(root, "nuclei"), open_count(root, "nmap")) == (1, 0)


def test_a_wrong_id_and_a_missing_one_are_errors(root, capsys):
    assert review.main(["accept", "00000000"], root) == 1
    with pytest.raises(SystemExit):
        review.main(["accept"], root)
    assert (open_count(root, "nuclei"), open_count(root, "nmap")) == (1, 2)


def test_a_device_cannot_drive_the_terminal(root, capsys):
    capsys.readouterr()
    review.main([], root)
    assert "\x1b" not in capsys.readouterr().out


def test_metrics_do_not_name_a_finding(root):
    for scan in ("nuclei", "nmap"):
        text = (root / f"{scan}.prom").read_text()
        assert "hole" not in text and "192.0.2" not in text
