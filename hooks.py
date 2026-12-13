"""Per-game maintenance hooks: keep mods and plugins working across updates.

Hooks are referenced from config.json as [name, *args] under "pre_start" and
"post_update".  Each is called as fn(server, changed, force, *args) where
`changed` means SteamCMD just installed a different build.
"""
import json
import re
import secrets
import shutil
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

import cfgedit
import winproc

UA = {"User-Agent": "ServerDeck/1.0"}
_version_cache = {}


def http_get(url, timeout=60):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read()


def download(url, dest):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=300) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)


def github_release(repo, tag=None):
    path = f"tags/{tag}" if tag else "latest"
    return json.loads(http_get(f"https://api.github.com/repos/{repo}/releases/{path}", timeout=30))


def extract(zip_path, dest, skip=lambda rel, target: False):
    """Unzip into dest, refusing paths that escape it."""
    dest = Path(dest).resolve()
    with zipfile.ZipFile(zip_path) as z:
        for m in z.infolist():
            if m.is_dir():
                continue
            target = (dest / m.filename).resolve()
            if dest not in target.parents:
                raise RuntimeError(f"unsafe path in archive: {m.filename}")
            if skip(m.filename, target):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(m) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)


def assembly_version(path):
    """.NET assembly version ("1.0.373"), cached per file mtime."""
    p = Path(path)
    try:
        key = (str(p), p.stat().st_mtime)
    except OSError:
        return None
    if key not in _version_cache:
        ps = f"[Reflection.AssemblyName]::GetAssemblyName('{p}').Version.ToString()"
        r = winproc.run_hidden(["powershell.exe", "-NoProfile", "-Command", ps], timeout=60)
        parts = r.stdout.decode("utf-8", "replace").strip().split(".")
        if len(parts) == 4 and parts[3] == "0":
            parts = parts[:3]
        _version_cache[key] = ".".join(parts) if parts != [""] else None
    return _version_cache[key]


def marker(server, name, value=None):
    """Small version notes ServerDeck keeps next to an install (.serverdeck/)."""
    d = Path(server.cfg["install_dir"]) / ".serverdeck"
    f = d / name
    if value is not None:
        d.mkdir(exist_ok=True)
        f.write_text(value)
        return value
    return f.read_text().strip() if f.exists() else None


# --------------------------------------------------------------------------
# generic
# --------------------------------------------------------------------------

def remove(server, changed, force, rel):
    p = Path(server.cfg["install_dir"]) / rel
    if p.exists():
        shutil.rmtree(p, ignore_errors=True)
        server.note(f"removed {rel}")


def has_avx2():
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.IsProcessorFeaturePresent(40))   # PF_AVX2_INSTRUCTIONS_AVAILABLE
    except Exception:
        return True


def remove_without_avx2(server, changed, force, rel):
    """Some game plugins (SCUM's SDSpeechTools) crash servers on CPUs without AVX2,
    e.g. AMD FX: remove them there, leave them alone everywhere else."""
    if not has_avx2():
        remove(server, changed, force, rel)


def rotate(server, changed, force, rel, max_mb=20, keep=3):
    """Logs that a server appends to forever (CS2's -condebug console.log):
    move them aside before a start once they pass max_mb."""
    p = Path(server.cfg["install_dir"]) / rel
    if not p.exists() or p.stat().st_size < max_mb * 1024 * 1024:
        return
    for i in range(keep - 1, 0, -1):
        older = p.with_name(f"{p.name}.{i}")
        if older.exists():
            older.replace(p.with_name(f"{p.name}.{i + 1}"))
    p.replace(p.with_name(f"{p.name}.1"))
    p.with_name(f"{p.name}.{keep + 1}").unlink(missing_ok=True)


# --------------------------------------------------------------------------
# CS2: Metamod:Source + CounterStrikeSharp (+ whatever plugins they load)
# --------------------------------------------------------------------------

def _csgo(server):
    return Path(server.cfg["install_dir"]) / "game" / "csgo"


