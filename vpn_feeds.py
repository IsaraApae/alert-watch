#!/usr/bin/env python3
"""Read the animeruka feed through free Thai VPN Gate servers, alongside watch.py.

animeruka only answers visitors in Thailand, so GitHub's own servers can't read it. This runs in the background while
watch.py does its other checks: it connects to the server that worked last time straight away, and to every usable
Thai server from VPN Gate (a free volunteer network run by the University of Tsukuba) at once as soon as VPN Gate's list
comes. It reads the feed through each one as soon as it's up, saves the first good copy to feeds/animeruka.xml and
writes feeds/done at once, which watch.py waits for before it reads it; the reads still going through the other
servers are then stopped, not waited for. The tunnels carry only these
requests (curl is tied to the tunnel by name): the runner's own routes and DNS never change, so watch.py, git and LINE
are unaffected throughout. Ordinary requests only (watch.py's usual user agent): this changes where the request comes
from, not what it looks like. It never fails the job: when no Thai server works, watch.py reads the feed directly and
reports the failure as before.
"""
import base64, binascii, csv, io, queue, re, shlex, shutil, signal, socket, subprocess, sys, tempfile, threading, time, urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from watch import FEEDS, UA

SITE = "animeruka"
URL = FEEDS[SITE]
SERVER_LIST = "https://www.vpngate.net/api/iphone/"  # VPN Gate's live server list (CSV)
TRACE = "https://www.cloudflare.com/cdn-cgi/trace"  # says which country this connection comes from (loc=TH)
OUT = Path(__file__).parent / "feeds"
DONE = OUT / "done"  # written when this has finished, whatever happened: watch.py waits for it (watch.FEED_WAIT)
# servers tried (all at once), seconds each may take to connect, seconds for everything (keep under watch.py's
# FEED_WAIT), seconds to check a server's port before trying it, seconds curl may take to read the feed
TRIES, CONNECT_WAIT, DEADLINE, PROBE_WAIT, READ_WAIT = 10, 30, 150, 3, 15
START = time.time()
# VPN Gate's servers use older encryption than Ubuntu's OpenVPN allows by default; these options let it connect.
# --route-nopull: the server's routes (its "send everything through me") are ignored, so only curl uses the tunnel.
OPENVPN_OPTS = ["--data-ciphers", "AES-256-GCM:AES-128-GCM:CHACHA20-POLY1305:AES-128-CBC",
                "--data-ciphers-fallback", "AES-128-CBC", "--tls-cipher", "DEFAULT:@SECLEVEL=0", "--route-nopull",
                "--connect-retry-max", "1", "--connect-timeout", "8",  # (189 good ones, Jan 2027: connected and read within 7.6)
                 "--verb", "3", "--script-security", "1"]
# The only OpenVPN settings taken from a server's config: every VPN Gate config uses the first twelve and the ca, cert
# and key blocks (checked on all 99 of its servers, Nov 2026), the rest are harmless ones a server might add. Anything
# else is dropped: scripts (up, plugin, script-security), routes, includes. The configs come from volunteers' servers,
# and OpenVPN runs as root on a runner that can push to this repository.
SAFE_DIRECTIVES = {"dev", "proto", "remote", "cipher", "data-ciphers", "auth", "resolv-retry", "nobind", "persist-key",
                   "persist-tun", "client", "verb", "data-ciphers-fallback", "tls-client", "remote-cert-tls", "key-direction",
                   "comp-lzo", "float", "auth-nocache", "keepalive", "reneg-sec", "tun-mtu", "mssfix", "explicit-exit-notify"}
