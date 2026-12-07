#!/usr/bin/env python3
# Automatic transparent proxy benchmarks for the hev-socks5-tproxy wiki.
#
# Steps:
#   fetch   - git clone/pull and build hev-socks5-server, hev-socks5-tproxy
#             and hev-socks5-tunnel (mainline).
#   run     - set up netns topology, run iperf3 through every transparent
#             proxy and record throughput, CPU and memory usage into a JSON
#             file. With --loops N every case is run N times and the run with
#             the highest throughput is kept, to filter out noise.
#   md      - regenerate Benchmarks.md from the JSON file.
#   chart   - regenerate res/*.png charts from the JSON file.
#   all     - fetch + run + md + chart.
#
# Must be run as root (netns, nftables, tun). See scripts/benchmark.sh.

import argparse
import array
import ctypes
import json
import mmap
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
WIKI_DIR = os.path.dirname(SCRIPT_DIR)
DEFAULT_WORK = os.path.join(SCRIPT_DIR, ".work")

NS_HOST = "bench-host"
NS_GUEST = "bench-guest"
ETH0_ADDR = "192.168.0.8"
ETH0_NET = "192.168.0.0/24"
VETH0_ADDR = "192.168.1.1"
VETH1_ADDR = "192.168.1.2"
VETH_MTU = 1500
LO_MTU = 65536
SOCKS_PORT = 1080
TUN_ADDR = "198.18.0.1"
TUN_NAME = "tun0"
TUN_MTU = 8500
TPROXY_PORT = 1088
TPROXY_MARK = 0x440      # 1088
TPROXY_MARK_OUT = 0x438  # 1080, set on the sockets of the proxy itself
TPROXY_MASK = 0x7ff
TPROXY_TABLE = 100
NFT_TABLE = "bench"

# Test cases: (key, iperf3 extra args)
# Download uses zero copy (-Z) on the iperf3 server side as sender, without
# it the download throughput is unstable. Upload is more stable without -Z.
CASES = [
    ("upload-single", []),
    ("upload-multi", ["-P", "10"]),
    ("download-single", ["-R", "-Z"]),
    ("download-multi", ["-R", "-Z", "-P", "10"]),
]


def log(msg):
    print(f"\033[1;34m==>\033[0m {msg}", flush=True)


def sh(cmd, check=True, capture=False, **kw):
    if capture:
        return subprocess.run(cmd, check=check, text=True, stdout=subprocess.PIPE, **kw).stdout
    return subprocess.run(cmd, check=check, **kw)


def nsexec(ns, cmd):
    return ["ip", "netns", "exec", ns] + cmd


def guest(*cmd, check=True):
    return sh(nsexec(NS_GUEST, list(cmd)), check=check,
              stderr=None if check else subprocess.DEVNULL)


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------

class Project:
    key = ""          # identifier, used in JSON / --only
    label = ""        # chart label
    heading = ""      # Benchmarks.md section heading
    repo = ""         # github owner/name
    conf_name = None  # config file name
    conf_lang = None  # markdown code block language
    redirect = None   # redirect rules shown in Benchmarks.md
    redirect_lang = None

    def __init__(self, work):
        self.work = work
        self.dir = os.path.join(work, "bin", self.key)
        self.version = None

    @property
    def url(self):
        return f"https://github.com/{self.repo}"

    def conf_path(self):
        return os.path.join(self.dir, self.conf_name)

    def conf_text(self):
        return None

    def write_conf(self):
        if self.conf_name:
            with open(self.conf_path(), "w") as f:
                f.write(self.conf_text())

    def version_file(self):
        return os.path.join(self.dir, "VERSION")

    def load_version(self):
        try:
            with open(self.version_file()) as f:
                self.version = f.read().strip()
        except OSError:
            self.version = None
        return self.version

    def save_version(self, v):
        self.version = v
        with open(self.version_file(), "w") as f:
            f.write(v + "\n")

    def fetch(self):
        raise NotImplementedError

    # Command shown in Benchmarks.md
    def command_md(self):
        raise NotImplementedError

    # List of argv to spawn (one process per entry)
    def argvs(self):
        raise NotImplementedError

    # List of argv to spawn for a test case (single/multi connections)
    def case_argvs(self, case):
        return self.argvs()

    def binary(self):
        raise NotImplementedError

    # Guest side traffic redirection, before the processes are spawned.
    def setup(self):
        pass

    # Called once the processes are started, before probing connectivity.
    def started(self, procs, deadline):
        pass

    # Undo setup(), after the processes are stopped.
    def teardown(self):
        pass