def cs2_gameinfo(server, changed=False, force=False):
    """Every CS2 update rewrites gameinfo.gi and drops the Metamod search path,
    which silently stops Metamod - and with it CSS and its plugins - loading."""
    gi = _csgo(server) / "gameinfo.gi"
    raw = gi.read_bytes().decode("utf-8", "replace")
    if "csgo/addons/metamod" in raw:
        return
    eol = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.split(eol)
    for i, line in enumerate(lines):
        if re.match(r"^\s*Game_LowViolence\b", line):
            indent = re.match(r"^(\s*)", line).group(1)
            shutil.copy2(gi, str(gi) + ".bak")
            lines.insert(i + 1, f"{indent}Game\tcsgo/addons/metamod")
            gi.write_bytes(eol.join(lines).encode("utf-8"))
            server.note("gameinfo.gi: Metamod search path re-added")
            return
    raise RuntimeError("gameinfo.gi: SearchPaths anchor not found - Metamod will not load")


def cs2_metamod(server):
    base = "https://mms.alliedmods.net/mmsdrop/2.0"
    name = http_get(f"{base}/mmsource-latest-windows").decode().strip()
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / name
        download(f"{base}/{name}", archive)
        # Keep a customised metaplugins.ini; CSS registers itself via its own .vdf.
        extract(archive, _csgo(server), skip=lambda rel, t: rel.endswith("metaplugins.ini") and t.exists())
    version = name.replace("mmsource-", "").replace("-windows.zip", "")
    marker(server, "metamod", version)
    server.note(f"Metamod {version} installed")


def css_installed(server):
    return assembly_version(_csgo(server) / "addons" / "counterstrikesharp" / "api" / "CounterStrikeSharp.API.dll")


def cs2_css(server, version):
    rel = github_release("roflmuffin/CounterStrikeSharp", f"v{version}")
    asset = next(a for a in rel["assets"] if "with-runtime" in a["name"] and "windows" in a["name"])
    configs = "addons/counterstrikesharp/configs/"
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / asset["name"]
        download(asset["browser_download_url"], archive)
        # Never overwrite the server's own CSS configs (only refresh *.example.json).
        extract(archive, _csgo(server),
                skip=lambda r, t: r.startswith(configs) and t.exists() and not r.endswith(".example.json"))
    server.note(f"CounterStrikeSharp {version} installed")


def cs2_addons(server, changed, force):
    csgo = _csgo(server)
    if changed or force or not (csgo / "addons" / "metamod").exists():
        cs2_metamod(server)          # Metamod's CS2 builds track game updates
    want = server.mgr.secret(server.cfg.get("css_version", ""))
    if want == "latest":
        # CS2 updates routinely break older CSS builds until CSS ships a fix,
        # so follow its releases; plugins built for an older API keep loading.
        want = github_release("roflmuffin/CounterStrikeSharp")["tag_name"].lstrip("v")
    if want and css_installed(server) != want:
        cs2_css(server, want)
    cs2_gameinfo(server)
    for name in (server.cfg.get("plugin_check") or {}).get("expect", []):
        if not (csgo / "addons" / "counterstrikesharp" / "plugins" / name / f"{name}.dll").exists():
            server.note(f"warning: the {name} plugin is missing from addons/counterstrikesharp/plugins")


def cs2_mods(server):
    return {"metamod": marker(server, "metamod") or "installed", "css": css_installed(server)}


# --------------------------------------------------------------------------
# Rust: Oxide (uMod)
# --------------------------------------------------------------------------

def _oxide_dll(server):
    return Path(server.cfg["install_dir"]) / "RustDedicated_Data" / "Managed" / "Oxide.Rust.dll"


def oxide_installed(server):
    return assembly_version(_oxide_dll(server)) if _oxide_dll(server).exists() else None


def rust_oxide(server, changed, force):
    """A game update replaces the Oxide-patched DLLs, so Oxide goes back on after
    every update; the Oxide zip only carries those DLLs, so oxide/plugins,
    config and data are never touched."""
    try:
        rel = github_release("OxideMod/Oxide.Rust")
        latest = rel["tag_name"]
        url = next(a["browser_download_url"] for a in rel["assets"] if a["name"] == "Oxide.Rust.zip")
    except Exception as e:
        if not (changed or force):
            server.note(f"Oxide release lookup failed ({e}); keeping the installed build")
            return
        latest, url = "latest", "https://github.com/OxideMod/Oxide.Rust/releases/latest/download/Oxide.Rust.zip"
    if not (changed or force or oxide_installed(server) != latest):
        return
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "Oxide.Rust.zip"
        download(url, archive)
        extract(archive, server.cfg["install_dir"])
    server.note(f"Oxide {oxide_installed(server) or latest} installed")


