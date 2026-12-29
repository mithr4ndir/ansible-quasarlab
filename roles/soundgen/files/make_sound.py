#!/usr/bin/python3 -IB
"""Make sound effects in the sandbox. The only supported way to run the model.

  ssh HOST sudo make-sound < prompts.txt > sounds.tar
  sudo make-sound --self-test

prompts.txt has one sound per line: name|seconds|prompt   or name|seconds|seed|prompt

This part is trusted and runs as root, so it never takes the model's word for
anything: each sound is read as plain samples and written out again as a new
file, and text from the model is stripped to printable characters.
"""

import fcntl
import io
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import uuid
import wave
from pathlib import Path

# The same names as in vars/main.yml.
USER = "soundgen"
JOBS = Path("/var/lib/soundgen/jobs")
LOCK = "/run/soundgen.lock"
MAX_INPUT = 64 * 1024
MAX_SOUNDS = 64
MAX_SECONDS = 120
RATES = {44100, 48000}


class Refused(Exception):
    pass


def parse_prompts(text):
    sounds = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("|", 3)]
        if len(parts) == 4 and parts[2].isdigit():
            name, seconds, seed, prompt = parts
        else:
            parts = [p.strip() for p in line.split("|", 2)]
            if len(parts) != 3:
                raise Refused(f"line {number}: expected name|seconds|prompt")
            (name, seconds, prompt), seed = parts, "1"
        if not re.fullmatch(r"[a-z0-9_]{1,40}", name):
            raise Refused(f"line {number}: a name is a-z, 0-9 and _ only")
        if not re.fullmatch(r"\d{1,3}(\.\d{1,2})?", seconds) or not 0.2 <= float(seconds) <= MAX_SECONDS:
            raise Refused(f"line {number}: seconds must be from 0.2 to {MAX_SECONDS}")
        if int(seed) >= 2**31:
            raise Refused(f"line {number}: seed too big")
        if not prompt or len(prompt) > 500 or not prompt.isprintable():
            raise Refused(f"line {number}: the prompt must be 1 to 500 printable characters")
        sounds.append({"name": name, "seconds": float(seconds), "seed": int(seed), "prompt": prompt})
    if not 1 <= len(sounds) <= MAX_SOUNDS:
        raise Refused(f"give 1 to {MAX_SOUNDS} sounds")
    if len({s["name"] for s in sounds}) != len(sounds):
        raise Refused("two sounds have the same name")
    return sounds


def read_regular(path, limit):
    """Read a file the sandbox wrote, without following a link out of it."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Refused(f"{Path(path).name} is not a plain file")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise Refused(f"{Path(path).name} is too big")
    return data


def rebuild_wav(raw, seconds):
    """Take only the samples and put them in a new file, so nothing else that
    might be tucked into the original comes along."""
    try:
        with wave.open(io.BytesIO(raw)) as w:
            channels, width, rate, count = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            frames = w.readframes(count)
    except (wave.Error, EOFError, struct.error) as e:
        raise Refused(f"not a sound file: {clean(str(e))}") from None
    if channels not in (1, 2) or width != 2 or rate not in RATES:
        raise Refused("unexpected sound format")
    if not frames or len(frames) != count * channels * width:
        raise Refused("the sound is empty or cut short")
    if count / rate > seconds + 1:
        raise Refused("the sound is longer than was asked for")
    fresh = io.BytesIO()
    with wave.open(fresh, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(frames)
    return fresh.getvalue()


def clean(text, limit=4000):
    return "".join(c if c == "\n" or 32 <= ord(c) < 127 else "?" for c in text[-limit:])


def run_job(job, collect):
    name = uuid.uuid4().hex
    folder = JOBS / name
    unit = f"soundgen@{name}.service"
    account = JOBS.stat().st_gid
    try:
        folder.mkdir(mode=0o750)
        os.chown(folder, 0, account)
        (folder / "job.json").write_text(json.dumps(job))
        os.chown(folder / "job.json", 0, account)
        os.chmod(folder / "job.json", 0o640)
        out = folder / "out"
        out.mkdir(mode=0o700)
        shutil.chown(out, USER, USER)
        done = subprocess.run(["systemctl", "start", unit], capture_output=True, text=True)
        log = subprocess.run(["journalctl", "-u", unit, "-o", "cat", "--no-pager", "_SYSTEMD_UNIT=" + unit], capture_output=True, text=True, errors="replace").stdout
        if log.strip():
            print(clean(log).rstrip(), file=sys.stderr)
        if done.returncode:
            raise Refused("the sandboxed job failed, see above")
        return collect(out)
    finally:
        subprocess.run(["systemctl", "stop", unit], capture_output=True)
        subprocess.run(["systemctl", "reset-failed", unit], capture_output=True)
        shutil.rmtree(folder, ignore_errors=True)


def self_test():
    result = run_job({"self_test": True}, lambda out: json.loads(read_regular(out / "selftest.json", 10_000)))
    for what, blocked in result.items():
        print(f"{'ok, cannot' if blocked is True else 'PROBLEM, CAN'} {clean(what)}")
    if len(result) < 15 or not all(v is True for v in result.values()):
        raise Refused("the sandbox does not hold")


def make(text, output):
    sounds = parse_prompts(text)

    def collect(out):
        limit = MAX_SECONDS * 48000 * 4 + 4096
        return [(s["name"], rebuild_wav(read_regular(out / f"{s['name']}.wav", limit), s["seconds"])) for s in sounds]

    finished = run_job({"sounds": sounds}, collect)
    with tarfile.open(fileobj=output, mode="w|") as tar:
        for name, data in finished:
            info = tarfile.TarInfo(f"{name}.wav")
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    print(f"{len(finished)} sounds made and checked", file=sys.stderr)


def main(argv):
    if os.geteuid() != 0:
        raise Refused("run this with sudo")
    if argv not in ([], ["--self-test"]):
        raise Refused("usage: make-sound < prompts.txt > sounds.tar, or make-sound --self-test")
    if not argv and sys.stdout.isatty():
        raise Refused("send the output to a file: make-sound < prompts.txt > sounds.tar")
    with open(LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if argv:
            self_test()
            return
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise Refused("too much text")
        make(raw.decode("utf-8"), sys.stdout.buffer)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (Refused, UnicodeDecodeError, FileNotFoundError) as e:
        sys.exit(f"STOPPED: {clean(str(e))}")
