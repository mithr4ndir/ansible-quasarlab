"""Work out which playbooks a set of changed files affects.

Reads a checkout, never runs Ansible: resolving the real inventory would reach
the Proxmox API and the vault for every merge.

The answer errs towards running too much. A match that is only a guess (an
encrypted file, a changed inventory) is marked uncertain, so the caller can run
an automatic playbook on it without telling a person to run a manual one.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import yaml

IGNORED_TOP = {".github", ".ansible", "docs", "tests", "workstation"}
VAR_SUFFIXES = {".yml", ".yaml"}
# Settings of the runs themselves: the next run picks them up.
RUN_SETTINGS = {"ansible.cfg", "requirements.yml", "inventory.proxmox.yml"}
RUN_SETTING_DIRS = {"callback_plugins", "inventory_plugins"}
ROLE_KEYS = {"include_role", "import_role", "ansible.builtin.include_role", "ansible.builtin.import_role"}
FILE_KEYS = {
    prefix + key
    for prefix in ("", "ansible.builtin.")
    for key in ("include_tasks", "import_tasks", "import_playbook", "include_vars")
}
# "{{ role_path }}/../other_role/files/x": one file of another role, not all of it.
SIBLING_FILE = re.compile(
    r"\.\./([\w-]+(?:/[\w-]+)*?/(?:files|defaults|templates|tasks|vars|library)/[\w./-]*\w)"
)


class _Loader(yaml.SafeLoader):
    """SafeLoader that keeps unknown tags such as !vault as plain text."""


_Loader.add_multi_constructor(
    "", lambda loader, _suffix, node: getattr(node, "value", "") if isinstance(node, yaml.ScalarNode) else ""
)


def load_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_Loader)  # noqa: S506  # nosec B506 (a SafeLoader)


@dataclass
class Match:
    reason: str
    certain: bool = True


@dataclass
class Playbook:
    name: str
    files: set[str] = field(default_factory=set)
    roles: set[str] = field(default_factory=set)
    hosts: list[str] = field(default_factory=list)
    any_role: bool = False
    text: str = ""


def _walk(node: Any) -> Iterable[tuple[str, Any]]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key), value
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _is_noise(path: str) -> bool:
    parts = path.split("/")
    return path.endswith(".md") or parts[0] in IGNORED_TOP or "tests" in parts or "__pycache__" in parts


class Repo:
    """The playbooks of one checkout and everything each of them uses."""

    def __init__(self, root: Path, groups: dict[str, set[str]], manual_parts: dict[str, dict[str, Any]] | None = None):
        """manual_parts takes roles out of a playbook and lists them as one of their own.

        {"x.yml": {"name": "x-cluster", "roles": ["k8s/cni"]}} makes a change to
        that role affect "x-cluster" and no longer "x.yml".
        """
        self.root = root
        self.groups = groups
        self.all_hosts = set().union(*groups.values()) if groups else set()
        self._role_cache: dict[str, tuple[set[str], set[str], bool, str]] = {}
        self._left_out: set[str] = set()
        self.playbooks: dict[str, Playbook] = {}
        for path in sorted((root / "playbooks").glob("*.yml")):
            part = (manual_parts or {}).get(path.name)
            self._left_out = set(part["roles"]) if part else set()
            playbook = self.playbooks[path.name] = self._load(path.name)
            if part:
                self._left_out = set()
                separate = self.playbooks[part["name"]] = Playbook(part["name"], hosts=list(playbook.hosts))
                for role in part["roles"]:
                    self._add_role(role, separate)

    # --- what a playbook uses --------------------------------------------------
    def _read(self, rel: str) -> str:
        try:
            return (self.root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _scan(self, rel: str, playbook: Playbook) -> None:
        """Add one playbook or task file, and all it includes."""
        rel = posixpath.normpath(rel)
        if rel in playbook.files or not (self.root / rel).is_file():
            return
        playbook.files.add(rel)
        text = self._read(rel)
        playbook.text += text
        try:
            data = load_yaml(text)
        except yaml.YAMLError:
            return
        for play in data if isinstance(data, list) else []:
            if isinstance(play, dict) and "hosts" in play:
                hosts = play["hosts"]
                playbook.hosts.append(":".join(hosts) if isinstance(hosts, list) else str(hosts))
        for key, value in _walk(data):
            if key in ROLE_KEYS and isinstance(value, dict):
                self._add_role(str(value.get("name") or value.get("role") or ""), playbook)
            elif key == "roles" and isinstance(value, list):
                for role in value:
                    name = (role.get("role") or role.get("name")) if isinstance(role, dict) else role
                    self._add_role(str(name), playbook)
            elif key in FILE_KEYS:
                target = value.get("file", "") if isinstance(value, dict) else str(value)
                self._scan(posixpath.join(posixpath.dirname(rel), target), playbook)
            elif key == "vars_files" and isinstance(value, list):
                for item in value:
                    path = posixpath.normpath(posixpath.join(posixpath.dirname(rel), str(item)))
                    playbook.files.add(path)

    def _add_role(self, name: str, playbook: Playbook) -> None:
        if "{{" in name:
            playbook.any_role = True
            return
        if not name or name in playbook.roles or name in self._left_out:
            return
        playbook.roles.add(name)
        roles, files, any_role, text = self._role(name)
        playbook.files |= files
        playbook.any_role |= any_role
        playbook.text += text
        for other in roles:
            self._add_role(other, playbook)

    def _role(self, name: str) -> tuple[set[str], set[str], bool, str]:
        if name in self._role_cache:
            return self._role_cache[name]
        base = self.root / "roles" / name
        used, files, any_role, texts = set(), set(), False, []
        for path in sorted(base.rglob("*")) if base.is_dir() else []:
            rel = path.relative_to(self.root).as_posix()
            if not path.is_file() or _is_noise(rel):
                continue
            text = self._read(rel)
            texts.append(text)
            for match in SIBLING_FILE.findall(text):
                files.add(posixpath.normpath(f"roles/{name}/../{match}"))
            if path.suffix not in VAR_SUFFIXES:
                continue
            try:
                data = load_yaml(text)
            except yaml.YAMLError:
                continue
            for key, value in _walk(data):
                found = []
                if key in ROLE_KEYS and isinstance(value, dict):
                    found = [value.get("name") or value.get("role")]
                elif key == "dependencies" and "/meta/" in rel and isinstance(value, list):
                    found = [d.get("role") or d.get("name") if isinstance(d, dict) else d for d in value]
                for role in filter(None, found):
                    any_role |= "{{" in str(role)
                    used.add(str(role))
        self._role_cache[name] = (used, files, any_role, "\n".join(texts))
        return self._role_cache[name]

    def _load(self, name: str) -> Playbook:
        playbook = Playbook(name)
        self._scan(f"playbooks/{name}", playbook)
        return playbook

    # --- which hosts it reaches ------------------------------------------------
    def hosts_of(self, playbook: Playbook) -> set[str]:
        reached: set[str] = set()
        for pattern in playbook.hosts:
            if "{{" in pattern:
                return set(self.all_hosts)
            include: set[str] = set()
            for token in filter(None, re.split(r"[:,]", pattern)):
                name = token.lstrip("!&")
                hosts = self.all_hosts if name == "all" else self.groups.get(name, {name})
                if token.startswith("!"):
                    include -= hosts
                elif token.startswith("&"):
                    include &= hosts
                else:
                    include |= hosts
            reached |= include
        return reached

    # --- changed variables -----------------------------------------------------
    def _var_scope(self, path: str) -> set[str] | None:
        """Hosts a variable file applies to, or None when Ansible never loads it by itself."""
        parts = path.split("/")
        if parts[0] not in ("group_vars", "host_vars") or len(parts) < 2:
            return None
        name = parts[1].rsplit(".", 1)[0] if len(parts) == 2 else parts[1]
        if parts[0] == "host_vars":
            return {name}
        if name == "all":
            return set(self.all_hosts)
        return self.groups.get(name)

    def _spread(self, keys: set[str]) -> set[str]:
        """Add variables whose value is built from a changed one."""
        definitions: dict[str, str] = {}
        for top in ("group_vars", "host_vars"):
            for path in sorted((self.root / top).rglob("*.y*ml")):
                try:
                    data = load_yaml(path.read_text(encoding="utf-8", errors="replace"))
                except (yaml.YAMLError, OSError):
                    continue
                if isinstance(data, dict):
                    for key, value in data.items():
                        definitions[str(key)] = definitions.get(str(key), "") + str(value)
        keys = set(keys)
        while True:
            more = {k for k, text in definitions.items() if k not in keys and _mentions(text, keys)}
            if not more:
                return keys
            keys |= more

    # --- the answer --------------------------------------------------------------
    def affected(self, changed: Iterable[str], changed_vars: Callable[[str], set[str] | None]) -> dict[str, Match]:
        """Map playbook name to why it is affected.

        changed_vars(path) gives the top level keys that differ, or None when the
        file cannot be compared (encrypted or not YAML).
        """
        result: dict[str, Match] = {}

        def add(name: str, reason: str, certain: bool = True) -> None:
            if name not in result or (certain and not result[name].certain):
                result[name] = Match(reason, certain)

        for path in sorted(self._with_script_users(p for p in changed if not _is_noise(p))):
            top = path.split("/")[0]
            for name, playbook in self.playbooks.items():
                if path in playbook.files:
                    add(name, path)
            if top == "roles":
                for name, playbook in self.playbooks.items():
                    if playbook.any_role or any(path.startswith(f"roles/{r}/") for r in playbook.roles):
                        add(name, path)
            elif top in ("group_vars", "host_vars"):
                self._add_var_users(path, changed_vars(path), add)
            elif path == "inventory.static.ini":
                for name in self.playbooks:
                    add(name, path, certain=False)
            elif top != "playbooks" and path not in RUN_SETTINGS and top not in RUN_SETTING_DIRS:
                base = re.compile(rf"(?<![\w.-]){re.escape(posixpath.basename(path))}(?![\w-])")
                for name, playbook in self.playbooks.items():
                    if base.search(playbook.text):
                        # A guess: comments and error messages name scripts too.
                        add(name, path, certain=False)
        return result

    def _add_var_users(self, path: str, keys: set[str] | None, add: Callable[..., None]) -> None:
        scope = self._var_scope(path)
        if scope is None:
            return
        if keys is not None:
            keys = self._spread(keys)
        for name, playbook in self.playbooks.items():
            if not scope & self.hosts_of(playbook):
                continue
            if keys is None:
                add(name, path, certain=False)
            elif any(k.startswith("ansible_") for k in keys):
                add(name, path, certain=False)
            elif keys and _mentions(playbook.text, keys):
                add(name, path)

    def _with_script_users(self, changed: Iterable[str]) -> set[str]:
        """Add scripts that call or source a changed script."""
        result = set(changed)
        scripts = {
            p.relative_to(self.root).as_posix(): p.read_text(encoding="utf-8", errors="replace")
            for p in (self.root / "scripts").rglob("*")
            if p.is_file() and p.suffix in {".sh", ".py"}
        }
        while True:
            names = {posixpath.basename(p) for p in result if p.startswith("scripts/")}
            more = {p for p, text in scripts.items() if p not in result and any(n in text for n in names)}
            if not more:
                return result
            result |= more


def _mentions(text: str, words: set[str]) -> bool:
    return any(re.search(rf"\b{re.escape(word)}\b", text) for word in words)


def parse_inventory(texts: Iterable[str]) -> dict[str, set[str]]:
    """Groups and their hosts, children included, from INI inventories."""
    hosts: dict[str, set[str]] = {}
    children: dict[str, set[str]] = {}
    for text in texts:
        section, kind = "", ""
        for line in text.splitlines():
            line = line.strip()
            if not line or line[0] in "#;":
                continue
            header = re.fullmatch(r"\[([^\]:]+)(?::(\w+))?\]", line)
            if header:
                section, kind = header.group(1), header.group(2) or "hosts"
            elif kind == "hosts":
                hosts.setdefault(section, set()).add(line.split()[0])
            elif kind == "children":
                children.setdefault(section, set()).add(line.split()[0])

    def members(name: str, seen: frozenset[str] = frozenset()) -> set[str]:
        found = set(hosts.get(name, set()))
        for child in children.get(name, set()) - seen:
            found |= members(child, seen | {name})
        return found

    return {name: members(name) for name in {*hosts, *children, *(c for cs in children.values() for c in cs)}}


def changed_keys(before: str | None, after: str | None) -> set[str] | None:
    """Top level keys that differ between two versions of a variable file."""
    versions = []
    for text in (before, after):
        if text is None:
            versions.append({})
            continue
        if text.startswith("$ANSIBLE_VAULT"):
            return None
        try:
            data = load_yaml(text)
        except yaml.YAMLError:
            return None
        if data is not None and not isinstance(data, dict):
            return None
        versions.append(data or {})
    old, new = versions
    return {str(k) for k in {*old, *new} if (k in old) != (k in new) or old.get(k) != new.get(k)}