SAFE_BLOCKS = {"ca", "cert", "key", "tls-auth", "tls-crypt"}
CONNECTED = "Initialization Sequence Completed"
GAVE_UP = ("SIGUSR1[soft", "SIGTERM", "AUTH_FAILED", "Exiting due to fatal error")  # OpenVPN failed or is starting over
DEBS = Path(__file__).parent / "debs"  # the OpenVPN packages, kept between runs by the workflow's cache step
LAST = Path(__file__).parent / "vpn_last.ovpn"  # the last server that worked, tried first (committed with the state)
# Install OpenVPN from the packages kept from an earlier run: no package lists to read, nothing to download. Without
# them (the first run, or the runner changed Ubuntu version), apt downloads them into debs/ for the cache to keep,
# without `apt-get update` (slow on GitHub's runners, which list many extra repositories) unless the runner's package
# list is too old. Either way: skip the recommended extras and the manual-page index rebuild, and don't wait for each
# file to reach the disk (--force-unsafe-io; the runner is thrown away after the job). If the kept packages no longer
# fit the runner, apt -f fills in what's missing. lock and partial/ are apt's own, and the cache can't read them.
# rp_filter off: answers arriving through a tunnel would otherwise be dropped, the runner's way out being its own network.
INSTALL = ("sudo sysctl -qw net.ipv4.conf.all.rp_filter=0 net.ipv4.conf.default.rp_filter=0; "
           "command -v openvpn >/dev/null && exit 0; sudo rm -f /var/lib/man-db/auto-update; "
           f"d={shlex.quote(str(DEBS))}; "
           "a() { sudo apt-get install -y -qq --no-install-recommends -o Dpkg::Options::=--force-unsafe-io \"$@\"; }; "
           # the kept packages are only unpacked (to /tmp/ovpn), not installed: dpkg -i took 2 to 14 seconds of every
           # check (its database, its triggers), unpacking takes none to speak of. /usr/local/bin/openvpn runs the
           # unpacked program with the unpacked libraries; if that doesn't start, they're installed as before.
           "r=/tmp/ovpn; w=/usr/local/bin/openvpn; "
           "if ls \"$d\"/*.deb >/dev/null 2>&1; then mkdir -p $r; for f in \"$d\"/*.deb; do dpkg-deb -x \"$f\" $r; done; "
           "printf '#!/bin/sh\\nLD_LIBRARY_PATH=%s exec %s \"$@\"\\n' $r/usr/lib/x86_64-linux-gnu $r/usr/sbin/openvpn "
           "| sudo tee $w >/dev/null; sudo chmod +x $w; "
           "openvpn --version 2>&1 | grep -q '^OpenVPN ' && exit 0; sudo rm -f $w; "
           "sudo dpkg --force-unsafe-io -i \"$d\"/*.deb >/dev/null || a -f; "
           "command -v openvpn >/dev/null && exit 0; fi; "
           "sudo rm -rf \"$d\"; mkdir -p \"$d/partial\"; o=\"-oDir::Cache::Archives=$d/\"; "
           "a \"$o\" openvpn || { sudo apt-get update -qq && a \"$o\" openvpn; }; sudo rm -rf \"$d/partial\" \"$d/lock\"")


def safe_config(text):
    """A server's OpenVPN config with only SAFE_DIRECTIVES and the SAFE_BLOCKS kept (comments dropped too)."""
    out, block, keep = [], None, False
    for line in text.splitlines():
        s = line.strip()
        if block:  # inside an inline block: kept whole if it's a certificate, else skipped, up to its end tag
            if keep:
                out.append(s)
            if s == f"</{block}>":
                block = None
            continue
        tag = re.fullmatch(r"<([\w-]+)>", s)
        if tag:
            block, keep = tag[1], tag[1] in SAFE_BLOCKS
            if keep:
                out.append(s)
        elif s and s[0] not in "#;" and s.split()[0] in SAFE_DIRECTIVES:
            out.append(s)
    return "\n".join(out) + "\n"


