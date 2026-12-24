"""The NAS textfile exporter reports the VM-disk datasets' capacity.

Runs the real roles/truenas/files/zfs-smart-textfile.sh with a stub zfs whose
answers are the values tank/proxmox_plugin gave on 2026-12-15 (the block was
also run read-only on the NAS itself and printed the same shape). A dataset
that does not exist must emit nothing rather than zeros, so that the quota
alert cannot fire on an empty series after tank/proxmox_zfs_vms is destroyed.
"""

from __future__ import annotations

import os
import subprocess
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "roles" / "truenas" / "files" / "zfs-smart-textfile.sh"

ZFS_STUB = textwrap.dedent("""\
    #!/bin/bash
    # zfs get -Hp -o property,value used,available,quota <ds>
    # zfs list -Hp -r -o usedbysnapshots <ds>
    # zfs list -H -r -t snapshot|volume -o name <ds>
    ds="${@: -1}"
    [ "$ds" = tank/proxmox_plugin ] || { echo "cannot open '$ds': dataset does not exist" >&2; exit 1; }
    case "$1 $*" in
      get*) printf 'used\\t52373848064\\navailable\\t4345672663040\\nquota\\t4398046511104\\n' ;;
      *usedbysnapshots*) printf '0\\n57413632\\n0\\n' ;;
      *snapshot*) for i in $(seq 8); do echo "$ds/vm-1-disk-0@auto-$i"; done ;;
      *volume*) for i in $(seq 8); do echo "$ds/vm-$i-disk-0"; done ;;
    esac
    """)


def test_dataset_metrics(tmp_path):
    bin_dir = tmp_path / "bin"
    out = tmp_path / "out"
    bin_dir.mkdir()
    out.mkdir()
    for name, body in {"zfs": ZFS_STUB, "zpool": "#!/bin/sh\nexit 0\n"}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "TEXTFILE_DIR": str(out),
           "SMART_DEV_GLOB": str(tmp_path / "nodev" / "sd?"),
           "TRUENAS_DATASET_METRICS": "tank/proxmox_plugin tank/proxmox_zfs_vms"}
    proc = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    lines = [l for l in (out / "zfs_smart.prom").read_text().splitlines() if l.startswith("zfs_dataset_")]
    assert lines == [
        'zfs_dataset_used_bytes{dataset="tank/proxmox_plugin"} 52373848064',
        'zfs_dataset_available_bytes{dataset="tank/proxmox_plugin"} 4345672663040',
        'zfs_dataset_quota_bytes{dataset="tank/proxmox_plugin"} 4398046511104',
        'zfs_dataset_snapshot_used_bytes{dataset="tank/proxmox_plugin"} 57413632',
        'zfs_dataset_snapshots{dataset="tank/proxmox_plugin"} 8',
        'zfs_dataset_volumes{dataset="tank/proxmox_plugin"} 8',
    ]


def test_service_passes_the_dataset_list():
    unit = (REPO / "roles/truenas/templates/zfs-smart-textfile.service.j2").read_text()
    assert "TRUENAS_DATASET_METRICS={{ truenas_dataset_metrics | join(' ') }}" in unit
