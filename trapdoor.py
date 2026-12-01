#!/usr/bin/env python3
# trapdoor.py
#
# opens a bunch of fake doors on ur box (ssh, telnet, ftp, http, mysql)
# and just... watches who walks in. nothing behind the doors is real lol.
# every knock, every password they try, every sketchy url, all logged.
#
# no deps. pure stdlib. python 3.9+
#
#   python3 trapdoor.py                 -> start the traps, live feed in terminal
#   python3 trapdoor.py --stats         -> hall of shame from the log
#
# run it on a box u own. dont be weird.

import argparse
import asyncio
import json
import re
import sys
from urllib.parse import unquote_plus
from collections import Counter
from datetime import datetime, timezone

LOG_FILE = "trapdoor.jsonl"
READ_LIMIT = 2048      # nobody gets to send me a novel
IDLE_TIMEOUT = 20      # u got 20s per step then ur out
MAX_CONNS = 200        # chill

# colors bc a honeypot without red text is just a log file
R, G, Y, B, M, C, DIM, RST = (
    "\033[91m", "\033[92m", "\033[93m", "\033[94m", "\033[95m", "\033[96m", "\033[2m", "\033[0m")

BANNER = rf"""{R}
  ████████╗██████╗  █████╗ ██████╗ ██████╗  ██████╗  ██████╗ ██████╗
  ╚══██╔══╝██╔══██╗██╔══██╗██╔══██╗██╔══██╗██╔═══██╗██╔═══██╗██╔══██╗
     ██║   ██████╔╝███████║██████╔╝██║  ██║██║   ██║██║   ██║██████╔╝
     ██║   ██╔══██╗██╔══██║██╔═══╝ ██║  ██║██║   ██║██║   ██║██╔══██╗
     ██║   ██║  ██║██║  ██║██║     ██████╔╝╚██████╔╝╚██████╔╝██║  ██║
     ╚═╝   ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝     ╚═════╝  ╚═════╝  ╚═════╝ ╚═╝  ╚═╝{RST}
  {DIM}doors are open. come on in.{RST}
"""

# ---------------------------------------------------------------------------
# sniffing out what kinda visitor this is
# ---------------------------------------------------------------------------

# tools that announce themselves. appreciate the honesty ngl
SCANNER_UA = re.compile(r"nmap|masscan|zgrab|nikto|sqlmap|gobuster|dirbuster|ffuf|wpscan|"
                        r"nuclei|hydra|curl|wget|python-requests|go-http-client|censys|shodan", re.I)

# stuff ppl go looking for on a web server they dont own
SKETCHY_PATHS = {
    "ENV_HUNTER": re.compile(r"\.env|\.git/|config\.php|wp-config|\.aws|id_rsa", re.I),
    "WP_ENJOYER": re.compile(r"wp-login|wp-admin|xmlrpc\.php", re.I),
    "ADMIN_HUNTER": re.compile(r"phpmyadmin|/admin|/manager/html|/console|/actuator", re.I),
    "PATH_TRAVERSAL": re.compile(r"\.\./|%2e%2e|/etc/passwd", re.I),
    "SQLI": re.compile(r"('|%27)\s*(or|and)\s|union(\s|%20)+select|sleep\(|--\s", re.I),
    "XSS": re.compile(r"<script|%3cscript|onerror=|javascript:", re.I),
    "RCE_ATTEMPT": re.compile(r";\s*(wget|curl|bash|sh)\b|\$\(|`|/bin/sh|cmd\.exe", re.I),
}

# the default creds every bot on earth tries first
LAZY_CREDS = {"root", "admin", "administrator", "user", "test", "guest", "oracle", "pi",
              "ubuntu", "support", "123456", "password", "12345678", "admin123", "toor", "1234"}


def tag_http(path, ua):
    decoded = unquote_plus(path)  # %27 tricks dont work on me
    tags = [name for name, rx in SKETCHY_PATHS.items() if rx.search(path) or rx.search(decoded)]
    if ua and SCANNER_UA.search(ua):
        tags.append("SCANNER")
    return tags


def tag_login(user, pw):
    tags = ["BRUTE_FORCE"]
    if user.lower() in LAZY_CREDS or pw.lower() in LAZY_CREDS:
        tags.append("DEFAULT_CREDS")
    if SKETCHY_PATHS["RCE_ATTEMPT"].search(user + " " + pw):
        tags.append("RCE_ATTEMPT")
    return tags


# ---------------------------------------------------------------------------
# logging + the live feed
# ---------------------------------------------------------------------------

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean(s, n=120):
    # strip control chars so nobody can mess w my terminal thru the logs
    return re.sub(r"[\x00-\x1f\x7f]", ".", s)[:n]


