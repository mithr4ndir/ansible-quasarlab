# Out-of-band KVM over a SIM

A second way in when the lab's internet, router or the desktop itself is down:

```
you -> Tailscale -> SIM -> cellular router -> KVM -> HDMI and USB of the machine
```

The script on the router reports to healthchecks.io every 15 minutes, only over
the SIM. It is separate from the lab's own Watchdog check, because it has to
work while the lab is down.

## Rules

- No port forwarding, and no public address on the SIM.
- Nothing connects the cellular router to the LAN. The KVM is on the cellular
  router only, so a flaw in the KVM does not open the lab.
- The KVM has its own long password in 1Password. Its Tailscale rule lets in
  your devices only, and it may not open connections to anything.
- Router and KVM are on the UPS.

## Set up

1. SIM: turn on auto-refill, and set a monthly data limit on the router.
   A KVM session is video and uses far more than the check-in does.
2. healthchecks.io: new check `oob-kvm`, period 15 minutes, grace 45 minutes, so
   an hour of silence alerts. Notify by mail and phone. Put the ping URL in
   1Password.
3. Router, from this folder:

   ```sh
   scp -O oob-heartbeat.sh root@ROUTER:/usr/bin/oob-heartbeat
   scp -O oob-heartbeat.conf.example root@ROUTER:/etc/oob-heartbeat.conf
   ssh root@ROUTER
   chmod 700 /usr/bin/oob-heartbeat; chmod 600 /etc/oob-heartbeat.conf
   vi /etc/oob-heartbeat.conf
   oob-heartbeat && echo fine
   echo '7,22,37,52 * * * * /usr/bin/oob-heartbeat' >> /etc/crontabs/root
   /etc/init.d/cron enable; /etc/init.d/cron restart
   ```

   It needs curl and the CA certificates (`opkg install curl ca-bundle`).
   A firmware update can remove the script: add both files to
   `/etc/sysupgrade.conf`, and check after every update.
4. Desktop BIOS: turn on after a power loss.

## Prove it before relying on it

| Do this | Expect |
|---|---|
| Unplug the KVM | a failure on healthchecks.io at the next run |
| Take the SIM out | an alert after an hour |
| Unplug the lab's internet | KVM still reachable through Tailscale |
| Power the desktop off | it can be started from the KVM |

Log in through the SIM once a month and look at the picture. The check only
proves that the KVM answers, not that the video or the power button works.

Tests: `sh tests/test_oob_heartbeat.sh`