def rust_oxide_present(server, changed, force):
    if not _oxide_dll(server).exists():
        rust_oxide(server, True, False)


def rust_mods(server):
    return {"oxide": oxide_installed(server)}


# --------------------------------------------------------------------------
# SCUM: restart warnings through its own scheduled notifications
# --------------------------------------------------------------------------

WARN_MARKS_MIN = (60, 30, 15, 10, 5, 3, 1)


def warning_offsets(warn_minutes):
    """Minutes before a restart at which players are warned, e.g. 10 -> [10, 5, 3, 1]."""
    if warn_minutes <= 0:
        return []
    return sorted({warn_minutes} | {m for m in WARN_MARKS_MIN if m <= warn_minutes}, reverse=True)


def _scum_time(minutes):
    minutes %= 1440
    return f"{minutes // 60}:{minutes % 60:02d}"          # SCUM's own style: "5:50", "23:59"


def _scum_restart_label(minutes):
    h, m = divmod(minutes % 1440, 60)
    return f"00:{m:02d}" if h == 0 else f"{h}:{m:02d}"     # as in the original file: "6:00", "00:00"


def scum_notifications(server, restart_minutes, warn_minutes):
    """Rewrite the "#RestartAt(..)" entries of SCUM's Notifications.json for the
    given restart times (minutes after midnight), keeping every other
    notification. SCUM reads the file when it starts. Returns True if changed."""
    path = Path(server.cfg["install_dir"]) / "SCUM" / "Saved" / "Config" / "WindowsServer" / "Notifications.json"
    raw = path.read_text(encoding="utf-8") if path.exists() else ""
    data = json.loads(raw) if raw.strip() else {}
    entries = data.get("Notifications", [])
    ours = [n for n in entries if str(n.get("message", "")).startswith("#RestartAt(")]
    color = ours[0].get("color", "255-180-50") if ours else "255-180-50"
    entries = [n for n in entries if n not in ours]
    offsets = warning_offsets(warn_minutes)
    if offsets:
        for t in sorted(restart_minutes):
            entries.append({"color": color, "message": f"#RestartAt({_scum_restart_label(t)})",
                            "time": [_scum_time(t - o) for o in offsets]})
    data["Notifications"] = entries
    text = json.dumps(data, indent=4)
    if raw.replace("\r\n", "\n").strip() == text:
        return False
    backup = path.with_name("Notifications.json.before-serverdeck")
    if path.exists() and not backup.exists():
        shutil.copy2(path, backup)
    path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))   # same CRLF / no-BOM format as SCUM's
    return True


# --------------------------------------------------------------------------
# Palworld: PalWorldSettings.ini
# --------------------------------------------------------------------------

PAL_INI = Path("Pal") / "Saved" / "Config" / "WindowsServer" / "PalWorldSettings.ini"


def _read_text(path):
    """(text, encoding) of a settings file, line endings untouched (UTF-16 if it has that BOM)."""
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16"), "utf-16"
    return raw.decode("utf-8-sig", errors="replace"), "utf-8"


def _pal_items(body):
    """'A=1,B="x,y",C=(P,Q)' -> [["A", "1"], ["B", '"x,y"'], ["C", "(P,Q)"]]: commas inside quotes
    or parentheses (CrossplayPlatforms=(Steam,Xbox,...)) don't split."""
    items, depth, quoted, start = [], 0, False, 0
    for i, ch in enumerate(body + ","):
        if ch == '"':
            quoted = not quoted
        elif quoted:
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            part = body[start:i].strip()
            if part:
                key, _, value = part.partition("=")
                items.append([key.strip(), value])
            start = i + 1
    return items