class GitProject(Project):
    def src(self):
        return os.path.join(self.work, "src", self.key)

    def clone(self):
        src = self.src()
        if os.path.isdir(os.path.join(src, ".git")):
            log(f"{self.key}: updating {src}")
            sh(["git", "-C", src, "fetch", "--depth", "1", "origin"])
            sh(["git", "-C", src, "reset", "--hard", "FETCH_HEAD"])
            sh(["git", "-C", src, "submodule", "update", "--init", "--recursive", "--depth", "1"])
        else:
            log(f"{self.key}: cloning {self.url}")
            os.makedirs(os.path.dirname(src), exist_ok=True)
            sh(["git", "clone", "--depth", "1", "--recursive", self.url + ".git", src])
        return sh(["git", "-C", src, "rev-parse", "--short", "HEAD"], capture=True).strip()

    def fetch(self):
        rev = self.clone()
        os.makedirs(self.dir, exist_ok=True)
        ver = self.build()
        self.save_version(f"{ver} ({rev})")


def hev_version(src):
    with open(os.path.join(src, "src", "hev-config-const.h")) as f:
        t = f.read()
    parts = [re.search(rf"#define {p}_VERSION \((\d+)\)", t).group(1) for p in ("MAJOR", "MINOR", "MICRO")]
    return ".".join(parts)


class HevProject(GitProject):
    def binary(self):
        return os.path.join(self.dir, self.key)

    def build(self):
        src = self.src()
        sh(["make", "-C", src, "clean"], check=False, stdout=subprocess.DEVNULL)
        sh(["make", "-C", src, f"-j{os.cpu_count()}"])
        shutil.copy(os.path.join(src, "bin", self.key), self.binary())
        return hev_version(src)


class HevSocks5Server(HevProject):
    key = "hev-socks5-server"
    label = key
    repo = "heiher/hev-socks5-server"
    conf_name = "main.yml"
    workers = 16

    def conf_text(self):
        return (f"main:\n  workers: {self.workers}\n  port: {SOCKS_PORT}\n"
                f"  listen-address: '{VETH0_ADDR}'\n")

    def argvs(self):
        return [[self.binary(), self.conf_path()]]


def nft_rules():
    # Local mode of the hev-socks5-tproxy README, reduced to the iperf3
    # server network. The proxy's own connections are marked and skipped.
    return f"""table inet {NFT_TABLE} {{
    chain prerouting {{
        type filter hook prerouting priority mangle; policy accept;
        meta mark & {TPROXY_MASK:#x} == {TPROXY_MARK_OUT:#x} return
        ip daddr {ETH0_NET} meta l4proto tcp tproxy ip to :{TPROXY_PORT} meta mark set meta mark & {~TPROXY_MASK & 0xffffffff:#x} | {TPROXY_MARK:#x} accept
    }}

    chain output {{
        type route hook output priority mangle; policy accept;
        meta mark & {TPROXY_MASK:#x} == {TPROXY_MARK_OUT:#x} return
        ip daddr {ETH0_NET} meta l4proto tcp meta mark set meta mark & {~TPROXY_MASK & 0xffffffff:#x} | {TPROXY_MARK:#x}
    }}
}}
"""


def route_rules():
    return [
        ["ip", "rule", "add", "fwmark", f"{TPROXY_MARK}/{TPROXY_MASK:#x}", "table", str(TPROXY_TABLE)],
        ["ip", "route", "add", "local", "default", "dev", "lo", "table", str(TPROXY_TABLE)],
    ]


class HevSocks5Tproxy(HevProject):
    key = "hev-socks5-tproxy"
    label = key
    heading = key
    repo = "heiher/hev-socks5-tproxy"
    conf_name = "main.yml"
    conf_lang = "yaml"
    redirect_lang = "bash"
    workers = 4

    def conf_text(self):
        return f"""main:
  workers: {self.workers}

socks5:
  port: {SOCKS_PORT}
  address: {VETH0_ADDR}
  udp: 'udp'
  mark: {TPROXY_MARK_OUT:#x}

tcp:
  port: {TPROXY_PORT}
  address: '0.0.0.0'
"""

    @property
    def redirect(self):
        rules = "\n".join(" ".join(r) for r in route_rules())
        return f"nft -f - <<'EOF'\n{nft_rules().rstrip()}\nEOF\n\n{rules}\n"

    def command_md(self):
        return "hev-socks5-tproxy conf/main.yml"

    def argvs(self):
        return [[self.binary(), self.conf_path()]]

    def setup(self):
        teardown_tproxy()
        # Route to the iperf3 server network for the initial lookup of the
        # local sockets. It goes into a dummy device: without the redirection
        # the iperf3 server can't be reached.
        guest("ip", "link", "add", "dummy0", "type", "dummy")
        guest("ip", "link", "set", "dummy0", "up")
        guest("ip", "route", "add", ETH0_NET, "dev", "dummy0")
        sh(nsexec(NS_GUEST, ["nft", "-f", "-"]), input=nft_rules(), text=True)
        for r in route_rules():
            guest(*r)

    def teardown(self):
        teardown_tproxy()