def record(event):
    event["time"] = now()
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")

    t = datetime.now().strftime("%H:%M:%S")
    tags = event.get("tags", [])
    color = R if any(x in tags for x in ("RCE_ATTEMPT", "SQLI", "PATH_TRAVERSAL")) else \
            Y if tags else C
    what = clean(event.get("detail", ""))
    tag_str = f" {M}[{', '.join(tags)}]{RST}" if tags else ""
    print(f"{DIM}{t}{RST}  {color}{event['ip']:<15}{RST}  {B}{event['service']:<6}{RST}  {what}{tag_str}", flush=True)


# ---------------------------------------------------------------------------
# the fake doors
# ---------------------------------------------------------------------------

async def readline(reader):
    data = await asyncio.wait_for(reader.readline(), IDLE_TIMEOUT)
    return data[:READ_LIMIT].decode("utf-8", "replace").strip()


async def fake_ssh(reader, writer, ip):
    # real ssh banner, zero real ssh behind it. we just grab their client version
    writer.write(b"SSH-2.0-OpenSSH_8.9p1 Ubuntu-3ubuntu0.6\r\n")
    await writer.drain()
    client = await readline(reader)
    tags = ["SCANNER"] if re.search(r"nmap|libssh|go|paramiko|zgrab", client, re.I) else []
    record({"ip": ip, "service": "ssh", "detail": f"client says: {client or '(nothing, shy)'}", "tags": tags})


async def fake_login(reader, writer, ip, service, banner, user_prompt, pass_prompt, fail_msg):
    # telnet + ftp style. they get 3 tries, every try gets logged, all of them fail. obviously
    writer.write(banner)
    await writer.drain()
    for _ in range(3):
        writer.write(user_prompt)
        await writer.drain()
        user = await readline(reader)
        if not user and reader.at_eof():
            return  # they left. cowards
        if service == "ftp":
            user = re.sub(r"^USER\s+", "", user, flags=re.I)
        writer.write(pass_prompt)
        await writer.drain()
        pw = await readline(reader)
        if service == "ftp":
            pw = re.sub(r"^PASS\s+", "", pw, flags=re.I)
        record({"ip": ip, "service": service, "detail": f"tried {user!r} / {pw!r}",
                "user": user, "password": pw, "tags": tag_login(user, pw)})
        await asyncio.sleep(1.5)  # make em wait a lil. bots hate this one trick
        writer.write(fail_msg)
        await writer.drain()


async def fake_telnet(reader, writer, ip):
    await fake_login(reader, writer, ip, "telnet",
                     b"\r\nUbuntu 22.04.4 LTS\r\n\r\n", b"login: ", b"Password: ",
                     b"\r\nLogin incorrect\r\n")


async def fake_ftp(reader, writer, ip):
    await fake_login(reader, writer, ip, "ftp",
                     b"220 (vsFTPd 3.0.5)\r\n", b"", b"331 Please specify the password.\r\n",
                     b"530 Login incorrect.\r\n")


LOGIN_PAGE = b"""<!doctype html><html><head><title>Admin Login</title></head>
<body style="font-family:sans-serif;background:#111;color:#ddd;display:grid;place-items:center;height:100vh">
<form method="POST" action="/login" style="background:#1b1b1b;padding:2rem;border-radius:8px">
<h3>Admin Panel</h3><input name="user" placeholder="username"><br><br>
<input name="pass" type="password" placeholder="password"><br><br><button>Sign in</button>
</form><!-- if ur reading this, hi. ur ip is already in the log :) --></body></html>"""


async def fake_http(reader, writer, ip):
    request = await readline(reader)
    headers, length = {}, 0
    while True:
        line = await readline(reader)
        if not line:
            break
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
        if len(headers) > 50:
            break
    try:
        length = min(int(headers.get("content-length", 0)), READ_LIMIT)
    except ValueError:
        length = 0
    body = ""
    if length:
        body = (await asyncio.wait_for(reader.read(length), IDLE_TIMEOUT)).decode("utf-8", "replace")

    parts = request.split(" ")
    method, path = (parts[0], parts[1]) if len(parts) >= 2 else ("?", request)
    ua = headers.get("user-agent", "")
    tags = tag_http(path + " " + body, ua)

    event = {"ip": ip, "service": "http", "detail": f"{method} {path}", "method": method,
             "path": path, "user_agent": ua, "tags": tags}
    if method == "POST" and body:
        event["detail"] += f"  body={body[:60]!r}"
        event["body"] = body[:500]
        if "user=" in body or "pass=" in body:
            event["tags"] = tags + ["BRUTE_FORCE"]
            vals = re.findall(r"(?:user|pass)\w*=([^&]*)", unquote_plus(body))
            if any(v.lower() in LAZY_CREDS for v in vals):
                event["tags"].append("DEFAULT_CREDS")
    record(event)

    # everyone gets the login page. no matter what they asked for. its the only page lol
    writer.write(b"HTTP/1.1 200 OK\r\nServer: Apache/2.4.52 (Ubuntu)\r\n"
                 b"Content-Type: text/html\r\nConnection: close\r\n"
                 b"Content-Length: " + str(len(LOGIN_PAGE)).encode() + b"\r\n\r\n" + LOGIN_PAGE)
    await writer.drain()


