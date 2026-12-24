"""ServerDeck - runs the game servers on a Windows PC from one web page.

Servers are listed in config.json (add them from templates in the UI - 28 games, survival / crafting,
sandbox / sim and shooters: SCUM, Rust, ARK, Valheim, 7 Days to Die, Space Engineers, Farming Simulator,
CS2, TF2, ...). ServerDeck keeps the ones that should be online running, installs game
updates with SteamCMD and re-applies mods afterwards (hooks.py: Metamod/CounterStrikeSharp,
Oxide), restarts servers on a schedule with player warnings, backs up configs and worlds and
restores them (backups.py), runs optional "sidecar" programs only while their server is online,
watches performance, lists who is playing with kicks, bans and admin roles (players.py), graphs how
many were on over the last day or week (trends.py), and posts to Discord (community.py) - including players
asking for help or an admin in game chat, and optionally all of the chat, each on its own webhook (chat.py).
It adds up the memory and CPU the servers that are turned on need and warns when that's more than the PC has
(burden.py). UI: http://127.0.0.1:8787.

Run it elevated (install.ps1 sets up a scheduled task that does): Windows services and
elevated game servers can only be controlled with admin rights.
"""
import collections
import ctypes
import glob
import json
import logging
import logging.handlers
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
import traceback
import zipfile
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import a2s  # noqa: E402
import backups  # noqa: E402
import burden as burdenlib  # noqa: E402
import chat as chatlib  # noqa: E402
import community  # noqa: E402
import fsfarm  # noqa: E402
import hooks  # noqa: E402
import palworld  # noqa: E402
import players as playerslib  # noqa: E402
import setupwiz  # noqa: E402
import rcon as rconlib  # noqa: E402
import remote as remotelib  # noqa: E402
import se_api  # noqa: E402
import steam  # noqa: E402
import trends  # noqa: E402
import winproc  # noqa: E402

LOG_DIR = HERE / "logs"
LOG_DIR.mkdir(exist_ok=True)
SEVEN_ZIP = Path(r"C:\Program Files\7-Zip\7z.exe")
log = logging.getLogger("serverdeck")


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def tail_file(path, n):
    try:
        with open(path, "rb") as f:
            head = f.read(2)
            f.seek(0, 2)
            size = f.tell()
            # SCUM writes UTF-16 logs: detect from the file start, read whole code units.
            utf16 = head in (b"\xff\xfe", b"\xfe\xff") or (len(head) == 2 and head[1] == 0)
            start = max(0, size - max(400_000, min(n * 400, 8_000_000)))
            if utf16:
                start -= start % 2
            f.seek(start)
            raw = f.read()
    except OSError as e:
        return [f"(cannot read {path}: {e})"]
    text = raw.decode("utf-16-le" if utf16 else "utf-8", "replace").lstrip("﻿")
    lines = text.replace("\r", "").split("\n")
    if start and len(lines) > 1:
        lines = lines[1:]          # first line is probably cut in half
    return lines[-n:]


def log_view(path, n):
    try:
        st = Path(path).stat()
        meta = {"path": str(path), "size": st.st_size, "mtime": st.st_mtime}
    except OSError:
        return {"path": str(path), "size": None, "mtime": None, "lines": ["(this log does not exist yet)"]}
    return dict(meta, lines=tail_file(path, n))


def newest(pattern):
    files = glob.glob(pattern)
    return max(files, key=lambda p: Path(p).stat().st_mtime) if files else None


class Cancelled(Exception):
    pass


def fmt_left(seconds):
    seconds = int(round(seconds))
    if seconds >= 60:
        m = round(seconds / 60)
        return f"{m} minute{'s' if m != 1 else ''}"
    return f"{seconds} seconds"


# Countdown marks (seconds before a restart) at which players are warned.
WARN_MARKS = (3600, 1800, 900, 600, 300, 180, 60, 30, 10)


# --------------------------------------------------------------------------
# Persistent state + event log
# --------------------------------------------------------------------------

class State:
    def __init__(self, path, defaults):
        self.path = path
        self.lock = threading.Lock()
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        servers = self.data.setdefault("servers", {})
        for sid, d in defaults.items():
            entry = servers.setdefault(sid, {})
            for k, v in d.items():
                entry.setdefault(k, v)
        self.save()

    def get(self, sid, key, default=None):
        with self.lock:
            return self.data["servers"].get(sid, {}).get(key, default)

    def set(self, sid, **kw):
        with self.lock:
            entry = self.data["servers"].setdefault(sid, {})
            if all(entry.get(k) == v for k, v in kw.items()):
                return
            entry.update(kw)
            self._save()

    def save(self):
        with self.lock:
            self._save()

    def top(self, key, default=None):
        """Manager-wide values (not per server), e.g. backup retention settings."""
        with self.lock:
            return self.data.get(key, default)

    def set_top(self, key, value):
        with self.lock:
            self.data[key] = value
            self._save()

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        tmp.replace(self.path)


class Events:
    """Activity feed; persisted so history survives ServerDeck/PC restarts."""

    def __init__(self, path):
        self.path = path
        self.items = collections.deque(maxlen=500)
        self.lock = threading.Lock()
        self.listeners = []            # e.g. the Discord feed; called after each event
        try:
            for line in path.read_text(encoding="utf-8").splitlines()[-500:]:
                self.items.append(json.loads(line))
        except (OSError, ValueError):
            pass
        if path.exists() and path.stat().st_size > 2_000_000:
            path.write_text("".join(json.dumps(e) + "\n" for e in self.items), encoding="utf-8")

    def add(self, level, server, msg):
        entry = {"t": time.time(), "level": level, "server": server, "msg": msg}
        with self.lock:
            self.items.append(entry)
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry) + "\n")
            except OSError:
                pass
        log.log(logging.ERROR if level == "error" else logging.WARNING if level == "warn" else logging.INFO,
                "[%s] %s", server or "-", msg)
        for fn in list(self.listeners):
            try:
                fn(entry)
            except Exception:
                log.exception("event listener failed")

    def recent(self, n=150):
        with self.lock:
            return list(self.items)[-n:]


