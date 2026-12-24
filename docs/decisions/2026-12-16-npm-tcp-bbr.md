# npm: BBR congestion control for remote Jellyfin streaming

- **Date:** 2026-12-16
- **Status:** Accepted, implemented in this PR
- **Affected:** `roles/common/vm_baseline` (new `vm_baseline_sysctl_host`),
  `host_vars/npm/vars.yml`

## Summary

Remote Jellyfin playback paused for 1 to 2 seconds at a time during 4K movies.
The server, the storage and the lab's internet link were not the cause. The
limit was one TCP connection carrying each video chunk across about 86 ms of
round trip with the default cubic congestion control. The reverse proxy (npm,
VM 100) now uses BBR with the fq queue discipline.

## What happened

On 2026-12-16 from 04:03Z to 05:08Z (8:03 to 9:08 PM PST on 2026-12-15) a
remote client watched "Dune" (2021) in Jellyfin Web (Chrome on a Mac), through
npm at `jelly.herro.me`, from outside the lab. Playback froze for 1 to 2
seconds several times, mostly from 04:41Z to 05:02Z.

## Findings

| What | Measured |
|---|---|
| File | HEVC Main 10, 3840x1604, Dolby Vision 8.1, 19.6 GB, average 16.8 Mbps |
| Chunk size | about 6 s each; median 13 MB (about 17 Mbps), largest 44.5 MB (about 59 Mbps), 8 chunks over 40 Mbps |
| Play method | Direct Stream: video copied untouched, E-AC-3 7.1 audio converted to stereo AAC |
| Jellyfin server | about 2.5% CPU, ffmpeg 9.6x to 33x real time, no errors |
| Per-chunk delivery to the client (npm access log) | minimum 25 Mbps, 10th percentile 43 Mbps, median 59 Mbps |
| Chunks slower to arrive than to play | 6 (6.1 to 7.7 s for about 6 s of video), plus about 30 more at 4 to 6 s |
| Round trip, client to lab | 86 ms average (80 to 97) |
| One TCP stream, lab to client, measured 2026-12-16 | 85, 91 and 121 Mbps |
| Lab WAN | 1 Gbps symmetric fiber; switch uplink averaged about 29 Mbps at the time |
| Client Wi-Fi link | Wi-Fi 5, 702 / 585 Mbps link rate |
| npm TCP settings before | `cubic`, `default_qdisc fq_codel`, BBR not loaded |

Not the cause:

- Jellyfin CPU or transcoding. Exception: a PGS (image) subtitle picked at
  04:08Z forced a one-minute 4K software burn-in transcode at about 1.8x real
  time. Text (SRT) subtitles avoid that.
- TrueNAS and the slow tank mirror-2. ffmpeg read minutes ahead of playback.
- Lab bandwidth and the client's Wi-Fi link rate. Both were far above the
  stream's needs.

The cause: a browser fetches each chunk over a single connection. On an 86 ms
path, cubic grows its window slowly and halves it after any loss, so one
stream topped out near 100 Mbps and dipped lower on a busy evening. Chunks of
40 to 59 Mbps then arrived slower than real time, and the browser's small
buffer ran dry.

## Decision

Use BBR on npm, with fq for pacing:

```yaml
# host_vars/npm/vars.yml
vm_baseline_sysctl_host:
  net.core.default_qdisc: fq
  net.ipv4.tcp_congestion_control: bbr
```

BBR estimates bandwidth and round trip instead of reacting to loss, so a
single long-distance stream holds a much higher rate. It only changes how npm
sends. Only npm opts in.

Why npm only, not the fleet: npm is the one host that sends large streams to
far-away clients. Inside the lab the round trip is under 1 ms and cubic is
fine. A fleet-wide change would touch Kubernetes nodes, NFS and iSCSI paths
for no measured gain.

## How it is applied

- `vm_baseline_sysctl_host` is a new per-host map, merged over the fleet map
  `vm_baseline_sysctl`. The default is empty, so no other host changes.
- When the merged map selects `bbr`, the role loads `tcp_bbr` now and writes
  `/etc/modules-load.d/tcp_bbr.conf` so it loads at every boot.
- The sysctls apply live. New connections use BBR at once. `default_qdisc`
  only affects queues created later, so npm's NIC keeps `fq_codel` until its
  next reboot. BBR paces on its own since Linux 4.13, so it works meanwhile.
- Deployed by `playbooks/vm_baseline.yml`, which the hourly Proxmox run includes.

## Verification after deploy

```sh
# on npm
sysctl net.ipv4.tcp_congestion_control net.core.default_qdisc
lsmod | grep tcp_bbr
ss -ti state established '( sport = :443 )' | grep -o 'bbr' | head -1
```

Then repeat the single-stream test from a remote client:

```sh
time ssh root@192.168.1.10 'head -c 200000000 /dev/zero' | wc -c
```

That test runs over WireGuard from the Proxmox host, not through npm, so it
measures the path, not this change. The real check is the npm access log: the
per-chunk download rate for `jelly.herro.me` in Loki
(`{job="varlogs",host="npm",site="jelly.herro.me"}`) during the next remote 4K
playback, compared with the numbers above.

## Rollback

Remove `vm_baseline_sysctl_host` from `host_vars/npm/vars.yml`, then on npm:

```sh
sysctl -w net.ipv4.tcp_congestion_control=cubic net.core.default_qdisc=fq_codel
rm /etc/modules-load.d/tcp_bbr.conf
```

The role does not remove settings it no longer manages, so the manual step is
needed.

## Other recommendations from the investigation

Not part of this change:

1. For remote viewing, use Jellyfin Media Player or Infuse instead of the
   browser. They play the file directly with a much larger buffer.
2. Keep a 1080p copy at about 8 to 10 Mbps of 4K films watched remotely.
   Jellyfin groups it as a second version.
3. Prefer SRT over PGS subtitles in the browser. Bazarr can fetch SRT.
4. Jellyfin has no hardware transcoding (`HardwareAccelerationType` none, no
   GPU in VM 115). See 2026-05-31-jellyfin-cpu-transcoding.md.

## Evidence

- Jellyfin: `/var/log/jellyfin/jellyfin20261216.log`, the DirectStream ffmpeg
  log from 2026-12-16 04:09:20, `/etc/jellyfin/encoding.xml`.
- npm access log in Loki: `{job="varlogs",host="npm",site="jelly.herro.me"}`.
- Prometheus: jellyfin and truenas node_exporter, pve exporter for VM 115.
