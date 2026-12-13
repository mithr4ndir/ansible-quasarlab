"""The Vector role drops an apt.vector.dev index that apt will not replace.

On 2026-12-13 the 20:15 run failed on every Linux host with "no installation
candidate" for vector=0.63.0-1, although apt.vector.dev serves 0.63.0-1. Every
host had cached a Release dated 2026-12-04. The repo was then republished as
a vector-only index dated 2026-11-30 that adds 0.62 and 0.63. apt treats a
Release older than the cached one as a replay and keeps the cached one, with
no error and no warning, so the hosts were stuck at 0.61 for good.

The fixtures are real `apt-cache madison vector` output: the stale one from the
npm host on 2026-12-13, the fresh one from `apt-get update` into an empty lists
directory the same day.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.playbook.conditional import Conditional
from ansible.template import Templar

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "monitoring" / "vector"
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
FIXTURES = REPO / "tests" / "fixtures" / "vector_madison"
STALE = (FIXTURES / "stale-2026-12-04-index.txt").read_text()
FRESH = (FIXTURES / "fresh-2026-11-30-index.txt").read_text()


def task(name_part: str) -> tuple[int, dict]:
    hits = [(i, t) for i, t in enumerate(TASKS) if name_part in t.get("name", "")]
    assert len(hits) == 1, f"expected one task named like {name_part!r}, got {len(hits)}"
    return hits[0]


def purges(madison_stdout: str, version: str) -> bool:
    """Evaluate the drop task's `when` the way Ansible does in production."""
    vars_ = dict(DEFAULTS, vector_version=version,
                 vector_madison={"stdout": madison_stdout})
    loader = DataLoader()
    cond = Conditional(loader=loader)
    _, drop = task("Drop the stale apt.vector.dev index")
    cond.when = drop["when"] if isinstance(drop["when"], list) else [drop["when"]]
    return cond.evaluate_conditional(Templar(loader=loader, variables=vars_), vars_)


def test_fixtures_show_the_failure():
    assert "0.63.0-1" not in STALE and "0.61.0-1" in STALE
    assert "0.63.0-1" in FRESH


def test_stale_index_is_dropped_for_the_pinned_version():
    assert purges(STALE, DEFAULTS["vector_version"]) is True


def test_fresh_index_is_left_alone():
    assert purges(FRESH, DEFAULTS["vector_version"]) is False


@pytest.mark.parametrize(("version", "expected"), [
    ("0.61.0-1", False),   # in the stale index: nothing to fix
    ("0.56.0-1", False),
    ("0.63.0-1", True),
    ("0.6", True),         # a prefix of a listed version is not that version
    ("0.61.0-", True),
    ("0.61.0.1", True),    # regex_escape: '.' must not match any character
])
def test_match_is_the_whole_version_column(version, expected):
    assert purges(STALE, version) is expected


def test_drop_covers_only_vector_lists_and_runs_before_install():
    madison_at, madison = task("cached apt index offers the pinned Vector version")
    find_at, find = task("Find the cached apt.vector.dev index files")
    drop_at, _ = task("Drop the stale apt.vector.dev index")
    install_at, install = next((i, t) for i, t in enumerate(TASKS) if t.get("name") == "Install Vector")
    assert madison_at < find_at < drop_at < install_at
    assert madison["check_mode"] is False and madison["changed_when"] is False
    f = find["ansible.builtin.find"]
    assert f["paths"] == "/var/lib/apt/lists" and f["patterns"] == "apt.vector.dev_*"
    assert f.get("recurse", False) is False, "never touch lists/partial or other repos"
    assert find["when"] == task("Drop the stale apt.vector.dev index")[1]["when"]
    # The install must refresh the cache after the drop, or the drop does nothing.
    assert install["ansible.builtin.apt"]["update_cache"] is True
