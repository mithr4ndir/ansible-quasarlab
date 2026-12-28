"""pfsense-syslog-heal: restart pfSense syslogd only when LogSourceSilent fires.

The script is driven end to end with a fake curl that answers by URL, a fake
logger and a fake secret cache library, so every branch runs the real bash.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest
import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

ROLE = Path(__file__).resolve().parents[1]
REPO = ROLE.parents[1]
SCRIPT = ROLE / "files" / "pfsense-syslog-heal.sh"
SERVICES_FIXTURE = ROLE / "tests" / "fixtures" / "pfsense-status-services-2.8.1.json"
KEY = "SUPERSECRETKEY123"

ALERT = {
    "labels": {"alertname": "LogSourceSilent", "log_source": "pfsense", "host": "core.home.arpa", "severity": "warning"},
    "status": {"state": "active", "silencedBy": [], "inhibitedBy": []},
}
RESTART_OK = {"code": 200, "status": "ok", "data": {"id": 5, "name": "syslogd", "enabled": True, "status": True}}


class Rig:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.bindir = tmp_path / "bin"
        self.bindir.mkdir()
        self.calls = tmp_path / "curl-calls"
        self.state = tmp_path / "state"
        self.lib = tmp_path / "op-secret-cache.sh"
        self.answers: dict[str, tuple[str, int]] = {}
        self.set_cache(True)
        (self.bindir / "logger").write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{tmp_path}/logger"\n')
        (self.bindir / "logger").chmod(0o755)

    def set_cache(self, ok: bool) -> None:
        if ok:
            self.lib.write_text(
                f'cached_op_read() {{ echo "$1 $2" >> "{self.tmp}/cache-reads"; '
                '[[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]] || { echo token-leaked >&2; return 9; }; '
                f'printf "%s" "{KEY}"; }}\n'
            )
        else:
            self.lib.write_text(f'cached_op_read() {{ echo "$1 $2" >> "{self.tmp}/cache-reads"; return 1; }}\n')

    def answer(self, url_suffix: str, body: object, rc: int = 0) -> None:
        self.answers[url_suffix] = (body if isinstance(body, str) else json.dumps(body), rc)

    def _write_curl(self) -> None:
        # Each call: one JSON line with argv and the header file contents.
        cases = []
        for suffix, (body, rc) in self.answers.items():
            body_file = self.tmp / f"body-{len(cases)}"
            body_file.write_text(body)
            cases.append(f'  *"{suffix}") cat "{body_file}"; exit {rc};;')
        script = (
            "#!/bin/bash\n"
            'hdr=""\n'
            'for a in "$@"; do [[ "$a" == @* ]] && hdr=$(cat "${a#@}"); done\n'
            f'python3 -c \'import json,sys; print(json.dumps({{"args": sys.argv[2:], "header": sys.argv[1]}}))\' "$hdr" "$@" >> "{self.calls}"\n'
            'url="${!#}"\n'
            'case "$url" in\n' + "\n".join(cases) + '\n  *) echo "unexpected url $url" >&2; exit 7;;\nesac\n'
        )
        curl = self.bindir / "curl"
        curl.write_text(script)
        curl.chmod(0o755)

    def run(self, **env_over: str) -> subprocess.CompletedProcess:
        self._write_curl()
        env = {
            "PATH": f"{self.bindir}:{os.environ['PATH']}",
            "OP_SERVICE_ACCOUNT_TOKEN": "must-be-unset-by-the-script",
            "PSH_ALERTMANAGER_URL": "http://192.168.1.233:9093",
            "PSH_OP_CACHE_LIB": str(self.lib),
            "PSH_PFSENSE_CA": "/etc/pfsense-syslog-heal/pfsense-webconfigurator.pem",
            "PSH_PFSENSE_API_NAME": "pfSense-6472a30d900a2",
            "PSH_PFSENSE_API_ADDRESS": "192.168.1.1",
            "PSH_STATE_DIR": str(self.state),
            "PSH_COOLDOWN_SECS": "1800",
        }
        env.update(env_over)
        return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)

    def curl_calls(self) -> list[dict]:
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def pf_calls(self) -> list[dict]:
        return [c for c in self.curl_calls() if any("pfSense-6472a30d900a2/api" in a for a in c["args"])]

    def log(self) -> str:
        p = self.tmp / "logger"
        return p.read_text() if p.exists() else ""

    def cache_reads(self) -> str:
        p = self.tmp / "cache-reads"
        return p.read_text() if p.exists() else ""


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    r = Rig(tmp_path)
    r.answer("/api/v2/alerts", [ALERT])
    r.answer("/api/v2/status/services", SERVICES_FIXTURE.read_text())
    r.answer("/api/v2/status/service", RESTART_OK)
    return r


def test_no_alert_does_nothing_and_reads_no_secret(rig):
    rig.answer("/api/v2/alerts", [])
    result = rig.run()
    assert result.returncode == 0, result.stderr
    assert rig.pf_calls() == []
    assert rig.cache_reads() == ""
    assert not (rig.state / "last-restart").exists()


def test_alertmanager_query_asks_only_for_live_unsilenced_pfsense_alerts(rig):
    rig.answer("/api/v2/alerts", [])
    rig.run()
    (am,) = rig.curl_calls()
    args = am["args"]
    for wanted in ("active=true", "silenced=false", "inhibited=false",
                   'filter=alertname="LogSourceSilent"', 'filter=log_source="pfsense"'):
        assert wanted in args
    assert args[-1] == "http://192.168.1.233:9093/api/v2/alerts"
    assert am["header"] == ""


def test_firing_alert_restarts_syslogd_by_looked_up_id(rig):
    services = json.loads(SERVICES_FIXTURE.read_text())
    for s in services["data"]:  # prove the id is looked up, not hard coded to 5
        if s["name"] == "syslogd":
            s["id"] = 42
    rig.answer("/api/v2/status/services", services)
    before = int(time.time())
    result = rig.run()
    assert result.returncode == 0, result.stderr + rig.log()
    listing, restart = rig.pf_calls()
    assert listing["args"][-1] == "https://pfSense-6472a30d900a2/api/v2/status/services"
    assert restart["args"][-1] == "https://pfSense-6472a30d900a2/api/v2/status/service"
    assert "POST" in restart["args"]
    assert '{"id":42,"action":"restart"}' in restart["args"]
    assert "restarted pfSense syslogd (service id 42)" in rig.log()
    assert int((rig.state / "last-restart").read_text()) >= before


def test_key_stays_off_command_lines_and_tls_is_pinned(rig):
    result = rig.run()
    assert result.returncode == 0
    assert "pfsense_api_key op://Infrastructure/pfSense API/password" in rig.cache_reads()
    for call in rig.pf_calls():
        args = call["args"]
        assert KEY not in "\n".join(args)
        assert call["header"] == f"X-API-Key: {KEY}"
        assert "--cacert" in args and "/etc/pfsense-syslog-heal/pfsense-webconfigurator.pem" in args
        assert "--resolve" in args and "pfSense-6472a30d900a2:443:192.168.1.1" in args
        assert not {"-k", "--insecure"} & set(args)
        header_path = next(a[1:] for a in args if a.startswith("@"))
        assert not Path(header_path).exists()
    assert KEY not in result.stdout + result.stderr + rig.log()


def test_token_is_unset_so_the_cache_cannot_call_op(rig):
    # The fake cache fails with "token-leaked" if OP_SERVICE_ACCOUNT_TOKEN survives.
    result = rig.run()
    assert result.returncode == 0
    assert "token-leaked" not in result.stderr


def test_cooldown_blocks_a_second_restart(rig):
    rig.state.mkdir()
    (rig.state / "last-restart").write_text(str(int(time.time()) - 60))
    result = rig.run()
    assert result.returncode == 0
    assert rig.pf_calls() == []
    assert rig.cache_reads() == ""
    assert "cooldown" in rig.log()


def test_expired_cooldown_restarts_again(rig):
    rig.state.mkdir()
    (rig.state / "last-restart").write_text(str(int(time.time()) - 1801))
    result = rig.run()
    assert result.returncode == 0
    assert len(rig.pf_calls()) == 2


def test_garbage_stamp_does_not_block_forever(rig):
    rig.state.mkdir()
    (rig.state / "last-restart").write_text("not-a-number")
    assert rig.run().returncode == 0
    assert len(rig.pf_calls()) == 2


@pytest.mark.parametrize(
    "alerts",
    [
        [dict(ALERT, labels=dict(ALERT["labels"], log_source="truenas"))],
        [dict(ALERT, labels=dict(ALERT["labels"], alertname="SomethingElse"))],
        [dict(ALERT, status={"state": "suppressed"})],
    ],
    ids=["other-source", "other-alert", "suppressed"],
)
def test_only_an_active_pfsense_logsourcesilent_counts(rig, alerts):
    # Even if Alertmanager ignored the filters, the script re-checks.
    rig.answer("/api/v2/alerts", alerts)
    assert rig.run().returncode == 0
    assert rig.pf_calls() == []


@pytest.mark.parametrize("body,rc", [("", 22), ("<html>", 0), ('{"not":"a list"}', 0)])
def test_alertmanager_failure_is_an_error_and_touches_nothing(rig, body, rc):
    rig.answer("/api/v2/alerts", body, rc)
    result = rig.run()
    assert result.returncode == 1
    assert rig.pf_calls() == []
    assert rig.cache_reads() == ""


def test_missing_cache_is_an_error_without_api_calls(rig):
    rig.set_cache(False)
    result = rig.run()
    assert result.returncode == 1
    assert rig.pf_calls() == []
    assert "secret cache" in rig.log()


def test_syslogd_missing_from_services_means_no_restart_post(rig):
    services = json.loads(SERVICES_FIXTURE.read_text())
    services["data"] = [s for s in services["data"] if s["name"] != "syslogd"]
    rig.answer("/api/v2/status/services", services)
    result = rig.run()
    assert result.returncode == 1
    assert len(rig.pf_calls()) == 1
    # The attempt still counts toward the cooldown (sshguard).
    assert (rig.state / "last-restart").exists()


def test_restart_not_reporting_running_is_an_error(rig):
    rig.answer("/api/v2/status/service", {"code": 200, "data": {"id": 5, "name": "syslogd", "status": False}})
    result = rig.run()
    assert result.returncode == 1
    assert "did not report running" in rig.log()


def test_api_auth_failure_is_an_error_and_starts_the_cooldown(rig):
    rig.answer("/api/v2/status/services", '{"code":401}', 22)
    result = rig.run()
    assert result.returncode == 1
    assert (rig.state / "last-restart").exists()
    second = rig.run()
    assert second.returncode == 0
    assert len(rig.pf_calls()) == 1


@pytest.mark.parametrize(
    "var,value",
    [
        ("PSH_COOLDOWN_SECS", "10; rm -rf /"),
        ("PSH_ALERTMANAGER_URL", "http://x/$(id)"),
        ("PSH_ALERTMANAGER_URL", "file:///etc/passwd"),
    ],
)
def test_bad_settings_are_rejected_before_any_request(rig, var, value):
    result = rig.run(**{var: value})
    assert result.returncode == 2
    assert rig.curl_calls() == []


def test_script_never_enables_xtrace_and_parses():
    text = SCRIPT.read_text()
    assert not re.search(r"^\s*set\s+-[a-z]*x", text, re.M)
    assert "unset OP_SERVICE_ACCOUNT_TOKEN" in text
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


# ---------------------------------------------------------------------------
# Role wiring
# ---------------------------------------------------------------------------


def _values() -> dict:
    values = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    group_all = yaml.safe_load((REPO / "group_vars" / "all" / "main.yml").read_text())
    values["alertmanager_url"] = group_all["alertmanager_url"]
    values.update(ansible_user="ladino", ansible_managed="managed",
                  ansible_automation_repo_path="/var/lib/ansible-quasarlab/repo")
    return values


def _render(name: str) -> str:
    env = Environment(loader=FileSystemLoader(str(ROLE / "templates")), undefined=StrictUndefined)
    return env.get_template(name).render(**_values())


def test_service_unit_runs_as_cache_owner_without_a_token_and_is_bounded():
    unit = _render("pfsense-syslog-heal.service.j2")
    assert "User=ladino" in unit
    assert "OP_SERVICE_ACCOUNT_TOKEN" not in unit.split("[Service]")[1].replace(
        "No OP_SERVICE_ACCOUNT_TOKEN is set", "")
    assert re.search(r"^TimeoutStartSec=\d+$", unit, re.M)
    assert "PSH_ALERTMANAGER_URL=http://192.168.1.233:9093" in unit
    assert "PSH_OP_CACHE_LIB=/var/lib/ansible-quasarlab/repo/scripts/lib/op-secret-cache.sh" in unit
    assert "PSH_PFSENSE_API_NAME=pfSense-6472a30d900a2" in unit
    assert "StateDirectory=pfsense-syslog-heal" in unit


def test_timer_interval_is_shorter_than_the_cooldown():
    timer = _render("pfsense-syslog-heal.timer.j2")
    assert "OnUnitActiveSec=5min" in timer
    assert _values()["cmd_center_pfsense_syslog_heal_cooldown_secs"] > 5 * 60


def test_disabled_everywhere_since_the_router_is_opnsense():
    assert _values()["cmd_center_pfsense_syslog_heal_enabled"] is False
    hv = yaml.safe_load((REPO / "host_vars" / "command-center1" / "vars.yml").read_text())
    assert hv["cmd_center_pfsense_syslog_heal_enabled"] is False
    assert hv["node_exporter_software_versions_pfsense_enabled"] is True
    assert hv["node_exporter_software_versions_router_api"] == "opnsense"


def test_pinned_certificate_source_exists_and_matches_api_name():
    tasks = yaml.safe_load((ROLE / "tasks" / "pfsense_syslog_heal.yml").read_text())
    pin = next(t for t in tasks if t["name"] == "Pin the pfSense webConfigurator certificate")
    src = pin["ansible.builtin.copy"]["src"].replace("{{ role_path }}", str(ROLE))
    pem = Path(src).resolve()
    assert pem.is_file()
    out = subprocess.run(["openssl", "x509", "-in", str(pem), "-noout", "-ext", "subjectAltName"],
                         capture_output=True, text=True, check=True).stdout
    assert f"DNS:{_values()['cmd_center_pfsense_syslog_heal_api_name']}" in out


def test_main_imports_the_tasks_behind_the_gate():
    main = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
    entry = next(t for t in main if t.get("ansible.builtin.import_tasks") == "pfsense_syslog_heal.yml")
    assert entry["when"] == "cmd_center_pfsense_syslog_heal_enabled | bool"


# ---------------------------------------------------------------------------
# Check mode: the template tasks write nothing under --check, and the systemd
# module fails on a missing unit even in check mode, so the enable task and the
# restart handler are skipped exactly when --check meets a host without the
# unit. The when lists go through Ansible's own evaluator.
# ---------------------------------------------------------------------------

EVALUATE_WHEN = r"""
import json, sys
from ansible.parsing.dataloader import DataLoader
from ansible.playbook.conditional import Conditional
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar
init_plugin_loader()
data = json.load(sys.stdin)
cond = Conditional(loader=DataLoader())
cond.when = data["when"]
print(json.dumps(cond.evaluate_conditional(Templar(loader=DataLoader()), data["vars"])))
"""
STAT = "Check whether the pfsense-syslog-heal timer unit is installed"
NOTE = "Note that check mode cannot enable a timer it has not written"
ENABLE = "Enable and start pfsense-syslog-heal timer"
HANDLER = "Restart pfsense-syslog-heal timer"


def _evaluate_when(when, variables: dict, tmp_path: Path) -> bool:
    import sys

    (tmp_path / "ansible.cfg").write_text("[defaults]\n")
    proc = subprocess.run(
        [sys.executable, "-c", EVALUATE_WHEN],
        input=json.dumps({"when": when if isinstance(when, list) else [when], "vars": variables}),
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
             "ANSIBLE_CONFIG": str(tmp_path / "ansible.cfg"),
             "ANSIBLE_LOCAL_TEMP": str(tmp_path / "ansible-tmp")},
        capture_output=True, text=True, check=False, cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _heal_tasks() -> list[dict]:
    return yaml.safe_load((ROLE / "tasks" / "pfsense_syslog_heal.yml").read_text())


def _task(name: str) -> dict:
    return next(t for t in _heal_tasks() if t["name"] == name)


def _handler() -> dict:
    handlers = yaml.safe_load((ROLE / "handlers" / "main.yml").read_text())
    return next(h for h in handlers if h["name"] == HANDLER)


# (check mode, unit on disk, enable and handler run, debug note runs)
CHECK_CASES = [
    pytest.param(True, False, False, True, id="check-fresh-host"),
    pytest.param(True, True, True, False, id="check-installed"),
    pytest.param(False, False, True, False, id="apply-fresh-host"),
    pytest.param(False, True, True, False, id="apply-installed"),
]


@pytest.mark.parametrize("check_mode,exists,expect_enable,expect_note", CHECK_CASES)
def test_enable_and_handler_skip_only_in_check_mode_without_the_unit(
    check_mode, exists, expect_enable, expect_note, tmp_path
):
    register = _task(STAT)["register"]
    variables = {"ansible_check_mode": check_mode, register: {"stat": {"exists": exists}}}
    assert _evaluate_when(_task(ENABLE)["when"], variables, tmp_path) is expect_enable
    assert _evaluate_when(_handler()["when"], variables, tmp_path) is expect_enable
    assert _evaluate_when(_task(NOTE)["when"], variables, tmp_path) is expect_note


@pytest.mark.parametrize("check_mode", [True, False])
def test_handler_still_runs_if_the_stat_never_registered(check_mode, tmp_path):
    # e.g. a later task in the role notifies it under a tag that skipped the stat.
    assert _evaluate_when(_handler()["when"], {"ansible_check_mode": check_mode}, tmp_path) is True


def test_stat_reads_the_timer_path_before_the_enable_and_runs_under_check():
    names = [t["name"] for t in _heal_tasks()]
    assert names.index("Deploy pfsense-syslog-heal systemd units") < names.index(STAT) < names.index(ENABLE)
    stat = _task(STAT)
    assert stat["ansible.builtin.stat"]["path"] == "/etc/systemd/system/pfsense-syslog-heal.timer"
    assert stat.get("check_mode") is not True  # stat must really run under --check
    # The writing tasks must keep honouring --check.
    for t in _heal_tasks():
        if any(k in t for k in ("ansible.builtin.copy", "ansible.builtin.template", "ansible.builtin.file")):
            assert "check_mode" not in t, t["name"]
    for t in (stat, _task(NOTE), _task(ENABLE)):
        assert "pfsense_syslog_heal" in t["tags"]


# --- Retirement at the OPNsense cut-over -------------------------------------

def _main_tasks():
    return yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())


def test_heal_is_removed_when_turned_off():
    tasks = {t.get("ansible.builtin.import_tasks"): t for t in _main_tasks()}
    assert tasks["pfsense_syslog_heal.yml"]["when"] == "cmd_center_pfsense_syslog_heal_enabled | bool"
    assert tasks["pfsense_syslog_heal_absent.yml"]["when"] == "not (cmd_center_pfsense_syslog_heal_enabled | bool)"


def test_removal_covers_everything_the_install_writes():
    install = (ROLE / "tasks" / "pfsense_syslog_heal.yml").read_text()
    absent = yaml.safe_load((ROLE / "tasks" / "pfsense_syslog_heal_absent.yml").read_text())
    removed = next(t for t in absent if t.get("ansible.builtin.file", {}).get("state") == "absent")["loop"]
    written = set(re.findall(r"^\s+(?:dest|path): (/[^\s{]+)", install, re.M))
    written |= {f"/etc/systemd/system/{u}" for u in ("pfsense-syslog-heal.service", "pfsense-syslog-heal.timer")}
    unit = (ROLE / "templates" / "pfsense-syslog-heal.service.j2").read_text()
    written.add("/var/lib/" + re.search(r"^StateDirectory=(\S+)$", unit, re.M).group(1))
    # A file inside a removed directory is covered by that directory.
    uncovered = {w for w in written if not any(w == r or w.startswith(r + "/") for r in removed)}
    assert not uncovered, uncovered
    stop = next(t for t in absent if t.get("ansible.builtin.systemd", {}).get("state") == "stopped")
    assert stop["ansible.builtin.systemd"]["enabled"] is False