class LogWatch:
    """Follows the newest log matching a glob and remembers whether the current
    server session has reached its "ready" or "failed" marker."""

    def __init__(self, pattern, ready, fail):
        self.pattern = pattern
        self.ready_re = re.compile(ready)
        self.fail_re = re.compile(fail) if fail else None
        self.path, self.offset, self.ready, self.failed = None, 0, False, None

    def poll(self):
        path = newest(self.pattern)
        if not path:
            return
        if path != self.path:
            self.path, self.offset, self.ready, self.failed = path, 0, False, None
        try:
            with open(path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return
        end = data.rfind(b"\n")
        if end < 0:
            return
        self.offset += end + 1
        text = data[:end].decode("utf-8", "replace")
        if self.ready_re.search(text):
            self.ready = True
        if self.fail_re:
            m = self.fail_re.search(text)
            if m:
                line = text[text.rfind("\n", 0, m.start()) + 1:].split("\n", 1)[0]
                self.failed = line.split("->", 1)[-1].strip()[:200]


# --------------------------------------------------------------------------
# Sidecar: a helper program that may only run while its game server is online
# --------------------------------------------------------------------------

class Sidecar:
    """A Python helper (e.g. an anti-cheat/identity bridge) that may only run while its
    game server is online: started once the server answers queries, stopped when it stops
    (or has stopped answering for GRACE seconds). Config: {"dir", "script", "config",
    "port", "label"}."""
    GRACE = 60

    def __init__(self, server, cfg):
        self.server = server
        self.mgr = server.mgr
        self.cfg = cfg
        self.dir = Path(cfg["dir"])
        self.pid = self.mgr.state.get(server.id, "sidecar_pid")
        self.offline_since = None
        self.last_start = 0

    def alive(self):
        if not self.pid or not winproc.is_alive(self.pid):
            return False
        return Path(winproc.image_path(self.pid) or "python").name.lower().startswith("python")

    def reconcile(self):
        st = self.server.status
        if st.get("online"):
            self.offline_since = None
            if not self.alive() and time.time() - self.last_start > 30:
                self.start()
        elif self.alive():
            if not st.get("running"):
                self.stop("server is not running")
            else:
                self.offline_since = self.offline_since or time.time()
                if time.time() - self.offline_since > self.GRACE:
                    self.stop("server stopped answering queries")

    def start(self):
        self.last_start = time.time()
        env = dict(os.environ, PYTHONUNBUFFERED="1",
                   SIDECAR_CONFIG=str(self.dir / self.cfg.get("config", "config.toml")))
        # Its normal log goes to sidecar.log (and stdout); stderr only carries
        # crashes/tracebacks, which would otherwise vanish.
        with open(self.errors_path(), "ab") as err:
            err.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} sidecar started by ServerDeck =====\n".encode())
            err.flush()
            p = subprocess.Popen([self.mgr.config.get("sidecar_python") or sys.executable,
                                  str(self.dir / self.cfg.get("script", "sidecar.py"))],
                                 cwd=str(self.dir), env=env, creationflags=winproc.CREATE_NO_WINDOW,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
        self.pid = p.pid
        self.mgr.state.set(self.server.id, sidecar_pid=p.pid)
        self.mgr.events.add("info", self.server.id, f"sidecar started - server is online (pid {p.pid})")

    def stop(self, reason):
        if self.pid:
            winproc.kill_tree(self.pid)
        self.pid = None
        self.mgr.state.set(self.server.id, sidecar_pid=None)
        self.mgr.events.add("info", self.server.id, f"sidecar stopped - {reason}")

    @property
    def label(self):
        return self.cfg.get("label", "Sidecar")

    def status(self, ports):
        alive = self.alive()
        return {"state": "running" if alive else "stopped", "port": self.cfg.get("port"), "label": self.label,
                "listening": bool(alive and ("tcp", self.cfg.get("port")) in ports)}

    def log_path(self):
        return str(self.dir / "sidecar.log")

    def errors_path(self):
        return str(self.dir / "sidecar.errors.log")


# --------------------------------------------------------------------------
# Servers
# --------------------------------------------------------------------------

class Server:
    def __init__(self, mgr, cfg):
        self.mgr = mgr
        self.cfg = cfg
        self.id = cfg["id"]
        self.name = cfg["name"]
        self.lock = threading.Lock()
        self.job = None
        self.status = {"state": "unknown"}
        self.cpu = winproc.CpuSampler()
        self.autostarts = collections.deque(maxlen=10)
        self.held_until = 0
        self.pending_stop = False
        self.sidecar = Sidecar(self, cfg["sidecar"]) if cfg.get("sidecar") else None
        self.plugin_status = None
        self.plugin_checked = 0
        self.plugin_pid = None
        self.cancel = threading.Event()
        self.perf = {}
        self.perf_checked = 0
        self.last_a2s = None           # (time, pid, info) of the last query answer
        self.health = {"ok": True, "reasons": []}
        self.bad_since = None
        self.good_since = None
        self.empty_since = None        # while an update waits for the server to empty
        self._farm = None
        self.farm_down_since = None    # Farming Simulator: web page up, farm not running, since

    # ---- restart schedule -----------------------------------------------
    def schedule(self):
        """Effective schedule: config defaults overlaid with what was saved from the UI."""
        sch = {"enabled": False, "every_hours": 6, "start": "00:00", "warn_minutes": 10}
        sch.update(self.cfg.get("schedule", {}))
        sch.update(self.mgr.state.get(self.id, "schedule") or {})
        return sch

    def schedule_times(self):
        """Restart times as minutes after midnight, e.g. every 6 h from 00:00 -> [0, 360, 720, 1080]."""
        sch = self.schedule()
        step = max(60, int(round(float(sch["every_hours"]) * 60)))
        h, m = map(int, sch["start"].split(":"))
        first = h * 60 + m
        return sorted({(first + k * step) % 1440 for k in range(-(-1440 // step))})

    def next_restart(self, now=None):
        now = now or datetime.now()
        slot = None
        if self.schedule()["enabled"]:
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            slot = next((midnight + timedelta(days=day, minutes=t) for day in (0, 1) for t in self.schedule_times()
                         if midnight + timedelta(days=day, minutes=t) > now), None)
        # Events (SCUM's Blood Moon) change server settings, so the server also
        # restarts when one opens and when it closes.
        boundary = self.mgr.community.next_boundary(self, now) if self.cfg.get("events") else None
        found = [x for x in (slot, boundary) if x]
        return min(found) if found else None

    def can_announce(self):
        """Can players be warned live (chat broadcast)?  SCUM can't, but its own
        Notifications.json warns them ahead of scheduled restarts."""
        return self.cfg.get("announce") in ("rcon_say", "se_chat", "palworld_rest")

    def _announce(self, msg):
        kind = self.cfg.get("announce")
        try:
            if kind == "rcon_say":
                self.rcon(self.cfg["rcon"].get("say", "say {msg}").replace("{msg}", msg), timeout=5)
            elif kind == "se_chat":
                api = self.cfg["remote_api"]
                se_api.chat(api["port"], self.mgr.secret(api["key"]), msg)
            elif kind == "palworld_rest":
                api = self.cfg["rest_api"]
                palworld.announce(api["port"], self.mgr.secret(api["password"]), msg)
        except Exception as e:
            self.mgr.events.add("warn", self.id, f"could not warn players: {e}")

    def _countdown(self, deadline, what="Server restart", skip_if_empty=True):
        """Warn players at 10/5/3/1 min, 30 s and 10 s before `deadline`, then
        return at `deadline`. Raises Cancelled if the user cancels."""
        total = deadline - time.time()
        if total <= 0:
            return
        if skip_if_empty and self.status.get("players") is not None and not self.status.get("humans"):
            self.step(f"{what.lower()}: nobody online - not waiting")
            return
        if self.job is not None:
            self.job["countdown_until"] = deadline
        marks = [m for m in WARN_MARKS if m <= total + 1]
        if self.can_announce() and (not marks or marks[0] < total - 30):
            marks.insert(0, total)                 # odd-length countdown: warn right away too
        self.cancel.clear()
        for mark in marks + [0]:
            while time.time() < deadline - mark:
                if self.cancel.wait(min(1.0, max(0.05, deadline - mark - time.time()))):
                    if self.can_announce():
                        self._announce(f"{what} cancelled")
                    raise Cancelled(f"{what.lower()} cancelled")
            if mark and self.can_announce():
                self._announce(f"{what} in {fmt_left(mark)}")
                self.step(f"warned players: {what.lower()} in {fmt_left(mark)}")
        if self.job is not None:
            self.job.pop("countdown_until", None)

    # ---- settings / versions --------------------------------------------
    def keep_online(self):
        return bool(self.mgr.state.get(self.id, "keep_online"))

    def auto_update(self):
        return bool(self.mgr.state.get(self.id, "auto_update"))

    def installed_build(self):
        return steam.installed_build(self.cfg["manifest"]) if self.cfg.get("manifest") else None

    def is_installed(self):
        """Its SteamCMD manifest, else its exe, is there (a service: assumed). A game the Steam client installs
        ("steam_client": its app id) counts once Steam says it's complete."""
        if self.cfg.get("manifest"):
            return Path(self.cfg["manifest"]).exists()
        client = self.client_install()
        if client is not None and not client["installed"]:
            return False
        return self.exe().exists() if self.cfg.get("exe") else True

    def client_install(self):
        """Steam client's view of a "steam_client" game (steam.client_state), None for everything else."""
        appid = self.cfg.get("steam_client")
        return steam.client_state(self.cfg.get("install_dir", ""), appid) if appid else None

    def on_desktop(self):
        """Runs on the logged-on user's desktop: "session": "desktop", or a Steam-client game (it needs Steam,
        which lives there) - not a copy installed some other way (Giants)."""
        return self.cfg.get("session") == "desktop" or self.client_install() is not None

    def waiting(self):
        """Why it can't be started right now although it's installed, or None."""
        if not self.on_desktop():
            return None
        if not winproc.desktop_session():
            return "waiting for you to log on to Windows - it runs on your desktop" + (", next to Steam" if self.cfg.get("steam_client") else "")
        client = self.client_install()
        if client and client["state"] != "installed":
            return f"Steam is {client['state']} it"
        if self.cfg.get("steam_client"):
            sc = winproc.steam_client()
            if sc["running"] and not sc["signed_in"]:
                return "waiting for Steam to be signed in"
            if not sc["exe"]:
                return "Steam isn't installed for this Windows user"
        return None

    def latest_build(self):
        return self.mgr.state.get(self.id, "latest_build")

    def game_behind(self):
        inst, latest = self.installed_build(), self.latest_build()
        return bool(inst and latest and int(latest) > int(inst))

    def mods(self):
        return self.status.get("mods") or {}

    def mods_behind(self):
        latest = self.mgr.state.get(self.id, "mods_latest") or {}
        installed = self.mods()
        return [k for k, v in latest.items() if v and installed.get(k) and installed[k] != v]

    def update_available(self):
        return self.game_behind() or bool(self.mods_behind())

    def note(self, msg):
        self.mgr.events.add("info", self.id, msg)

    # ---- jobs -----------------------------------------------------------
    def busy(self):
        return self.job is not None

    def run_job(self, name, fn, *args):
        if not self.lock.acquire(blocking=False):
            return False
        self.job = {"name": name, "step": "", "started": time.time()}
        self.mgr.events.add("info", self.id, f"{name}: started")

        def runner():
            try:
                fn(*args)
                self.mgr.events.add("info", self.id, f"{name}: done")
            except Cancelled as e:
                self.mgr.events.add("warn", self.id, f"{name}: {e}")
            except Exception as e:
                self.mgr.events.add("error", self.id, f"{name} failed: {e}")
                log.error("job %s/%s crashed:\n%s", self.id, name, traceback.format_exc())
            finally:
                self.job = None
                self.lock.release()
                try:
                    self.refresh()
                except Exception:
                    pass

        threading.Thread(target=runner, daemon=True, name=f"{self.id}:{name}").start()
        return True

    def step(self, text):
        if self.job is not None:
            self.job["step"] = text
        self.mgr.events.add("info", self.id, text)

    def job_start(self):
        self.mgr.backups.snapshot_quiet(self.id, "start")      # config files, if they changed
        self.step("starting")
        self._start()

    def job_start_farm(self):
        self.step("starting the farm on its web page")
        if not self.farm().start():
            raise RuntimeError("the farm didn't start within 5 minutes - check the game log")

    def farm(self):
        """Farming Simulator's farm behind its web page (fsfarm.Farm), None for every other server. The page's
        admin login is the one ServerDeck seeds into dedicatedServer.xml."""
        if self.cfg.get("template") not in ("fs22", "fs25"):
            return None
        if self._farm is None:
            seed = next((s[1].get("seed", {}) for s in self.cfg.get("pre_start", []) if s[0] == "settings"), {})
            self._farm = fsfarm.Farm(self.cfg["ports"][0][1], seed.get("webserver/initial_admin/username", "admin"),
                                     self.mgr.secret(seed.get("webserver/initial_admin/passphrase", "")))
        return self._farm

    def job_stop(self):
        self.step("stopping")
        self._stop()

    def job_restart(self, warn_minutes=0, deadline=None, scheduled=False):
        """Restart; with a deadline (scheduled) or warn_minutes (manual) players get
        a countdown first. Scheduled restarts happen exactly on their slot."""
        if self.is_running():
            if deadline is None and warn_minutes and self.can_announce():
                deadline = time.time() + warn_minutes * 60
            if deadline:
                self._countdown(deadline, "Server restart", skip_if_empty=not scheduled)
            self.step("stopping")
            self._stop()
        self._backup("restart")
        if self.auto_update() and self.update_available():
            self._apply_update()
        self.step("starting")
        self._start()

    def job_update(self, force=False):
        if not force and not self.update_available():
            self.step("already up to date")
            return
        was_running = self.is_running()
        if was_running:
            if self.can_announce():
                minutes = min(self.schedule()["warn_minutes"], 5)
                if minutes:
                    self._countdown(time.time() + minutes * 60, "Server restart for an update")
            self.step("stopping for update")
            self._stop()
        self._backup("update")
        self._apply_update(force)
        if self.keep_online() or was_running:
            self.step("starting")
            self._start()

    def _apply_update(self, force=False):
        changed = False
        if not self.cfg.get("appid"):
            # Installed from somewhere else (Farming Simulator: the game's own install) - nothing to download.
            if force:
                raise RuntimeError(f"{self.name} isn't installed by SteamCMD - update it where it came from "
                                   "(Steam or the game's installer)")
            return
        if force or self.game_behind():
            before = self.installed_build()
            # Config files that ship with the game (CS2's cfg/server.cfg) are put
            # back to Valve's defaults by `validate`; keep the server's own copy.
            preserved = {}
            for rel in self.cfg.get("preserve", []):
                p = Path(self.cfg["install_dir"]) / rel
                if p.is_file():
                    preserved[p] = p.read_bytes()
            self.step(f"steamcmd app_update {self.cfg['appid']} validate")
            try:
                ok, _ = steam.app_update(self.mgr.steamcmd, self.cfg["appid"], LOG_DIR / f"steamcmd-{self.id}.log",
                                         install_dir=self.cfg.get("steam_install_dir"), progress=self._steam_progress)
            finally:
                if self.job is not None:
                    self.job.pop("progress", None)
            for p, content in preserved.items():
                if not p.exists() or p.read_bytes() != content:
                    p.write_bytes(content)
                    self.note(f"restored {p.name} (the update had reset it to the game's default)")
            if not ok:
                raise RuntimeError(f"steamcmd did not report success (see logs/steamcmd-{self.id}.log)")
            changed = self.installed_build() != before
            self.step(f"game build {before} -> {self.installed_build()}" if changed
                      else f"game files validated (build {self.installed_build()})")
        self._hooks("post_update", changed, force)

    def _steam_progress(self, state, percent, done, total):
        """SteamCMD's progress on the card - not in Activity, it changes every few seconds."""
        if self.job is not None:
            size = (lambda b: f"{b / 2 ** 30:.1f} GB") if total >= 2 ** 30 else (lambda b: f"{b / 2 ** 20:.0f} MB")
            self.job["step"] = f"SteamCMD: {state} {percent:.0f}% ({size(done)} of {size(total)})"
            self.job["progress"] = round(percent, 1)

    def _hooks(self, phase, changed=False, force=False):
        """Run maintenance hooks; a failing hook is reported but never keeps
        the server offline (same "vanilla fallback" idea as the old scripts)."""
        for name, *args in self.cfg.get(phase, []):
            try:
                hooks.HOOKS[name](self, changed, force, *args)
            except Exception as e:
                self.mgr.events.add("error", self.id, f"{phase} step '{name}' failed: {e}")
                log.error("hook %s/%s failed:\n%s", self.id, name, traceback.format_exc())

    def evaluate_health(self):
        """Is the server struggling? (crashed, not answering, or its tick rate /
        sim speed below the configured floor). A condition has to last a minute
        before it counts, and 30 s of good readings clear it."""
        st, h, now = self.status, self.cfg.get("health", {}), time.time()
        reasons = []
        if self.busy() or not st.get("running"):
            pass   # stopped, or mid start/stop/update: not "struggling"
        else:
            if st.get("state") == "crashed":
                reasons.append(st.get("note") or "crashed")
            if not st.get("online") and (st.get("uptime") or 0) > h.get("startup_grace", 600):
                reasons.append(st.get("note") or "running but not answering")
            pf = self.perf if st.get("online") else {}
            if pf.get("sim_speed") is not None and pf["sim_speed"] < h.get("min_sim_speed", 0):
                reasons.append(f"sim speed {pf['sim_speed']:.2f} (should be 1.00)")
            if pf.get("fps") is not None:
                humans = st.get("humans") or 0
                floor = h.get("min_fps_busy" if humans else "min_fps_idle")
                if floor and pf["fps"] < floor:
                    reasons.append(f"server FPS {pf['fps']:.1f}" + (f" with {humans} player(s) on" if humans else ""))
        if reasons:
            self.good_since = None
            self.bad_since = self.bad_since or now
            if self.health["ok"] and now - self.bad_since >= h.get("for_seconds", 60):
                self.mgr.events.add("error", self.id, "STRUGGLING: " + "; ".join(reasons))
            if not self.health["ok"] or now - self.bad_since >= h.get("for_seconds", 60):
                self.health = {"ok": False, "reasons": reasons, "since": self.bad_since}
        else:
            self.bad_since = None
            if not self.health["ok"]:
                self.good_since = self.good_since or now
                if now - self.good_since >= 30:
                    self.health = {"ok": True, "reasons": []}
                    self.mgr.events.add("info", self.id, "recovered - no longer struggling")

    def check_perf(self):
        """Performance numbers that show a server bogging down (every 30 s)."""
        kind = (self.cfg.get("perf") or {}).get("kind")
        if not kind or not self.status.get("online"):
            self.perf = {}
            return
        if time.time() - self.perf_checked < 30:
            return
        self.perf_checked = time.time()
        try:
            if kind == "se_remote":
                api = self.cfg["remote_api"]
                d = se_api.server_info(api["port"], self.mgr.secret(api["key"]))
                self.perf = {"sim_speed": d.get("SimSpeed"), "sim_cpu": d.get("SimulationCpuLoad")}
            elif kind == "rust_serverinfo":
                d = json.loads(self.rcon("serverinfo", timeout=5))
                self.perf = {"fps": d.get("Framerate"), "entities": d.get("EntityCount")}
            elif kind == "cs2_stats":
                # "CPU   In    Out   Uptime  Users   FPS    Players" / "31.72  0.00 ... 62.42  10"
                rows = [r.split() for r in self.rcon("stats", timeout=5).strip().splitlines() if r.strip()]
                d = dict(zip(rows[0], rows[1])) if len(rows) >= 2 else {}
                self.perf = {"fps": float(d["FPS"])} if "FPS" in d else {}
            elif kind == "scum_log":
                # SCUM logs "Global Stats: 32.5ms ( 30.8FPS), ... | P:   1 (  1) ..." every 5 s:
                # its tick rate and player count (it drops to MinServerTickRate when empty).
                # It writes 4000+ lines a minute (more with players on), so look well back.
                lines = tail_file(Path(self.cfg["install_dir"]) / self.cfg["perf"]["log"], 6000)
                line = next((x for x in reversed(lines) if "LogSCUM: Global Stats" in x), "")
                fps = re.search(r"Global Stats:\s*[\d.]+ms \(\s*([\d.]+)FPS\)", line)
                players = re.search(r"[|,]\s*P:\s*(\d+)", line)
                if fps:
                    self.perf = {"fps": float(fps.group(1)),
                                 "players": int(players.group(1)) if players else None,
                                 "at": time.time()}
                elif time.time() - self.perf.get("at", 0) > 120:
                    self.perf = {}         # keep the last reading through a short gap
                ini = Path(self.cfg["install_dir"]) / self.cfg["perf"]["settings"]
                cap = re.search(r"^scum\.MaxPlayers=(\d+)", ini.read_text(encoding="utf-8", errors="replace"), re.M)
                self.perf["max_players"] = int(cap.group(1)) if cap else None
            elif kind == "palworld_rest":
                api = self.cfg["rest_api"]
                password = self.mgr.secret(api["password"])
                d = palworld.metrics(api["port"], password)
                # The name only changes with a restart (check_perf clears perf while it's offline).
                name = self.perf.get("server_name") or palworld.info(api["port"], password).get("servername")
                self.perf = {"fps": d.get("serverfps"), "players": d.get("currentplayernum"),
                             "max_players": d.get("maxplayernum"), "server_name": name, "at": time.time()}
        except Exception as e:
            log.info("perf %s: %s", self.id, e)

    def _backup(self, label):
        self.mgr.backups.snapshot_quiet(self.id, label)        # config files, if they changed
        b = self.cfg.get("backup")
        if not b:
            return
        dest = Path(b["dest"])
        dest.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = dest / f"serverdeck_{self.id}_{stamp}_{label}.zip"
        paths = [str(Path(self.cfg.get("install_dir", "")) / p) for p in b["paths"]]
        paths = [p for p in paths if Path(p).exists()]
        if not paths:
            return
        self.step(f"backing up to {target.name}")
        if SEVEN_ZIP.exists():
            cmd = [str(SEVEN_ZIP), "a", "-tzip", "-mx=3", str(target)] + paths
            cmd += [f"-xr!{x}" for x in b.get("exclude", [])]
            r = winproc.run_hidden(cmd, timeout=1800)
            if r.returncode > 1:
                raise RuntimeError("backup failed: " + r.stdout.decode("utf-8", "replace")[-400:])
        else:
            with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
                for root in paths:
                    rootp = Path(root)
                    for f in (rootp.rglob("*") if rootp.is_dir() else [rootp]):
                        if f.is_file() and not any(x in f.parts for x in b.get("exclude", [])):
                            z.write(f, Path(rootp.name) / f.relative_to(rootp) if rootp.is_dir() else f.name)
        # Retention: older than N days goes, but the newest few always stay (backups.py).
        removed, freed = self.mgr.backups.prune(only=self.id)
        if removed:
            self.note(f"retention: removed {removed} old backup(s), {freed / 1e6:.0f} MB")

    def check_plugins(self):
        """Ask the server (over RCON) whether the plugins it depends on ("plugin_check":
        {"command", "expect"}) are actually loaded; a game update can silently knock them out."""
        pc = self.cfg.get("plugin_check")
        if not pc:
            return
        if not self.status.get("online") or self.status.get("pid") != self.plugin_pid:
            # New (or no) server process: earlier results no longer apply.
            self.plugin_status, self.plugin_checked = None, 0
            self.plugin_pid = self.status.get("pid")
            if not self.status.get("online"):
                return
        if (self.status.get("uptime") or 0) < 60 or time.time() - self.plugin_checked < pc.get("interval", 120):
            return
        self.plugin_checked = time.time()
        try:
            out = self.rcon(pc["command"], timeout=5)
            missing = [name for name in pc["expect"] if name not in out]
            result = {"ok": not missing, "missing": missing, "checked": time.time()}
        except Exception as e:
            result = {"ok": None, "error": str(e), "checked": time.time()}
        prev, self.plugin_status = self.plugin_status, result
        if result["ok"] is False and (not prev or prev.get("ok") is not False):
            self.mgr.events.add("error", self.id, "plugin(s) NOT loaded: " + ", ".join(result["missing"]))
        elif result["ok"] and (not prev or prev.get("ok") is not True):
            self.note("plugins loaded: " + ", ".join(pc["expect"]))

    # ---- RCON -------------------------------------------------------------
    def rcon(self, command, timeout=10):
        """One console command: Source RCON, Rust WebRCON or a telnet console ("kind"). A game's own
        commands for warnings and clean stops are in "say" ("say {msg}") and "stop" (["quit"])."""
        r = self.cfg.get("rcon")
        if not r:
            raise RuntimeError(f"{self.name} has no RCON")
        password = self.mgr.secret(r.get("password") or "")
        fn = {"source": rconlib.source, "web": rconlib.web, "telnet": rconlib.telnet}[r["kind"]]
        return fn("127.0.0.1", r["port"], password, command, timeout)

    # ---- status -----------------------------------------------------------
    def is_running(self):
        return bool(self.status.get("running"))

    def _proc_status(self, pid, ports):
        st = {"pid": pid, "running": bool(pid)}
        # "tree": the exe is a runner that keeps the game going as its child (SE2 Online) - the child holds the
        # ports and the memory, so the whole tree counts.
        tree = winproc.descendants(pid) if pid and self.cfg.get("tree") else [pid]
        if pid:
            ps = winproc.process_stats(pid)
            if ps:
                created = ps[0]
                stats = [s for s in (ps, *map(winproc.process_stats, tree[1:])) if s]
                cpu, private, ws = (sum(s[i] for s in stats) for i in (1, 2, 3))
                st["uptime"] = max(0, time.time() - created)
                st["cpu"] = self.cpu.percent(pid, cpu)
                st["mem"] = private        # reserved: committed memory (RAM + page file), Task Manager's "commit size"
                st["mem_ws"] = ws          # in use: physical RAM it occupies right now (working set)
        st["ports"] = [{"proto": p, "port": n, "up": ports.get((p, n)) in tree if pid else False}
                       for p, n in self.cfg.get("ports", [])]
        return st

    def _query(self, st):
        q = self.cfg.get("query")
        if q and st.get("running"):
            try:
                info = a2s.info(q.get("host", "127.0.0.1"), q["port"])
                self.last_a2s = (time.time(), st.get("pid"), info)
            except Exception:
                # A busy server (SCUM under load) can miss one query: ride out a short
                # gap with the last answer from the same process instead of flapping.
                last = self.last_a2s
                info = last[2] if last and last[1] == st.get("pid") and time.time() - last[0] < 45 else None
            if info:
                # Steam answers queries early in startup (CS2 does so before its
                # config/RCON are up), so "online" also needs every port listening.
                st.update(players=info["players"], bots=info["bots"], max_players=info["max_players"],
                          map=info["map"], server_name=info["name"],
                          online=all(p["up"] for p in st.get("ports", [])),
                          humans=max(0, info["players"] - info["bots"]))
            else:
                st["online"] = False
        elif st.get("running"):
            st["online"] = all(p["up"] for p in st.get("ports", [])) if st.get("ports") else True
        else:
            st["online"] = False

    def _extras(self, st, ports):
        if self.cfg.get("mods") in hooks.MODS:
            try:
                st["mods"] = hooks.MODS[self.cfg["mods"]](self)
            except Exception as e:
                log.warning("mods %s: %s", self.id, e)
        if self.sidecar:
            st["sidecar"] = self.sidecar.status(ports)
        if st.get("players") is None and self.perf.get("players") is not None and st.get("running"):
            # No Steam query (SCUM, Palworld): use the player count the server reports itself.
            st.update(players=self.perf["players"], humans=self.perf["players"], bots=0,
                      max_players=self.perf.get("max_players"))
        if st.get("players") is None and st.get("online") and playerslib.source(self.cfg) not in (None, "a2s"):
            # No Steam query either (ARK: Survival Ascended): count the list the players poll got over RCON.
            c = self.mgr.players.cache.get(self.id) or {}
            if c.get("error") is None and "online" in c and time.time() - c.get("at", 0) < 90:
                n = len(c["online"])
                st.update(players=n, humans=n, bots=0, max_players=self.cfg.get("max_players"))
        if not st.get("server_name") and self.cfg.get("name_setting"):
            # No Steam query to ask (SCUM): show the name from the server's own settings file.
            st["server_name"] = self._setting(self.cfg["name_setting"])
        if not st.get("server_name") and self.perf.get("server_name") and st.get("running"):
            st["server_name"] = self.perf["server_name"]     # Palworld: from its REST API

    def _setting(self, ref):
        """{"file": <ini, relative to install_dir or absolute>, "key": "scum.ServerName"} -> its value
        (re-read only when the file changes)."""
        path = Path(self.cfg.get("install_dir", "")) / ref["file"]
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        cache = getattr(self, "_setting_cache", {})
        if cache.get(ref["key"], (None,))[0] != mtime:
            m = re.search(r"^%s=(.*)$" % re.escape(ref["key"]), path.read_text(encoding="utf-8-sig", errors="replace"), re.M)
            cache[ref["key"]] = (mtime, m.group(1).strip() if m else None)
            self._setting_cache = cache
        return cache[ref["key"]][1]

    def log_sources(self):
        """Ordered {label: file}: the server's own logs (newest file for globs),
        then its sidecar's, then its SteamCMD update log."""
        out = {}
        for name, pattern in self.cfg.get("logs", {}).items():
            path = newest(pattern) if any(c in pattern for c in "*?") else pattern
            if path:
                out[name] = path
        if self.sidecar:
            out[self.sidecar.label] = self.sidecar.log_path()
            if Path(self.sidecar.errors_path()).exists():
                out["Sidecar errors"] = self.sidecar.errors_path()
        update_log = LOG_DIR / f"steamcmd-{self.id}.log"
        if update_log.exists():
            out["Updates (SteamCMD)"] = str(update_log)
        return out

    def log_file(self, source):
        sources = self.log_sources()
        return sources.get(source) or next(iter(sources.values()), None)

    def log_lines(self, source, n):
        path = self.log_file(source)
        return log_view(path, n) if path else {"path": None, "lines": ["(no log yet)"]}

    def summary(self):
        st = dict(self.status)
        st.update(
            id=self.id, name=self.name, kind=self.cfg.get("kind_label", "Windows"),
            keep_online=self.keep_online(), auto_update=self.auto_update(),
            installed_build=self.installed_build(), latest_build=self.latest_build(),
            update_available=self.update_available(), mods_behind=self.mods_behind(),
            update_hold=self.mgr.state.get(self.id, "update_hold"),
            mods_latest=self.mgr.state.get(self.id, "mods_latest") or {},
            latest_checked=self.mgr.state.get(self.id, "latest_checked"),
            job=self.job, held=self.held_until > time.time(), pending_stop=self.pending_stop,
            has_rcon=bool(self.cfg.get("rcon")),
            players_source=playerslib.source(self.cfg),
            players_online=self.mgr.players.names(self) if self.status.get("online") else [],
            plugins=self.plugin_status, plugin_names=(self.cfg.get("plugin_check") or {}).get("expect", []),
            logs=list(self.log_sources()), perf=self.perf,
            schedule=self.schedule(), schedule_times=[f"{t // 60:02d}:{t % 60:02d}" for t in self.schedule_times()],
            next_restart=nr.timestamp() if (nr := self.next_restart()) else None,
            can_announce=self.can_announce(), announce=self.cfg.get("announce"),
            health=self.health, events=self.mgr.community.server_events(self),
            installed=self.is_installed(), install_dir=self.cfg.get("install_dir"),
            steam_app=bool(self.cfg.get("appid")),
            steam_client=self.cfg.get("steam_client"), client_install=self.client_install(),
            desktop=self.on_desktop(), waiting=self.waiting(),
        )
        return st


class WinProcessServer(Server):
    """A server that runs as a plain process - every template except Space Engineers'."""

    def exe(self):
        """The program to start; "exe_fallback" if "exe" isn't there (a 32-bit srcds.exe where a game's
        public branch has no srcds_win64.exe)."""
        path = Path(self.cfg["install_dir"]) / self.cfg["exe"]
        alt = self.cfg.get("exe_fallback")
        if alt and not path.exists() and (Path(self.cfg["install_dir"]) / alt).exists():
            return Path(self.cfg["install_dir"]) / alt
        return path

    def find_pid(self):
        """The server's process. "process" names it when "exe" is only a launcher that starts the real server
        and exits (Conan Exiles, ICARUS): an image name or pattern, anywhere inside install_dir."""
        exe = self.exe()
        pattern = self.cfg.get("process")
        root = Path(self.cfg["install_dir"]).resolve()
        # The Steam client updates a game while it runs (Farming Simulator): it moves the running exe aside to
        # <library>\steamapps\temp\<app id>\ and the process keeps running from there.
        appid = self.cfg.get("steam_client") or self.cfg.get("appid")
        moved = (root.parent.parent / "temp" / str(appid)).resolve() if appid and root.parent.name.lower() == "common" else None
        found = []
        for pid in winproc.find_pids(pattern or exe.name):
            # A process that has just exited can linger in the process list
            # (e.g. while another tool still holds a handle to it) - skip those.
            if not winproc.is_alive(pid):
                continue
            path = winproc.image_path(pid)
            if path is None:
                found.append(pid)
                continue
            path = Path(path).resolve()
            if (root in path.parents if pattern else path == exe.resolve()) or (moved is not None and moved in path.parents):
                found.append(pid)
        if len(found) > 1 and self.cfg.get("ports"):
            # More than one copy: the one holding the server's ports is the server.
            owners = winproc.listening_ports()
            for proto, port in self.cfg["ports"]:
                if owners.get((proto, int(port))) in found:
                    return owners[(proto, int(port))]
        return found[0] if found else None

    def refresh(self, ports=None):
        ports = ports if ports is not None else winproc.listening_ports()
        st = self._proc_status(self.find_pid(), ports)
        self._query(st)
        self._farm_status(st)
        st["state"] = "stopped" if not st["running"] else ("running" if st["online"] else "starting")
        self._extras(st, ports)
        self.status = st

    def _farm_status(self, st):
        """Farming Simulator: its web page answering isn't the farm running - online only while the farm runs."""
        farm = self.farm()
        if farm is None or not st.get("online"):
            self.farm_down_since = None
            return
        fs = farm.status()
        st["farm"] = "running" if fs.get("running") else ("unknown" if "error" in fs else "stopped")
        st["online"] = bool(fs.get("running"))
        if st["farm"] == "stopped":
            self.farm_down_since = self.farm_down_since or time.time()
            st["note"] = "the web page is up but the farm isn't running" + (
                " - ServerDeck starts it" if self.keep_online() else " - press Start on its web page")
        else:
            self.farm_down_since = None
            if st["farm"] == "unknown":
                st["note"] = "can't tell whether the farm is running: " + fs["error"]

    def _start(self):
        if self.find_pid():
            if self.farm() is not None and self.status.get("farm") == "stopped":
                self.job_start_farm()
            return
        exe = self.exe()
        if not exe.exists():
            raise RuntimeError(f"{exe} not found - install the server first")
        self._hooks("pre_start")
        self.mgr.players.before_start(self)          # bans kept in a file (SCUM's BannedUsers.ini)
        args = [self.mgr.secret(str(a)) for a in self.cfg.get("args", [])]
        cmd = [str(exe)] + args
        if self.cfg.get("raw_args"):
            # Unreal only reads -Key="Value with spaces" written exactly like that: the template does the
            # quoting, so the arguments go on the command line as they are.
            cmd = subprocess.list2cmdline([str(exe)]) + " " + " ".join(args)
        env = {k: self.mgr.secret(str(v)) for k, v in (self.cfg.get("env") or {}).items()}   # Valheim: SteamAppId
        cwd = Path(self.cfg["install_dir"]) / self.cfg["cwd"] if self.cfg.get("cwd") else exe.parent
        if self.on_desktop():
            # Farming Simulator's Steam version: on the user's desktop, next to the Steam client it needs.
            why = self.waiting()
            if why:
                raise RuntimeError(why)
            if self.cfg.get("steam_client"):
                self._ensure_steam()
            pid, _ = winproc.launch_in_desktop(cmd, cwd=str(cwd), env=env or None)
            self.note(f"launched {exe.name} on your desktop (pid {pid})")
        else:
            pid, detached = winproc.launch_console_hidden(cmd, cwd=str(cwd), env=env or None)
            self.note(f"launched {exe.name} (pid {pid}{', outside the task job' if detached else ''})")
        launched = time.time()
        deadline = launched + self.cfg.get("start_timeout", 600)
        farm_started = False
        while time.time() < deadline:
            time.sleep(5)
            self.refresh()
            if not self.status["running"]:
                # A launcher ("process" set) can take a moment to start the real server.
                if self.cfg.get("process") and (winproc.is_alive(pid) or time.time() - launched < 60):
                    continue
                raise RuntimeError("the server process exited during startup - check its log")
            if self.status["online"]:
                return
            if self.status.get("farm") == "stopped" and not farm_started:
                # Farming Simulator: the web page is up - press Start there (unless its autostart already did).
                farm_started = True
                self.step("starting the farm on its web page")
                self.farm().start(wait=0)
        self.mgr.events.add("warn", self.id, "still not answering after the start timeout")

    def _ensure_steam(self):
        """A Steam-client game needs Steam running and signed in on the desktop: start it (to the tray) if it
        isn't running, and give it two minutes to sign in."""
        sc = winproc.steam_client()
        if sc["signed_in"]:
            return
        if not sc["running"]:
            self.step("starting Steam on your desktop")
            winproc.launch_in_desktop([sc["exe"], "-silent"], cwd=str(Path(sc["exe"]).parent), hidden=False)
        deadline = time.time() + 120
        while time.time() < deadline:
            time.sleep(5)
            if winproc.steam_client()["signed_in"]:
                time.sleep(10)                  # let it finish signing in before the game asks it anything
                return
        raise RuntimeError("Steam didn't sign in within 2 minutes - start Steam and sign in, then press Start")

    def _stop(self):
        pid = self.find_pid()
        if not pid:
            return
        method = self.cfg.get("stop_method", "terminate")
        timeout = self.cfg.get("stop_timeout", 90)
        if method == "rcon":
            *before, last = self.cfg["rcon"].get("stop") or ["quit"]    # e.g. ARK: SaveWorld, then DoExit
            try:
                for cmd in before:
                    self.rcon(cmd, timeout=120)
                self.rcon(last, timeout=10)
            except (ConnectionRefusedError, rconlib.AuthError) as e:
                self.mgr.events.add("warn", self.id, f"RCON {last} not possible ({e}) - terminating")
                timeout = 0
            except Exception:
                pass  # "quit" usually drops the connection before any reply
            if timeout and winproc.wait_exit(pid, timeout):
                self.note(f"stopped cleanly via RCON {' + '.join(before + [last])}")
                return
            if timeout:
                self.mgr.events.add("warn", self.id, f"no clean exit after {timeout}s - terminating")
        elif method == "palworld_rest":
            if self._stop_palworld(pid, timeout):
                return
        elif method == "ctrl_c":
            if winproc.send_ctrl_c(pid) and winproc.wait_exit(pid, timeout):
                self.note("stopped cleanly")
                return
            self.mgr.events.add("warn", self.id, "no clean exit - terminating")
        # SCUMServer.exe has no console and no windows: terminating is the only
        # way (and what the old 6-hourly kill did); it writes its DB continuously.
        if self.on_desktop() or self.cfg.get("tree"):
            winproc.kill_tree(pid)                # Farming Simulator: the game it started for the farm too
        else:
            winproc.terminate(pid)
        winproc.wait_exit(pid, 30)
        if method == "terminate":
            self.note("process terminated")

    def _stop_palworld(self, pid, timeout):
        """Save the world and shut down over Palworld's REST API. True once the process is gone."""
        api = self.cfg["rest_api"]
        try:
            password = self.mgr.secret(api["password"])
            palworld.save(api["port"], password)
            palworld.shutdown(api["port"], password, 3, "Server shutting down now.")
        except Exception as e:
            # API off or a different AdminPassword: Unreal's own Ctrl+C quit saves too.
            self.mgr.events.add("warn", self.id, f"REST API shutdown not possible ({e}) - trying Ctrl+C")
            if winproc.send_ctrl_c(pid) and winproc.wait_exit(pid, timeout):
                self.note("stopped cleanly (Ctrl+C)")
                return True
            self.mgr.events.add("warn", self.id, "no clean exit - terminating")
            return False
        if winproc.wait_exit(pid, timeout):
            self.note("stopped cleanly (world saved over the REST API)")
            return True
        self.mgr.events.add("warn", self.id, f"no clean exit after {timeout}s - terminating")
        return False


class WinServiceServer(Server):
    """A server that runs as a Windows service (Space Engineers)."""

    def __init__(self, mgr, cfg):
        super().__init__(mgr, cfg)
        self.logwatch = LogWatch(cfg["log_glob"], cfg.get("ready_pattern", "."), cfg.get("fail_pattern"))

    def svc(self):
        r = winproc.run_hidden(["sc.exe", "queryex", self.cfg["service"]], timeout=15)
        out = r.stdout.decode("utf-8", "replace")
        state = re.search(r"STATE\s*:\s*(\d+)", out)
        pid = re.search(r"PID\s*:\s*(\d+)", out)
        return (int(state.group(1)) if state else 0), (int(pid.group(1)) if pid else 0)

    def refresh(self, ports=None):
        ports = ports if ports is not None else winproc.listening_ports()
        code, pid = self.svc()
        st = self._proc_status(pid or None, ports)
        self._query(st)
        self.logwatch.poll()
        # The SE server answers queries before its world has loaded, and after
        # a failed load it restarts itself - so the log is the source of truth.
        st["online"] = st["online"] and self.logwatch.ready
        st["service_state"] = {1: "stopped", 2: "start pending", 3: "stop pending", 4: "running"}.get(code, "unknown")
        if code == 4 and pid and self.logwatch.failed and not self.logwatch.ready:
            st["state"] = "crashed"
            st["note"] = "world failed to load: " + self.logwatch.failed
        elif code == 4 and pid:
            st["state"] = "running" if st["online"] else "starting"
        elif code == 2:
            st["state"] = "starting"
        elif code == 3:
            st["state"] = "stopping"
        else:
            st["state"] = "stopped"
            st["running"] = False
        self._extras(st, ports)
        self.status = st

    def _sc(self, verb):
        r = winproc.run_hidden(["sc.exe", verb, self.cfg["service"]], timeout=30)
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def _start(self):
        code, _ = self.svc()
        if code != 4:
            self.mgr.players.before_start(self)      # role changes that waited for it to stop
            rc, out = self._sc("start")
            if rc not in (0, 1056):  # 1056 = already running
                raise RuntimeError(f"sc start failed ({rc}): {out.strip()[-300:]}")
        deadline = time.time() + self.cfg.get("start_timeout", 900)
        while time.time() < deadline:
            time.sleep(5)
            self.refresh()
            if self.status["state"] == "stopped":
                raise RuntimeError("service stopped during startup - check the server log")
            if self.status["state"] == "crashed":
                raise RuntimeError(self.status.get("note", "server failed to start"))
            if self.status["online"]:
                return
        self.mgr.events.add("warn", self.id, "still not accepting connections after start timeout")

    def _stop(self):
        code, pid = self.svc()
        if code == 1:
            return
        self._sc("stop")
        deadline = time.time() + self.cfg.get("stop_timeout", 180)
        while time.time() < deadline:
            time.sleep(3)
            code, _ = self.svc()
            if code == 1:
                return
        self.mgr.events.add("warn", self.id, "service did not stop in time - killing the process")
        if pid:
            winproc.terminate(pid)
            winproc.wait_exit(pid, 30)


# --------------------------------------------------------------------------
# Manager
# --------------------------------------------------------------------------

KINDS = {"win_process": WinProcessServer, "win_service": WinServiceServer}


class Manager:
    def __init__(self, config_path):
        self.config_path = Path(config_path)
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.config.setdefault("servers", [])
        self.steamcmd = self.config.get("steamcmd") or r"C:\steamcmd\steamcmd.exe"
        self.events = Events(LOG_DIR / "events.jsonl")
        defaults = {s["id"]: dict(s.get("defaults", {})) for s in self.config["servers"]}
        self.state = State(HERE / "state.json", defaults)
        self.servers = [KINDS[s["type"]](self, s) for s in self.config["servers"]]
        self.by_id = {s.id: s for s in self.servers}
        # Blood Moon, SCUM tips/notices and the Discord feed (community.py)
        self.community = community.Community(self, HERE / "community.json")
        self.events.listeners.append(self.community.on_event)
        self.remote = remotelib.Remote(self, HERE / "remote.json")       # phone login + push alerts
        self.events.listeners.append(self.remote.on_event)
        self.backups = backups.Backups(self, HERE)
        self.players = playerslib.Players(self, HERE / "players.json")   # who's on, bans, roles
        self.trends = trends.Trends(self, HERE / "trends.json")          # player counts for the graphs
        self.chat = chatlib.ChatWatch(self)                              # game chat -> admin alerts, chat log
        self.burden = burdenlib.Burden(self, HERE / "templates")         # memory / CPU the servers that are on need
        self.setup = setupwiz.Setup(self, HERE, self.config_path)
        hooks.HOOKS["scum_live"] = lambda s, changed=False, force=False: s.mgr.community.prestart(s)
        self.sys = {}
        self.check_lock = threading.Lock()
        self.last_check = max([self.state.get(s.id, "latest_checked") or 0 for s in self.servers] + [0])
        self.admin = is_admin()
        self.in_job = winproc.in_job()
        self.sys_health = {"ok": True, "reasons": []}
        self.sys_bad_since = self.sys_good_since = None
        for s in self.servers:
            attempt = self.state.get(s.id, "auto_update_attempt") or {}
            if attempt and not attempt.get("done", True):
                # ServerDeck stopped mid-update: that isn't a failure, so retry.
                self.state.set(s.id, auto_update_attempt=None)
                self.events.add("warn", s.id, "an update was interrupted when ServerDeck stopped - it will be retried")

    def secret(self, ref):
        """Resolve "{bat:<file>:<VAR>}" / "{toml:<file>:<key>}" so credentials stay in
        the files that already hold them (_env.bat, sidecar config.toml)."""
        m = re.fullmatch(r"\{(bat|toml|xml):(.+):(\w+)\}", ref)
        if not m:
            return ref
        kind, path, key = m.groups()
        for attempt in range(6):
            try:
                if kind == "toml":
                    with open(path, "rb") as f:
                        return str(tomllib.load(f)[key])
                text = Path(path).read_text(encoding="utf-8", errors="replace")
                break
            except PermissionError:              # the game is saving that file right now (SE does on every ban)
                if attempt == 5:
                    raise
                time.sleep(0.3)
        if kind == "xml":
            found = re.search(r"<%s>(.*?)</%s>" % (key, key), text, re.S)
            if not found:
                raise KeyError(f"<{key}> not found in {path}")
            return found.group(1).strip()
        found = re.search(r'^\s*set "%s=(.*)"\s*$' % re.escape(key), text, re.M)
        if not found:
            raise KeyError(f"{key} not set in {path}")
        return found.group(1)

    # ---- background loops --------------------------------------------------
    def start(self):
        if self.admin:
            for s in self.servers:
                self.sync_scum_notifications(s)
        for target, name in ((self.supervise_loop, "supervisor"), (self.update_loop, "updates"),
                             (self.schedule_loop, "scheduler")):
            threading.Thread(target=target, daemon=True, name=name).start()
        self.community.start()
        self.remote.start()
        self.chat.start()
        self.backups.start()

    def refresh_all(self):
        ports = winproc.listening_ports()
        for s in self.servers:
            try:
                s.refresh(ports)
            except Exception as e:
                log.warning("refresh %s failed: %s", s.id, e)
        self.sys = winproc.system_stats()
        for d in winproc.fixed_drives():
            try:
                u = shutil.disk_usage(d)
                self.sys[f"disk_{d[0]}"] = {"free": u.free, "total": u.total}
            except OSError:
                pass

    def supervise_loop(self):
        time.sleep(3)
        while True:
            try:
                self.refresh_all()
                for s in self.servers:
                    if s.pending_stop and not s.busy():
                        s.pending_stop = False
                        s.run_job("stop", s.job_stop)
                    self._keep_alive(s)
                    if self.admin:
                        self._release_held_update(s)
                    if s.sidecar and self.admin:
                        s.sidecar.reconcile()
                    if self.admin and not s.busy():
                        s.check_plugins()
                        s.check_perf()
                        self.players.poll(s)
                        self.players.sync(s)
                    s.evaluate_health()
                    self.trends.sample(s)
                self.trends.flush()
                self.evaluate_system()
                self.burden.sample()
            except Exception:
                log.error("supervisor error:\n%s", traceback.format_exc())
            time.sleep(5)

    def evaluate_system(self):
        """The PC itself running out of RAM/CPU makes every server struggle."""
        lim, now = self.config.get("system_health", {}), time.time()
        total, used, cpu = self.sys.get("mem_total"), self.sys.get("mem_used"), self.sys.get("cpu")
        reasons = []
        if total and used and used / total * 100 > lim.get("max_ram_percent", 92):
            reasons.append(f"PC memory {used / total * 100:.0f}% used")
        if cpu is not None and cpu > lim.get("max_cpu_percent", 95):
            reasons.append(f"PC CPU at {cpu:.0f}%")
        if reasons:
            self.sys_good_since = None
            self.sys_bad_since = self.sys_bad_since or now
            if now - self.sys_bad_since >= 60:
                if self.sys_health["ok"]:
                    self.events.add("error", None, "PC STRUGGLING: " + "; ".join(reasons))
                self.sys_health = {"ok": False, "reasons": reasons, "since": self.sys_bad_since}
        else:
            self.sys_bad_since = None
            if not self.sys_health["ok"]:
                self.sys_good_since = self.sys_good_since or now
                if now - self.sys_good_since >= 30:
                    self.sys_health = {"ok": True, "reasons": []}
                    self.events.add("info", None, "PC recovered - memory/CPU back to normal")

    def can_control(self, s):
        return self.admin

    def _keep_alive(self, s):
        if s.farm_down_since and s.keep_online() and not s.busy() and self.can_control(s) \
                and time.time() - s.farm_down_since > 180:
            # Farming Simulator's web page is up but its farm has been stopped for 3 minutes (long enough for
            # someone changing mods on the page to start it again themselves).
            now = time.time()
            if s.held_until > now:
                return
            if len([t for t in s.autostarts if now - t < 1800]) >= 4:
                s.held_until = now + 1800
                self.events.add("error", s.id, "the farm keeps stopping: 4 starts in 30 min - auto-start paused for 30 min")
                return
            s.autostarts.append(now)
            s.farm_down_since = None
            self.events.add("warn", s.id, "the farm isn't running but should be online - starting it")
            s.run_job("start farm", s.job_start_farm)
            return
        if not s.keep_online() or s.busy() or s.is_running() or s.status.get("state") == "unknown":
            return
        if not self.can_control(s) or not s.is_installed() or s.waiting():
            return          # nothing to start yet (Install comes first), or no desktop / Steam to start it on
        now = time.time()
        if s.held_until > now:
            return
        recent = [t for t in s.autostarts if now - t < 1800]
        if len(recent) >= 4:
            s.held_until = now + 1800
            self.events.add("error", s.id, "crash loop: 4 restarts in 30 min - auto-restart paused for 30 min")
            return
        s.autostarts.append(now)
        self.events.add("warn", s.id, "server is down but should be online - starting it")
        s.run_job("auto-start", s.job_start)

    def update_loop(self):
        time.sleep(60)
        while True:
            try:
                self.check_updates()
            except Exception:
                log.error("update check error:\n%s", traceback.format_exc())
            time.sleep(self.config.get("update_check_minutes", 30) * 60)

    def check_updates(self, apply=True):
        if not self.check_lock.acquire(blocking=False):
            return
        try:
            appids = sorted({s.cfg["appid"] for s in self.servers if s.cfg.get("appid")})
            if not appids:
                return
            latest = steam.latest_builds(self.steamcmd, appids)
            for s in self.servers:
                b = latest.get(s.cfg.get("appid"))
                if b:
                    self.state.set(s.id, latest_build=b, latest_checked=time.time())
                mods_latest = {}
                for mod, repo in s.cfg.get("mod_releases", {}).items():
                    try:
                        mods_latest[mod] = hooks.github_release(repo)["tag_name"].lstrip("v")
                    except Exception as e:
                        log.warning("latest %s lookup failed: %s", mod, e)
                if mods_latest:
                    self.state.set(s.id, mods_latest=mods_latest)
            self.last_check = time.time()
            if apply:
                for s in self.servers:
                    if s.auto_update() and s.update_available() and not s.busy() and self.can_control(s):
                        # Don't retry the very same update more than every 6 h:
                        # a broken download must not bounce a live server every 30 min.
                        target = self._update_target(s)
                        last = self.state.get(s.id, "auto_update_attempt") or {}
                        if last.get("target") == target and time.time() - last.get("t", 0) < 6 * 3600:
                            continue
                        if not self._hold_update(s, target):
                            self._start_auto_update(s, target)
        finally:
            self.check_lock.release()

    def _update_target(self, s):
        return f"{s.latest_build()}|{json.dumps(self.state.get(s.id, 'mods_latest'))}"

    def _start_auto_update(self, s, target):
        self.state.set(s.id, auto_update_attempt={"target": target, "t": time.time(), "done": False}, update_hold=None)
        what = (f"build {s.installed_build()} -> {s.latest_build()}" if s.game_behind()
                else "mods: " + ", ".join(s.mods_behind()))
        self.events.add("info", s.id, f"update available ({what}) - updating")

        def auto_update():
            try:
                s.job_update()
            finally:   # finished or failed: the 6 h backoff applies
                self.state.set(s.id, auto_update_attempt={"target": target, "t": time.time(), "done": True})
        s.run_job("auto-update", auto_update)

    def _hold_update(self, s, target):
        """Players on a server that can't warn them in game (SCUM, Enshrouded) would be dropped by an
        update without a word. So hold it until the server is empty (_release_held_update) or its next
        scheduled restart, which warns them and installs the update on the way - 6 h at most without a
        schedule. True while held."""
        if s.can_announce() or not s.is_running() or not s.status.get("humans"):
            return False
        hold, now = self.state.get(s.id, "update_hold") or {}, time.time()
        if hold.get("target") != target:
            hold = {"target": target, "since": now}
        nxt = s.next_restart()
        until = nxt.timestamp() if nxt else hold["since"] + 6 * 3600
        if not nxt and now >= until:
            return False
        if hold.get("until") != until:              # new, or its restart slot passed without one
            hold.update(until=until, restart=bool(nxt))
            self.state.set(s.id, update_hold=hold)
            when = f"its {nxt:%H:%M} restart" if nxt else f"{datetime.fromtimestamp(until):%H:%M} at the latest"
            self.events.add("info", s.id, f"update available - {s.status['humans']} player(s) on and this server "
                                          f"can't warn them in game: waiting until it's empty or {when}")
        return True

    def _release_held_update(self, s):
        """Start a held update once the server has been empty for a minute (or isn't running)."""
        hold = self.state.get(s.id, "update_hold")
        if not hold:
            return
        if not (s.auto_update() and s.update_available()):
            self.state.set(s.id, update_hold=None)   # installed by a restart, or auto-update turned off
            return
        if s.busy() or not self.can_control(s):
            return
        if s.is_running() and s.status.get("humans"):
            s.empty_since = None
            return
        s.empty_since = s.empty_since or time.time()
        if s.is_running() and time.time() - s.empty_since < 60:
            return
        s.empty_since = None
        self.events.add("info", s.id, "nobody is on any more - installing the update that was waiting")
        self._start_auto_update(s, self._update_target(s))

    def schedule_loop(self):
        """Fire each server's restart cycle. Servers that can warn players live
        start their countdown warn_minutes early, so the restart itself lands on
        the slot; SCUM's warnings come from its Notifications.json."""
        while True:
            time.sleep(10)
            try:
                self.schedule_tick(datetime.now())
            except Exception:
                log.error("scheduler error:\n%s", traceback.format_exc())

    def schedule_tick(self, now):
        for s in self.servers:
            slot = s.next_restart(now)
            if not slot:
                continue
            lead = s.schedule()["warn_minutes"] * 60 if s.can_announce() else 0
            # One 10 s tick early, so the countdown can open with the full "10 minutes".
            if (slot - now).total_seconds() > max(lead, 30) + 10:
                continue
            key = slot.strftime("%Y-%m-%d %H:%M")
            if self.state.get(s.id, "last_slot") == key:
                continue
            self.state.set(s.id, last_slot=key)
            if not (s.keep_online() and s.is_running() and self.can_control(s)):
                continue
            if s.busy():
                self.events.add("warn", s.id, f"scheduled restart {slot:%H:%M} skipped - busy ({s.job['name']})")
                continue
            if (s.status.get("uptime") or 0) < 600:
                self.events.add("info", s.id, f"scheduled restart {slot:%H:%M} skipped - "
                                              "it was (re)started less than 10 minutes ago")
                continue
            s.run_job(f"scheduled restart {slot:%H:%M}", s.job_restart, 0, slot.timestamp(), True)

    def sync_scum_notifications(self, s):
        """Keep SCUM's own Notifications.json (restart warnings, tips, event notices) in step
        with its schedule; it is rewritten again right before every SCUM start."""
        if s.cfg.get("announce") != "scum_notifications":
            return None
        try:
            changed = self.community.write_scum_notifications(s)
        except Exception as e:
            self.events.add("error", s.id, f"could not update SCUM's Notifications.json: {e}")
            return "could not update SCUM's Notifications.json"
        if changed:
            self.events.add("info", s.id, "restart warnings written to SCUM's Notifications.json "
                                          "(SCUM loads them when it next starts)")
            return "SCUM loads the new warnings when it next starts - restart it to apply them now."
        return None

    def restart_self(self, force=False):
        """Restart ServerDeck through its scheduled task (keeps it elevated).
        Game servers and sidecars are separate processes and keep running, but
        a running job (update, restart countdown...) would be cut off - so wait."""
        busy = [f"{s.name}: {s.job['name']}" for s in self.servers if s.busy()]
        if busy and not force:
            return busy
        self.events.add("warn", None, "ServerDeck is restarting")
        self.trends.flush(force=True)                   # the 5 minutes in progress
        if self.community.dirty:
            self.community.save()                       # incl. where each server's chat log was read up to
        # (`timeout` refuses to run without a console, hence the ping delay.) Started by hand
        # rather than by the scheduled task? Then relaunch the same way it is running now.
        py = Path(sys.executable)
        pyw = py.with_name("pythonw.exe") if py.with_name("pythonw.exe").exists() else py
        relaunch = f'start "" "{pyw}" "{Path(__file__).resolve()}"'
        winproc.spawn_detached(["cmd.exe", "/c", f"ping -n 5 127.0.0.1 >nul & (schtasks /run /tn ServerDeck >nul 2>&1 || {relaunch})"])
        threading.Timer(1.0, lambda: os._exit(0)).start()
        return None

    # ---- API ---------------------------------------------------------------
    def status(self):
        try:
            ui = (HERE / "web" / "index.html").stat().st_mtime     # an open page reloads itself when this changes
        except OSError:
            ui = None
        return {
            "time": time.time(),
            "ui": ui,
            "admin": self.admin,
            "system": self.sys,
            "system_health": self.sys_health,
            "burden": self.burden.summary(),
            "ui_prefs": self.state.top("ui") or {},
            "last_check": self.last_check,
            "servers": [s.summary() for s in self.servers],
            "events": self.events.recent(),
            "community": self.community.summary(),
            "chat": self.chat.summary(),
            "remote": self.remote.summary(),
            "first_run": not self.servers,
        }

    def widget(self):
        """Compact status for the Android home-screen widget (android/): the PC's CPU and memory, and each
        server that is on (or should be) with a one-line "how is it doing". Warnings are flags only - the
        reasons are in the app."""
        sysd = self.sys or {}
        gb = lambda b: f"{(b or 0) / 2**30:.1f}"
        pc = {"text": f"CPU {round(sysd.get('cpu') or 0)}%  ·  RAM {gb(sysd.get('mem_used'))}/{gb(sysd.get('mem_total'))} GB",
              "warn": not self.sys_health.get("ok", True)}
        rows = []
        for s in self.servers:
            st = s.summary()
            on, job = st.get("online"), st.get("job")
            if not (on or job or st.get("keep_online")) or not st.get("installed", True):
                continue
            warn = not (st.get("health") or {}).get("ok", True)
            perf = st.get("perf") or {}
            players = st.get("players") if st.get("players") is not None else perf.get("players")
            cap = st.get("max_players") or perf.get("max_players")
            if job:
                dot, text = "busy", "restarting" if "restart" in job["name"] else job["name"].replace("auto-", "")
            elif on:
                bits = [f"{players}/{cap}" if players is not None and cap else f"{players} on" if players is not None else ""]
                if perf.get("fps") is not None:
                    bits.append(f"{perf['fps']:.0f} fps")
                elif perf.get("sim_speed") is not None:
                    bits.append(f"sim {perf['sim_speed']:.2f}")
                dot, text = ("warn" if warn else "ok"), "  ·  ".join(b for b in bits if b) or "online"
            else:
                dot, text = "bad", "starting" if st.get("state") == "starting" else "down"
                warn = True
            rows.append({"name": s.name, "dot": dot, "text": text, "warn": warn})
        rows.sort(key=lambda r: (r["dot"] == "ok", r["name"].lower()))     # trouble first
        return {"t": time.time(), "pc": pc, "servers": rows,
                "warn": pc["warn"] or any(r["warn"] for r in rows)}

    def action(self, sid, action, body):
        s = self.by_id.get(sid)
        if not s:
            return 404, {"error": "unknown server"}
        if action == "settings":
            changes = {k: bool(body[k]) for k in ("keep_online", "auto_update") if k in body}
            self.state.set(sid, **changes)
            self.events.add("info", sid, "settings: " + ", ".join(f"{k}={v}" for k, v in changes.items()))
            return 200, {"ok": True}
        if action == "rcon":
            if not self.admin:
                return 403, {"error": "ServerDeck is not running elevated"}
            command = str(body.get("command", "")).strip()
            if not command:
                return 400, {"error": "empty command"}
            try:
                out = s.rcon(command)
            except Exception as e:
                return 502, {"error": f"RCON failed: {e}"}
            self.events.add("info", sid, f"rcon: {command}")
            return 200, {"output": out}
        if action == "schedule":
            try:
                sch = {"enabled": bool(body.get("enabled")), "every_hours": float(body.get("every_hours", 6)),
                       "start": str(body.get("start", "00:00")), "warn_minutes": int(body.get("warn_minutes", 10))}
                h, m = map(int, sch["start"].split(":"))
                if not (1 <= sch["every_hours"] <= 24 and 0 <= h < 24 and 0 <= m < 60 and 0 <= sch["warn_minutes"] <= 60):
                    raise ValueError
                sch["start"] = f"{h:02d}:{m:02d}"
            except (ValueError, TypeError):
                return 400, {"error": "invalid schedule: every 1-24 hours, start HH:MM, warning 0-60 minutes"}
            self.state.set(sid, schedule=sch)
            times = ", ".join(f"{t // 60:02d}:{t % 60:02d}" for t in s.schedule_times())
            self.events.add("info", sid, f"restart schedule: every {sch['every_hours']:g} h from {sch['start']} "
                                         f"({times}), {sch['warn_minutes']} min warning" if sch["enabled"]
                            else "restart schedule: off")
            return 200, {"ok": True, "note": self.sync_scum_notifications(s)}
        if action == "cancel":
            if s.job and s.job.get("countdown_until"):
                s.cancel.set()
                return 202, {"ok": True}
            return 409, {"error": "no countdown to cancel"}
        if action == "sidecar_restart":
            # e.g. after updating sidecar.py: stop it, and the supervisor starts it
            # again within seconds - but only if its server is online.
            if not self.admin or not s.sidecar:
                return 400, {"error": "no sidecar to restart" if not s.sidecar else "not running elevated"}
            if s.sidecar.alive():
                s.sidecar.stop("restarting it on request")
            s.sidecar.last_start = 0
            return 202, {"ok": True, "note": None if s.status.get("online") else
                         "the server is offline, so the sidecar stays off until it is online"}
        if action in ("kick", "role"):
            if not self.admin:
                return 403, {"error": "ServerDeck is not running elevated"}
            steam_id = str(body.get("steam_id", "")).strip()
            if not playerslib.STEAM_ID.fullmatch(steam_id):
                return 400, {"error": "that is not a SteamID64 (17 digits, starting 7656)"}
            if action == "kick":
                return self.players.kick(s, steam_id, str(body.get("reason") or "").strip()[:200])
            role = body.get("role") or None
            if role not in (None, *playerslib.ROLES):
                return 400, {"error": "role must be admin, moderator or none"}
            return self.players.set_role(s, steam_id, str(body.get("name") or "").strip()[:64], role)
        jobs = {"start": s.job_start, "stop": s.job_stop, "restart": s.job_restart, "update": s.job_update}
        if action not in jobs:
            return 400, {"error": "unknown action"}
        if not self.can_control(s):
            return 403, {"error": "ServerDeck is not running elevated - start it from its scheduled task"}
        if s.busy():
            if action == "stop":
                # Don't make the user wait out an update/start: stop right after it
                # (a restart countdown is simply cancelled first).
                self.state.set(sid, keep_online=False)
                s.pending_stop = True
                if s.job.get("countdown_until"):
                    s.cancel.set()
                self.events.add("info", sid, f"stop queued until '{s.job['name']}' finishes")
                return 202, {"ok": True, "queued": True}
            return 409, {"error": f"{s.name} is busy ({s.job['name']})"}
        # "Start" means bring it online and keep it there; "Stop" means keep it off.
        if action == "start":
            self.state.set(sid, keep_online=True)
            s.held_until = 0
            s.autostarts.clear()
        elif action == "stop":
            self.state.set(sid, keep_online=False)
        if action == "restart":
            warn = max(0, min(60, int(body.get("warn_minutes") or 0)))
            args = (warn,)
        else:
            args = (True,) if action == "update" else ()
        if action == "update" and not s.cfg.get("appid"):
            if s.cfg.get("steam_client"):
                return 400, {"error": f"Steam installs and updates {s.name}: press Install with Steam on its card"}
            return 400, {"error": f"ServerDeck can't download {s.name} - it comes with the game: install or update "
                                  f"the game (Steam or its own installer) into {s.cfg.get('install_dir')}"}
        name = "install" if action == "update" and not s.is_installed() else action
        if not s.run_job(name, jobs[action], *args):
            return 409, {"error": f"{s.name} is busy"}
        return 202, {"ok": True}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

# The phone app's files (installable web app): served to anyone, they hold nothing private.
STATIC = {"/manifest.webmanifest": "application/manifest+json", "/sw.js": "text/javascript",
          "/offline.html": "text/html; charset=utf-8", "/icon-192.png": "image/png", "/icon-512.png": "image/png"}


class Handler(BaseHTTPRequestHandler):
    mgr: Manager = None
    REMOTE = False                    # the login-protected phone listener (RemoteHandler)

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, payload, ctype="application/json", headers=()):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path in ("/", "/index.html"):
            return self._send(200, (HERE / "web" / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path in STATIC:
            return self._send(200, (HERE / "web" / url.path[1:]).read_bytes(), STATIC[url.path])
        if url.path == "/api/status":
            return self._send(200, dict(self.mgr.status(), remote_view=self.REMOTE))
        if url.path == "/api/widget":
            return self._send(200, self.mgr.widget())
        q = parse_qs(url.query)
        n = max(10, min(int(q.get("n", ["500"])[0]), 10000))
        source = q.get("source", [""])[0]
        m = re.fullmatch(r"/api/servers/([\w-]+)/(log|logfile|players)", url.path)
        if m and m.group(1) in self.mgr.by_id:
            s = self.mgr.by_id[m.group(1)]
            if m.group(2) == "log":
                return self._send(200, s.log_lines(source, n))
            if m.group(2) == "players":
                return self._send(200, self.mgr.players.api_players(s))
            return self._send_file(s.log_file(source))
        if url.path == "/api/bans":
            return self._send(200, self.mgr.players.api_bans())
        if url.path == "/api/trends":
            return self._send(200, self.mgr.trends.api(q.get("range", ["24h"])[0]))
        if url.path == "/api/setup":
            return self._send(200, self.mgr.setup.overview())
        m = re.fullmatch(r"/api/backups(?:/([\w-]+)(?:/(file|manifest|download))?)?", url.path)
        if m:
            b = self.mgr.backups
            tid, sub = m.group(1), m.group(2)
            if not tid:
                return self._send(200, b.overview())
            if tid not in b.targets:
                return self._send(404, {"error": "unknown backup target"})
            try:
                if sub is None:
                    return self._send(200, b.detail(tid))
                if sub == "file":
                    return self._send(200, b.read_text(b.targets[tid], q.get("rel", [""])[0]))
                if sub == "manifest":
                    return self._send(200, b.manifest(b.targets[tid], q.get("name", [""])[0]))
                p = b.download_path(tid, q.get("kind", [""])[0], q.get("name", [""])[0])
                return self._send_file(p) if p else self._send(404, {"error": "not found"})
            except (FileNotFoundError, ValueError, KeyError, OSError, zipfile.BadZipFile) as e:
                return self._send(404, {"error": str(e)})
        if url.path == "/api/deck/log":
            return self._send(200, log_view(LOG_DIR / "serverdeck.log", n))
        if url.path == "/api/deck/logfile":
            return self._send_file(LOG_DIR / "serverdeck.log")
        self._send(404, {"error": "not found"})

    def _send_file(self, path):
        """Whole log as a download (opened with shared access - servers keep writing)."""
        try:
            f = open(path, "rb")
        except (OSError, TypeError):
            return self._send(404, {"error": "log not found"})
        with f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(0)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{Path(path).name}"')
            self.send_header("Content-Length", str(size))
            self.end_headers()
            remaining = size
            while remaining > 0:
                chunk = f.read(min(1 << 20, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_POST(self):
        # Blocks cross-site form posts: browsers can't add custom headers to
        # cross-origin requests without a CORS preflight, which we never allow.
        if self.headers.get("X-ServerDeck") != "1":
            return self._send(403, {"error": "missing X-ServerDeck header"})
        url = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            body = {}
        if url.path == "/api/check-updates":
            threading.Thread(target=self.mgr.check_updates, daemon=True).start()
            return self._send(202, {"ok": True})
        if url.path == "/api/ui":
            # Card layout on the page: their order and which are collapsed (server ids).
            ids = set(self.mgr.by_id)
            prefs = dict(self.mgr.state.top("ui") or {})
            for key in ("order", "collapsed"):
                if key in body:
                    if not isinstance(body[key], list):
                        return self._send(400, {"error": f"{key} must be a list of server ids"})
                    prefs[key] = [str(x) for x in body[key] if str(x) in ids]
            self.mgr.state.set_top("ui", prefs)
            return self._send(200, {"ok": True, "ui_prefs": prefs})
        if url.path == "/api/deck/restart":
            busy = self.mgr.restart_self(force=bool(body.get("force")))
            if busy:
                return self._send(409, {"error": "wait for these to finish first: " + "; ".join(busy)})
            return self._send(202, {"ok": True})
        if url.path == "/api/community":
            code, payload = self.mgr.community.api(body)
            return self._send(code, payload)
        if url.path == "/api/chat":
            code, payload = self.mgr.chat.api(body)
            return self._send(code, payload)
        if url.path == "/api/remote":
            code, payload = self.mgr.remote.api(body)
            return self._send(code, payload)
        if url.path == "/api/bans":
            if not self.mgr.admin:
                return self._send(403, {"error": "ServerDeck is not running elevated"})
            code, payload = self.mgr.players.api(body)
            return self._send(code, payload)
        m = re.fullmatch(r"/api/setup/(\w+)", url.path)
        if m:
            code, payload = self.mgr.setup.api(m.group(1), body)
            return self._send(code, payload)
        m = re.fullmatch(r"/api/backups/([\w-]+)/(\w+)", url.path)
        if m:
            code, payload = self.mgr.backups.api(m.group(1), m.group(2), body)
            return self._send(code, payload)
        m = re.fullmatch(r"/api/servers/([\w-]+)/(\w+)", url.path)
        if m:
            code, payload = self.mgr.action(m.group(1), m.group(2), body)
            return self._send(code, payload)
        self._send(404, {"error": "not found"})


class RemoteHandler(Handler):
    """The phone's way in (remote.py): the same page and API, but only with a login, and without the
    settings that could run programs on the PC (adding servers, SteamCMD path, ServerDeck's own config.json)
    or change the login itself."""
    REMOTE = True
    OPEN = {"/login", "/api/login"} | set(STATIC)
    timeout = 60                      # seconds a connection may sit idle (or stall its TLS handshake)

    def end_headers(self):
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if hasattr(self.request, "do_handshake"):
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        super().end_headers()

    def _token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == remotelib.COOKIE:
                return v
        return None

    def setup(self):
        super().setup()
        if hasattr(self.request, "do_handshake"):        # direct connect: TLS, in this connection's thread
            self.request.do_handshake()

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (OSError, ValueError):                     # dropped / bad TLS clients: nothing to report
            self.close_connection = True

    def _proxied(self):
        """Came through `tailscale serve` (plain HTTP from localhost) - not direct connect (TLS)."""
        return not hasattr(self.request, "do_handshake") and self.client_address[0] == "127.0.0.1"

    def _ip(self):
        # Behind `tailscale serve` the phone's address is in X-Forwarded-For; on direct connect that
        # header comes from the internet and is ignored.
        if self._proxied() and self.headers.get("X-Forwarded-For"):
            return self.headers["X-Forwarded-For"].split(",")[0].strip()
        return self.client_address[0]

    def _client(self):
        who = self.headers.get("Tailscale-User-Login") if self._proxied() else None
        return f"{who} ({self._ip()})" if who else self._ip()

    def _authed(self):
        return self.mgr.remote.check(self._token())

    @staticmethod
    def _pc_only(path):
        """ServerDeck's own files (config.json: every server's exe and args, RCON passwords, webhooks) -
        reading, editing, restoring or downloading them is only possible on the PC itself."""
        return path.startswith("/api/setup/") or re.fullmatch(r"/api/backups/deck(?:/.*)?", path) is not None

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/login":
            page = remotelib.LOGIN_PAGE
            if self.mgr.remote.totp_on():
                page = page.replace(" hidden disabled>", ">")
            return self._send(200, page.encode(), "text/html; charset=utf-8")
        if path not in self.OPEN and not self._authed():
            if path.startswith("/api/"):
                return self._send(401, {"error": "log in first"})
            return self._send(302, b"", "text/plain", [("Location", "/login")])
        if self._pc_only(path):
            return self._send(403, {"error": "ServerDeck's own settings are only available on the PC itself"})
        if path == "/api/backups":
            o = self.mgr.backups.overview()
            o["targets"] = [t for t in o["targets"] if t["id"] != "deck"]
            return self._send(200, o)
        super().do_GET()

    def do_POST(self):
        path = urlparse(self.path).path
        if self.headers.get("X-ServerDeck") != "1":
            return self._send(403, {"error": "missing X-ServerDeck header"})
        if path == "/api/login":
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)) or b"{}")
            except ValueError:
                body = {}
            token, why = self.mgr.remote.login(str(body.get("password") or ""), str(body.get("code") or ""),
                                               self.headers.get("User-Agent") or "", self._client(), self._ip())
            if not token:
                return self._send(403, {"error": why})
            cookie = f"{remotelib.COOKIE}={token}; Path=/; Max-Age={remotelib.SESSION_IDLE}; Secure; HttpOnly; SameSite=Strict"
            return self._send(200, {"ok": True}, headers=[("Set-Cookie", cookie)])
        if not self._authed():
            return self._send(401, {"error": "log in first"})
        if path == "/api/remote":
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            # logout is the one thing a phone may do here; the rest is only on the PC's own page
            self.mgr.remote.logout(self._token())
            return self._send(200, {"ok": True}, headers=[("Set-Cookie", f"{remotelib.COOKIE}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Strict")])
        if self._pc_only(path):
            return self._send(403, {"error": "adding or removing servers and ServerDeck's own settings are only "
                                             "possible on the PC itself"})
        super().do_POST()


class DeckHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        # A second ServerDeck must fail to bind, not silently share the port.
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class TLSDeckHTTPServer(DeckHTTPServer):
    """Direct connect (remote.py): HTTPS on every interface. Connections are wrapped without the
    handshake, which RemoteHandler.setup does in the connection's own thread - a client that connects
    and says nothing only ties up its own thread (for RemoteHandler.timeout), never the listener."""

    def __init__(self, addr, handler, ctx):
        self.ctx = ctx
        super().__init__(addr, handler)

    def get_request(self):
        sock, addr = self.socket.accept()
        return self.ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr

    def handle_error(self, request, client_address):
        log.debug("direct connect: connection from %s failed", client_address[0], exc_info=True)


def main():
    handler = logging.handlers.RotatingFileHandler(LOG_DIR / "serverdeck.log", maxBytes=5_000_000, backupCount=5,
                                                   encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(threadName)s %(message)s")
    try:
        before, after = winproc.normal_priority()     # before starting any game server
        if before != after:
            log.info("priority (CPU class, memory, I/O) raised from %s to %s - servers started from here "
                     "inherit it", before, after)
    except Exception as e:
        log.warning("could not check this process's priority: %s", e)
    config = HERE / "config.json"
    if not config.exists():                        # first run: start empty, add servers in the UI
        example = HERE / "config.example.json"
        config.write_text(example.read_text(encoding="utf-8") if example.exists()
                          else json.dumps({"servers": []}, indent=2), encoding="utf-8")
    mgr = Manager(config)
    ui = mgr.config.get("ui", {})
    Handler.mgr = mgr
    try:
        httpd = DeckHTTPServer((ui.get("host", "127.0.0.1"), ui.get("port", 8787)), Handler)
    except OSError as e:
        log.error("cannot bind the UI port (already running?): %s", e)
        sys.exit(3)
    if ui.get("remote_port", 8788):               # 0 turns the phone listener off
        try:
            rhttpd = DeckHTTPServer(("127.0.0.1", ui.get("remote_port", 8788)), RemoteHandler)
            threading.Thread(target=rhttpd.serve_forever, daemon=True, name="remote-ui").start()
        except OSError as e:
            mgr.events.add("error", None, f"phone listener could not start: {e}")
    mgr.remote.server_cls, mgr.remote.handler_cls = TLSDeckHTTPServer, RemoteHandler   # direct connect
    mgr.events.add("info", None, f"ServerDeck started (admin={mgr.admin})")
    if not mgr.admin:
        mgr.events.add("warn", None, "not running elevated: servers can be monitored but not controlled")
    mgr.start()
    httpd.serve_forever()


if __name__ == "__main__":
    main()
