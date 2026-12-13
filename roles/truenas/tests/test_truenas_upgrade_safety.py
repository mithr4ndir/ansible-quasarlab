"""What the truenas role must still do on the first boot of a new TrueNAS version.

Two defects found while preparing the 24.10 to 25.10 to 27 upgrade:

1. The watchdog POSTINIT entry ran /var/lib/ugreen-wdt/disable-wdt.py. /var is
   a per-boot-environment dataset (boot-pool/ROOT/<version>/var), and the
   systemd unit lives in /etc, which is per-BE as well. On the first boot of a
   new version both are missing, the POSTINIT entry fails, and the box resets
   at ~161s into every boot: the 2026-09-20 loop. The entry now carries the
   register write inline, so the config DB alone is enough. The inline code is
   run here against the same stub Super I/O as the real script.

2. TrueNAS 25.04 and later replaced the flat syslog fields with a
   `syslogservers` list. The old task sent the flat names unconditionally once
   they compared unequal, which they always do when the keys are absent.
"""

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from test_ugreen_watchdog import HARNESS, UNLOCK

ROLE = Path(__file__).resolve().parents[1]
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
COMMAND = DEFAULTS["truenas_wdt_postinit_command"]


def task(name):
    found = [t for t in TASKS if t.get("name") == name]
    assert len(found) == 1, f"expected one task named {name!r}, got {len(found)}"
    return found[0]


def render(expr, **variables):
    """Evaluate a role expression with Jinja plus Ansible's own filters."""
    from ansible.plugins.filter.core import FilterModule
    from jinja2 import Environment

    env = Environment()
    env.filters.update(FilterModule().filters())
    return env.from_string("{{ (" + expr + ") | to_json }}").render(**variables)


def render_template(template, **variables):
    """Render a whole task argument, braces included, as Ansible would."""
    from ansible.plugins.filter.core import FilterModule
    from jinja2 import Environment

    env = Environment()
    env.filters.update(FilterModule().filters())
    return env.from_string(template).render(**variables)


# ---------------------------------------------------------------------------
# 1. The inline watchdog command
# ---------------------------------------------------------------------------


def inline_code():
    argv = shlex.split(COMMAND)
    assert argv[:2] == ["python3", "-c"] and len(argv) == 3, argv
    return argv[2]


def run_inline(tmp_path, chip=0x8613, sticky=()):
    script = tmp_path / "inline.py"
    script.write_text(inline_code())
    src = (
        HARNESS.replace("CHIP", hex(chip))
        .replace("STICKY", repr(set(sticky)))
        .replace("SCRIPT_PATH", repr(str(script)))
    )
    p = subprocess.run([sys.executable, "-I", "-c", src], capture_output=True, text=True)
    report = json.loads(p.stderr[p.stderr.index("{") :])
    report["stdout"] = p.stdout
    return report


def test_the_command_survives_sh_c_unchanged():
    """Middleware runs `sh -c <command>`. Inside the double quotes sh would
    expand $ and backticks and eat backslashes, and a double quote would end
    the argument early. None may appear, and sh must hand Python exactly the
    code that is tested below."""
    code = inline_code()
    for ch in ['"', "$", "`", "\\", "\n"]:
        assert ch not in code, f"{ch!r} would be interpreted by sh"
    out = subprocess.run(
        ["sh", "-c", COMMAND.replace("python3 -c", "printf %s", 1)],
        capture_output=True, text=True, check=True,
    ).stdout
    assert out == code


def test_the_command_does_not_depend_on_any_file():
    assert "/var/lib" not in COMMAND
    assert DEFAULTS["truenas_wdt_script"] not in COMMAND


def test_inline_disarms_the_watchdog_on_the_expected_chip(tmp_path):
    r = run_inline(tmp_path)
    assert r["rc"] == 0, r
    assert r["regs"]["07:73"] == 0
    assert r["regs"]["07:74"] == 0
    assert r["unlock"] == UNLOCK
    assert all(ldn == 0x07 for ldn, _, _ in r["writes"]), r["writes"]
    assert "0xb4 -> 0x00" in r["stdout"], r["stdout"]


def test_inline_refuses_an_unexpected_chip(tmp_path):
    r = run_inline(tmp_path, chip=0x8728)
    assert r["rc"] != 0
    assert [w for w in r["writes"] if w[1] in (0x73, 0x74)] == [], r["writes"]
    assert r["regs"]["07:73"] == 0xB4
    assert "8613" in r["rc_raw"] and "8728" in r["rc_raw"], r["rc_raw"]


def test_inline_fails_loudly_when_the_register_will_not_clear(tmp_path):
    r = run_inline(tmp_path, sticky=[(0x07, 0x73)])
    assert r["rc"] != 0
    assert "FAIL" in r["rc_raw"].upper(), r["rc_raw"]


def test_inline_and_file_write_the_same_registers(tmp_path):
    """Same protocol as files/ugreen-wdt-disable.py, register for register."""
    from test_ugreen_watchdog import run as run_file

    assert run_inline(tmp_path)["writes"] == run_file()["writes"]


def test_the_entry_is_created_with_the_inline_command():
    t = task("Register the watchdog disable as a TrueNAS POSTINIT command")
    payload = t["ansible.builtin.command"]["argv"][-1]
    assert "'command': truenas_wdt_postinit_command" in payload
    assert "truenas_wdt_script" not in payload


