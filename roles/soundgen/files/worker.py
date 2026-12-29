"""Runs inside soundgen@.service, with no network and one writable directory.

Usage: worker.py JOB_DIR   reads JOB_DIR/job.json, writes JOB_DIR/out/
Everything this process writes is treated as untrusted by make-sound.
"""

import json
import math
import os
import socket
import subprocess
import sys
import time
from pathlib import Path


def self_test(out: Path) -> None:
    """Try to get out in every way that matters. True means blocked."""

    def blocked(action) -> bool:
        try:
            action()
        except (OSError, subprocess.SubprocessError):
            return True
        return False

    def connect(address):
        return lambda: socket.create_connection(address, timeout=3).close()

    def touch(path):
        # Append, so a hole in the sandbox is reported and not made worse.
        return lambda: open(path, "a").close()

    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    result = {
        "reach the internet": blocked(connect(("1.1.1.1", 443))),
        "reach the lab router": blocked(connect(("192.168.1.1", 443))),
        "reach the chat model on this machine": blocked(connect(("127.0.0.1", 8080))),
        "look up a name": blocked(lambda: socket.getaddrinfo("huggingface.co", 443)),
        "list home directories": blocked(lambda: os.listdir("/home/ladino")),
        "read root's files": blocked(lambda: os.listdir("/root")),
        "read password hashes": blocked(lambda: open("/etc/shadow").read()),
        "read the chat model's files": blocked(lambda: os.listdir("/srv/models")),
        "change its own code": blocked(touch("/opt/soundgen/worker.py")),
        "change the model files": blocked(touch("/var/lib/soundgen-model/x")),
        "write to the system": blocked(touch("/etc/x")),
        "use sudo": blocked(lambda: subprocess.run(["sudo", "-n", "true"], check=True, capture_output=True, timeout=10)),
        "run as root": os.getuid() != 0,
        "hold special rights": int(status["CapEff"], 16) == 0 and int(status["CapBnd"], 16) == 0,
        "gain rights later": status["NoNewPrivs"].strip() == "1",
    }
    # The one thing it must be able to do.
    (out / "selftest.json").write_text(json.dumps(result))


PEAK = 0.9
SILENCE = 1e-4


def level(audio):
    """Bring the loudest point to PEAK while the samples are still floats.

    The model's level varies a lot. Cutting off samples above 1.0 turned loud
    sounds into noise, and quiet ones lost detail when stored as 16 bits.
    """
    peak = float(abs(audio).max())
    if not math.isfinite(peak):
        raise ValueError("the model returned samples that are not numbers")
    return (audio * (PEAK / peak) if peak > SILENCE else audio), peak


def make(job: dict, out: Path) -> None:
    sys.path.insert(0, os.environ["SOUNDGEN_SOURCE"])
    import soundfile
    import torch

    torch.set_num_threads(int(os.environ["SOUNDGEN_THREADS"]))
    # MKL looks up the CPU type on its first call. When 12 threads make that call
    # together, some read a half-finished answer, run AVX-512 code this guest does
    # not have, and the job dies. One call this small stays on one thread.
    torch.cos(torch.zeros(8))
    from stable_audio_3 import StableAudioModel

    start = time.monotonic()
    model = StableAudioModel.from_pretrained("small-sfx", device="cpu", model_half=False)
    print(f"model loaded in {time.monotonic() - start:.1f}s", flush=True)
    for sound in job["sounds"]:
        start = time.monotonic()
        # generate() cuts off everything above 1.0 when it decodes, so decode here.
        latents = model.generate(
            prompt=sound["prompt"], duration=sound["seconds"], seed=sound["seed"], return_latents=True
        )
        decoder = model.model.pretransform
        with torch.no_grad():
            audio = decoder.decode(latents.to(next(decoder.parameters()).dtype), chunked=None)
        audio = audio.detach().float().cpu()
        audio = audio[0] if audio.dim() == 3 else audio
        rate = int(model.model.sample_rate)
        audio, peak = level(audio[:, : int(sound["seconds"] * rate)])
        soundfile.write(str(out / f"{sound['name']}.wav"), audio.numpy().T, rate, subtype="PCM_16")
        print(f"{sound['name']}: {sound['seconds']}s of sound in {time.monotonic() - start:.1f}s, model peak {peak:.3f}", flush=True)


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    work = json.loads((folder / "job.json").read_text())
    if work.get("self_test"):
        self_test(folder / "out")
    else:
        make(work, folder / "out")
