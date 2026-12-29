"""The updater moves only the listed names, and only to an address two services agree on."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "files" / "public_dns" / "public-dns-update.py"
spec = importlib.util.spec_from_file_location("public_dns_update", SCRIPT)
dns = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dns)

NOW, OLD, KEY = "8.8.4.4", "8.8.8.8", "test-key-value"
A, B = "a.example.org", "b.example.org"


class World:
    """Answers like the two address services and Cloudflare."""

    def __init__(self, records, trace=f"h=x\nip={NOW}\nts=1\n", plain=f"{NOW}\n", refuse=()):
        self.records, self.plain, self.trace, self.refuse, self.writes = records, plain, trace, refuse, []

    def fetch(self, host, method, path, headers=None, body=None):
        if host == "checkip.amazonaws.com":
            return 200, self.plain
        if host == "one.one.one.one":
            return 200, self.trace
        assert host == "api.cloudflare.com" and headers["Authorization"] == f"Bearer {KEY}"
        if method in self.refuse:
            return 403, json.dumps({"success": False, "errors": [{"code": 10000}]})
        if method == "PATCH":
            self.writes.append((path.rsplit("/", 1)[1], json.loads(body)))
            return 200, json.dumps({"success": True, "result": json.loads(body)})
        assert method == "GET"
        if path.startswith("/client/v4/zones?"):
            return 200, json.dumps({"success": True, "result": [{"id": "z1"}]})
        name = path.split("name=")[1]
        return 200, json.dumps({"success": True, "result": self.records.get(name, [])})


def record(ident, content, proxied=False):
    return [{"id": ident, "content": content, "proxied": proxied}]


@pytest.fixture
def run(monkeypatch, tmp_path):
    def go(world, *args, key=KEY, names=f"{A} {B}"):
        prom = tmp_path / "public_dns.prom"
        monkeypatch.setattr(dns, "fetch", world.fetch)
        for name, value in {"PUBLIC_DNS_ZONE": "example.org", "PUBLIC_DNS_NAMES": names,
                            "PUBLIC_DNS_PROM_FILE": str(prom), "CF_API_TOKEN": key}.items():
            monkeypatch.setenv(name, value)
        code = dns.main(list(args))
        return code, prom.read_text() if prom.exists() else ""
    return go


def test_only_the_name_that_is_wrong_is_changed(run):
    world = World({A: record("ra", OLD), B: record("rb", NOW)})
    code, text = run(world)
    assert code == 0 and world.writes == [("ra", {"content": NOW})]
    assert f'public_dns_record_ok{{name="{A}"}} 1' in text and "public_dns_update_ok 1" in text


def test_nothing_is_written_when_all_is_right(run):
    world = World({A: record("ra", NOW), B: record("rb", NOW)})
    run(world)
    assert world.writes == []


@pytest.mark.parametrize("answers", [
    {"plain": OLD}, {"plain": "192.168.1.1"}, {"trace": "ip=100.64.0.1\n", "plain": "100.64.0.1"},
    {"plain": "<html>login</html>"}, {"plain": ""}, {"trace": "ip=2001:db8::1\n"},
])
def test_a_doubtful_address_changes_nothing(run, answers):
    world = World({A: record("ra", OLD), B: record("rb", OLD)}, **answers)
    code, text = run(world)
    assert code == 0 and world.writes == [] and "public_dns_update_ok 0" in text


@pytest.mark.parametrize("found", [[], record("r1", OLD) + record("r2", OLD), record("r1", OLD, proxied=True)])
def test_a_missing_double_or_proxied_record_is_reported_and_left_alone(run, found):
    world = World({A: found, B: record("rb", OLD)})
    _, text = run(world)
    assert world.writes == [("rb", {"content": NOW})]
    assert f'public_dns_record_ok{{name="{A}"}} 0' in text and "public_dns_update_ok 0" in text


def test_a_refused_write_is_reported_without_the_key(run, capsys):
    _, text = run(World({A: record("ra", OLD), B: record("rb", NOW)}, refuse=("PATCH",)))
    assert f'public_dns_record_ok{{name="{A}"}} 0' in text
    out = capsys.readouterr()
    assert "refused PATCH with 403" in out.err and KEY not in out.err + out.out


def test_without_a_key_nothing_is_asked(run):
    world = World({A: record("ra", OLD)})
    code, text = run(world, key="")
    assert code == 0 and world.writes == [] and "public_dns_update_ok 0" in text


def test_dry_run_writes_neither_records_nor_metrics(run):
    world = World({A: record("ra", OLD), B: record("rb", NOW)})
    assert run(world, "--dry-run") == (0, "") and world.writes == []


def test_names_outside_the_zone_are_refused(run):
    assert run(World({}), names="a.example.org b.example.com")[0] == 2