def _entry(command, enabled=True, timeout=30, eid=2):
    return {"id": eid, "type": "COMMAND", "command": command, "when": "POSTINIT",
            "enabled": enabled, "timeout": timeout, "script": "", "comment": "x"}


def _identified(entries):
    template = task("Identify the POSTINIT entries that run the watchdog disable")[
        "ansible.builtin.set_fact"]["truenas_wdt_postinit"].strip()
    assert template.startswith("{{") and template.endswith("}}")
    out = render(
        template[2:-2],
        truenas_initscripts_raw={"stdout": json.dumps(entries)},
        truenas_wdt_postinit_command=COMMAND,
        truenas_wdt_script=DEFAULTS["truenas_wdt_script"],
    )
    return [e["id"] for e in json.loads(out)]


def test_the_legacy_entry_is_found_so_it_is_converted_not_duplicated():
    """The live NAS has entry 2 running the file. If identification only knew
    the new command, the create task would add a second entry beside it."""
    legacy = _entry(DEFAULTS["truenas_wdt_script"], eid=2)
    node = _entry("getent group node_exporter || true", eid=1)
    assert _identified([node, legacy]) == [2]
    assert _identified([node, _entry(COMMAND, eid=5)]) == [5]


def _converges(entry):
    t = task("Converge the watchdog POSTINIT entry to the inline command, enabled")
    conds = t["when"]
    variables = dict(
        truenas_wdt_disable_enabled=True,
        truenas_wdt_postinit=[entry],
        truenas_wdt_postinit_command=COMMAND,
        truenas_wdt_postinit_timeout=DEFAULTS["truenas_wdt_postinit_timeout"],
    )
    return all(json.loads(render(str(c), **variables)) for c in conds)


@pytest.mark.parametrize(
    "entry,expected",
    [
        (_entry("/var/lib/ugreen-wdt/disable-wdt.py"), True),
        (_entry(COMMAND, enabled=False), True),
        (_entry(COMMAND, timeout=10), True),
        (_entry(COMMAND), False),
    ],
    ids=["legacy-file-entry", "disabled", "wrong-timeout", "converged"],
)
def test_the_entry_converges_and_a_converged_run_changes_nothing(entry, expected):
    assert _converges(entry) is expected


# ---------------------------------------------------------------------------
# 2. Syslog across the 24.10 / 25.x shape change
# ---------------------------------------------------------------------------

FLAT = "Point syslog at the vector aggregator (TrueNAS 24.10, flat fields)"
LIST = "Point syslog at the vector aggregator (TrueNAS 25.04 and later, list)"
WANT = dict(truenas_syslog_server="192.168.1.232:5514", truenas_syslog_transport="TCP",
            truenas_syslog_level="F_NOTICE")


def fires(name, advanced):
    expr = task(name)["when"]
    return json.loads(render(expr, truenas_advanced=advanced, **WANT))


ADV_2410_OK = {"syslogserver": "192.168.1.232:5514", "syslog_transport": "TCP",
               "sysloglevel": "F_NOTICE", "fqdn_syslog": False}
ADV_25_OK = {"syslogservers": [{"host": "192.168.1.232:5514", "transport": "TCP",
                                "tls_certificate": None}],
             "sysloglevel": "F_NOTICE", "fqdn_syslog": False}


def test_24_10_converged_runs_nothing():
    assert fires(FLAT, ADV_2410_OK) is False
    assert fires(LIST, ADV_2410_OK) is False


def test_24_10_drift_uses_the_flat_task_only():
    adv = dict(ADV_2410_OK, syslogserver="")
    assert fires(FLAT, adv) is True
    assert fires(LIST, adv) is False


def test_25_converged_runs_nothing():
    """The defect: on 25.x the flat keys are absent, default('') never equals
    the target, and the old task sent rejected field names every hour."""
    assert fires(FLAT, ADV_25_OK) is False
    assert fires(LIST, ADV_25_OK) is False


@pytest.mark.parametrize(
    "servers,level",
    [
        ([], "F_NOTICE"),
        ([{"host": "10.0.0.9:514", "transport": "UDP", "tls_certificate": None}], "F_NOTICE"),
        ([{"host": "192.168.1.232:5514", "transport": "UDP", "tls_certificate": None}], "F_NOTICE"),
        (ADV_25_OK["syslogservers"] + [{"host": "x", "transport": "TCP", "tls_certificate": None}], "F_NOTICE"),
        (ADV_25_OK["syslogservers"], "F_INFO"),
    ],
    ids=["empty", "other-host", "udp", "extra-server", "level"],
)
def test_25_drift_uses_the_list_task_only(servers, level):
    adv = dict(ADV_25_OK, syslogservers=servers, sysloglevel=level)
    assert fires(LIST, adv) is True
    assert fires(FLAT, adv) is False


def test_the_25_payload_uses_the_list_shape():
    payload = task(LIST)["ansible.builtin.command"]["argv"][-1]
    rendered = json.loads(render_template(payload, **WANT))
    assert rendered == {
        "syslogservers": [{"host": "192.168.1.232:5514", "transport": "TCP"}],
        "sysloglevel": "F_NOTICE",
    }
