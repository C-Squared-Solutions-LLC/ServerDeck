"""Phone access and push alerts.

Remote page: a second listener (127.0.0.1:8788 by default) serves the same dashboard, but only after a
login with the remote password. Nothing reaches it from outside by itself - put Tailscale (or another
private tunnel) in front of it: `tailscale serve --bg --https=443 http://127.0.0.1:8788` makes it
https://<pc>.<tailnet>.ts.net on your own devices only. The page installs on a phone as an app (web/
manifest + service worker). The local page (8787) never asks for a password and is the only place the
password, the alerts and the sessions can be changed.

Direct connect (for a PC with a static IP and its own firewall, instead of Tailscale): the same login page
is also served over HTTPS on every network interface (port 7443 by default) with your certificate - e.g.
Let's Encrypt PEM files from win-acme for a name that points at the static IP. It only starts with the
password AND an authenticator-app code (TOTP) set up, locks out an address after 5 wrong logins (and
everyone after 30), and opens its port in Windows Firewall while it runs. The TLS handshake happens in
the connection's own thread, so a client that stalls can't hold up the listener.

Alerts: critical events (crashes, crash loops, failed starts/updates, "struggling", ServerDeck itself
starting after a reboot or power cut, logins) are pushed to the ntfy app (ntfy.sh or your own ntfy
server) on a long random topic. An optional heartbeat URL (e.g. healthchecks.io) is pinged every 5
minutes so you also hear when the whole PC is down - something the PC itself can't tell you.

Secrets (password hash, session hashes, topic, tokens) live in remote.json - never commit it.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import secrets
import shutil
import ssl
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from urllib.parse import quote

import qr
import winproc

log = logging.getLogger("serverdeck.remote")

SESSION_IDLE = 30 * 86400          # a phone stays logged in while it's used at least once a month
LOCK_FAILS, LOCK_WINDOW = 5, 900   # 5 wrong logins in 15 min lock that address for 15 min ...
GLOBAL_FAILS = 30                  # ... and 30 from anywhere lock everyone out for 15 min
PBKDF2_ITER = 300_000
COOKIE = "__Host-sd"               # __Host-: only over HTTPS, only from this exact host
HEARTBEAT_EVERY = 300
REPEAT_AFTER = 900                 # the same alert again only after 15 min
PUBLIC_PORT = 7443
FW_RULE = "ServerDeck - phone (TCP)"


def _hash_pw(password, salt, iterations=PBKDF2_ITER):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), iterations).hex()


def _tok_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def totp_at(secret, counter):
    """RFC 6238 code (SHA-1, 6 digits, 30 s) - what Google Authenticator, Authy, 1Password... show."""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = h[-1] & 15
    return f"{(struct.unpack('>I', h[o:o + 4])[0] & 0x7fffffff) % 1_000_000:06d}"


def totp_match(secret, code, after=-1):
    """The time step the code belongs to (now, or 30 s either side for clock drift), if it's newer than
    `after` (a code can't be used twice) - else None."""
    code = re.sub(r"\s", "", str(code or ""))
    now = int(time.time() // 30)
    for c in (now, now - 1, now + 1):
        if c > after and hmac.compare_digest(totp_at(secret, c), code):
            return c
    return None


def cert_expiry(path):
    try:
        return datetime.strptime(ssl._ssl._test_decode_cert(path)["notAfter"], "%b %d %H:%M:%S %Y %Z").timestamp()
    except Exception:
        return None


class Remote:
    def __init__(self, mgr, path):
        self.mgr = mgr
        self.path = path
        self.lock = threading.Lock()
        try:
            self.d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.d = {}
        self.d.setdefault("sessions", {})
        self.d.setdefault("ntfy", {"server": "https://ntfy.sh", "topic": "", "token": ""})
        self.d.setdefault("public", {"enabled": False, "port": PUBLIC_PORT, "cert": "", "key": ""})
        self.fails = {}                      # address -> times of wrong logins
        self.ip_locked = {}                  # address -> locked until
        self.all_fails = []
        self.locked_until = 0                # everyone
        self.q = queue.Queue(maxsize=200)
        self.server_cls = self.handler_cls = None      # set by serverdeck.main(): the HTTPS listener
        self.public = None                   # the running HTTPS server
        self.public_ctx = self.public_error = None
        self.cert_mtime = 0
        self.recent = {}                     # alert key -> last sent
        self.last_push = self.last_error = None
        self.last_beat = self.beat_error = None

    def save(self):
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.d, indent=2), encoding="utf-8")
            tmp.replace(self.path)

    # ---- password + sessions ----
    def password_set(self):
        return bool(self.d.get("password"))

    def set_password(self, password):
        salt = secrets.token_hex(16)
        self.d["password"] = {"salt": salt, "iter": PBKDF2_ITER, "hash": _hash_pw(password, salt)}
        self.d["sessions"] = {}              # a new password logs every phone out
        self.save()

    def totp_on(self):
        return bool((self.d.get("totp") or {}).get("confirmed"))

    def login(self, password, code, agent, client, ip):
        """-> (token, None) or (None, why). `client` is for people (may name the Tailscale user),
        `ip` is what lockouts count against."""
        now = time.time()
        until = max(self.locked_until, self.ip_locked.get(ip, 0))
        if now < until:
            return None, f"too many wrong logins - try again in {int(until - now) // 60 + 1} min"
        pw = self.d.get("password")
        if not pw:
            return None, "no remote password is set - set one on the PC (Phone & alerts)"
        ok = hmac.compare_digest(_hash_pw(password, pw["salt"], pw["iter"]), pw["hash"])
        step = None
        if ok and self.totp_on():
            t = self.d["totp"]
            step = totp_match(t["secret"], code, t.get("last", -1))
            ok = step is not None
        if not ok:
            self.fails[ip] = [t for t in self.fails.get(ip, []) if now - t < LOCK_WINDOW] + [now]
            self.all_fails = [t for t in self.all_fails if now - t < LOCK_WINDOW] + [now]
            if len(self.all_fails) >= GLOBAL_FAILS:
                self.locked_until, self.all_fails = now + LOCK_WINDOW, []
                self.alert(5, "Remote login locked for everyone", f"{GLOBAL_FAILS} wrong logins in 15 minutes "
                                                                  f"(last from {client}) - nobody can log in for 15 minutes",
                           "rotating_light")
            elif len(self.fails[ip]) >= LOCK_FAILS:
                self.ip_locked[ip] = now + LOCK_WINDOW
                self.fails.pop(ip)
                self.alert(5, "Remote login locked", f"{LOCK_FAILS} wrong logins from {client} - "
                                                     f"that address is locked out for 15 minutes", "rotating_light")
            for a in [a for a, u in self.ip_locked.items() if u < now]:
                del self.ip_locked[a]
            return None, "wrong password or code" if self.totp_on() else "wrong password"
        self.fails.pop(ip, None)
        if step is not None:
            self.d["totp"]["last"] = step
        token = secrets.token_urlsafe(32)
        self.d["sessions"][_tok_hash(token)] = {"created": now, "seen": now, "agent": agent[:120], "client": client}
        self.save()
        self.alert(3, "New remote login", f"{_device(agent)} from {client}", "key")
        return token, None

    def check(self, token):
        if not token or not self.password_set():
            return False
        h = _tok_hash(token)
        s = self.d["sessions"].get(h)
        now = time.time()
        if not s or now - s["seen"] > SESSION_IDLE:
            return False
        if now - s["seen"] > 3600:           # don't rewrite the file on every request
            s["seen"] = now
            self.save()
        return True

    def logout(self, token):
        if token and self.d["sessions"].pop(_tok_hash(token), None):
            self.save()

    def logout_all(self):
        self.d["sessions"] = {}
        self.save()

    # ---- local-only settings API (POST /api/remote from the PC's own page) ----
    def api(self, body):
        a = body.get("action")
        if a == "password":
            pw = str(body.get("password") or "")
            if len(pw) < 10:
                return 400, {"error": "use at least 10 characters"}
            self.set_password(pw)
            self.mgr.events.add("info", None, "remote password changed - all phones logged out")
            return 200, {"ok": True}
        if a == "logout_all":
            self.logout_all()
            self.mgr.events.add("info", None, "remote: every phone logged out")
            return 200, {"ok": True}
        if a == "ntfy":
            n = self.d["ntfy"]
            server = str(body.get("server") or n.get("server") or "https://ntfy.sh").strip().rstrip("/")
            if not re.fullmatch(r"https://[\w.-]+(:\d+)?(/[\w.-]+)*", server):
                return 400, {"error": "the ntfy server must be an https:// address"}
            n["server"] = server
            if body.get("new_topic") or not n.get("topic"):
                n["topic"] = "sd-" + secrets.token_urlsafe(18).replace("_", "x").replace("-", "y")
            if "token" in body and body["token"] != "":
                n["token"] = str(body["token"]).strip()
            if body.get("clear_token"):
                n["token"] = ""
            self.save()
            return 200, {"ok": True, **self.secrets_view()}
        if a == "settings":
            for k in ("public_url", "heartbeat_url"):
                if k in body:
                    v = str(body[k] or "").strip()
                    if v and not v.startswith("https://"):
                        return 400, {"error": f"{k.replace('_', ' ')} must start with https://"}
                    self.d[k] = v
            if "notify_recovered" in body:
                self.d["notify_recovered"] = bool(body["notify_recovered"])
            self.save()
            return 200, {"ok": True, **self.secrets_view()}
        if a == "totp_new":
            if self.d["public"].get("enabled"):
                return 400, {"error": "turn direct connect off first - it needs the codes"}
            secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
            self.d["totp"] = {"secret": secret, "confirmed": False}
            self.save()
            host = urllib.parse.urlparse(self.d.get("public_url") or "").hostname or "remote"
            uri = f"otpauth://totp/ServerDeck:{quote(host)}?secret={secret}&issuer=ServerDeck"
            return 200, {"secret": " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)),
                         "uri": uri, "qr": qr.svg(uri)}
        if a == "totp_confirm":
            t = self.d.get("totp") or {}
            step = t.get("secret") and totp_match(t["secret"], body.get("code"))
            if step is None or not t.get("secret"):
                return 400, {"error": "that code doesn't match - check the phone's clock and try the next one"}
            t.update(confirmed=True, last=step)
            self.logout_all()                # from now on every login needs a code
            self.mgr.events.add("info", None, "remote: authenticator codes turned on - all phones logged out")
            return 200, {"ok": True}
        if a == "totp_off":
            if self.d["public"].get("enabled"):
                return 400, {"error": "turn direct connect off first - it needs the codes"}
            self.d.pop("totp", None)
            self.save()
            self.mgr.events.add("info", None, "remote: authenticator codes turned off")
            return 200, {"ok": True}
        if a == "public":
            p = self.d["public"]
            try:
                port = int(body.get("port", p.get("port", PUBLIC_PORT)))
            except (TypeError, ValueError):
                port = 0
            if not 1024 <= port <= 65535 or port in (8787, 8788):
                return 400, {"error": "pick a port from 1024 to 65535 (not 8787/8788)"}
            p.update(port=port, cert=str(body.get("cert", p.get("cert")) or "").strip().strip('"'),
                     key=str(body.get("key", p.get("key")) or "").strip().strip('"'),
                     enabled=bool(body.get("enabled")))
            if p["enabled"]:
                why = self.public_blocker()
                if why:
                    p["enabled"] = False
                    self.save()
                    return 400, {"error": why}
            self.save()
            self.apply_public()
            if p["enabled"] and not self.public:
                return 500, {"error": self.public_error or "could not start"}
            return 200, {"ok": True}
        if a == "test":
            if not self.d["ntfy"].get("topic"):
                return 400, {"error": "make a topic first"}
            ok, why = self.push({"title": "ServerDeck test", "message": "Alerts reach this phone.",
                                 "priority": 3, "tags": ["white_check_mark"]})
            return (200, {"ok": True}) if ok else (502, {"error": why})
        if a == "detect":
            return 200, {"tailscale": tailscale_name()}
        return 400, {"error": "unknown action"}

    # ---- direct connect: HTTPS on all interfaces ----
    def public_blocker(self):
        p = self.d["public"]
        if not self.password_set():
            return "set the remote password first"
        if not self.totp_on():
            return "turn on authenticator codes first - direct connect is open to the whole internet"
        for k in ("cert", "key"):
            if not p.get(k) or not os.path.isfile(p[k]):
                return f"the {'certificate' if k == 'cert' else 'private key'} file wasn't found: {p.get(k) or '(empty)'}"
        try:
            self.make_ctx()
        except (ssl.SSLError, OSError) as e:
            return f"the certificate and key don't load: {e}"
        return None

    def make_ctx(self):
        p = self.d["public"]
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(p["cert"], p["key"])
        self.cert_mtime = max(os.path.getmtime(p["cert"]), os.path.getmtime(p["key"]))
        return ctx

    def apply_public(self):
        """Start, restart or stop the HTTPS listener to match the settings."""
        if self.public:
            srv, self.public = self.public, None
            srv.shutdown()
            srv.server_close()
        self.firewall(None)
        p = self.d["public"]
        if not p.get("enabled") or not self.server_cls:
            self.public_error = None
            return
        why = self.public_blocker()
        if why:
            self.public_error = why
            self.mgr.events.add("error", None, f"direct connect not started: {why}")
            return
        try:
            self.public_ctx = self.make_ctx()
            srv = self.server_cls(("0.0.0.0", p["port"]), self.handler_cls, self.public_ctx)
        except (OSError, ssl.SSLError) as e:
            self.public_error = f"port {p['port']}: {e}"
            self.mgr.events.add("error", None, f"direct connect not started: {self.public_error}")
            return
        threading.Thread(target=srv.serve_forever, daemon=True, name="remote-https").start()
        self.public, self.public_error = srv, None
        self.firewall(p["port"])
        self.mgr.events.add("info", None, f"direct connect: HTTPS on port {p['port']}")

    def firewall(self, port):
        """Windows Firewall inbound rule for the HTTPS port while it's on; removed when it's off."""
        try:
            winproc.run_hidden(["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FW_RULE}"], timeout=30)
            if port:
                r = winproc.run_hidden(["netsh", "advfirewall", "firewall", "add", "rule", f"name={FW_RULE}", "dir=in",
                                        "action=allow", "protocol=TCP", f"localport={port}", "profile=any"], timeout=30)
                if r.returncode:
                    self.mgr.events.add("warn", None, f"firewall rule for port {port} FAILED (is ServerDeck elevated?)")
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("firewall: %s", e)

    def check_cert(self):
        """Renewed certificate files (win-acme renews every ~60 days) are picked up without a restart;
        a certificate running out is an alert."""
        p = self.d["public"]
        if not self.public:
            return
        try:
            if max(os.path.getmtime(p["cert"]), os.path.getmtime(p["key"])) > self.cert_mtime:
                self.public_ctx.load_cert_chain(p["cert"], p["key"])
                self.cert_mtime = max(os.path.getmtime(p["cert"]), os.path.getmtime(p["key"]))
                self.mgr.events.add("info", None, "direct connect: renewed certificate loaded")
        except (OSError, ssl.SSLError) as e:
            self.mgr.events.add("error", None, f"direct connect: the new certificate doesn't load: {e}")
            self.cert_mtime = time.time()
        exp = cert_expiry(p["cert"])
        if exp and exp - time.time() < 14 * 86400 and time.time() - getattr(self, "cert_warned", 0) > 86400:
            self.cert_warned = time.time()
            self.alert(4, "Certificate running out", f"the direct-connect certificate expires "
                                                    f"{datetime.fromtimestamp(exp):%Y-%m-%d} - is win-acme renewing it?",
                       "warning")

    def secrets_view(self):
        n = self.d["ntfy"]
        return {"server": n.get("server"), "topic": n.get("topic"), "token_set": bool(n.get("token")),
                "subscribe": f"{n.get('server')}/{n.get('topic')}" if n.get("topic") else "",
                "heartbeat_url": self.d.get("heartbeat_url", "")}

    def summary(self):
        """For /api/status - no secrets in here (the phone sees it too)."""
        now = time.time()
        return {"password_set": self.password_set(),
                "sessions": sorted(({"device": _device(s["agent"]), "client": s.get("client"), "seen": s["seen"]}
                                    for s in self.d["sessions"].values() if now - s["seen"] <= SESSION_IDLE),
                                   key=lambda s: -s["seen"]),
                "ntfy": bool(self.d["ntfy"].get("topic")), "public_url": self.d.get("public_url", ""),
                "totp": self.totp_on(),
                "public": {"enabled": bool(self.d["public"].get("enabled")), "running": bool(self.public),
                           "port": self.d["public"].get("port", PUBLIC_PORT), "cert": self.d["public"].get("cert", ""),
                           "key": self.d["public"].get("key", ""), "error": self.public_error,
                           "expires": cert_expiry(self.d["public"]["cert"]) if self.d["public"].get("cert") else None},
                "heartbeat": bool(self.d.get("heartbeat_url")), "notify_recovered": self.d.get("notify_recovered", True),
                "last_push": self.last_push, "last_error": self.last_error,
                "last_beat": self.last_beat, "beat_error": self.beat_error}

    # ---- alerts ----
    def on_event(self, entry):
        msg, sid = entry.get("msg", ""), entry.get("server")
        srv = self.mgr.by_id.get(sid) if sid else None
        name = srv.name if srv else "PC"
        if srv is not None and not srv.is_installed():
            return
        pri, tag = None, None
        if msg.startswith("crash loop") or msg.startswith("the farm keeps stopping"):
            pri, tag = 5, "rotating_light"
        elif msg.startswith(("STRUGGLING: ", "PC STRUGGLING: ")):
            pri, tag = 5, "red_circle"
        elif re.match(r"(scheduled restart \d\d:\d\d|restart|auto-start|start|stop|update|auto-update) failed: ", msg):
            pri, tag = 5, "x"
        elif msg == "server is down but should be online - starting it":
            pri, tag, msg = 4, "warning", "went down unexpectedly - ServerDeck is bringing it back up"
        elif entry.get("level") == "error":
            pri, tag = 4, "warning"
        elif msg.startswith("ServerDeck started"):
            pri, tag, msg = 3, "electric_plug", "ServerDeck started - the PC rebooted or ServerDeck was restarted"
        elif msg.startswith(("recovered - no longer struggling", "PC recovered")) and self.d.get("notify_recovered", True):
            pri, tag = 3, "green_circle"
        if pri:
            self.alert(pri, name, msg, tag)

    def alert(self, priority, title, message, tag=None):
        if not self.d["ntfy"].get("topic"):
            return
        key = title + "|" + re.sub(r"[\d.]+", "#", message)[:60]
        now = time.time()
        if now - self.recent.get(key, 0) < REPEAT_AFTER:
            return
        self.recent[key] = now
        item = {"title": title, "message": message[:900], "priority": priority, "tags": [tag] if tag else []}
        if self.d.get("public_url"):
            item["click"] = self.d["public_url"]
        try:
            self.q.put_nowait(item)
        except queue.Full:
            log.warning("alert queue full - dropped")

    def push(self, item):
        n = self.d["ntfy"]
        body = json.dumps(dict(item, topic=n["topic"])).encode()
        headers = {"Content-Type": "application/json", "User-Agent": "ServerDeck"}
        if n.get("token"):
            headers["Authorization"] = "Bearer " + n["token"]
        for attempt in range(3):
            try:
                req = urllib.request.Request(n["server"], data=body, method="POST", headers=headers)
                with urllib.request.urlopen(req, timeout=15) as r:
                    r.read()
                self.last_push, self.last_error = time.time(), None
                return True, "sent"
            except urllib.error.HTTPError as e:
                self.last_error = f"ntfy refused the alert (HTTP {e.code})" + \
                    (" - check the access token" if e.code in (401, 403) else "")
                if e.code != 429:
                    break
            except (urllib.error.URLError, OSError) as e:
                self.last_error = f"cannot reach ntfy ({getattr(e, 'reason', e)})"
            time.sleep(10 * (attempt + 1))
        log.warning("push: %s", self.last_error)     # never the topic
        return False, self.last_error

    def worker(self):
        while True:
            self.push(self.q.get())
            time.sleep(1)

    def heartbeat_loop(self):
        while True:
            url = self.d.get("heartbeat_url")
            if url:
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "ServerDeck"})
                    with urllib.request.urlopen(req, timeout=15) as r:
                        r.read()
                    self.last_beat, self.beat_error = time.time(), None
                except (urllib.error.URLError, OSError) as e:
                    self.beat_error = f"heartbeat failed ({getattr(e, 'reason', e)})"
            try:
                self.check_cert()
            except Exception:
                log.exception("certificate check failed")
            time.sleep(HEARTBEAT_EVERY)

    def start(self):
        threading.Thread(target=self.worker, daemon=True, name="push").start()
        threading.Thread(target=self.heartbeat_loop, daemon=True, name="heartbeat").start()
        self.apply_public()


