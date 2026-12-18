"""Phone access and push alerts.

Remote page: a second listener (127.0.0.1:8788 by default) serves the same dashboard, but only after a
login with the remote password. Nothing reaches it from outside by itself - put Tailscale (or another
private tunnel) in front of it: `tailscale serve --bg --https=443 http://127.0.0.1:8788` makes it
https://<pc>.<tailnet>.ts.net on your own devices only. The page installs on a phone as an app (web/
manifest + service worker). The local page (8787) never asks for a password and is the only place the
password, the alerts and the sessions can be changed.

Alerts: critical events (crashes, crash loops, failed starts/updates, "struggling", ServerDeck itself
starting after a reboot or power cut, logins) are pushed to the ntfy app (ntfy.sh or your own ntfy
server) on a long random topic. An optional heartbeat URL (e.g. healthchecks.io) is pinged every 5
minutes so you also hear when the whole PC is down - something the PC itself can't tell you.

Secrets (password hash, session hashes, topic, tokens) live in remote.json - never commit it.
"""
import hashlib
import hmac
import json
import logging
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("serverdeck.remote")

SESSION_IDLE = 30 * 86400          # a phone stays logged in while it's used at least once a month
LOCK_FAILS, LOCK_WINDOW = 5, 900   # 5 wrong passwords in 15 min lock the login for 15 min
PBKDF2_ITER = 300_000
COOKIE = "__Host-sd"               # __Host-: only over HTTPS, only from this exact host
HEARTBEAT_EVERY = 300
REPEAT_AFTER = 900                 # the same alert again only after 15 min


def _hash_pw(password, salt, iterations=PBKDF2_ITER):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), iterations).hex()


def _tok_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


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
        self.fails = []                      # times of wrong passwords
        self.locked_until = 0
        self.q = queue.Queue(maxsize=200)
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

    def login(self, password, agent, client):
        """-> (token, None) or (None, why)."""
        now = time.time()
        if now < self.locked_until:
            return None, f"too many wrong passwords - try again in {int(self.locked_until - now) // 60 + 1} min"
        pw = self.d.get("password")
        if not pw:
            return None, "no remote password is set - set one on the PC (Phone & alerts)"
        if not hmac.compare_digest(_hash_pw(password, pw["salt"], pw["iter"]), pw["hash"]):
            self.fails = [t for t in self.fails if now - t < LOCK_WINDOW] + [now]
            if len(self.fails) >= LOCK_FAILS:
                self.locked_until, self.fails = now + LOCK_WINDOW, []
                self.alert(5, "Remote login locked", f"{LOCK_FAILS} wrong passwords from {client} - "
                                                     f"logins locked for 15 minutes", "rotating_light")
            return None, "wrong password"
        self.fails = []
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
        if a == "show":
            return 200, self.secrets_view()
        if a == "test":
            if not self.d["ntfy"].get("topic"):
                return 400, {"error": "make a topic first"}
            ok, why = self.push({"title": "ServerDeck test", "message": "Alerts reach this phone.",
                                 "priority": 3, "tags": ["white_check_mark"]})
            return (200, {"ok": True}) if ok else (502, {"error": why})
        if a == "detect":
            return 200, {"tailscale": tailscale_name()}
        return 400, {"error": "unknown action"}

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
            time.sleep(HEARTBEAT_EVERY)

    def start(self):
        threading.Thread(target=self.worker, daemon=True, name="push").start()
        threading.Thread(target=self.heartbeat_loop, daemon=True, name="heartbeat").start()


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
                                          body: JSON.stringify({ password: document.getElementById("pw").value }) });
    const j = await r.json().catch(() => ({}));
    if (r.ok) location.replace("/"); else msg.textContent = j.error || r.statusText;
  } catch (e) { msg.textContent = "Can't reach ServerDeck - is Tailscale on?"; }
});
if ("serviceWorker" in navigator && isSecureContext) navigator.serviceWorker.register("/sw.js").catch(() => {});
</script></body></html>
"""
