<#
.SYNOPSIS
    Install or update windows_exporter on the workstation. Safe to run again.
.DESCRIPTION
    Run it as administrator. Prometheus reads the exporter through the WireGuard
    tunnel, whose address is the same at home and away. See README.md.
#>
[CmdletBinding()]
param(
    # Address of this machine inside the tunnel.
    [ValidateNotNullOrEmpty()] [ipaddress] $TunnelAddress = '192.168.3.2',
    # Prometheus leaves the cluster with the address of the node it runs on.
    [ValidateNotNullOrEmpty()] [ipaddress[]] $PrometheusAddress = @('192.168.1.89', '192.168.1.90', '192.168.1.91')
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Run this as administrator.' }

$version = '0.32.2'
$sha256 = '03978be4ba62fcc3577e8c30e7dedc6f97fdae0dc2d65cd09aba5b1db8b26719'
$service = 'windows_exporter'
$account = "NT SERVICE\$service"
$port = 9182
$folder = Join-Path $env:ProgramFiles $service
$config = Join-Path $folder 'workstation.yaml'

# Program Files is writable by administrators only, so no other program can
# change what the service reads or runs.
New-Item -ItemType Directory -Force $folder | Out-Null
Copy-Item (Join-Path $PSScriptRoot 'config.yaml') $config -Force
$msi = Join-Path $folder "windows_exporter-$version-amd64.msi"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$ProgressPreference = 'SilentlyContinue'
Invoke-WebRequest "https://github.com/prometheus-community/windows_exporter/releases/download/v$version/windows_exporter-$version-amd64.msi" -OutFile $msi -UseBasicParsing
if ((Get-FileHash $msi -Algorithm SHA256).Hash -ne $sha256) {
    Remove-Item $msi
    throw 'The download does not have the expected checksum.'
}

# SECURITY: a virtual account instead of LocalSystem. The installer's own
# firewall rule is not used, it cannot be limited to the tunnel address.
$arguments = "/i `"$msi`" /qn /norestart CONFIG_FILE=`"$config`" LISTEN_PORT=$port SERVICE_ACCOUNT=`"$account`""
$install = Start-Process msiexec.exe -ArgumentList $arguments -Wait -PassThru
Remove-Item $msi
if ($install.ExitCode -notin 0, 3010) { throw "msiexec ended with $($install.ExitCode)." }

# S-1-5-32-558 is Performance Monitor Users in every display language.
Add-LocalGroupMember -SID 'S-1-5-32-558' -Member $account -ErrorAction SilentlyContinue

# SECURITY: the exporter has no login, so only Prometheus may connect, and only
# through the tunnel. On any other network the port is closed.
Get-NetFirewallRule -Name 'windows_exporter-tunnel' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -Name 'windows_exporter-tunnel' -DisplayName 'windows_exporter (Prometheus through WireGuard)' `
    -Direction Inbound -Action Allow -Protocol TCP -LocalPort $port -Profile Any `
    -LocalAddress "$TunnelAddress" -RemoteAddress ($PrometheusAddress | ForEach-Object { "$_" }) | Out-Null

Restart-Service $service
Start-Sleep -Seconds 5
$metrics = (Invoke-WebRequest "http://127.0.0.1:$port/metrics" -UseBasicParsing -TimeoutSec 20).Content -split "`n"
$failed = @($metrics | Where-Object { $_ -match '^windows_exporter_collector_success\{.*\} 0' })
if ($failed) { Write-Warning "Collectors without data: $($failed -join ', ')" }
Write-Output "$service $version is running, $(@($metrics -match '^windows_').Count) series."
