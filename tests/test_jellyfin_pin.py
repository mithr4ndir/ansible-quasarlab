"""A fleet dist-upgrade must not move Jellyfin off its pinned version.

On 2026-12-12 an unpinned dist-upgrade took Jellyfin from 10.11.11 to 12.4,
which turned legacy authorization off and broke Jellyseerr's library sync.

These tests run the real apt resolver against a throwaway repository and dpkg
status file, so they exercise the rendered pin rather than its wording.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

ROLE = Path(__file__).resolve().parents[1] / "roles" / "jellyfin"
CORE = ("jellyfin", "jellyfin-server", "jellyfin-web")

needs_apt = pytest.mark.skipif(
    not (shutil.which("apt-get") and shutil.which("dpkg")), reason="needs apt"
)


def render_pin() -> str:
    defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    template = (ROLE / "templates/jellyfin-apt-preferences.j2").read_text()
    return jinja2.Template(template, undefined=jinja2.StrictUndefined).render(defaults) + "\n"


def release(version: str, ffmpeg: str, ffmpeg_version: str, installed: bool = False) -> str:
    """Package stanzas shaped like a Jellyfin release."""
    status = "Status: install ok installed\n" if installed else ""
    filename = "" if installed else "Filename: ./x.deb\nSize: 1\nSHA256: " + "0" * 64 + "\n"

    def stanza(name: str, ver: str, depends: str = "") -> str:
        return (
            f"Package: {name}\n{status}Version: {ver}\nArchitecture: all\n"
            f"Maintainer: test\nDescription: test\n{depends}{filename}\n"
        )

    return (
        stanza("jellyfin", version, f"Depends: jellyfin-server, jellyfin-web, {ffmpeg}\n")
        + stanza("jellyfin-server", version)
        + stanza("jellyfin-web", version)
        + stanza(ffmpeg, ffmpeg_version)
    )


def simulate(tmp_path: Path, command: list[str], installed: str, available: str, pin: str) -> str:
    repo = tmp_path / "repo"
    for d in (repo, tmp_path / "lists/partial", tmp_path / "cache/archives/partial"):
        d.mkdir(parents=True)
    (repo / "Packages").write_text(available)
    (tmp_path / "sources.list").write_text(f"deb [trusted=yes] file:{repo} ./\n")
    (tmp_path / "status").write_text(installed)
    (tmp_path / "preferences").write_text(pin)
    (tmp_path / "empty").mkdir()
    opts = {
        "Dir::State::lists": tmp_path / "lists",
        "Dir::State::status": tmp_path / "status",
        "Dir::State::extended_states": tmp_path / "extended_states",
        "Dir::Cache": tmp_path / "cache",
        "Dir::Etc::sourcelist": tmp_path / "sources.list",
        "Dir::Etc::sourceparts": tmp_path / "empty",
        "Dir::Etc::preferences": tmp_path / "preferences",
        "Dir::Etc::preferencesparts": tmp_path / "empty",
        "APT::Sandbox::User": "",
        "Debug::NoLocking": "1",
    }
    args = [a for k, v in opts.items() for a in ("-o", f"{k}={v}")]
    subprocess.run(["apt-get", *args, "update"], check=True, capture_output=True, text=True)
    return subprocess.run(
        ["apt-get", *args, "-s", *command], check=True, capture_output=True, text=True
    ).stdout


def changes(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.startswith(("Inst ", "Remv "))]


CURRENT = ("12.4+ubu2404", "jellyfin-ffmpeg8", "8.1.3-2-noble")
NEWER = {
    "next major": ("13.0+ubu2404", "jellyfin-ffmpeg9", "9.0.1-1-noble"),
    "next minor": ("12.5+ubu2404", "jellyfin-ffmpeg8", "8.2.0-1-noble"),
}


@needs_apt
@pytest.mark.parametrize("newer", NEWER.values(), ids=NEWER.keys())
def test_dist_upgrade_leaves_the_pinned_release_alone(tmp_path, newer):
    installed = release(*CURRENT, installed=True)
    available = release(*CURRENT) + release(*newer)

    unpinned = simulate(tmp_path / "a", ["dist-upgrade"], installed, available, "")
    assert any(newer[0] in line for line in changes(unpinned)), (
        "without the pin this must upgrade, or the test proves nothing"
    )

    pinned = simulate(tmp_path / "b", ["dist-upgrade"], installed, available, render_pin())
    assert changes(pinned) == []


@needs_apt
def test_pin_holds_after_the_repo_drops_the_pinned_release(tmp_path):
    out = simulate(
        tmp_path,
        ["dist-upgrade"],
        release(*CURRENT, installed=True),
        release(*NEWER["next major"]),
        render_pin(),
    )
    assert changes(out) == []


@needs_apt
def test_fresh_install_gets_the_pinned_release(tmp_path):
    available = release(*CURRENT) + release(*NEWER["next major"])
    out = changes(simulate(tmp_path, ["install", "jellyfin"], "", available, render_pin()))
    for name in CORE:
        assert any(line.startswith(f"Inst {name} (12.4+ubu2404 ") for line in out), out
    assert any(line.startswith("Inst jellyfin-ffmpeg8 (8.1.3-2-noble ") for line in out), out


def test_pin_is_written_before_jellyfin_is_installed():
    names = [t.get("name") for t in yaml.safe_load((ROLE / "tasks/main.yml").read_text())]
    assert names.index("Pin Jellyfin to the tested version") < names.index("Install Jellyfin")