def teardown_tproxy():
    guest("nft", "delete", "table", "inet", NFT_TABLE, check=False)
    guest("ip", "rule", "del", "fwmark", f"{TPROXY_MARK}/{TPROXY_MASK:#x}",
          "table", str(TPROXY_TABLE), check=False)
    guest("ip", "route", "flush", "table", str(TPROXY_TABLE), check=False)
    guest("ip", "link", "del", "dummy0", check=False)


class HevSocks5Tunnel(HevProject):
    key = "hev-socks5-tunnel"
    label = key
    heading = key
    repo = "heiher/hev-socks5-tunnel"
    conf_name = "main.yml"
    conf_lang = "yaml"
    redirect_lang = "bash"
    queues = 4

    def conf_text(self):
        return f"""tunnel:
  name: {TUN_NAME}
  mtu: {TUN_MTU}
  multi-queue: true
  ipv4: {TUN_ADDR}
  ipv6: 'fc00::1'

socks5:
  port: {SOCKS_PORT}
  address: {VETH0_ADDR}
  udp: 'udp'
"""

    @property
    def redirect(self):
        return f"ip route add {ETH0_NET} dev {TUN_NAME}\n"

    def command_md(self):
        return ("# Multi-queue on, 1 process for single connection,\n"
                f"# {self.queues} processes for multiple connections\n"
                f"hev-socks5-tunnel conf/main.yml")

    def argvs(self):
        return [[self.binary(), self.conf_path()] for _ in range(self.queues)]

    def case_argvs(self, case):
        if case.endswith("-single"):
            return self.argvs()[:1]
        return self.argvs()

    def started(self, procs, deadline):
        while time.time() < deadline:
            if not procs.alive():
                raise RuntimeError("tunnel exited early")
            if tun_exists():
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("tun device not created")
        time.sleep(0.5)
        guest("ip", "link", "set", TUN_NAME, "mtu", str(TUN_MTU), "up", check=False)
        guest("ip", "route", "replace", ETH0_NET, "dev", TUN_NAME)


