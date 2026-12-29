# windows_exporter on the workstation

Sends the hardware load of a Windows laptop to Prometheus: CPU, clock, power,
temperature, memory, both graphics cards, disks, network and battery. The
dashboard is Platform / Laptop. The scrape job is
`infrastructure/monitoring/workstation-scrapeconfig.yaml` in k8s-argocd.

Ansible does not manage the laptop, so this is run by hand, in PowerShell as
administrator. Running it again updates the settings.

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

- Prometheus connects through the WireGuard tunnel, so it works away from home
  too. No VPN or a sleeping laptop leaves a gap, and nothing alerts on it.
- The router must send traffic from the cluster nodes to the tunnel, not to a
  WAN gateway. On pfSense that takes a LAN rule without a gateway above the
  default one. OPNsense needs none, its LAN rule has no gateway.
- The always-on desktop uses the same script with its fixed LAN address:
  `.\install.ps1 -TunnelAddress <LAN address>`. Its scrape job is
  `desktop-scrapeconfig.yaml`, and it does alert when it is off. It has no
  battery, so a warning about the wmi collector may show up there.
- The service runs as a virtual account, not as LocalSystem. The firewall rule
  admits the cluster nodes on the tunnel address and nobody else.
- To update, change `$version` and `$sha256` in `install.ps1`. The checksum is
  in `sha256sums.txt` of the release.
- Fan speed and the temperature of single cores are missing: reading them takes
  a kernel driver, which is not worth the risk on this machine.

Remove it with `winget uninstall windows_exporter` and
`Remove-NetFirewallRule -Name windows_exporter-tunnel`, then delete the scrape job.
