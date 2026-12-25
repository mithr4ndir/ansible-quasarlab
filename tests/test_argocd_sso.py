"""Argo CD behind authentik: group and second factor, and the local admin stays.

Rehearsed on 2026-12-24 with Argo CD 3.6.6 and authentik 2026.11.1 on a copy: a
member with a passkey becomes admin. Password only, a recovery link and an account
outside the group are refused. The local admin works with authentik stopped.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import jinja2
import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles/k8s/argocd"
DEFAULTS = yaml.safe_load((REPO / "group_vars/all/main.yml").read_text())
SSO = {t["name"]: t for t in yaml.safe_load((ROLE / "tasks/sso.yml").read_text())}
CM = SSO["Offer the authentik login in Argo CD"]
RBAC = SSO["Give the authentik admin group the Argo CD admin role"]


class Tagged(yaml.SafeLoader):
    """Keeps authentik's !Find, !KeyOf and !Env as (tag, value)."""


def _tag(loader, suffix, node):
    kinds = {yaml.ScalarNode: loader.construct_scalar, yaml.SequenceNode: loader.construct_sequence}
    return (suffix, kinds[type(node)](node))


Tagged.add_multi_constructor("!", _tag)
ENTRIES = yaml.load((REPO / "roles/authentik/templates/quasarlab-sso.yaml.j2").read_text(), Tagged)["entries"]


def entry(id_: str) -> dict:
    (found,) = [e for e in ENTRIES if e.get("id") == id_]
    return found


def data(task: dict) -> dict:
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    raw = task["kubernetes.core.k8s"]["definition"]["data"]
    return {k: env.from_string(v).render(**DEFAULTS) for k, v in raw.items()}


def test_group_and_second_factor_are_both_required():
    assert entry("argocd-app")["attrs"]["policy_engine_mode"] == "all"
    bound = [e for e in ENTRIES if e["model"].endswith("policybinding")
             and e["identifiers"]["target"] == ("KeyOf", "argocd-app")]
    group, factor = bound
    assert group["identifiers"]["group"] == ("KeyOf", "argocd-admins")
    assert factor["identifiers"]["policy"] == ("KeyOf", "used-second-factor")
    assert factor["attrs"] == {"enabled": True, "failure_result": False}


def test_both_sides_name_the_same_client_and_address():
    provider = entry("argocd-provider")["attrs"]
    oidc = yaml.safe_load(data(CM)["oidc.config"])
    assert oidc["clientID"] == provider["client_id"]
    assert provider["redirect_uris"] == [
        {"matching_mode": "strict", "url": data(CM)["url"] + "/auth/callback"}]
    slug = entry("argocd-app")["identifiers"]["slug"]
    assert oidc["issuer"] == f"https://auth.herro.me/application/o/{slug}/"


def test_groups_reach_argocd():
    """Without them a member logs in and may do nothing."""
    provider = entry("argocd-provider")["attrs"]
    assert provider["include_claims_in_id_token"] is True
    assert any("scope-profile" in str(m) for m in provider["property_mappings"])
    assert "profile" in yaml.safe_load(data(CM)["oidc.config"])["requestedScopes"]


def test_a_client_without_a_secret_uses_pkce():
    provider = entry("argocd-provider")["attrs"]
    assert provider["client_type"] == "public" and "client_secret" not in provider
    assert provider["grant_types"] == ["authorization_code"]
    assert yaml.safe_load(data(CM)["oidc.config"])["enablePKCEAuthentication"] is True


def test_only_the_admin_group_gets_rights():
    rbac = data(RBAC)
    assert rbac["policy.default"] == ""
    assert rbac["scopes"] == "[groups]"
    name = entry("argocd-admins")["identifiers"]["name"]
    assert rbac["policy.csv"].split("\n") == [f"g, {name}, role:admin", ""] or \
        rbac["policy.csv"] == f"g, {name}, role:admin"


def test_local_admin_is_never_switched_off():
    for task in SSO.values():
        assert not any(k.startswith(("admin.", "accounts.")) for k in task["kubernetes.core.k8s"]["definition"].get("data", {}))


def test_switch_removes_only_the_login():
    off = SSO["Take the authentik login out of Argo CD"]
    assert off["kubernetes.core.k8s"]["definition"]["data"] == {"oidc.config": None}
    assert off["when"] == f"not ({CM['when']})"


def test_runs_after_the_install_and_with_the_role_tag():
    tasks = yaml.safe_load((ROLE / "tasks/main.yml").read_text())
    where = [i for i, t in enumerate(tasks) if t.get("ansible.builtin.import_tasks") == "sso.yml"]
    install = [t["name"] for t in tasks].index("Install Argo CD HA manifests")
    assert len(where) == 1 and where[0] > install


def test_name_is_lan_only_and_resolves_to_the_proxy():
    npm = yaml.safe_load((REPO / "roles/npm_access_log/defaults/main.yml").read_text())
    assert "argocd.herro.me" in npm["npm_access_log_lan_only_hosts"]
    dns = yaml.safe_load((REPO / "roles/opnsense/defaults/main.yml").read_text())["opnsense_unbound_host_overrides"]
    assert [d["value"] for d in dns if d["hostname"] == "argocd"] == ["192.168.1.150"]


def test_pods_are_replaced_when_the_login_settings_change():
    """A pod started without oidc.config never trusts authentik's certificate: login loop on 2026-12-25."""
    names = list(SSO)
    restart = "Replace the argocd-server pods when the login settings change"
    assert names.index(restart) > names.index("Offer the authentik login in Argo CD")
    assert names.index(restart) > names.index("Take the authentik login out of Argo CD")
    assert "when" not in SSO[restart], "switching off must count as a change too"
    args = SSO[restart]["kubernetes.core.k8s"]
    assert (args["kind"], args["name"]) == ("Deployment", "argocd-server")
    (value,) = args["definition"]["spec"]["template"]["metadata"]["annotations"].values()
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.filters["hash"] = lambda s, kind: hashlib.new(kind, s.encode()).hexdigest()

    def rendered(result: dict) -> str:
        return env.from_string(value).render(**{CM["register"]: result})

    on = {"changed": False, "result": {"data": {"oidc.config": "a"}}}
    other = {"changed": True, "result": {"data": {"oidc.config": "b"}}}
    off = {"changed": False, "skipped": True}
    assert len({rendered(on), rendered(other), rendered(off)}) == 3
