"""Host Vector counts kernel storage errors by kind, and nothing else.

Since the TrueNAS plugin swap, VM disks reach the NAS through the PVE host's
own open-iscsi, so a failed I/O or a dropped iSCSI connection is logged by the
host kernel. `storage_kernel_errors` turns those lines into
host_storage_kernel_errors_total{kind}, which the k8s-argocd rules alert on.

The COUNT messages are filled in from the exact format strings shipped on pve2
(kernel 6.8.12-43-pve, checked 2026-12-15 in scsi_transport_iscsi.ko,
libiscsi.ko, /usr/sbin/iscsid, and blk_print_req_error / fs/buffer.c). The
IGNORE messages are real lines from the same hosts' kernel log during the
plugin moves, plus near misses, and must not count.

Runs Vector's own unit tests against the rendered config, like
test_vector_noise_filter.py, and skips when vector is not on PATH.
"""

from __future__ import annotations

import shutil

import pytest

from test_vector_noise_filter import log_input, render, run_vector_test

COUNT = {
    "io_error_write": ("kernel", "I/O error, dev sdd, sector 2048 op 0x1:(WRITE) flags 0x8800 phys_seg 1 prio class 2", "io_error"),
    "critical_medium": ("kernel", "critical medium error, dev sde, sector 4096 op 0x0:(READ) flags 0x80700 phys_seg 1 prio class 2", "io_error"),
    "buffer_io": ("kernel", "Buffer I/O error on dev sdf, logical block 0, async page read", "io_error"),
    "conn_error": ("kernel", "connection1:0: detected conn error (1020)", "conn_error"),
    "conn_error_prefixed": ("kernel", " connection1:0: detected conn error (1011)", "conn_error"),
    "ping_timeout": ("kernel", "connection1:0: ping timeout of 5 secs expired, recv timeout 5, last rx 4295893185, last ping 4295894440, now 4295895744", "conn_error"),
    "session_recovery": ("kernel", "session1: session recovery timed out after 5 secs", "session_recovery_timeout"),
    "offline_device": ("kernel", "sd 7:0:0:1: rejecting I/O to offline device", "offline_device"),
    "iscsid_conn": ("iscsid", "Kernel reported iSCSI connection 1:0 error (1020 - ISCSI_ERR_TCP_CONN_CLOSE: TCP connection closed) state (3)", "conn_error"),
}

IGNORE = {
    "sync_cache": ("kernel", "sd 7:0:0:4: [sdh] Synchronizing SCSI cache"),
    "capacity_change": ("kernel", "sde: detected capacity change from 67108864 to 71303168"),
    "transport": ("kernel", "iscsi: registered transport (tcp)"),
    "iscsid_operational": ("iscsid", "Connection1:0 to [target: iqn.2005-10.org.freenas.ctl:proxmox-plugin, portal: 10.10.12.2,3260] through [iface: default] is operational now"),
    "io_error_from_userspace": ("kvm", "I/O error, dev sdd, sector 2048 op 0x1:(WRITE) flags 0x8800 phys_seg 1 prio class 2"),
    "qemu_lba_status": ("kvm", "kvm: iSCSI GET_LBA_STATUS failed at lba 221184: SENSE KEY:ILLEGAL_REQUEST(5) ASCQ:INVALID_FIELD_IN_CDB(0x2400)"),
    "no_message": ("kernel", None),
}

pytestmark = pytest.mark.skipif(shutil.which("vector") is None, reason="vector binary not on PATH")


def fields(ident: str, msg: str | None) -> dict:
    out = {"SYSLOG_IDENTIFIER": ident}
    if msg is not None:
        out["message"] = msg
    return out


def cases() -> list[dict]:
    out = [
        {
            "name": f"counts {name}",
            "inputs": log_input("storage_kernel_errors", fields(ident, msg)),
            "outputs": [{
                "extract_from": "storage_kernel_errors_metric",
                "conditions": [{"type": "vrl", "source": (
                    f'.name == "host_storage_kernel_errors_total" && .tags.kind == "{kind}"'
                    ' && .tags.host == "pve2" && .type == "counter" && .kind == "incremental"'
                )}],
            }],
        }
        for name, (ident, msg, kind) in COUNT.items()
    ]
    out += [
        {
            "name": f"ignores {name}",
            "inputs": log_input("storage_kernel_errors", fields(ident, msg)),
            "no_outputs_from": ["storage_kernel_errors"],
        }
        for name, (ident, msg) in IGNORE.items()
    ]
    return out


def test_proxmox_host_counts_storage_kernel_errors(tmp_path):
    config = render(tmp_path, "pve2", ["proxmox", "linux"])
    run_vector_test(config, cases(), tmp_path)


def test_k8s_node_has_no_storage_error_counter(tmp_path):
    import yaml
    rendered = yaml.safe_load(render(tmp_path, "k8cluster1", ["k8s", "linux"]).read_text())
    assert "storage_kernel_errors" not in rendered["transforms"]
    assert "storage_kernel_errors_metric" not in rendered["transforms"]
