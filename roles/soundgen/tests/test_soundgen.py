"""The model on llm1 is untrusted. These cover the two places its bytes come in:
the download, and the sounds that leave the sandbox. The sandbox itself can only
be tested on the host, which the role does with `make-sound --self-test`."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import sys
import types
import urllib.request
import wave
from pathlib import Path

import pytest
import yaml

ROLE = Path(__file__).resolve().parents[1]


def load(name):
    if name == "make_sound":
        pytest.importorskip("fcntl", reason="make-sound is Linux only")
    spec = importlib.util.spec_from_file_location(name, ROLE / "files" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch = load("fetch_model")


@pytest.fixture
def sound():
    return load("make_sound")


# The download


class FakeHub:
    def __init__(self, files):
        self.files, self.seen = files, []

    def open(self, request, timeout):
        self.seen.append(request)
        name = request.full_url.split("/resolve/")[1].split("/", 1)[1]
        return io.BytesIO(self.files[name])


def manifest_for(tmp_path, files, **changes):
    entries = []
    for name, data in files.items():
        entries.append({"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    m = {"repo": "maker/model", "revision": "a" * 40, "files": entries, **changes}
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(m))
    return path


def test_a_good_download_lands_in_the_offline_layout(tmp_path):
    files = {"model.safetensors": b"weights", "sub/config.json": b"{}"}
    fetch.main(manifest_for(tmp_path, files), tmp_path / "m", "tok", FakeHub(files))
    root = tmp_path / "m/hub/models--maker--model"
    assert (root / "snapshots" / ("a" * 40) / "sub/config.json").read_bytes() == b"{}"
    assert (root / "refs/main").read_text() == "a" * 40


@pytest.mark.parametrize("sent", [b"weightz", b"weights and more", b"short"])
def test_changed_bytes_are_refused_and_not_kept(tmp_path, sent):
    manifest = manifest_for(tmp_path, {"model.safetensors": b"weights"})
    with pytest.raises(fetch.Refused):
        fetch.main(manifest, tmp_path / "m", "", FakeHub({"model.safetensors": sent}))
    assert not [p for p in (tmp_path / "m").rglob("*") if p.is_file()]


def test_only_sha256_counts_as_a_checksum(tmp_path):
    entry = {"path": "a.json", "size": 6, "git_sha1": "ce013625030ba8dba906f756967f9e9ca394464a"}
    with pytest.raises(fetch.Refused, match="no checksum"):
        fetch.check_manifest({"repo": "maker/model", "revision": "a" * 40, "files": [entry]})
    fetch.check_manifest(json.loads((ROLE / "files" / "manifest.json").read_text()))


@pytest.mark.parametrize("name", ["model.ckpt", "model.pt", "model.bin", "run.py", "../out.json", "/etc/x.json"])
def test_risky_names_are_refused_before_any_download(tmp_path, name):
    hub = FakeHub({})
    with pytest.raises(fetch.Refused):
        fetch.main(manifest_for(tmp_path, {name: b"x"}), tmp_path / "m", "", hub)
    assert not hub.seen


@pytest.mark.parametrize("url,kept", [("https://huggingface.co/other", True), ("https://storage.example/x", False)])
def test_the_token_never_follows_a_redirect_off_the_hub(url, kept):
    request = urllib.request.Request("https://huggingface.co/a", headers={"Authorization": "Bearer tok"})
    new = fetch.DropTokenOnRedirect().redirect_request(request, None, 302, "", {}, url)
    assert new.has_header("Authorization") is kept


def test_a_redirect_to_plain_http_is_refused():
    with pytest.raises(fetch.Refused):
        fetch.DropTokenOnRedirect().redirect_request(urllib.request.Request("https://huggingface.co/a"), None, 302, "", {}, "http://x/y")


def test_the_real_manifest_is_fully_pinned():
    manifest = json.loads((ROLE / "files/manifest.json").read_text())
    fetch.check_manifest(manifest)
    assert {"model.safetensors", "model_config.json"} <= {f["path"] for f in manifest["files"]}


def test_every_locked_package_has_a_hash():
    lock = (ROLE / "files/uv.lock").read_text()
    files = re.findall(r"\{ url = [^}]*\}", lock)
    assert len(files) > 40
    assert all('hash = "sha256:' in f for f in files)


# What comes out of the sandbox


def wav(rate=44100, seconds=1.0, width=2, channels=2):
    f = io.BytesIO()
    with wave.open(f, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(b"\x01" * int(rate * seconds) * width * channels)
    return f.getvalue()


def test_a_sound_is_rebuilt_without_anything_hidden_after_it(sound):
    clean = wav()
    assert sound.rebuild_wav(clean + b"MZ hidden program", 1) == clean


@pytest.mark.parametrize("bad", [b"", b"MZ\x90\x00 not a sound", wav()[:60], wav(rate=8000), wav(width=1), wav(seconds=9)])
def test_anything_that_is_not_the_sound_asked_for_is_refused(sound, bad):
    with pytest.raises(sound.Refused):
        sound.rebuild_wav(bad, 1)


def test_links_planted_by_the_model_are_not_followed(sound, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("x")
    (tmp_path / "soft.wav").symlink_to(secret)
    os.link(secret, tmp_path / "hard.wav")
    with pytest.raises(OSError):
        sound.read_regular(tmp_path / "soft.wav", 100)
    with pytest.raises(sound.Refused):
        sound.read_regular(tmp_path / "hard.wav", 100)


def test_model_text_cannot_carry_terminal_codes(sound):
    assert "\x1b" not in sound.clean("\x1b[2Jhello\u202e")


def test_prompts_are_read(sound):
    got = sound.parse_prompts("step|2|soft ash\nwind|10|7|low wind | far away\n")
    assert [(s["name"], s["seconds"], s["seed"]) for s in got] == [("step", 2.0, 1), ("wind", 10.0, 7)]
    assert got[1]["prompt"] == "low wind | far away"


@pytest.mark.parametrize("line", ["", "a|2", "../a|2|x", "a|0|x", "a|999|x", "a|2|", "a|2|x\na|2|y", "a|nan|x"])
def test_bad_prompts_are_refused(sound, line):
    with pytest.raises(sound.Refused):
        sound.parse_prompts(line)


# The unit


@pytest.mark.parametrize(
    "line",
    [
        "PrivateNetwork=true",
        "RestrictAddressFamilies=AF_UNIX",
        "ProtectSystem=strict",
        "ProtectHome=true",
        "NoNewPrivileges=true",
        "CapabilityBoundingSet=",
        "User={{ soundgen_user }}",
    ],
)
def test_the_unit_keeps_its_locks(line):
    assert line in (ROLE / "templates/soundgen@.service.j2").read_text().splitlines()


def test_launcher_agrees_with_the_role(sound):
    """make-sound has the names written into it, so they must not be settings."""
    fixed = yaml.safe_load((ROLE / "vars" / "main.yml").read_text())
    settings = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert str(sound.JOBS) == f"{fixed['soundgen_state_dir']}/jobs"
    assert sound.USER == fixed["soundgen_user"]
    assert not fixed.keys() & settings.keys()


# The level of a finished sound


class Samples(list):
    """Just enough of a tensor for worker.level, so the tests need no torch."""

    def __abs__(self):
        return Samples(abs(x) for x in self)

    def __mul__(self, factor):
        return Samples(x * factor for x in self)

    def max(self):
        return max(self)


@pytest.mark.parametrize("loudest", [0.002, 0.5, 1.0, 7.0])
def test_loud_and_quiet_sounds_are_scaled_not_cut_off(loudest):
    before = Samples([0.0, loudest / 2, -loudest, loudest / 4])
    after, peak = load("worker").level(before)
    assert peak == loudest
    assert after == pytest.approx([0.0, 0.45, -0.9, 0.225])


def test_near_silence_is_not_blown_up_into_noise():
    quiet = Samples([0.0, 0.00005, -0.00005])
    assert load("worker").level(quiet)[0] == quiet


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_broken_samples_are_refused(bad):
    with pytest.raises(ValueError):
        load("worker").level(Samples([bad, bad]))


def test_the_first_math_call_is_small_and_comes_before_the_model(monkeypatch, tmp_path):
    calls = []

    class Model:
        @staticmethod
        def from_pretrained(*args, **kwargs):
            calls.append("load")

    fakes = {
        "soundfile": types.SimpleNamespace(),
        "torch": types.SimpleNamespace(
            set_num_threads=lambda n: calls.append("threads"),
            zeros=lambda n: n,
            cos=lambda n: calls.append(f"cos {n}"),
        ),
        "stable_audio_3": types.SimpleNamespace(StableAudioModel=Model),
    }
    for name, fake in fakes.items():
        monkeypatch.setitem(sys.modules, name, fake)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("SOUNDGEN_SOURCE", str(tmp_path))
    monkeypatch.setenv("SOUNDGEN_THREADS", "12")

    load("worker").make({"sounds": []}, tmp_path)

    assert calls == ["threads", "cos 8", "load"]
