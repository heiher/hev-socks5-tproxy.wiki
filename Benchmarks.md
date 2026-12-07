# Benchmarks

## Summary

### Speed

![](./res/upload-speed.png)
![](./res/download-speed.png)

### CPU usage

![](./res/upload-cpu.png)
![](./res/download-cpu.png)

### Memory usage

![](./res/upload-mem.png)
![](./res/download-mem.png)

## Hardware/Software

CPU: AMD Ryzen 9 7950X 16-Core Processor (Max 5.9GHz)

OS: Ubuntu 26.04.1 LTS (Linux 7.3.7-arch1-1)

Iperf3: 3.20

Nftables: 1.1.6

Date: 2026-12-07

Results: best throughput of 10 runs per test

### Socks5 server

Version: 2.14.0 (7cbd057)

```yaml
main:
  workers: 16
  port: 1080
  listen-address: '192.168.1.1'
```

### Topology

```
Namespace host                         Namespace guest
eth0:  192.168.0.8 (dummy)
veth0: 192.168.1.1                     veth1: 192.168.1.2
socks5 server(listen on: 192.168.1.1)  transparent proxy(connect to: 192.168.1.1)
iperf3 server(listen on: 192.168.0.8)  iperf3 client(connect to: 192.168.0.8)
```

### MTU

eth0/veth0/veth1: 1500

lo: 65536 (hev-socks5-tproxy)

tun0: 8500 (hev-socks5-tunnel)

### Reproduce

```bash
scripts/benchmark.sh all
```

## hev-socks5-tproxy

Version: 2.14.0 (68e09fb)

Command:

```bash
hev-socks5-tproxy conf/main.yml
```

```yaml
main:
  workers: 4

socks5:
  port: 1080
  address: 192.168.1.1
  udp: 'udp'
  mark: 0x438

tcp:
  port: 1088
  address: '0.0.0.0'
```

Redirect rules:

```bash
nft -f - <<'EOF'
table inet bench {
    chain prerouting {
        type filter hook prerouting priority mangle; policy accept;
        meta mark & 0x7ff == 0x438 return
        ip daddr 192.168.0.0/24 meta l4proto tcp tproxy ip to :1088 meta mark set meta mark & 0xfffff800 | 0x440 accept
    }

    chain output {
        type route hook output priority mangle; policy accept;
        meta mark & 0x7ff == 0x438 return
        ip daddr 192.168.0.0/24 meta l4proto tcp meta mark set meta mark & 0xfffff800 | 0x440
    }
}
EOF

ip rule add fwmark 1088/0x7ff table 100
ip route add local default dev lo table 100
```

### Upload

```
$ iperf3 -c 192.168.0.8
- - - - - - - - - - - - - - - - - - - - - - - - -
[  5]   0.00-10.00  sec   117 GBytes   100 Gbits/sec    0            sender
[  5]   0.00-10.00  sec   117 GBytes   100 Gbits/sec                  receiver
CPU usage: 63%
MEM usage: 2.5M
```

```
$ iperf3 -c 192.168.0.8 -P 10
- - - - - - - - - - - - - - - - - - - - - - - - -
[SUM]   0.00-10.00  sec   239 GBytes   205 Gbits/sec    0             sender
[SUM]   0.00-10.00  sec   239 GBytes   205 Gbits/sec                  receiver
CPU usage: 205%
MEM usage: 2.6M
```

### Download

```
$ iperf3 -c 192.168.0.8 -R -Z
- - - - - - - - - - - - - - - - - - - - - - - - -
[  5]   0.00-10.00  sec   138 GBytes   119 Gbits/sec    0            sender
[  5]   0.00-10.00  sec   138 GBytes   119 Gbits/sec                  receiver
CPU usage: 60%
MEM usage: 2.5M
```

```
$ iperf3 -c 192.168.0.8 -R -Z -P 10
- - - - - - - - - - - - - - - - - - - - - - - - -
[SUM]   0.00-10.00  sec   379 GBytes   326 Gbits/sec    0             sender
[SUM]   0.00-10.00  sec   379 GBytes   326 Gbits/sec                  receiver
CPU usage: 234%
MEM usage: 2.6M
```

## hev-socks5-tunnel

Version: 2.20.0 (0bdd856)

Command:

```bash
# Multi-queue on, 1 process for single connection,
# 4 processes for multiple connections
hev-socks5-tunnel conf/main.yml
```

```yaml
tunnel:
  name: tun0
  mtu: 8500
  multi-queue: true
  ipv4: 198.18.0.1
  ipv6: 'fc00::1'

socks5:
  port: 1080
  address: 192.168.1.1
  udp: 'udp'
```

Redirect rules:

```bash
ip route add 192.168.0.0/24 dev tun0
```

### Upload

```
$ iperf3 -c 192.168.0.8
- - - - - - - - - - - - - - - - - - - - - - - - -
[  5]   0.00-10.00  sec  68.3 GBytes  58.7 Gbits/sec    0            sender
[  5]   0.00-10.00  sec  68.3 GBytes  58.7 Gbits/sec                  receiver
CPU usage: 84%
MEM usage: 2.6M
```

```
$ iperf3 -c 192.168.0.8 -P 10
- - - - - - - - - - - - - - - - - - - - - - - - -
[SUM]   0.00-10.00  sec   131 GBytes   113 Gbits/sec    0             sender
[SUM]   0.00-10.00  sec   131 GBytes   113 Gbits/sec                  receiver
CPU usage: 355%
MEM usage: 4.4M
```

### Download

```
$ iperf3 -c 192.168.0.8 -R -Z
- - - - - - - - - - - - - - - - - - - - - - - - -
[  5]   0.00-10.00  sec  72.7 GBytes  62.5 Gbits/sec    0            sender
[  5]   0.00-10.00  sec  72.7 GBytes  62.5 Gbits/sec                  receiver
CPU usage: 85%
MEM usage: 2.5M
```

```
$ iperf3 -c 192.168.0.8 -R -Z -P 10
- - - - - - - - - - - - - - - - - - - - - - - - -
[SUM]   0.00-10.00  sec   216 GBytes   185 Gbits/sec    0             sender
[SUM]   0.00-10.00  sec   216 GBytes   185 Gbits/sec                  receiver
CPU usage: 342%
MEM usage: 3.6M
```
