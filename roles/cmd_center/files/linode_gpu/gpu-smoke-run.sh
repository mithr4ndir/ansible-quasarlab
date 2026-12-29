#!/bin/bash
# Install the NVIDIA driver without a reboot and pass only if nvidia-smi works.
set -uo pipefail
exec > >(tee output/install.log) 2>&1
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
APT="apt-get -y -q -o DPkg::Lock::Timeout=300 -o Acquire::Retries=3"
K=$(uname -r)
echo "kernel $K"
$APT update || exit 1
$APT install ubuntu-drivers-common pciutils || exit 1
lspci -nn | grep -i nvidia || { echo "FAIL: no NVIDIA GPU on this VM"; exit 1; }

# Newest server branch first. Trying several on one VM is cheaper than a new VM per try.
mapfile -t BRANCHES < <(ubuntu-drivers list --gpgpu | grep -oE 'nvidia-driver-[0-9]+-server(-open)?' |
    sed 's/nvidia-driver-//' | sort -Vru | head -4)
echo "candidates: ${BRANCHES[*]:-none}"
for b in "${BRANCHES[@]}"; do
    echo "=== trying $b"
    utils="nvidia-utils-${b%-open}"
    # Prebuilt modules for the running kernel are quick; DKMS builds them if there are none.
    $APT install --no-install-recommends "linux-modules-nvidia-$b-$K" "nvidia-headless-no-dkms-$b" "$utils" ||
        $APT install --no-install-recommends "linux-headers-$K" "nvidia-headless-$b" "$utils" || continue
    modprobe -r nouveau 2>/dev/null
    modprobe nvidia || { dmesg | tail -15; continue; }
    if nvidia-smi; then
        nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv | tee output/gpu.csv
        echo "$b" > output/driver-branch.txt
        echo "PASS after ${SECONDS}s"
        exit 0
    fi
done
echo "FAIL: no driver branch worked"
exit 1
