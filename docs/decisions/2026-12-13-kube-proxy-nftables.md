# kube-proxy: move from IPVS to nftables mode

- **Date:** 2026-12-13
- **Status:** Proposed. Apply after Calico 3.32 (ansible-quasarlab#302) is live.
- **Affected:** `kube-system/kube-proxy` ConfigMap and DaemonSet,
  `playbooks/k8s_kube_proxy_mode.yml`, k8s-argocd#204

## Summary

Switch kube-proxy from `ipvs` to `nftables` on the 1.35 cluster once Calico is
on 3.32.4, before or with the 1.36 upgrade. Do not move to `iptables`, and do
not stay on IPVS.

## Facts

- The live mode is `ipvs` with `ipvs.strictARP: true`. It was set by hand on
  the ConfigMap. `roles/k8s/kube_init` runs `kubeadm init` without a config, and
  nothing else in either repo sets it. kubeadm upgrade keeps the ConfigMap, so
  the hand edit has survived every upgrade.
- IPVS mode is deprecated in 1.35 (kubernetes#134539). 1.37 adds the
  `KubeProxyIPVS` feature gate and a kubeadm warning that points to nftables.
  The gate defaults off in 1.40 and the code is due to be removed in 1.43
  (KEP-5495). nftables mode has been GA since 1.33 and needs kernel 5.13 or
  later. The nodes run 6.8.
- Calico's nftables support:
  - 3.30 `nftablesMode` defaults to `Disabled`, and running Calico on iptables
    next to kube-proxy in nftables mode is unsupported (calico#8025).
  - 3.31 makes the nftables dataplane GA, still default `Disabled`.
  - 3.32.4 defaults to `Auto` and follows kube-proxy's mode. Checked in the
    3.32.4 manifest's FelixConfiguration CRD: `default: Auto`. 3.33 does too.
  So Calico 3.32 first, then kube-proxy. No Felix setting is needed.
- MetalLB L2 needs `strictARP` only in IPVS mode. It is ignored in nftables
  mode and can stay set.

## k8s-argocd#204 (NetworkPolicy egress bypass)

A pod whose policy allows only DNS and TCP 443 to non-RFC1918 addresses
reached the `kubernetes` ClusterIP about 1 time in 3 (3 endpoints, round
robin). Calico's live rules on k8cluster1 show why IPVS causes it:

- `cali-INPUT` runs `cali-forward-check` and returns early for marked packets.
- `cali-OUTPUT` sends them to `cali-forward-endpoint-mark`, where egress policy
  is checked after IPVS picks the real server.
- When IPVS picks the node's own address, the packet is delivered locally and
  never passes OUTPUT. Egress policy never runs, and the connection is allowed.

nftables mode does the DNAT in the nat hooks before Calico's filter chains, so
egress policy sees `nodeIP:6443` and denies it. This is read from source and
rules, not yet tested. The playbook's node check matters here: if `kube-ipvs0`
survives the switch, Calico keeps its IPVS handling and the bypass stays.

## Options considered

| Option | Verdict |
|---|---|
| Stay on IPVS | No. Deprecated, gated off in 1.40, and it keeps #204. |
| iptables mode | Works with Calico 3.30 today and would also close #204, but it is the mode upstream is moving away from, so this would mean a second migration later. |
| nftables mode | Chosen. GA, upstream's recommended replacement, closes #204, and Calico 3.32 follows it automatically. |
| Calico HostEndpoint policy on IPVS | Addresses the symptom only, adds policy to the control-plane interfaces (lockout risk), and the deprecation stays. |

## Known differences in nftables mode

- NodePorts listen on the node's primary IP only (`nodePortAddresses` is
  unset). Clients here use MetalLB LoadBalancer IPs, not NodePorts.
- No localhost NodePorts (`127.0.0.1:<nodePort>`). Nothing here is known to use
  them.
- Each node resets its existing service connections once, when its kube-proxy
  restarts in the new mode (inferred, not documented upstream). Pods are not
  restarted.

## Rollback

`ansible-playbook playbooks/k8s_kube_proxy_mode.yml -i inventory-cache.ini -e k8s_kube_proxy_mode=ipvs`.
kube-proxy recreates `kube-ipvs0` and the IPVS rules on start. Calico 3.32
follows back to iptables handling (`Auto`).
