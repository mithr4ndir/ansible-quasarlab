# npm: BBR congestion control for remote Jellyfin streaming

- **Date:** 2026-12-16
- **Status:** Accepted, implemented in #366. Follow-up of 2026-12-21 (send
  buffer ceiling): applied and kept for now, with no measured gain for the
  one client tested and more loss. See the section near the end.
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
- The sysctls apply live in the host's network namespace. `default_qdisc`
  only affects queues created later, so npm's NIC keeps `fq_codel` until its
  next reboot. BBR paces on its own since Linux 4.13, so it works meanwhile.
- Correction, 2026-12-21: nginx does not run in the host's network namespace.
  The `npm` container sits on the Docker bridge network `npm_default` and has
  a namespace of its own, and the TCP settings here are per namespace. A new
  namespace takes its values from the host at the moment it is created, so
  the container picks up a change only when it is recreated or the VM
  reboots. The role wrote the settings at 19:18Z on 2026-12-16 and npm was
  rebooted at 21:29Z and 21:47Z that day, so nginx has used BBR since 21:29Z
  at the latest, and the NIC has been on `fq` since the same reboot.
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
needed. That covers the running kernel only. The role also wrote the lines to
`/etc/sysctl.conf`, so delete them there too or they return at the next boot.
The container keeps the old values until it is recreated (see the correction
under "How it is applied"). Rolling back only the send buffer is described in
the next section.

## Follow-up 2026-12-21: send buffer ceiling

Status: applied to npm on 2026-12-21 and kept for now by the owner's
decision. A sample at 4 MB showed the send buffer limiting a download. A
sample at 32 MB showed that limit gone, the same average speed, and more
loss, because the path to that client tops out near 300 Mbps. Read "Sample
after the change" before relying on this setting.

### State of npm on 2026-12-21 (read-only checks, 19:45Z)

| What | Value |
|---|---|
| `net.ipv4.tcp_congestion_control` | `bbr`, in the host and in the container namespace |
| `net.core.default_qdisc` | `fq` |
| `tc qdisc show dev eth0` | `fq` (no reboot outstanding) |
| `lsmod` | `tcp_bbr` loaded |
| `uptime -s` | 2026-12-16 21:47:07 UTC, after the BBR deploy |
| `net.ipv4.tcp_wmem` | `4096 16384 4194304`, in the host and in the container namespace |
| `net.core.wmem_max` | `212992` (host only, the key does not exist in the container namespace) |
| `net.ipv4.tcp_mem` | `69453 92605 138906` pages: pressure at about 362 MB, limit about 543 MB |
| Memory | 5925 MB total, 4957 MB available, no swap |
| Kernel | 6.8.0-155-generic |
| HTTP/2 for `jelly.herro.me` | on (`http2 on;` in `proxy_host/5.conf`), `proxy_buffering off` |
| nginx `sndbuf=` on any listener | not set, so the kernel autotunes the send buffer |

### What the access log shows