def palworld_settings(server, changed=False, force=False):
    """Palworld reads PalWorldSettings.ini - every setting on one "OptionSettings=(...)" line - which
    stays empty until someone copies DefaultPalWorldSettings.ini into it. Create it on the first start
    (server name, port and player cap from the Servers dialog) and before every start keep the REST API
    on that ServerDeck uses for player counts, warnings and clean stops (port + AdminPassword)."""
    install = Path(server.cfg["install_dir"])
    ini, api, first = install / PAL_INI, server.cfg["rest_api"], server.cfg.get("palworld", {})
    password = server.mgr.secret(api["password"])
    if not password or '"' in password:
        raise ValueError("the AdminPassword in config.json must be set and can't contain a double quote")
    want = {"RESTAPIEnabled": "True", "RESTAPIPort": str(int(api["port"])), "AdminPassword": f'"{password}"'}
    text, enc = _read_text(ini) if ini.exists() else ("", "utf-8")
    if "OptionSettings=(" not in text:
        default = install / "DefaultPalWorldSettings.ini"
        text, enc = _read_text(default) if default.exists() else ("", "utf-8")
        if "OptionSettings=(" not in text:
            text = "[/Script/Pal.PalGameWorldSettings]\r\nOptionSettings=()\r\n"
        name = str(first.get("server_name") or "Palworld Server").replace('"', "'")
        want.update(ServerName=f'"{name}"', PublicPort=str(int(first.get("port") or 8211)),
                    ServerPlayerMaxNum=str(int(first.get("max_players") or 32)))
        server.note("PalWorldSettings.ini created from DefaultPalWorldSettings.ini")
    m = re.search(r"^\s*OptionSettings=\((.*)\)\s*$", text, re.M)
    items = _pal_items(m.group(1))
    index = {k: i for i, (k, _) in enumerate(items)}
    for k, v in want.items():
        if k in index:
            items[index[k]][1] = v
        else:
            items.append([k, v])
    new = text[:m.start(1)] + ",".join(f"{k}={v}" for k, v in items) + text[m.end(1):]
    if new != text or not ini.exists():
        ini.parent.mkdir(parents=True, exist_ok=True)
        ini.write_bytes(new.encode(enc))


# --------------------------------------------------------------------------
# Enshrouded: enshrouded_server.json
# --------------------------------------------------------------------------

# The game's own groups and permissions; the password a player joins with picks the group.
ENSHROUDED_GROUPS = (
    ("Admin", dict(canKickBan=True, canAccessInventories=True, canEditWorld=True, canEditBase=True,
                   canExtendBase=True)),
    ("Friend", dict(canKickBan=False, canAccessInventories=True, canEditWorld=True, canEditBase=True,
                    canExtendBase=False)),
    ("Guest", dict(canKickBan=False, canAccessInventories=False, canEditWorld=True, canEditBase=False,
                   canExtendBase=False)),
    ("Visitor", dict(canKickBan=False, canAccessInventories=False, canEditWorld=False, canEditBase=False,
                     canExtendBase=False)),
)


def enshrouded_config(server, changed=False, force=False):
    """Enshrouded keeps its settings in enshrouded_server.json, and the one it writes itself on the
    first start has no passwords. So write it before the first start - name, port, slots and group
    passwords (Guest's may stay empty: then anyone can join as a guest) - and afterwards only keep the
    port in step with ServerDeck's firewall rule and query; edit the rest under Configs."""
    c = server.cfg.get("enshrouded", {})
    path = Path(server.cfg["install_dir"]) / "enshrouded_server.json"
    port = int(c.get("port") or 15637)
    if not path.exists():
        pw = {name: server.mgr.secret(c.get(f"{name.lower()}_password") or "") for name, _ in ENSHROUDED_GROUPS}
        for name in ("Admin", "Friend", "Visitor"):
            pw[name] = pw[name] or secrets.token_urlsafe(12)
        data = {"name": c.get("server_name") or "Enshrouded Server", "saveDirectory": "./savegame",
                "logDirectory": "./logs", "ip": "0.0.0.0", "queryPort": port, "slotCount": int(c.get("slots") or 16),
                "gameSettingsPreset": "Default",
                "userGroups": [{"name": name, "password": pw[name], **perms, "reservedSlots": 0}
                               for name, perms in ENSHROUDED_GROUPS]}
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        server.note("enshrouded_server.json written: name, port, slots and group passwords")
        return
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if data.get("queryPort") != port:
        data["queryPort"] = port
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        server.note(f"enshrouded_server.json: queryPort set to {port}, the port ServerDeck opened and queries")
    for g in data.get("userGroups", []):
        pw = str(g.get("password") or "")
        if g.get("canKickBan") and (not pw or re.fullmatch(r"[A-Za-z]*X{6,}", pw)):
            server.mgr.events.add("warn", server.id, f"enshrouded_server.json: the {g.get('name')} group can "
                                  "kick and ban but has no real password - set one under Configs")


