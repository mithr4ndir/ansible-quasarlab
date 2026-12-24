"""tank/media refquota (tasks/media_quota.yml).

Rendered with Ansible's own Templar and Conditional from the real task file,
against a pool.dataset.query answer shaped like the live one of 2026-12-18
(refquota 7 TiB set LOCAL, used 4378344370176).
"""

import json
import pathlib

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.playbook.conditional import Conditional
from ansible.template import Templar

ROLE = pathlib.Path(__file__).resolve().parents[1]
TASKS = yaml.safe_load((ROLE / "tasks" / "media_quota.yml").read_text())
MAIN = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
D = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())

TIB = 2**40
GIB = 2**30


def task(name):
    found = [t for t in TASKS if t.get("name") == name]
    assert len(found) == 1, name
    return found[0]


def render(expr, v):
    return Templar(loader=DataLoader(), variables=v).template(expr)


def evaluate(when, v, check_mode=False):
    v = dict(v, ansible_check_mode=check_mode)
    c = Conditional(loader=DataLoader())
    c.when = when if isinstance(when, list) else [when]
    return c.evaluate_conditional(Templar(loader=DataLoader(), variables=v), v)


def row(refquota=7696581394432, used=4378344370176, typ="FILESYSTEM"):
    rq = ({"parsed": None, "rawvalue": "0", "value": None, "source": "DEFAULT"} if refquota is None
          else {"parsed": refquota, "rawvalue": str(refquota), "value": "x", "source": "LOCAL"})
    return {"id": "tank/media", "type": typ, "refquota": rq,
            "used": {"parsed": used, "rawvalue": str(used), "value": "x", "source": "NONE"}}


def variables(rows, **over):
    v = dict(D, **over)
    v["truenas_media_raw"] = {"stdout": json.dumps(rows)}
    expr = task("Work out the media refquota state")["ansible.builtin.set_fact"]["truenas_media_state"]
    v["truenas_media_state"] = render(expr, v)
    return v


def assert_passes(v):
    return all(evaluate(c, v) for c in task("Assert the media refquota is safe to apply")["ansible.builtin.assert"]["that"])


SET = task("Set the media refquota")


def test_default_is_5_5_tib_with_200_gib_floor():
    assert D["truenas_media_refquota"] == int(5.5 * TIB)
    assert D["truenas_media_refquota_min_headroom"] == 200 * GIB
    assert D["truenas_media_dataset"] == "tank/media"


def test_live_7_tib_is_lowered():
    v = variables([row()])
    assert v["truenas_media_state"]["refquota"] == 7696581394432
    assert assert_passes(v)
    assert evaluate(SET["when"], v)
    payload = json.loads(render(SET["ansible.builtin.command"]["argv"][4], v))
    assert payload == {"refquota": 6047313952768}
    assert render(SET["ansible.builtin.command"]["argv"][3], v) == "tank/media"


def test_converged_reports_no_change():
    v = variables([row(refquota=6047313952768)])
    assert assert_passes(v)
    assert not evaluate(SET["when"], v)


def test_unset_refquota_is_set():
    v = variables([row(refquota=None)])
    assert v["truenas_media_state"]["refquota"] == 0
    assert evaluate(SET["when"], v)


def test_check_mode_never_writes():
    assert not evaluate(SET["when"], variables([row()]), check_mode=True)


def test_refuses_when_headroom_below_floor():
    # used just over 5.5 TiB - 200 GiB: setting the quota would leave < 200 GiB.
    v = variables([row(used=int(5.5 * TIB) - 200 * GIB + 1)])
    assert not assert_passes(v)


def test_accepts_exactly_at_floor():
    assert assert_passes(variables([row(used=int(5.5 * TIB) - 200 * GIB)]))


def test_refuses_when_used_over_target():
    assert not assert_passes(variables([row(used=6 * TIB)]))


def test_refuses_missing_dataset_and_zvol():
    assert not assert_passes(variables([]))
    assert not assert_passes(variables([row(typ="VOLUME")]))


def test_main_includes_it_behind_the_flag():
    inc = [t for t in MAIN if t.get("ansible.builtin.include_tasks") == "media_quota.yml"]
    assert len(inc) == 1
    assert inc[0]["when"] == "truenas_media_refquota_enabled | bool"
    assert D["truenas_media_refquota_enabled"] is True


def test_reads_never_change_and_run_in_check_mode():
    t = task("Read the media dataset")
    assert t["changed_when"] is False and t["check_mode"] is False
