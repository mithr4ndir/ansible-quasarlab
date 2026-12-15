#!/usr/bin/env python3
"""Build the self-contained WRITER USB image for a pre-seeded OPNsense disk.

The writer is the official OPNsense serial installer image (hybrid: boots by
UEFI and by legacy BIOS) with three changes:
  - partition 5, GPT label "opnpayload": a manifest sector, a log area and the
    zstd-compressed pre-seeded disk image;
  - /writer.sh (writer.sh next to this file) on the installer's UFS root;
  - /boot/loader.conf.local: init_script="/writer.sh", so the writer runs
    before /etc/rc and the live system never brings up a NIC.

usage: mkwriter.py --installer OPNsense-26.7-serial-amd64.img
                   --payload preseed.raw [--payload-zst preseed.raw.zst]
                   --products FW4B --min-disk-gb 100 --max-disk-gb 260
                   --qemu "qemu-system-x86_64" --workdir DIR --out writer.img

Editing UFS needs FreeBSD, so the UFS step boots an untouched copy of the
installer in QEMU (legacy BIOS, no NIC) with the writer image as a second
disk, logs in on the serial console and copies the two files over it. The
--qemu command is run with extra arguments appended; it must see --workdir
at the same path (a container wrapper may bind-mount it).

read-log: mkwriter.py --read-log /dev/disk/by-id/usb-... prints the log the
writer left on the stick (read-only; the whole stick or its partition 5).
Exit status 0 only when the log ends in result=OK.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

MIB = 1024 * 1024
MAGIC = "OPNWRITER1"
LOG_OFFSET = 512 * 1024
DATA_OFFSET = MIB
HERE = Path(__file__).resolve().parent


def sha256_file(path: Path, limit: int | None = None) -> str:
    h = hashlib.sha256()
    left = limit
    with path.open("rb") as f:
        while True:
            n = 4 * MIB if left is None else min(4 * MIB, left)
            if n == 0:
                break
            b = f.read(n)
            if not b:
                break
            h.update(b)
            if left is not None:
                left -= len(b)
    return h.hexdigest()


def manifest(fields: dict[str, str]) -> bytes:
    allowed = re.compile(r"[A-Za-z0-9 ,._()+-]*")
    lines = [f"magic={MAGIC}"]
    for k, v in fields.items():
        if not allowed.fullmatch(v):
            raise SystemExit(f"manifest value for {k} has characters writer.sh rejects: {v!r}")
        lines.append(f"{k}={v}")
    data = ("\n".join(lines) + "\n").encode()
    if len(data) > 512:
        raise SystemExit("manifest longer than one sector")
    return data.ljust(512, b"\0")


def parse_manifest(sector: bytes) -> dict[str, str]:
    out = {}
    for line in sector.rstrip(b"\0").decode().splitlines():
        k, _, v = line.partition("=")
        out[k] = v
    return out


def run(*cmd: str) -> str:
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def add_payload_partition(img: Path, zsize: int) -> int:
    """Grow img and add partition 5 for the payload. Returns its byte offset."""
    psize = DATA_OFFSET + (zsize + MIB - 1) // MIB * MIB
    with img.open("r+b") as f:
        f.truncate(img.stat().st_size + psize + 2 * MIB)
    run("sgdisk", "-e", str(img))  # backup header to the new end
    run("sgdisk", "-a", "2048", f"-n=5:0:+{psize // 1024}K", "-t=5:8300", "-c=5:opnpayload", str(img))
    out = run("sgdisk", "-i=5", str(img))
    first = int(re.search(r"First sector: (\d+)", out).group(1))
    last = int(re.search(r"Last sector: (\d+)", out).group(1))
    if (last - first + 1) * 512 < psize:
        raise SystemExit("payload partition came out too small")
    return first * 512


class Console:
    """Minimal expect over a QEMU serial unix socket."""

    def __init__(self, path: Path, timeout: float = 120):
        deadline = time.time() + timeout
        while True:
            try:
                self.s = socket.socket(socket.AF_UNIX)
                self.s.connect(str(path))
                break
            except OSError:
                self.s.close()
                if time.time() > deadline:
                    raise
                time.sleep(0.3)
        self.buf = b""

    def expect(self, rx: str, timeout: float = 300) -> str:
        pat = re.compile(rx.encode())
        deadline = time.time() + timeout
        self.s.settimeout(1)
        while time.time() < deadline:
            m = pat.search(self.buf)
            if m:
                out = self.buf[: m.end()].decode("latin-1")
                self.buf = self.buf[m.end():]
                return out
            try:
                b = self.s.recv(65536)
            except socket.timeout:
                continue
            if not b:
                break
            self.buf += b
        raise SystemExit(f"console: timed out waiting for {rx!r}; last output:\n"
                         + self.buf[-1500:].decode("latin-1"))

    def send(self, text: str) -> None:
        self.s.sendall(text.encode())

    def sh(self, cmd: str, timeout: float = 120) -> str:
        """Run cmd in /bin/sh and return its output, framed by unique markers."""
        tag = os.urandom(4).hex()
        self.send(f"{cmd}; echo RC-{tag}-$?\r")
        out = self.expect(rf"RC-{tag}-(\d+)", timeout)
        rc = int(re.search(rf"RC-{tag}-(\d+)", out).group(1))
        if rc != 0:
            raise SystemExit(f"console command failed ({rc}): {cmd}\n{out[-800:]}")
        return out


def edit_ufs(args: argparse.Namespace, out: Path, work: Path) -> None:
    helper = work / "helper-installer.img"
    shutil.copyfile(args.installer, helper)  # the helper OS boots from an untouched copy
    sock = work / "serial.sock"
    sock.unlink(missing_ok=True)
    qemu = shlex.split(args.qemu) + [
        "-machine", "q35", "-m", "2048", "-smp", "2", "-nic", "none", "-display", "none",
        "-drive", f"file={helper},format=raw,if=virtio",
        "-drive", f"file={out},format=raw,if=virtio",
        "-serial", f"unix:{sock},server,nowait",
    ]
    if args.kvm:
        qemu[len(shlex.split(args.qemu)):len(shlex.split(args.qemu))] = ["-enable-kvm", "-cpu", "host"]
    vm = subprocess.Popen(qemu, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        con = Console(sock)
        con.expect(r"login:", 600)
        con.send("root\r")
        con.expect(r"Password:", 60)
        con.send("opnsense\r")
        con.expect(r"Enter an option:", 120)
        con.send("8\r")
        con.expect(r"(#|\$) $", 60)
        con.send("exec /bin/sh\r")
        time.sleep(2)
        con.sh("stty -echo")
        # The writer image is the second virtio disk; its UFS root is p4.
        con.sh("mkdir -p /tmp/w && mount /dev/vtbd1p4 /tmp/w && test -f /tmp/w/boot/loader.conf")
        files = {
            "/tmp/w/writer.sh": (HERE / "writer.sh").read_bytes(),
            "/tmp/w/boot/loader.conf.local": (
                b'# OPNsense writer: run /writer.sh instead of the live system.\n'
                b'init_script="/writer.sh"\n'
                b'autoboot_delay="3"\n'
                b'boot_multicons="YES"\n'
                b'console="comconsole,vidconsole"\n'
            ),
        }
        for dest, data in files.items():
            con.sh(f": > {dest}.b64")
            b64 = base64.b64encode(data).decode()
            for i in range(0, len(b64), 200):  # the tty truncates long input lines
                con.sh(f"printf '%s\\n' '{b64[i:i + 200]}' >> {dest}.b64")
            con.sh(f"b64decode -r < {dest}.b64 > {dest} && rm {dest}.b64")
            got = re.search(r"\b([0-9a-f]{64})\b", con.sh(f"sha256 -q {dest}")).group(1)
            if got != hashlib.sha256(data).hexdigest():
                raise SystemExit(f"{dest}: copied file does not match")
        con.sh("chmod 555 /tmp/w/writer.sh && chmod 444 /tmp/w/boot/loader.conf.local")
        con.sh("umount /tmp/w")
        # The writer image is unmounted, so stopping the helper is safe even
        # if the live system's shutdown hangs.
        con.send("poweroff\r")
        try:
            vm.wait(timeout=60)
        except subprocess.TimeoutExpired:
            vm.terminate()
    finally:
        if vm.poll() is None:
            vm.kill()
        helper.unlink(missing_ok=True)


def build(args: argparse.Namespace) -> None:
    work = Path(args.workdir)
    work.mkdir(parents=True, exist_ok=True)
    payload = Path(args.payload)
    rsize = payload.stat().st_size
    if rsize % MIB:
        raise SystemExit("payload size must be a whole number of MiB")
    zst = Path(args.payload_zst) if args.payload_zst else work / (payload.name + ".zst")
    if not args.payload_zst:
        run("zstd", "-q", "-T0", "-10", "-f", str(payload), "-o", str(zst))
    # The compressed stream must decompress to exactly the payload.
    rsha = sha256_file(payload)
    dsha = subprocess.run(f"zstd -dcq {shlex.quote(str(zst))} | sha256sum", shell=True, check=True,
                          capture_output=True, text=True).stdout.split()[0]
    if dsha != rsha:
        raise SystemExit("compressed payload does not decompress to the payload")
    zsize = zst.stat().st_size
    zsha = sha256_file(zst)

    out = Path(args.out)
    shutil.copyfile(args.installer, out)
    os.chmod(out, 0o600)
    off = add_payload_partition(out, zsize)
    fields = {
        "name": payload.name,
        "rawsize": str(rsize), "rawsha256": rsha,
        "zsize": str(zsize), "zsha256": zsha,
        "products": args.products,
        "min_disk_bytes": str(args.min_disk_gb * 10**9),
        "max_disk_bytes": str(args.max_disk_gb * 10**9),
    }
    with out.open("r+b") as f, zst.open("rb") as z:
        f.seek(off)
        f.write(manifest(fields))
        f.seek(off + LOG_OFFSET)
        f.write(b"\0" * (DATA_OFFSET - LOG_OFFSET))
        f.seek(off + DATA_OFFSET)
        shutil.copyfileobj(z, f, 4 * MIB)
    edit_ufs(args, out, work)
    print(f"wrote {out}: payload {payload.name} raw {rsize} sha256 {rsha}, zstd {zsize}; "
          f"writer image sha256 {sha256_file(out)}")


def find_payload(f) -> int:
    """Byte offset of the opnpayload partition: 0 if f is the partition itself,
    else looked up by GPT label, so a whole stick or image works too."""
    f.seek(0)
    if f.read(512).startswith(f"magic={MAGIC}".encode()):
        return 0
    f.seek(512)
    hdr = f.read(92)
    if hdr[:8] != b"EFI PART":
        raise SystemExit("neither a writer payload partition nor a GPT disk")
    lba = int.from_bytes(hdr[72:80], "little")
    count = int.from_bytes(hdr[80:84], "little")
    size = int.from_bytes(hdr[84:88], "little")
    f.seek(lba * 512)
    table = f.read(count * size)
    for i in range(count):
        e = table[i * size:(i + 1) * size]
        if e[56:128].decode("utf-16-le").rstrip("\0") == "opnpayload":
            return int.from_bytes(e[32:40], "little") * 512
    raise SystemExit("no partition labelled opnpayload")


def check_log(log: str, not_before: int | None = None) -> str | None:
    """None when the log is one complete successful run, else the reason.

    writer.sh overwrites the whole log area with a "start run=" record before
    it touches anything, so a valid log has exactly one start line first and
    exactly one result line last. Anything else is an interrupted run, a
    failed run, or a log that is not from this writer.
    """
    lines = [ln for ln in log.splitlines() if ln.strip()]
    if not lines:
        return "no log: the writer never ran from this stick"
    starts = [ln for ln in lines if " start run=" in ln]
    if len(starts) != 1 or starts[0] is not lines[0]:
        return "log does not begin with exactly one start record"
    m = re.search(r" start run=[0-9a-f]{16} epoch=([0-9]+)", starts[0])
    if not m:
        return "start record malformed"
    results = [ln for ln in lines if "result=" in ln]
    if not results:
        return "run started but never finished (interrupted or power lost)"
    if len(results) != 1 or results[0] is not lines[-1]:
        return "more than one result line, or a result line that is not last"
    if "result=OK" not in results[0]:
        return "run failed: " + results[0]
    if not_before is not None and int(m.group(1)) < not_before:
        return (f"run started at epoch {m.group(1)}, before --not-before {not_before} "
                "(an older run, or the box clock is behind)")
    return None


def read_log(dev: str, not_before: int | None = None) -> None:
    with open(dev, "rb") as f:
        base = find_payload(f)
        f.seek(base)
        m = parse_manifest(f.read(512))
        f.seek(base + LOG_OFFSET)
        log = f.read(DATA_OFFSET - LOG_OFFSET).rstrip(b"\0").decode(errors="replace")
    if m.get("magic") != MAGIC:
        raise SystemExit(f"{dev}: no writer manifest")
    print(f"payload {m.get('name')} rawsha256 {m.get('rawsha256')}")
    if log:
        print(log)
    why = check_log(log, not_before)
    print("GATE PASS" if why is None else f"GATE FAIL: {why}")
    sys.exit(0 if why is None else 1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--read-log")
    ap.add_argument("--not-before", type=int,
                    help="with --read-log: refuse a run that started before this epoch")
    ap.add_argument("--installer")
    ap.add_argument("--payload")
    ap.add_argument("--payload-zst")
    ap.add_argument("--products", default="FW4B")
    ap.add_argument("--min-disk-gb", type=int, default=100)
    ap.add_argument("--max-disk-gb", type=int, default=260)
    ap.add_argument("--qemu", default="qemu-system-x86_64")
    ap.add_argument("--kvm", action="store_true")
    ap.add_argument("--workdir")
    ap.add_argument("--out")
    a = ap.parse_args()
    if a.read_log:
        read_log(a.read_log, a.not_before)
    else:
        for k in ("installer", "payload", "workdir", "out"):
            if not getattr(a, k):
                raise SystemExit(f"--{k.replace('_', '-')} is required")
        build(a)


if __name__ == "__main__":
    main()