# --------------------------------------------------------------------------
# Any game: a settings file written before the server starts (cfgedit.py does the editing)
# --------------------------------------------------------------------------

def settings(server, changed, force, spec):
    """Prepare a settings file before a start. spec:
      file     path, relative to install_dir or absolute
      format   ini | cfg | xmlprop | xml | json | yaml (see cfgedit.py)
      create   the file's text if it doesn't exist yet - or copy: a default file (relative) to start from
      seed     {key: value} written once, the first time ServerDeck starts the server (name, slots, world):
               afterwards the file is the admin's, edited under Configs
      enforce  {key: value} written before every start - what ServerDeck relies on (ports, RCON)
      game_creates  true: the game writes the file itself on its first run (Windrose: ids and an invite code
               ServerDeck can't make up) - until then it's left alone
    A file the game writes on its first run (xml, no create/copy) gets its settings at the next start."""
    install = Path(server.cfg["install_dir"])
    path = Path(spec["file"])
    path = path if path.is_absolute() else install / path
    fmt = spec.get("format", "ini")
    flag = "seeded-" + re.sub(r"[^A-Za-z0-9.]+", "_", str(spec["file"]))[-80:]
    seed = {} if marker(server, flag) else dict(spec.get("seed") or {})
    values = {k: server.mgr.secret(v) if isinstance(v, str) else v
              for k, v in {**seed, **(spec.get("enforce") or {})}.items()}
    if path.exists():
        text, enc = cfgedit.read(path)
    elif spec.get("create") is not None:
        create = spec["create"]
        text = create if isinstance(create, str) else json.dumps(create, indent=2) + "\n"
        enc = "utf-8"
    elif spec.get("copy") and (install / spec["copy"]).exists():
        text, enc = cfgedit.read(install / spec["copy"])
    elif fmt in ("ini", "cfg", "json", "yaml") and not spec.get("game_creates"):
        text, enc = "", "utf-8"
    else:
        server.note(f"{path.name} isn't there yet - the game writes it on its first run; "
                    "ServerDeck sets it up before the next start")
        return
    new = cfgedit.edit(text, fmt, values) if values else text
    if new != text or not path.exists():
        cfgedit.write(path, new, enc)
        server.note(f"{path.name}: {', '.join(values) or 'created'}" + (" (first start)" if seed else ""))
    if seed:
        marker(server, flag, time.strftime("%Y-%m-%d %H:%M"))


def helper(server, changed, force, rel, args=()):
    """A program the server needs running first (ATLAS: its Redis database): started hidden in its own folder,
    outside ServerDeck's job like the servers themselves, unless it already runs. It is left running when the
    server stops - other servers of the same cluster may still use it."""
    exe = Path(server.cfg["install_dir"]) / rel
    if not exe.exists():
        raise RuntimeError(f"{rel} not found - is the server installed?")
    for pid in winproc.find_pids(exe.name):
        path = winproc.image_path(pid)
        if winproc.is_alive(pid) and (path is None or Path(path).resolve() == exe.resolve()):
            return
    pid, _ = winproc.launch_console_hidden([str(exe)] + [str(a) for a in args], cwd=str(exe.parent))
    server.note(f"started {exe.name} (pid {pid})")
    time.sleep(2)


def _xml_set(text, tag, value):
    """Set a top-level <tag>value</tag> (or <tag />) in an SE config; added before the closing root tag if missing."""
    from xml.sax.saxutils import escape
    new = f"<{tag}>{escape(str(value))}</{tag}>"
    pat = re.compile(r"<%s\s*/>|<%s>.*?</%s>" % (tag, tag, tag), re.S)
    if pat.search(text):
        return pat.sub(lambda m: new, text, count=1)
    return re.sub(r"(\s*)</MyConfigDedicated>", lambda m: f"\n  {new}{m.group(1)}</MyConfigDedicated>", text, count=1)


