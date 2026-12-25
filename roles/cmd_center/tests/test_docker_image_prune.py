"""Tests for files/docker-image-prune: what it removes, and what it must not."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml
from jinja2 import Environment, StrictUndefined

ROLE = Path(__file__).resolve().parents[1]
REPO = ROLE.parents[1]
DAY = 86400
NOW = 1_800_000_000.0


def load():
    loader = importlib.machinery.SourceFileLoader("docker_image_prune", str(ROLE / "files/docker-image-prune"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


prune = load()


def image(iid, tags=(), digests=()):
    return {"Id": iid, "RepoTags": list(tags), "RepoDigests": list(digests)}


IMAGES = {i["Id"]: i for i in (
    image("sha256:untagged"),
    image("sha256:pulled", ["golang:1.25"], ["golang@sha256:1"]),
    image("sha256:local", ["lab-scout:dev"]),
    image("sha256:localreg", ["localhost:5000/x:1"], ["localhost:5000/x@sha256:2"]),
    image("sha256:kept", ["ghcr.io/gitleaks/gitleaks:v8"], ["ghcr.io/gitleaks/gitleaks@sha256:3"]),
    image("sha256:used", ["postgres:16"], ["postgres@sha256:4"]),
)}


def run_plan(state, used=("sha256:used",)):
    return prune.plan(IMAGES, set(used), state, NOW, 7, 30, ["ghcr.io/gitleaks/gitleaks:*"])


def seen(days):
    return {i: NOW - days * DAY for i in IMAGES}


def test_first_sight_removes_nothing():
    remove, _, state = run_plan({})
    assert remove == []
    assert state == {"sha256:untagged": NOW, "sha256:pulled": NOW}


@pytest.mark.parametrize("days,expected", [
    (6.9, []),
    (7, ["sha256:untagged"]),
    (29.9, ["sha256:untagged"]),
    (30, ["sha256:untagged", "sha256:pulled"]),
    (4000, ["sha256:untagged", "sha256:pulled"]),
])
def test_ages(days, expected):
    assert run_plan(seen(days))[0] == expected


def test_only_copies_are_reported_not_removed():
    assert run_plan(seen(4000))[1] == ["lab-scout:dev", "localhost:5000/x:1"]


def test_use_resets_the_age():
    state = run_plan(seen(4000), used=("sha256:pulled",))[2]
    assert "sha256:pulled" not in state


def test_clock_going_backwards_does_not_age_an_image():
    remove, _, state = run_plan({"sha256:pulled": NOW + 900 * DAY})
    assert "sha256:pulled" not in remove and state["sha256:pulled"] == NOW


@pytest.mark.parametrize("text", ["", "{", "[]", '{"a": null}', "3"])
def test_unreadable_state_starts_over(tmp_path, text):
    path = tmp_path / "state.json"
    path.write_text(text)
    assert prune.load_state(path) == {}


class FakeDocker:
    def __init__(self, tag_ids=None, refuse=()):
        self.calls, self.tag_ids, self.refuse = [], tag_ids or {}, refuse

    def __call__(self, *args):
        self.calls.append(args)
        if args[:3] == ("image", "inspect", "--format"):
            return self.tag_ids[args[4]] + "\n"
        if args[:2] == ("image", "rm") and args[2] in self.refuse:
            raise subprocess.CalledProcessError(1, "docker", stderr="image is being used by running container")
        return ""


def test_a_tag_that_moved_is_left_alone(monkeypatch):
    fake = FakeDocker({"a:1": "sha256:old", "a:latest": "sha256:new"})
    monkeypatch.setattr(prune, "docker", fake)
    assert prune.remove_image("sha256:old", ["a:1", "a:latest"])
    assert [c for c in fake.calls if c[1] == "rm"] == [("image", "rm", "a:1")]


def test_a_refusal_is_not_forced_or_fatal(monkeypatch, capsys):
    fake = FakeDocker(refuse=("sha256:x",))
    monkeypatch.setattr(prune, "docker", fake)
    assert prune.remove_image("sha256:x", []) is False
    assert "being used" in capsys.readouterr().out
    assert not any(a in ("-f", "--force") for c in fake.calls for a in c)


def _main(monkeypatch, tmp_path, *extra):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({i: 0 for i in IMAGES}))
    gone = []
    monkeypatch.setattr(prune, "load_images", lambda: IMAGES)
    monkeypatch.setattr(prune, "used_images", lambda: {"sha256:used"})
    monkeypatch.setattr(prune, "remove_image", lambda iid, tags: gone.append(iid) or True)
    assert prune.main(["--state", str(state), *extra]) == 0
    return gone, json.loads(state.read_text())


def test_dry_run_changes_nothing(monkeypatch, tmp_path):
    gone, state = _main(monkeypatch, tmp_path, "--dry-run")
    assert gone == [] and len(state) == len(IMAGES)


def test_real_run_removes_what_is_due(monkeypatch, tmp_path):
    # Without --keep the gitleaks image is just another pulled one.
    assert _main(monkeypatch, tmp_path)[0] == ["sha256:untagged", "sha256:pulled", "sha256:kept"]


def test_rendered_unit_passes_the_defaults_and_is_bounded():
    defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    env = Environment(undefined=StrictUndefined, trim_blocks=True, keep_trailing_newline=True)
    unit = env.from_string((ROLE / "templates/docker-image-prune.service.j2").read_text()).render(defaults)
    lines = unit.splitlines()
    args = shlex.split(next(x for x in lines if x.startswith("ExecStart=")).split("=", 1)[1])
    assert args[args.index("--untagged-days") + 1] == "7"
    assert args[args.index("--tagged-days") + 1] == "30"
    assert args[args.index("--keep") + 1] == "ghcr.io/gitleaks/gitleaks:*"
    assert "StateDirectory=docker-image-prune" in lines and "TimeoutStartSec=1800" in lines


def test_a_failed_run_can_raise_servicedown():
    host = yaml.safe_load((REPO / "host_vars/command-center1/vars.yml").read_text())
    assert host["cmd_center_docker_prune_enabled"] is True
    assert "docker-image-prune.service" in host["node_exporter_systemd_units"]