async def fake_mysql(reader, writer, ip):
    # just the greeting packet so scanners go "oh mysql 8 nice" and log the attempt
    greeting = b"\x0a8.0.36-0ubuntu0.22.04.1\x00" + b"\x01\x00\x00\x00" + b"abcdefgh\x00" + b"\xff\xf7"
    writer.write(len(greeting).to_bytes(3, "little") + b"\x00" + greeting)
    await writer.drain()
    try:
        data = await asyncio.wait_for(reader.read(READ_LIMIT), IDLE_TIMEOUT)
    except asyncio.TimeoutError:
        data = b""
    # username sits after a 36 byte header in the handshake response
    user = data[36:].split(b"\x00")[0].decode("utf-8", "replace") if len(data) > 36 else ""
    record({"ip": ip, "service": "mysql", "detail": f"login as {user!r}" if user else "knocked, left",
            "user": user, "tags": ["BRUTE_FORCE"] if user else []})


SERVICES = {"ssh": fake_ssh, "telnet": fake_telnet, "ftp": fake_ftp, "http": fake_http, "mysql": fake_mysql}
DEFAULT_PORTS = {"ssh": 2222, "telnet": 2323, "ftp": 2121, "http": 8080, "mysql": 3306}

active = 0


def door(service):
    handler = SERVICES[service]

    async def handle(reader, writer):
        global active
        ip = writer.get_extra_info("peername")[0]
        if active >= MAX_CONNS:
            writer.close()
            return
        active += 1
        try:
            await handler(reader, writer, ip)
        except (asyncio.TimeoutError, ConnectionError, asyncio.IncompleteReadError):
            pass  # they ghosted. rude but ok
        except Exception as e:  # never let one weird client kill the whole trap
            record({"ip": ip, "service": service, "detail": f"handler oops: {type(e).__name__}", "tags": []})
        finally:
            active -= 1
            try:
                writer.close()
            except Exception:
                pass
    return handle


async def run(ports, host):
    servers = []
    for service, port in ports.items():
        try:
            servers.append(await asyncio.start_server(door(service), host, port))
            print(f"  {G}[open]{RST} {service:<6} -> {host}:{port}", flush=True)
        except OSError as e:
            print(f"  {R}[nah]{RST}  {service:<6} -> port {port} ({e.strerror})")
    if not servers:
        sys.exit("no doors opened. check ur ports")
    print(f"\n  {DIM}logging to {LOG_FILE}. ctrl+c to close up shop{RST}\n")
    await asyncio.gather(*(s.serve_forever() for s in servers))


# ---------------------------------------------------------------------------
# hall of shame
# ---------------------------------------------------------------------------

def stats():
    try:
        events = [json.loads(l) for l in open(LOG_FILE, encoding="utf-8") if l.strip()]
    except FileNotFoundError:
        sys.exit("no log yet. go open the doors first")

    def top(counter, title, n=10):
        print(f"\n{Y}{title}{RST}")
        for item, count in counter.most_common(n):
            print(f"  {count:>5}  {clean(str(item), 70)}")

    print(BANNER)
    print(f"  {len(events)} events from {len({e['ip'] for e in events})} unique visitors")
    top(Counter(e["ip"] for e in events), "most persistent visitors")
    top(Counter(e["service"] for e in events), "favourite doors")
    top(Counter(t for e in events for t in e.get("tags", [])), "what they were up to")
    top(Counter(e["password"] for e in events if e.get("password")), "passwords they actually tried")
    top(Counter(e["user"] for e in events if e.get("user")), "usernames")
    top(Counter(e["path"] for e in events if e.get("path")), "paths they went looking for")
    print()


def main():
    global LOG_FILE
    ap = argparse.ArgumentParser(description="trapdoor - fake doors, real logs")
    ap.add_argument("--host", default="0.0.0.0", help="where to listen (default: everywhere)")
    ap.add_argument("--only", nargs="+", choices=SERVICES, help="only open some doors")
    for s, p in DEFAULT_PORTS.items():
        ap.add_argument(f"--{s}-port", type=int, default=p)
    ap.add_argument("--log", default=LOG_FILE)
    ap.add_argument("--stats", action="store_true", help="show the hall of shame and dip")
    args = ap.parse_args()

    LOG_FILE = args.log
    if args.stats:
        return stats()

    chosen = args.only or list(SERVICES)
    ports = {s: getattr(args, f"{s}_port") for s in chosen}
    print(BANNER)
    try:
        asyncio.run(run(ports, args.host))
    except KeyboardInterrupt:
        print(f"\n  {DIM}doors closed. run --stats to see who showed up{RST}")


if __name__ == "__main__":
    main()
