"""Download the pinned model files and refuse anything that does not match.

Usage: fetch_model.py MANIFEST MODEL_DIR   (token on stdin, may be empty)

Standard library only, so no third-party package ever sees the token. Files land
in the Hugging Face cache layout, which lets the model load with networking off.
"""

import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlsplit

HUB = "huggingface.co"
# Pickle-based formats run code when they are opened. There is no reason for one.
ALLOWED = {".safetensors", ".json", ".model", ".md", ""}
CHUNK = 1 << 20


class Refused(Exception):
    pass


class DropTokenOnRedirect(urllib.request.HTTPRedirectHandler):
    """urllib forwards Authorization to wherever it is redirected. Big files are
    redirected to a storage host, which must not be given the token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise Refused(f"redirect to a non-https address: {urlsplit(newurl).netloc}")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlsplit(newurl).netloc != HUB:
            new.remove_header("Authorization")
        return new


def check_manifest(manifest):
    if not re.fullmatch(r"[0-9a-f]{40}", manifest["revision"]):
        raise Refused("the revision must be a full commit sha")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", manifest["repo"]):
        raise Refused("bad repo name")
    for f in manifest["files"]:
        path = PurePosixPath(f["path"])
        if path.is_absolute() or ".." in path.parts:
            raise Refused(f"path leaves the model directory: {path}")
        if path.suffix not in ALLOWED:
            raise Refused(f"file type not allowed: {path}")
        if not re.fullmatch(r"[0-9a-f]{64}", f.get("sha256", "")) and not re.fullmatch(r"[0-9a-f]{40}", f.get("git_sha1", "")):
            raise Refused(f"no checksum for {path}")


def digest_for(entry):
    """Large files have a sha256. Small ones only have git's own blob hash."""
    if "sha256" in entry:
        return hashlib.sha256(), entry["sha256"]
    return hashlib.sha1(b"blob %d\0" % entry["size"], usedforsecurity=False), entry["git_sha1"]


def matches(path, entry):
    if not path.is_file() or path.stat().st_size != entry["size"]:
        return False
    digest, want = digest_for(entry)
    with path.open("rb") as f:
        while block := f.read(CHUNK):
            digest.update(block)
    return digest.hexdigest() == want


def download(opener, url, token, target, entry):
    request = urllib.request.Request(url, headers={"User-Agent": "soundgen-fetch"})
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    part = target.with_name(target.name + ".part")
    digest, want = digest_for(entry)
    size = 0
    try:
        with opener.open(request, timeout=60) as response, part.open("wb") as out:
            while block := response.read(CHUNK):
                size += len(block)
                if size > entry["size"]:
                    raise Refused(f"{entry['path']} is bigger than published")
                digest.update(block)
                out.write(block)
        if size != entry["size"] or digest.hexdigest() != want:
            raise Refused(f"{entry['path']} does not match its published checksum")
        part.chmod(0o440)
        part.replace(target)
    finally:
        part.unlink(missing_ok=True)


def main(manifest_path, model_dir, token, opener=None):
    manifest = json.loads(Path(manifest_path).read_text())
    check_manifest(manifest)
    opener = opener or urllib.request.build_opener(DropTokenOnRedirect)
    repo, revision = manifest["repo"], manifest["revision"]
    root = Path(model_dir) / "hub" / ("models--" + repo.replace("/", "--"))
    snapshot = root / "snapshots" / revision
    for entry in manifest["files"]:
        target = snapshot / entry["path"]
        if matches(target, entry):
            print(f"already here  {entry['path']}", flush=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        download(opener, f"https://{HUB}/{repo}/resolve/{revision}/{quote(entry['path'])}", token, target, entry)
        print(f"verified      {entry['path']}", flush=True)
    # Written last: without it the model cannot be found, so a half-finished
    # download is never used.
    (root / "refs").mkdir(parents=True, exist_ok=True)
    (root / "refs" / "main").write_text(revision)
    print("all files match their published checksums")


if __name__ == "__main__":
    os.umask(0o027)
    try:
        main(sys.argv[1], sys.argv[2], sys.stdin.read().strip())
    except urllib.error.HTTPError as e:
        hint = " (has the licence been accepted, and is the token valid?)" if e.code in (401, 403) else ""
        sys.exit(f"refused by the server: HTTP {e.code}{hint}")
    except Refused as e:
        sys.exit(f"STOPPED: {e}")