From `{job="varlogs",host="npm",site="jelly.herro.me"}`. The log has had
`request_time` only since 2026-12-12 (#272), so nothing older can be compared.

A caution about `request_time` first. It ends when nginx has handed the last
byte to the kernel, not when the client has it, and the kernel accepts up to
a send buffer's worth at once. The log shows this plainly: of the streaming
chunks under 4 MB, 98% before BBR and 96% after are logged as sent within
0.05 s, and almost none of the chunks over 4 MB are. So `bytes / request_time`
overstates the rate of anything that is not much larger than 4 MB, and the
per-chunk rates in the Findings table above (minimum 25, median 59 Mbps) are
overstated the same way. The pauses found on 2026-12-16 stand, since the real
arrival was later than logged, not earlier. The sharp edge at 4 MB also says
the send buffer already grows to its 4 MB ceiling on these connections.

Streaming chunks from the internet, compared like for like by size, because
the films differ (median chunk 12.9 MB on 2026-12-16, 3.1 MB afterwards, and
no chunk over 9.6 MB afterwards):

| Chunks of 6 to 10 MB | Before (cubic), 2026-12-16 | After (BBR), 2026-12-21 |
|---|---|---|
| Count | 84 | 450 |
| Median size | 7.8 MB | 7.2 MB |
| Time for nginx to send, median | 1.05 s | 0.65 s |
| Time for nginx to send, 90th percentile | 1.48 s | 0.91 s |
| Rate with the last 4 MB left out, median | 29 Mbps | 37 Mbps |

Chunks went out about 1.3 to 1.6 times faster. That is consistent with BBR
and modest. It is one film on one evening on each side, so it is not proof.
The count of slow chunks (35 of 488 over 4 s before, none of 1806 after) says
nothing either way, because no later chunk was big enough to take 4 s.

File downloads (`/Items/<id>/Download`): the first ones in the log are from
2026-12-21, so there is no "before" for them at all. On that day one browser
fetched 18 files, 33.3 GB, between 19:15:41Z and 19:35:58Z, all over HTTP/2.
These are large enough that the caution above does not matter:

- total: 33.3 GB in 1217 s, an average of 219 Mbps
- the 8.3 GB file: 182 Mbps over its 364 s, of which the first 49 s were alone
- the 17 files of about 1.45 GB that ran beside it: 10 to 23 Mbps each
  (1.3 to 2.9 MB/s each)

A browser sends every HTTP/2 request for one site over a single TCP
connection, so the 219 Mbps is most likely one connection, not eighteen. The
only earlier figures for one sustained connection are the three tests of
2026-12-16 (85, 91 and 121 Mbps), which did not go through npm. About twice
that is again consistent with BBR and again not a controlled comparison: the
client computer and the kind of transfer both differ. Note that a per-file
figure near 2 MB/s is what each of the 17 parallel files shows after BBR as
well, because they share the one connection. A "2 MB/s before, 239 Mbps
after" comparison may be one file against the total.

Verdict: the data fits BBR as the cause of a real improvement of roughly 1.5
to 2 times, and BBR is the only change made to how npm sends. The log cannot
confirm a larger jump, because it holds no download from before the deploy.

### Why the send buffer is the suspect

A sender cannot have more unacknowledged data in flight than its send buffer
holds. The kernel grows the buffer on its own up to the third number of
`tcp_wmem`. At 86 ms of round trip:

- 4 MB (the default ceiling) allows at most about 370 to 390 Mbps on one
  connection, and less in practice because the buffer also holds data not yet
  sent and per-packet overhead
- 1 Gbps needs about 11 MB in flight, so a ceiling of 32 MB leaves room

The measured 219 Mbps on one connection is below the 4 MB ceiling and of the
same order, and the log shows the buffer reaching 4 MB. That fits a connection
held back by its send buffer, but the log alone could not tell it from other
limits: the remote site's downlink, the receiving computer's TCP window or
disk, or Jellyfin reading 18 files at once. The sample below settles it for
one connection.

### Sample of a running download, 2026-12-21 20:06Z

Taken inside the container's namespace while the container still had the
4 MB ceiling (the host had already been changed, see "How it takes effect").
One connection carried the download; six samples, 8 s apart:

| What | Value |
|---|---|
| Congestion control | `bbr` |
| Data acknowledged | 538 MB to 1373 MB over 37.3 s of busy time: 179 Mbps |
| Send buffer (`skmem` `tb`) | 4194304 in every sample, the ceiling |
| Queued in the send buffer (`skmem` `w`) | 3.1 to 4.2 MB, so full |
| In flight (`unacked`) | 1820 to 2476 packets, 2.5 to 3.4 MB |
| Congestion window (`cwnd`) | 6051 to 6530 packets, 8.3 to 9.0 MB |
| `sndbuf_limited` | 4835 ms to 16043 ms: 30% of the busy time between first and last sample |
| `rwnd_limited` | 171 ms in every sample, so none during the samples |
| Client's advertised window (`snd_wnd`) | 16.8 MB |
| Retransmitted | 0.31 MB of 835 MB, 0.04% |
| Round trip | 100 to 140 ms smoothed, 72.6 ms minimum |

The send buffer was the limit on this connection. It sat at its ceiling and
full, the connection spent about a third of its time waiting for buffer
space, and it had about 3 MB in flight while BBR allowed about 9 MB and the
client offered 16.8 MB. The client's window and loss were not limits.

The client reached npm from 192.168.3.2 with an MSS of 1380, so this transfer
came through a tunnel, not from the public address of the 19:15Z downloads.

### Sample after the change, 2026-12-21 20:13Z

The host was changed at 20:02Z and the container restarted at 20:12Z, after
which the container's namespace showed `4096 16384 33554432`. Same client,
same path, same kind of download, one connection, six samples 8 s apart:

| | 4 MB ceiling (20:06Z) | 32 MB ceiling (20:13Z) |
|---|---|---|
| Average over the 40 s | 179 Mbps | 144 Mbps |
| Per 8 s interval | 186, 186, 143, 161, 159 Mbps | 91, 233, 201, 119, 76 Mbps |
| Average over the connection's life | 161 Mbps (68 s busy) | 163 Mbps (122 s busy) |
| Send buffer (`skmem` `tb`) | 4.2 MB, full | 18.0 MB, 3.8 to 6.4 MB queued |
| `sndbuf_limited` | 30% of busy time | none reported |
| `rwnd_limited` | none | none (30 ms in total) |
| Retransmitted during the sample | 0.04% | 1.2% (9.3% in the worst interval) |
| Smoothed round trip | 100 to 140 ms | 86 to 257 ms |
| Minimum round trip | 72.6 ms | 70.9 ms |
| Highest BBR bandwidth estimate | 306 Mbps | 325 Mbps |
| Congestion window | 8.3 to 9.0 MB throughout | 4 to 6206 packets, collapsing after loss |

- The change did what it was meant to: the connection no longer waits on
  send buffer space.
- It did not make this download faster. Peaks are higher (233 against
  186 Mbps), dips are lower (76 against 143 Mbps), and the average over each
  connection's life is the same. The person downloading saw it swing between
  about 10 and 26 MB/s.
- The next limit is on the path, right behind the old one. BBR's bandwidth
  estimate tops out at 306 to 325 Mbps in both samples. At 310 Mbps and 71 ms
  that is about 2.8 MB in flight, and the 4 MB buffer already held 2.5 to
  3.4 MB in flight. It was acting as a brake just under what the path can
  carry. Without it the connection overruns the path: the round trip
  stretches to 257 ms, packets are dropped, and the window collapses.
- The client was on Wi-Fi 5 with a 585 Mbps receive link rate, behind a cable
  ISP. Either the Wi-Fi link or the remote downlink would explain a ceiling
  near 300 Mbps. They have not been told apart.

So for a client that tops out near 300 Mbps, 32 MB brings no gain and more
loss. The reason for it (1 Gbps at 86 ms needs about 11 MB) only applies to a
client that can take more than this one. The owner chose to keep 32 MB for
now.

### What is not known

- Whether any client gains. No client faster than about 300 Mbps has been
  measured. A test from a wired remote client would show it.
- Whether the loss is typical. Each side is one 40 s sample over Wi-Fi.
- Whether a middle ceiling such as 8 MB would keep the steadiness of 4 MB and
  still help a faster client. Not tried.
- What caps the tested client near 300 Mbps: its Wi-Fi or its ISP downlink.

To sample again, inside the container's namespace, because the host's
namespace shows none of these connections:

```sh
# on npm, while a remote download is running
sudo nsenter -t "$(docker inspect -f '{{.State.Pid}}' npm)" -n \
  ss -tinom state established '( sport = :443 )'
```

If downloads to ordinary clients turn out uneven, the rollback below is the
fix.

### Decision

```yaml
# host_vars/npm/vars.yml
vm_baseline_sysctl_host:
  net.core.default_qdisc: fq
  net.ipv4.tcp_congestion_control: bbr
  net.ipv4.tcp_wmem: "4096 16384 33554432"
```

Only the ceiling changes, from 4194304 to 33554432. The minimum and default
are the values npm already had. `net.core.wmem_max` is not changed: it limits
buffers a program sets itself with `SO_SNDBUF`, nginx does not do that, and
autotuning does not consult it.

Cost: the ceiling is per connection and a connection only grows to what it
uses. All TCP memory on the VM is still bounded by `tcp_mem` (pressure at
about 362 MB), so around eleven connections filling 32 MB each would reach
pressure, at which point the kernel stops growing buffers. That is far from
this host's normal load.

### How it takes effect

1. Merge. The hourly run sets the value in the host namespace and writes it
   to `/etc/sysctl.conf`. Existing and new nginx connections do not change
   yet, because the container namespace keeps the value it was created with.
2. Recreate the container's namespace: `docker restart npm` on npm, or a VM
   reboot. A restart drops every connection through the proxy for a few
   seconds, for all sites, so do it when nobody is streaming. The role does
   not do this.
3. Confirm, then repeat the download and take the `ss` sample above:

```sh
sysctl net.ipv4.tcp_wmem
sudo nsenter -t "$(docker inspect -f '{{.State.Pid}}' npm)" -n sysctl net.ipv4.tcp_wmem
```

Both should print `4096 16384 33554432`. This was done on 2026-12-21: after
the role ran at 20:02Z the host showed 33554432 and the container still
4194304, and after `docker restart npm` at 20:12Z the container showed
33554432. The restart took 3.6 s. So a restarted container does take the
value from the host, and no `sysctls:` entry is needed in the compose
template.

### Rollback of the send buffer only

Remove the `net.ipv4.tcp_wmem` line from `host_vars/npm/vars.yml` and merge.
The role does not remove settings it no longer manages, so then on npm:

```sh
sudo sysctl -w net.ipv4.tcp_wmem="4096 16384 4194304"
sudo sed -i '/^net\.ipv4\.tcp_wmem=/d' /etc/sysctl.conf
sudo docker restart npm   # or reboot; the container keeps 32 MB until then
```

`4096 16384 4194304` is the exact value npm had before this change, read on
2026-12-21.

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