def tun_exists():
    r = subprocess.run(nsexec(NS_GUEST, ["ip", "link", "show", TUN_NAME]),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return r.returncode == 0


PROXIES = [HevSocks5Tproxy, HevSocks5Tunnel]


# ---------------------------------------------------------------------------
# Topology
# ---------------------------------------------------------------------------

def topo_down():
    for ns in (NS_HOST, NS_GUEST):
        sh(["ip", "netns", "del", ns], check=False, stderr=subprocess.DEVNULL)


def topo_up():
    topo_down()
    log("setting up netns topology")
    for ns in (NS_HOST, NS_GUEST):
        sh(["ip", "netns", "add", ns])
        sh(nsexec(ns, ["ip", "link", "set", "lo", "up"]))
    h = lambda *c: sh(nsexec(NS_HOST, list(c)))
    h("ip", "link", "add", "eth0", "mtu", str(VETH_MTU), "type", "dummy")
    h("ip", "addr", "add", f"{ETH0_ADDR}/24", "dev", "eth0")
    h("ip", "link", "set", "eth0", "up")
    h("ip", "link", "add", "veth0", "mtu", str(VETH_MTU), "type", "veth",
      "peer", "name", "veth1", "netns", NS_GUEST)
    h("ip", "addr", "add", f"{VETH0_ADDR}/24", "dev", "veth0")
    h("ip", "link", "set", "veth0", "up")
    guest("ip", "addr", "add", f"{VETH1_ADDR}/24", "dev", "veth1")
    guest("ip", "link", "set", "veth1", "up")
    # No route to eth0 in the guest: iperf3 can only reach it via the proxy.


# ---------------------------------------------------------------------------
# Process control and sampling
# ---------------------------------------------------------------------------

CLK_TCK = os.sysconf("SC_CLK_TCK")
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
PM_PRESENT = 1 << 63
PM_PFN_MASK = (1 << 55) - 1


def resident_pfns(pid):
    # Physical frame numbers of all resident pages of a process, read from
    # /proc/PID/pagemap. PFNs are only exposed to CAP_SYS_ADMIN, otherwise 0.
    pfns = set()
    with open(f"/proc/{pid}/maps") as maps, open(f"/proc/{pid}/pagemap", "rb") as pm:
        for line in maps:
            f = line.split()
            # Skip inaccessible reservations (no resident pages) and [vsyscall].
            if f[1].startswith("---") or (len(f) > 5 and f[5] == "[vsyscall]"):
                continue
            start, end = (int(x, 16) for x in f[0].split("-"))
            pm.seek(start // PAGE_SIZE * 8)
            entries = array.array("Q", pm.read((end - start) // PAGE_SIZE * 8))
            pfns.update(e & PM_PFN_MASK for e in entries if e & PM_PRESENT)
    return pfns


def zero_pfn():
    # PFN of the kernel zero page, which is mapped by reads of untouched
    # anonymous memory and is not accounted in RSS.
    m = mmap.mmap(-1, PAGE_SIZE)
    try:
        m[0]
        addr = ctypes.addressof(ctypes.c_char.from_buffer(m))
        with open("/proc/self/pagemap", "rb") as pm:
            pm.seek(addr // PAGE_SIZE * 8)
            e = int.from_bytes(pm.read(8), "little")
        return e & PM_PFN_MASK if e & PM_PRESENT else None
    except (OSError, BufferError):
        return None
    finally:
        try:
            m.close()
        except BufferError:
            pass


ZERO_PFN = zero_pfn()


class Procs:
    def __init__(self, ns, argvs, cwd, logfile):
        self.log = open(logfile, "ab")
        self.procs = [subprocess.Popen(nsexec(ns, a), cwd=cwd, stdout=self.log,
                                       stderr=subprocess.STDOUT, start_new_session=True)
                      for a in argvs]

    def pids(self):
        # 'ip netns exec' execs the command, so the pid is the target itself.
        # Include any children too.
        pids = []
        for p in self.procs:
            pids.append(p.pid)
            try:
                with open(f"/proc/{p.pid}/task/{p.pid}/children") as f:
                    pids += [int(x) for x in f.read().split()]
            except OSError:
                pass
        return pids

    def alive(self):
        return all(p.poll() is None for p in self.procs)

    def cpu_ticks(self):
        total = 0
        for pid in self.pids():
            try:
                with open(f"/proc/{pid}/stat") as f:
                    fields = f.read().rsplit(")", 1)[1].split()
                total += int(fields[11]) + int(fields[12])  # utime + stime
            except OSError:
                pass
        return total

    def rss_kb(self):
        # Resident memory of the whole process set, with every physical page
        # counted once. Summing VmRSS of each process would count the shared
        # pages (binary text, libraries, shared mappings) once per process and
        # be unfair to the multi-process proxies.
        pfns = set()
        for pid in self.pids():
            try:
                pfns |= resident_pfns(pid)
            except OSError:
                pass
        if pfns and pfns != {0}:
            pfns.discard(ZERO_PFN)
            return len(pfns) * PAGE_SIZE // 1024
        # No PFNs exposed (not root): fall back to the sum of PSS, which also
        # splits the shared pages among the processes sharing them.
        total = 0
        for pid in self.pids():
            try:
                with open(f"/proc/{pid}/smaps_rollup") as f:
                    for line in f:
                        if line.startswith("Pss:"):
                            total += int(line.split()[1])
            except OSError:
                pass
        return total

    def stop(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        deadline = time.time() + 5
        for p in self.procs:
            try:
                p.wait(max(0.1, deadline - time.time()))
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
        self.log.close()


IPERF_SUM_RE = re.compile(r"^\[(?:SUM|\s*\d+)\]\s+\S+\s+sec\s+.*?(sender|receiver)\s*$")


def parse_iperf(text):
    # Keep the summary lines after the last dashed separator.
    lines = text.splitlines()
    idx = max((i for i, l in enumerate(lines) if l.startswith("- - -")), default=-1)
    summary = [l.rstrip() for l in lines[idx + 1:] if IPERF_SUM_RE.match(l)]
    # With -P N, only keep the [SUM] lines.
    if any(l.startswith("[SUM]") for l in summary):
        summary = [l for l in summary if l.startswith("[SUM]")]
    rx = next((l for l in summary if l.endswith("receiver")), None)
    if rx is None:
        raise RuntimeError("cannot parse iperf3 output:\n" + text)
    m = re.search(r"([\d.]+)\s+([KMG]?)bits/sec", rx)
    gbps = float(m.group(1)) * {"": 1e-9, "K": 1e-6, "M": 1e-3, "G": 1}[m.group(2)]
    return summary, gbps


def run_iperf(extra, duration, procs=None, interval=0.2):
    cmd = nsexec(NS_GUEST, ["iperf3", "-c", ETH0_ADDR, "-t", str(duration)] + extra)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    rss = []
    t0 = time.monotonic()
    c0 = procs.cpu_ticks() if procs else 0
    while p.poll() is None:
        if procs:
            rss.append(procs.rss_kb())
        time.sleep(interval)
    t1 = time.monotonic()
    c1 = procs.cpu_ticks() if procs else 0
    out = p.stdout.read()
    if p.returncode != 0:
        raise RuntimeError(f"iperf3 failed:\n{out}")
    summary, gbps = parse_iperf(out)
    cpu = (c1 - c0) / CLK_TCK / (t1 - t0) * 100
    # Skip the warm up samples of the first second.
    skip = int(1 / interval)
    samples = rss[skip:] or rss
    mem = sum(samples) / len(samples) / 1024 if samples else 0
    return {"cmd": "iperf3 -c " + " ".join([ETH0_ADDR] + extra),
            "summary": summary, "gbps": gbps, "cpu": cpu, "mem": mem}


def wait_ready(proxy, procs, timeout=20):
    deadline = time.time() + timeout
    proxy.started(procs, deadline)
    # Probe connectivity through the proxy.
    while time.time() < deadline:
        if not procs.alive():
            raise RuntimeError("proxy exited early")
        r = subprocess.run(nsexec(NS_GUEST, ["iperf3", "-c", ETH0_ADDR, "-t", "1"]),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if r.returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError("no connectivity through the proxy")


def system_info():
    info = {}
    try:
        with open("/proc/cpuinfo") as f:
            m = re.search(r"^model name\s*:\s*(.+)$", f.read(), re.M)
            info["cpu"] = m.group(1).strip() if m else platform.processor()
    except OSError:
        info["cpu"] = platform.processor()
    info["nproc"] = os.cpu_count()
    try:
        with open("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq") as f:
            info["cpu_max_ghz"] = round(int(f.read()) / 1e6, 1)
    except OSError:
        pass
    osname = platform.system()
    try:
        with open("/etc/os-release") as f:
            m = re.search(r'^PRETTY_NAME="?([^"\n]+)"?', f.read(), re.M)
            if m:
                osname = m.group(1)
    except OSError:
        pass
    info["os"] = osname
    info["kernel"] = platform.release()
    out = sh(["iperf3", "--version"], capture=True, check=False)
    m = re.search(r"iperf\s+(\S+)", out)
    info["iperf3"] = m.group(1) if m else "unknown"
    out = sh(["nft", "--version"], capture=True, check=False)
    m = re.search(r"v(\S+)", out)
    info["nftables"] = m.group(1) if m else "unknown"
    info["date"] = time.strftime("%Y-%m-%d")
    return info


def load_results(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"system": {}, "projects": {}}


def save_results(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fix_owner(os.path.dirname(path))
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    fix_owner(path)


def fix_owner(path):
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if uid and gid:
        try:
            os.lchown(path, int(uid), int(gid))
        except OSError:
            pass


def run_bench(args, proxies):
    work = args.work
    logdir = os.path.join(work, "logs")
    os.makedirs(logdir, exist_ok=True)
    server = HevSocks5Server(work)
    server.workers = args.workers
    if not server.load_version() or not os.path.exists(server.binary()):
        sys.exit("hev-socks5-server not built, run 'fetch' first")

    data = load_results(args.results)
    data["system"] = system_info()
    data["system"]["socks5_server"] = {"repo": server.url, "version": server.version,
                                       "conf": server.conf_text()}
    data["system"]["duration"] = args.duration
    data["system"]["loops"] = args.loops

    topo_up()
    iperf = Procs(NS_HOST, [["iperf3", "-s", "-B", ETH0_ADDR]], work,
                  os.path.join(logdir, "iperf3-server.log"))
    server.write_conf()
    socks = Procs(NS_HOST, server.argvs(), server.dir, os.path.join(logdir, "socks5-server.log"))
    time.sleep(1)
    try:
        for t in proxies:
            if not t.load_version() or not os.path.exists(t.binary()):
                log(f"{t.key}: not available, skipped (run 'fetch')")
                continue
            t.write_conf()
            res = {"version": t.version, "repo": t.url, "label": t.label,
                   "heading": t.heading, "command": t.command_md(),
                   "conf": t.conf_text(), "conf_lang": t.conf_lang,
                   "redirect": t.redirect, "redirect_lang": t.redirect_lang, "cases": {}}
            for key, extra in CASES:
                best = None
                for i in range(args.loops):
                    log(f"{t.key}: {key}" + (f" [{i + 1}/{args.loops}]" if args.loops > 1 else ""))
                    t.setup()
                    procs = Procs(NS_GUEST, t.case_argvs(key), t.dir, os.path.join(logdir, f"{t.key}.log"))
                    try:
                        wait_ready(t, procs)
                        time.sleep(1)
                        r = run_iperf(extra, args.duration, procs)
                    finally:
                        procs.stop()
                        t.teardown()
                        time.sleep(1)
                    print("\n".join(r["summary"]))
                    print(f"CPU usage: {r['cpu']:.0f}%  MEM usage: {r['mem']:.1f}M", flush=True)
                    # Keep the whole run (summary, CPU, MEM) with the highest throughput.
                    if best is None or r["gbps"] > best["gbps"]:
                        best = r
                if args.loops > 1:
                    log(f"{t.key}: {key} best of {args.loops}: {best['gbps']:g} Gbits/sec")
                res["cases"][key] = best
            data["projects"][t.key] = res
            save_results(args.results, data)
    finally:
        socks.stop()
        iperf.stop()
        topo_down()
    save_results(args.results, data)


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------

ORDER = [t.key for t in PROXIES]


def fmt_mem(mb):
    return f"{mb:.1f}M" if mb < 100 else f"{mb:.0f}M"


def gen_md(data):
    s = data["system"]
    cpu = s.get("cpu", "unknown")
    if s.get("cpu_max_ghz"):
        cpu += f" (Max {s['cpu_max_ghz']}GHz)"
    srv = s.get("socks5_server", {})
    out = [
        "# Benchmarks", "",
        "## Summary", "",
        "### Speed", "",
        "![](./res/upload-speed.png)", "![](./res/download-speed.png)", "",
        "### CPU usage", "",
        "![](./res/upload-cpu.png)", "![](./res/download-cpu.png)", "",
        "### Memory usage", "",
        "![](./res/upload-mem.png)", "![](./res/download-mem.png)", "",
        "## Hardware/Software", "",
        f"CPU: {cpu}", "",
        f"OS: {s.get('os', 'unknown')} (Linux {s.get('kernel', 'unknown')})", "",
        f"Iperf3: {s.get('iperf3', 'unknown')}", "",
        f"Nftables: {s.get('nftables', 'unknown')}", "",
        f"Date: {s.get('date', 'unknown')}", "",
    ]
    if s.get("loops", 1) > 1:
        out += [f"Results: best throughput of {s['loops']} runs per test", ""]
    out += [
        "### Socks5 server", "",
        f"Version: {srv.get('version', 'unknown')}", "",
        "```yaml",
        srv.get("conf", "").rstrip(),
        "```", "",
        "### Topology", "",
        "```",
        f"{'Namespace host':39s}Namespace guest",
        f"eth0:  {ETH0_ADDR} (dummy)",
        f"{'veth0: ' + VETH0_ADDR:39s}veth1: {VETH1_ADDR}",
        f"{'socks5 server(listen on: ' + VETH0_ADDR + ')':39s}transparent proxy(connect to: {VETH0_ADDR})",
        f"{'iperf3 server(listen on: ' + ETH0_ADDR + ')':39s}iperf3 client(connect to: {ETH0_ADDR})",
        "```", "",
        "### MTU", "",
        f"eth0/veth0/veth1: {VETH_MTU}", "",
        f"lo: {LO_MTU} (hev-socks5-tproxy)", "",
        f"{TUN_NAME}: {TUN_MTU} (hev-socks5-tunnel)", "",
        "### Reproduce", "",
        "```bash",
        "scripts/benchmark.sh all",
        "```", "",
    ]
    projects = data["projects"]
    for key in sorted(projects, key=lambda k: ORDER.index(k) if k in ORDER else 99):
        p = projects[key]
        out += [f"## {p['heading']}", "",
                f"Version: {p['version']}", "",
                "Command:", "",
                "```bash", p["command"], "```", ""]
        if p.get("conf"):
            out += [f"```{p['conf_lang']}", p["conf"].rstrip(), "```", ""]
        if p.get("redirect"):
            out += ["Redirect rules:", "",
                    f"```{p.get('redirect_lang') or ''}", p["redirect"].rstrip(), "```", ""]
        for title, prefix in (("Upload", "upload"), ("Download", "download")):
            out += [f"### {title}", ""]
            for kind in ("single", "multi"):
                c = p["cases"].get(f"{prefix}-{kind}")
                if not c:
                    continue
                out += ["```", f"$ {c['cmd']}",
                        "- - - - - - - - - - - - - - - - - - - - - - - - -"]
                out += c["summary"]
                out += [f"CPU usage: {c['cpu']:.0f}%", f"MEM usage: {fmt_mem(c['mem'])}", "```", ""]
    return "\n".join(out).rstrip() + "\n"


def write_md(args):
    data = load_results(args.results)
    if not data["projects"]:
        sys.exit(f"no results in {args.results}")
    path = os.path.join(args.out, "Benchmarks.md")
    with open(path, "w") as f:
        f.write(gen_md(data))
    fix_owner(path)
    log(f"updated {path}")


# ---------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------

def fmt_val(v):
    if v >= 100:
        return f"{v:.0f}"
    if v >= 10:
        return f"{v:.1f}".rstrip("0").rstrip(".")
    return f"{v:.2f}".rstrip("0").rstrip(".")


def gen_charts(args):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    data = load_results(args.results)
    projects = data["projects"]
    if not projects:
        sys.exit(f"no results in {args.results}")

    from matplotlib.patches import FancyBboxPatch

    metrics = {
        "speed": ("speed", "Gbps", lambda c: c["gbps"], True),
        "cpu": ("CPU usage", "% per Gbps", lambda c: c["cpu"] / c["gbps"] if c["gbps"] else 0, False),
        "mem": ("memory usage", "MB", lambda c: c["mem"], False),
    }
    res_dir = os.path.join(args.out, "res")
    os.makedirs(res_dir, exist_ok=True)
    fix_owner(res_dir)

    surface, ink, ink2, rule = "#ffffff", "#191919", "#666666", "#e6e6e6"
    series = (("Single connection", "#257de0"), ("Multiple connections", "#f47230"))
    plt.rcParams.update({
        "font.family": ["Liberation Sans", "DejaVu Sans"],
        "text.color": ink, "axes.labelcolor": ink2,
        "xtick.color": ink2, "ytick.color": ink,
    })

    for direction in ("upload", "download"):
        for mname, (title, unit, fn, higher_better) in metrics.items():
            rows = []
            for key, p in projects.items():
                s = p["cases"].get(f"{direction}-single")
                m = p["cases"].get(f"{direction}-multi")
                if s and m:
                    rows.append((key, p["label"], fn(s), fn(m)))
            # hev-socks5-tproxy first, others sorted by single connection value.
            head = [r for r in rows if r[0] == HevSocks5Tproxy.key]
            rest = sorted([r for r in rows if r[0] != HevSocks5Tproxy.key],
                          key=lambda r: r[2], reverse=higher_better)
            rows = head + rest

            n = len(rows)
            fig, ax = plt.subplots(figsize=(7, 0.9 + 0.58 * n), dpi=100)
            fig.patch.set_facecolor(surface)
            ax.set_facecolor(surface)
            vmax = max([max(r[2], r[3]) for r in rows] + [1])
            ax.set_xlim(0, vmax * 1.12)
            ax.set_ylim(-0.6, n - 0.4)
            ys = list(range(n))[::-1]
            h, gap = 0.3, 0.055

            ax.set_yticks(ys)
            ax.set_yticklabels([r[1] for r in rows], fontsize=10)
            for t, r in zip(ax.get_yticklabels(), rows):
                if r[0] == HevSocks5Tproxy.key:
                    t.set_fontweight("bold")
            ax.tick_params(axis="y", length=0, pad=8)
            ax.tick_params(axis="x", length=0, labelsize=8.5, pad=4)
            ax.xaxis.set_major_locator(plt.MaxNLocator(5))
            ax.grid(axis="x", color=rule, linewidth=0.8, zorder=0)
            ax.set_axisbelow(True)
            for sp in ("top", "right", "bottom"):
                ax.spines[sp].set_visible(False)
            ax.spines["left"].set_color("#bdbdbd")
            ax.spines["left"].set_linewidth(1)
            ax.spines["left"].set_zorder(4)

            note = "higher is better" if higher_better else "lower is better"
            fig.text(0.012, 0.975, f"{direction.capitalize()} {title}", fontsize=13,
                     fontweight="bold", va="top", ha="left")
            fig.text(0.012, 0.975 - 0.33 / fig.get_figheight(), f"{unit} · {note}",
                     fontsize=9, color=ink2, va="top", ha="left")
            for i, (label, color) in enumerate(series):
                ax.bar(0, 0, color=color, label=label)
            fig.legend(loc="upper right", bbox_to_anchor=(0.99, 0.985), ncol=2,
                       frameon=False, fontsize=9, handlelength=0.9, handleheight=0.9,
                       columnspacing=1.4, handletextpad=0.5, labelcolor=ink2)

            fig.tight_layout(rect=(0, 0, 1, 1 - 0.62 / fig.get_figheight()))

            # Bars with rounded data ends (square at the baseline).
            fig.canvas.draw()
            bb = ax.get_window_extent()
            xpp = (ax.get_xlim()[1] - ax.get_xlim()[0]) / bb.width
            ypp = (ax.get_ylim()[1] - ax.get_ylim()[0]) / bb.height
            rx = 4 * fig.dpi / 100 * xpp
            for y, r in zip(ys, rows):
                for (label, color), v, yc in ((series[0], r[2], y + (h + gap) / 2),
                                              (series[1], r[3], y - (h + gap) / 2)):
                    y0 = yc - h / 2
                    rr = min(rx, v / 2)
                    if v > 0:
                        ax.add_patch(plt.Rectangle((0, y0), max(v - rr, 0), h, color=color,
                                                   linewidth=0, zorder=3))
                        ax.add_patch(FancyBboxPatch(
                            (0, y0), v, h, linewidth=0, color=color, zorder=3,
                            boxstyle=f"round,pad=0,rounding_size={rr}",
                            mutation_aspect=ypp / xpp))
                    ax.text(v + vmax * 0.012, yc, fmt_val(v), va="center", ha="left",
                            fontsize=9, color=ink2,
                            fontweight="bold" if r[0] == HevSocks5Tproxy.key else "normal")

            path = os.path.join(res_dir, f"{direction}-{mname}.png")
            fig.savefig(path, facecolor=surface)
            plt.close(fig)
            fix_owner(path)
            log(f"generated {path}")


# ---------------------------------------------------------------------------

def fetch_all(args, proxies):
    os.makedirs(args.work, exist_ok=True)
    server = HevSocks5Server(args.work)
    for p in [server] + proxies:
        try:
            p.fetch()
            log(f"{p.key}: version {p.version}")
        except Exception as e:  # keep going, the project is skipped in 'run'
            log(f"{p.key}: fetch failed: {e}")


def main():
    ap = argparse.ArgumentParser(description="transparent proxy benchmarks")
    ap.add_argument("action", choices=["fetch", "run", "md", "chart", "all", "clean"])
    ap.add_argument("--work", default=os.environ.get("BENCH_WORK", DEFAULT_WORK),
                    help="work directory for sources, binaries and logs")
    ap.add_argument("--out", default=WIKI_DIR,
                    help="wiki directory to write Benchmarks.md and res/*.png into")
    ap.add_argument("--results", help="results JSON file (default: OUT/res/benchmarks.json)")
    ap.add_argument("--only", help="comma separated projects: " + ",".join(ORDER))
    ap.add_argument("--duration", type=int, default=10, help="iperf3 duration (s)")
    ap.add_argument("--loops", type=int, default=1,
                    help="runs per test case, the one with the highest throughput is kept")
    ap.add_argument("--workers", type=int, default=HevSocks5Server.workers,
                    help="hev-socks5-server worker threads")
    ap.add_argument("--tproxy-workers", type=int, default=HevSocks5Tproxy.workers,
                    help="hev-socks5-tproxy worker threads")
    ap.add_argument("--queues", type=int, default=HevSocks5Tunnel.queues,
                    help="hev-socks5-tunnel multi-queue processes")
    args = ap.parse_args()
    if args.loops < 1:
        ap.error("--loops must be >= 1")
    args.work = os.path.abspath(args.work)
    args.out = os.path.abspath(args.out)
    args.results = os.path.abspath(args.results or os.path.join(args.out, "res", "benchmarks.json"))
    HevSocks5Server.workers = args.workers
    HevSocks5Tunnel.queues = args.queues
    HevSocks5Tproxy.workers = args.tproxy_workers

    only = set(args.only.split(",")) if args.only else None
    if only and not only <= set(ORDER):
        sys.exit(f"unknown project in --only: {', '.join(only - set(ORDER))}")
    proxies = [P(args.work) for P in PROXIES if not only or P.key in only]

    needs_root = args.action in ("run", "all", "clean")
    if needs_root and os.geteuid() != 0:
        sys.exit("must be run as root")

    if args.action == "clean":
        topo_down()
    if args.action in ("fetch", "all"):
        fetch_all(args, proxies)
    if args.action in ("run", "all"):
        run_bench(args, proxies)
    if args.action in ("fetch", "run", "all") and os.path.isdir(args.work):
        for root, dirs, files in os.walk(args.work):
            for n in [root] + [os.path.join(root, x) for x in dirs + files]:
                fix_owner(n)
    if args.action in ("md", "all"):
        write_md(args)
    if args.action in ("chart", "all"):
        gen_charts(args)


if __name__ == "__main__":
    main()