def se_instance(server, changed, force, spec):
    """Space Engineers without its GUI configurator. On the first start: copy a scenario that comes with the
    server (Content\\CustomWorlds\\<world>, e.g. "Star System") into <dir>\\Saves - that is how the configurator
    makes a new world too - and write SpaceEngineers-Dedicated.cfg: the scenario's settings made public with the
    player cap, LoadWorld, name, ports and the Remote API (a random key) that ServerDeck uses. Before every start:
    ports and the Remote API are put back. SE rewrites the file while it runs, so this only happens stopped.
    spec: {"dir", "world", "server_name", "port", "steam_port", "remote_api_port", "max_players"}"""
    install, inst = Path(server.cfg["install_dir"]), Path(spec["dir"])
    cfg = inst / "SpaceEngineers-Dedicated.cfg"
    inst.mkdir(parents=True, exist_ok=True)
    if cfg.exists():
        text, enc = cfgedit.read(cfg)
    else:
        scenario = install / "Content" / "CustomWorlds" / spec["world"]
        if not (scenario / "Sandbox.sbc").exists():
            have = sorted(p.name for p in (install / "Content" / "CustomWorlds").glob("*") if p.is_dir())
            raise RuntimeError(f"no scenario '{spec['world']}' in Content\\CustomWorlds - there are: {', '.join(have) or 'none (installed?)'}")
        world = inst / "Saves" / spec["world"]
        if not world.exists():
            shutil.copytree(scenario, world)
        wc, wenc = cfgedit.read(world / "Sandbox_config.sbc")
        settings_xml = re.search(r"<Settings[^>]*>(.*?)</Settings>", wc, re.S).group(1)
        for tag, value in (("OnlineMode", "PUBLIC"), ("MaxPlayers", int(spec["max_players"]))):
            settings_xml = re.sub(r"<%s>.*?</%s>" % (tag, tag), f"<{tag}>{value}</{tag}>", settings_xml, count=1)
        wc = re.sub(r"(<Settings[^>]*>).*?(</Settings>)", lambda m: m.group(1) + settings_xml + m.group(2), wc, count=1, flags=re.S)
        wc = re.sub(r"<SessionName>.*?</SessionName>", f"<SessionName>{spec['world']}</SessionName>", wc, count=1)
        cfgedit.write(world / "Sandbox_config.sbc", wc, wenc)
        text = ('<?xml version="1.0"?>\n<MyConfigDedicated xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
                'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
                f"  <SessionSettings>{settings_xml}</SessionSettings>\n  <LoadWorld />\n  <Administrators />\n  <Banned />\n"
                "</MyConfigDedicated>\n")
        enc = "utf-8"
        for tag, value in (("LoadWorld", world / "Sandbox.sbc"), ("IP", "0.0.0.0"), ("ServerName", spec["server_name"]),
                           ("WorldName", spec["world"]), ("PauseGameWhenEmpty", "false"), ("IgnoreLastSession", "false"),
                           ("RemoteSecurityKey", __import__("base64").b64encode(secrets.token_bytes(16)).decode()),
                           ("GroupID", 0), ("NetworkType", "steam"), ("ConsoleCompatibility", "false")):
            text = _xml_set(text, tag, value)
        server.note(f"Space Engineers: new world '{spec['world']}' in {world} (first start)")
    new = text
    for tag, value in (("ServerPort", int(spec["port"])), ("SteamPort", int(spec["steam_port"])),
                       ("RemoteApiEnabled", "true"), ("RemoteApiPort", int(spec["remote_api_port"]))):
        new = _xml_set(new, tag, value)
    if new != text or not cfg.exists():
        cfgedit.write(cfg, new, enc)


ATLAS_SAMPLE = ("https://raw.githubusercontent.com/GrapeshotGames/ServerGridEditor/"
                "019c4903ca848ab013d33c9838a2f7957d79da89/Projects/ServerGrid2x2.json")


# every Redis connection name the last ATLAS server build looks up (found in ShooterGameServer.exe)
ATLAS_DBS = ("Default", "TribeDB", "TravelDataDB", "TerritoryDB", "LogDB", "TradeDB", "MonumentDB", "FileManagerDB")


def public_ip():
    """This PC's address on the internet, as an outside service sees it (None if none answers)."""
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com"):
        try:
            ip = http_get(url, timeout=10).decode().strip()
            if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip):
                return ip
        except Exception:
            continue
    return None