def _device(agent):
    m = re.search(r"\(([^;)]*(?:Android|iPhone|iPad|Windows|Mac)[^;)]*)", agent or "")
    return m.group(1).strip() if m else (agent or "unknown device")[:40]


def tailscale_name():
    """This PC's Tailscale name (e.g. my-pc.tail1234.ts.net), or "" when Tailscale isn't set up."""
    exe = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
    try:
        out = subprocess.run([exe, "status", "--json"], capture_output=True, timeout=10,
                             creationflags=0x08000000).stdout
        return (json.loads(out).get("Self") or {}).get("DNSName", "").rstrip(".")
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#1a1f27">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/icon-192.png">
<title>ServerDeck</title>
<style>
  :root { --bg:#f4f5f7; --panel:#fff; --text:#1d2330; --muted:#677085; --line:#e2e5ea; --accent:#3b6fd8; --bad:#d64545; color-scheme: light; }
  @media (prefers-color-scheme: dark) { :root { --bg:#12151b; --panel:#1a1f27; --text:#e6e9ef; --muted:#98a1b3; --line:#2a313c; --accent:#6d96ff; --bad:#ff6b6b; color-scheme: dark; } }
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; display:grid; place-items:center; background:var(--bg); color:var(--text);
         font:15px/1.45 "Segoe UI", system-ui, -apple-system, sans-serif; padding:16px; }
  form { background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:24px; width:min(360px,100%);
         display:flex; flex-direction:column; gap:14px; }
  h1 { margin:0; font-size:20px; display:flex; gap:10px; align-items:center; }
  h1 img { width:32px; height:32px; border-radius:7px; }
  input, button { font:inherit; padding:10px 12px; border-radius:8px; border:1px solid var(--line); background:var(--panel); color:var(--text); }
  button { background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; cursor:pointer; }
  #msg { color:var(--bad); min-height:1.4em; margin:0; font-size:14px; }
  p.muted { color:var(--muted); margin:0; font-size:13px; }
</style></head><body>
<form id="f">
  <h1><img src="/icon-192.png" alt="">ServerDeck</h1>
  <input type="password" id="pw" placeholder="Remote password" autocomplete="current-password" autofocus required>
  <input type="text" id="code" placeholder="6-digit code from your authenticator" inputmode="numeric"
         autocomplete="one-time-code" maxlength="7" required hidden disabled>
  <button>Log in</button>
  <p id="msg"></p>
  <p class="muted">The password is set on the PC: ServerDeck - Phone &amp; alerts.</p>
</form>
<script>
document.getElementById("f").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const msg = document.getElementById("msg"); msg.textContent = "";
  try {
    const r = await fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json", "X-ServerDeck": "1" },
                                          body: JSON.stringify({ password: document.getElementById("pw").value,
                                                                 code: document.getElementById("code").value }) });
    const j = await r.json().catch(() => ({}));
    if (r.ok) location.replace("/"); else msg.textContent = j.error || r.statusText;
  } catch (e) { msg.textContent = "Can't reach ServerDeck - is Tailscale on?"; }
});
if ("serviceWorker" in navigator && isSecureContext) navigator.serviceWorker.register("/sw.js").catch(() => {});
</script></body></html>
"""