def server_list(again=4):
    """VPN Gate's list as it sends it. It usually comes within seconds but sometimes takes 15: when it hasn't in `again`
    seconds, or failed, it's asked for once more alongside, and the first answer counts."""
    got, asked, failed, error = queue.Queue(), 0, 0, None

    def ask():
        try:
            req = urllib.request.Request(SERVER_LIST, headers={"User-Agent": UA})
            got.put(urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace"))
        except Exception as e:
            got.put(e)

    while failed < 2:
        if asked < 2:
            threading.Thread(target=ask, daemon=True).start()
            asked += 1
        try:
            answer = got.get(timeout=again if asked < 2 else 20)
        except queue.Empty:
            if asked < 2:
                continue
            break
        if isinstance(answer, str):
            return answer
        failed, error = failed + 1, answer
    raise error or TimeoutError("no answer in time")


def thai_servers():
    """VPN Gate's Thai servers, best score first: [(ip, score, config text)]. A row it can't read is skipped."""
    text = server_list()
    lines = [l for l in text.splitlines() if l and not l.startswith("*")]  # "*vpn_servers" and "*" frame the CSV
    lines[0] = lines[0].lstrip("#")  # the header row starts "#HostName,IP,Score,..."
    rows = [r for r in csv.DictReader(io.StringIO("\n".join(lines)))
            if r.get("CountryShort") == "TH" and r.get("OpenVPN_ConfigData_Base64")]
    servers = []
    for r in rows:
        try:
            servers.append((int(r.get("Score") or 0), r["IP"], r["Score"],
                            base64.b64decode(r["OpenVPN_ConfigData_Base64"]).decode("utf-8", "replace")))
        except (ValueError, binascii.Error):
            print(f"VPN: skipped a server VPN Gate listed oddly ({r.get('IP')})")
    return [(ip, score, config) for _, ip, score, config in sorted(servers, key=lambda s: s[0], reverse=True)]


def answers(config):
    """False if the server's OpenVPN port refuses or ignores a TCP connection; True if it accepts, or uses UDP (which
    can't be checked without OpenVPN)."""
    proto, remote = "udp", None
    for line in config.splitlines():
        words = line.split()
        if len(words) >= 2 and words[0] == "proto":
            proto = words[1]
        elif len(words) >= 3 and words[0] == "remote" and remote is None:
            if not words[2].isdigit():
                return False  # no port it can be reached on
            remote = (words[1], int(words[2]))
            if len(words) >= 4:
                proto = words[3]
    if remote is None or not proto.startswith("tcp"):
        return True
    try:
        socket.create_connection(remote, PROBE_WAIT).close()
        return True
    except OSError:
        return False


STOP = threading.Event()  # the feed is in: the reads still going through other tunnels are stopped, not waited for
CURLS, CURLS_LOCK = set(), threading.Lock()


def stop_reads():
    STOP.set()
    with CURLS_LOCK:
        for p in CURLS:
            p.kill()


def curl(url, dev):
    """A page's text through this tunnel only; '' if it fails or once the feed is in. --compressed: the feed comes
    gzipped, much smaller."""
    if STOP.is_set():
        return ""
    p = subprocess.Popen(["curl", "-s", "--compressed", "--connect-timeout", "5", "--max-time", str(READ_WAIT),
                          "--noproxy", "*", "--interface", f"if!{dev}", "-A", UA, url], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    with CURLS_LOCK:
        CURLS.add(p)
    if STOP.is_set():  # stopped while it was starting
        p.kill()
    try:
        out, _ = p.communicate()
    finally:
        with CURLS_LOCK:
            CURLS.discard(p)
    return out.decode("utf-8", "replace") if p.returncode == 0 else ""


class Tunnel:
    """One OpenVPN connection to one server, on its own tun device."""

    def __init__(self, n, ip, config, tmp):
        self.ip, self.dev, self.config = ip, f"tun{n}", safe_config(config)  # also what vpn_last.ovpn keeps
        cfg, auth, self.log, self.pid = (tmp / f"vpn{n}.{x}" for x in ("ovpn", "auth", "log", "pid"))
        cfg.write_text(self.config, encoding="utf-8")
        auth.write_text("vpn\nvpn\n", encoding="utf-8")  # VPN Gate's public login
        self.log.write_text("", encoding="utf-8")
        self.until = min(time.time() + CONNECT_WAIT, START + DEADLINE)
        self.proc = subprocess.Popen(["sudo", "openvpn", "--config", str(cfg), "--auth-user-pass", str(auth), *OPENVPN_OPTS,
                                      "--dev", self.dev, "--writepid", str(self.pid), "--log", str(self.log)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def state(self):
        """'up', 'waiting', or why it failed."""
        text = self.log.read_text(encoding="utf-8", errors="replace")
        if CONNECTED in text:
            return "up"
        gave_up = next((l for l in text.splitlines() if any(s in l for s in GAVE_UP)), None)
        if gave_up:
            return gave_up.strip()[-120:]
        if self.proc.poll() is not None:
            return "OpenVPN stopped"
        return "waiting" if time.time() < self.until else f"not connected after {CONNECT_WAIT}s"

    def stop(self):
        try:
            subprocess.run(["sudo", "kill", self.pid.read_text(encoding="utf-8").strip()], capture_output=True)
        except OSError:  # no pid file yet
            subprocess.run(["sudo", "pkill", "-f", "--", f"--dev {self.dev} "], capture_output=True)


def read_through(tunnel):
    """The feed through this tunnel; '' if the site didn't send it (and says why). Getting the feed at all proves the
    tunnel comes out in Thailand, so where it comes out is only asked when it fails."""
    page = curl(URL, tunnel.dev)
    if "<rss" in page[:1000]:
        return page
    if STOP.is_set():  # stopped because another server had it: nothing to report
        return ""
    loc = next((l[4:] for l in curl(TRACE, tunnel.dev).splitlines() if l.startswith("loc=")), "?")
    why = f"it exits in {loc}, not Thailand" if loc != "TH" else repr(" ".join(page[:120].split()))
    print(f"VPN: {SITE} didn't send its feed through {tunnel.ip}: {why}")
    return ""


def find_servers(found):
    """Put each of VPN Gate's Thai servers that answers in the queue `found`, (ip, score, config text), as soon as it
    does: one that never answers takes PROBE_WAIT seconds to give up on, and must not hold the good ones up."""
    servers = thai_servers()
    if not servers:
        print("VPN: no Thai servers in VPN Gate's list right now")
        return

    def check(server):
        ok = answers(server[2])
        if ok:
            found.put(server)
        return ok

    with ThreadPoolExecutor(len(servers)) as pool:
        up = list(pool.map(check, servers))
    if not all(up):
        print(f"VPN: {up.count(False)} of {len(servers)} Thai servers don't answer, skipped")


def last_server():
    """The server that read the feed last time, as (ip, None, config text), or None. vpn_last.ovpn is its OpenVPN
    config under two comment lines, the first just its IP."""
    try:
        ip, _, config = LAST.read_text(encoding="utf-8").split("\n", 2)
    except (OSError, ValueError):
        return None
    return (ip[2:].strip(), None, config) if ip.startswith("# ") and config.strip() else None


def connect_and_read(first, found, listed):
    """Connect to the last server that worked straight away, and to the others as they turn up in the queue
    `found` (listed, a Future, is done once all of them have), all at once. Read the feed through each as soon as it's up, in the background so a slow one
    holds up no other. The first copy of the feed wins, and its server is kept for next time."""
    with tempfile.TemporaryDirectory() as d, ThreadPoolExecutor(TRIES) as pool:
        try:
            live, reading, tried = [], {}, set()  # tunnels connecting; {feed being read: its tunnel}; IPs tried

            def start(servers):
                for ip, score, config in servers:
                    if ip not in tried and len(tried) < TRIES and time.time() < START + DEADLINE - 5:
                        print(f"VPN: trying Thai server {ip} ({f'score {score}' if score else 'worked last time'})")
                        live.append(Tunnel(len(tried), ip, config, Path(d)))
                        tried.add(ip)

            start([first] if first else [])
            have_list = False
            while (live or reading or not have_list) and time.time() < START + DEADLINE:
                if not have_list:
                    have_list = listed.done()  # asked first: nothing is added to the queue after that
                    while not found.empty():
                        start([found.get()])
                    if have_list and (e := listed.exception()):
                        print(f"VPN: couldn't read VPN Gate's list: {type(e).__name__}: {e}")
                for t in list(live):
                    state = t.state()
                    if state == "waiting":
                        continue
                    live.remove(t)
                    if state == "up":
                        reading[pool.submit(read_through, t)] = t
                    else:
                        print(f"VPN: {t.ip} didn't connect: {state}")
                        t.stop()
                for f in [f for f in reading if f.done()]:
                    t = reading.pop(f)
                    page = f.result() if not f.exception() else ""
                    if page:
                        (OUT / f"{SITE}.xml").write_text(page, encoding="utf-8")
                        DONE.touch()  # watch.py can read it now, not once the other tunnels' reads have timed out
                        stop_reads()
                        print(f"VPN: Thai server {t.ip} ok after {time.time() - START:.0f}s, saved {SITE}")
                        if not first or t.ip != first[0]:
                            LAST.write_text(f"# {t.ip}\n# the VPN Gate server that last read the {SITE} feed: "
                                            f"vpn_feeds.py tries it first\n{t.config}", encoding="utf-8")
                        return True
                    t.stop()
                time.sleep(0.2)
            return False
        finally:  # before the pool closes: reads still going through the other tunnels then end at once
            stop_reads()
            subprocess.run(["sudo", "pkill", "-x", "openvpn"], capture_output=True)


def main():
    OUT.mkdir(exist_ok=True)
    for f in [*OUT.glob("*.xml"), DONE]:
        f.unlink(missing_ok=True)
    install = subprocess.Popen(["bash", "-c", INSTALL], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # VPN Gate's list is read in the background meanwhile: the last server that worked needn't wait for it. A thread of
    # its own (daemon) so that a slow list never keeps this from finishing once the feed is in.
    found, listed = queue.Queue(), Future()

    def read_list():
        try:
            listed.set_result(find_servers(found))
        except Exception as e:
            listed.set_exception(e)

    threading.Thread(target=read_list, daemon=True).start()
    try:
        install.wait(timeout=max(1, START + DEADLINE - CONNECT_WAIT - time.time()))
    except subprocess.TimeoutExpired:
        install.kill()  # reported below as not installed
    if not shutil.which("openvpn"):
        print("VPN: couldn't install OpenVPN; watch.py reads the feed directly")
        return
    print(f"VPN: ready after {time.time() - START:.0f}s")
    if not connect_and_read(last_server(), found, listed):
        print("VPN: no Thai server worked; watch.py reads the feed directly")


def test():
    """Offline: no VPN, no requests, nothing sent. Run: python3 vpn_feeds.py test"""
    global OUT, DONE, LAST
    from unittest import mock
    made, real_answers = [], answers

    class FakeTunnel:  # "good" connects at once, any other server never does
        def __init__(self, n, ip, config, tmp):
            self.ip, self.config = ip, config
            made.append((ip, time.time()))

        def state(self):
            return "up" if self.ip == "good" else "AUTH_FAILED"

        def stop(self):
            pass

    def slow_probe(config):
        time.sleep(1 if config == "dead" else 0)
        return config != "dead"

    def go(first, servers):
        made.clear()
        STOP.clear()
        found, listed = queue.Queue(), Future()

        def find():
            try:
                listed.set_result(find_servers(found))
            except Exception as e:
                listed.set_exception(e)

        began = time.time()
        with mock.patch.multiple(__name__, thai_servers=servers, answers=slow_probe, Tunnel=FakeTunnel,
                                 read_through=lambda t: "<rss>"), mock.patch("subprocess.run"), mock.patch("builtins.print"):
            threading.Thread(target=find, daemon=True).start()
            return connect_and_read(first, found, listed), time.time() - began

    with tempfile.TemporaryDirectory() as d:
        OUT = Path(d)
        DONE, LAST = OUT / "done", OUT / "last"
        # a server that doesn't answer holds up no other; the one that worked is kept for next time
        ok, took = go(("old", None, "x"), lambda: [("dead", "9", "dead"), ("good", "5", "x")])
        assert ok and took < 0.9 and [ip for ip, _ in made] == ["old", "good"], (ok, took, made)
        assert DONE.exists() and (OUT / f"{SITE}.xml").read_text() == "<rss>" and last_server()[0] == "good"
        # none works, the list is empty or can't be read: it gives up, once every server has been looked at
        assert not go(None, lambda: [("bad", "9", "x"), ("dead", "5", "dead")])[0] and [ip for ip, _ in made] == ["bad"]
        assert not go(None, lambda: [])[0] and not go(None, lambda: 1 / 0)[0]
    # the list: a slow answer is asked for again, a failed one too, and two failures are reported
    reply = lambda text, wait=0: lambda *a, **k: (time.sleep(wait), io.BytesIO(text))[1]
    for replies, want in (([reply(b"slow", 1), reply(b"fast")], "fast"), ([OSError("x"), reply(b"2nd")], "2nd"), ([reply(b"1st")], "1st")):
        calls = iter(replies)

        def urlopen(*a, **k):
            r = next(calls)
            if isinstance(r, Exception):
                raise r
            return r()
        with mock.patch("urllib.request.urlopen", urlopen):
            assert server_list(again=0.2) == want
    with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
        try:
            server_list(again=0.2)
            raise AssertionError("two failures must be reported")
        except OSError:
            pass
    assert real_answers("proto udp\nremote 1.2.3.4 99") and not real_answers("remote 1.2.3.4 x")
    assert safe_config("up /bin/sh\nproto tcp\n<ca>\nA\n</ca>\n") == "proto tcp\n<ca>\nA\n</ca>\n"
    print("ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]:
        test()
        sys.exit(0)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # stopped from outside: still close the tunnels and write DONE
    try:
        main()
    except Exception as e:  # never fail the job: watch.py carries on and reports the sites it couldn't read
        print(f"VPN: failed: {type(e).__name__}: {e}")
    finally:
        OUT.mkdir(exist_ok=True)
        DONE.touch()
    sys.exit(0)