def atlas_grid(server, changed, force, spec):
    """ATLAS without its ServerGridEditor. The server files have no ShooterGame\\ServerGrid.json, so on the first
    start one is made from Grapeshot's own 2x2 sample: its home cell 0,0 (Tropical Freeport, with its islands)
    becomes a 1x1 grid with this PC's public address (spec "public_ip", else looked up), the ports from the
    template, a new world id and the Redis password from AtlasTools\\RedisDatabase\\redis.conf. Before every start
    the cell's address and ports and the Redis password are put back; everything else in it is yours to edit.
    spec: {"name", "public_ip", "port", "query_port", "seamless_port"}"""
    install = Path(server.cfg["install_dir"])
    path = install / "ShooterGame" / "ServerGrid.json"
    conf = install / "AtlasTools" / "RedisDatabase" / "redis.conf"
    m = re.search(r"^\s*requirepass\s+(\S+)", conf.read_text(encoding="utf-8", errors="replace"), re.M) if conf.exists() else None
    redis_pw = m.group(1) if m else ""
    if path.exists():
        grid, created = json.loads(path.read_text(encoding="utf-8-sig")), False
    else:
        sample = json.loads(http_get(ATLAS_SAMPLE, timeout=60).decode("utf-8-sig"))
        cell = next(c for c in sample["servers"] if c["gridX"] == 0 and c["gridY"] == 0)
        grid = dict(sample, totalGridsX=1, totalGridsY=1, servers=[cell], MetaWorldURL="", shipPaths=[],
                    WorldFriendlyName=spec.get("name") or "ATLAS", WorldAtlasId=str(secrets.randbelow(9 * 10 ** 9) + 10 ** 9),
                    WorldAtlasPassword="", AuthListURL="")
        cell.update(MachineIdTag="", isHomeServer=True, name=spec.get("name") or cell.get("name"))
        created = True
    ip = str(spec.get("public_ip") or "").strip() or (grid["servers"][0].get("ip") if not created else "") or public_ip()
    if not ip:
        raise RuntimeError("couldn't find this PC's public IP address - enter it as the server's public_ip")
    cell = grid["servers"][0]
    want = {"ip": ip, "gamePort": int(spec["port"]), "port": int(spec["query_port"]), "seamlessDataPort": int(spec["seamless_port"])}
    before = json.dumps(grid, sort_keys=True)
    cell.update(want)
    dbs = grid.setdefault("DatabaseConnections", [])
    for name in ATLAS_DBS:                       # later ATLAS builds want more than the 2019 sample lists
        if not any(d.get("Name") == name for d in dbs):
            dbs.append({"Name": name})
    for db in dbs:
        db.update(URL="127.0.0.1", Port=6379, Password=redis_pw)
    # The server reads Redis and S3 settings from ServerGrid.ServerOnly.json, which the editor exports next to it
    # (the same fields, taken from the grid) - without it ATLAS quits right after starting.
    only_path = path.with_name("ServerGrid.ServerOnly.json")
    only = {k: grid.get(k, "" if k.startswith("LocalS3") else {}) for k in
            ("LocalS3URL", "LocalS3AccessKeyId", "LocalS3SecretKey", "LocalS3BucketName", "LocalS3Region",
             "TribeLogConfig", "SharedLogConfig", "TravelDataConfig", "DatabaseConnections")}
    if not only_path.exists() or json.loads(only_path.read_text(encoding="utf-8-sig")).get("DatabaseConnections") != only["DatabaseConnections"]:
        old = json.loads(only_path.read_text(encoding="utf-8-sig")) if only_path.exists() else {}
        only_path.parent.mkdir(parents=True, exist_ok=True)
        only_path.write_text(json.dumps({**only, **{k: v for k, v in old.items() if k != "DatabaseConnections"}},
                                        indent=2), encoding="utf-8")
    if created or json.dumps(grid, sort_keys=True) != before:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(grid, indent=2), encoding="utf-8")
        server.note("ServerGrid.json: " + ("a 1x1 grid made from Grapeshot's sample (cell 0,0 Tropical Freeport)" if created
                                            else "address / ports / Redis password put back") + f", address {ip}")


HOOKS = {
    "atlas_grid": atlas_grid,
    "se_instance": se_instance,
    "remove": remove,
    "remove_without_avx2": remove_without_avx2,
    "rotate": rotate,
    "settings": settings,
    "helper": helper,
    "cs2_gameinfo": cs2_gameinfo,
    "cs2_addons": cs2_addons,
    "rust_oxide": rust_oxide,
    "rust_oxide_present": rust_oxide_present,
    "palworld_settings": palworld_settings,
    "enshrouded_config": enshrouded_config,
}
MODS = {"cs2": cs2_mods, "rust": rust_mods}
