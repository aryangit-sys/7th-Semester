#!/usr/bin/env python3
"""
webui.py - a tiny local browser UI for chalkbox.

No new dependencies: stdlib http.server serves one page plus a few JSON
endpoints that reuse chalkbox's own functions. The CLI stays the engine.

Two sides:
  - student dashboard (open): start a pack, read the brief, check, advance.
  - teacher panel (gated by a demo login): see every pack's progress, edit
    and publish briefs, start/stop/reset any pack.

  python chalkbox.py web        # or:  python webui.py

Runs locally on the laptop (bound to 127.0.0.1). The interactive shell opens
in a real desktop terminal window (Konsole on KDE) via the "Open terminal"
button; the dashboard also shows the command to copy.

ponytail: demo auth with one credential (override with CHALKBOX_ADMIN_USER /
CHALKBOX_ADMIN_PASS), login sessions in memory.
"""
import os
import re
import io
import json
import shutil
import secrets
import threading
import subprocess
import contextlib
import webbrowser
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from urllib.parse import urlparse, parse_qs
from types import SimpleNamespace

import chalkbox as cb

ANSI = re.compile(r"\x1b\[[0-9;]*m")

# demo teacher credentials, exactly as requested. NOT real auth -- a local
# gate so the teacher panel isn't the default view. See README security note.
#
# To use your own teacher login, set CHALKBOX_ADMIN_USER / CHALKBOX_ADMIN_PASS
# before starting the web UI. Unset, the demo pair below applies.
DEMO_USER, DEMO_PASS = "sample", "password123"
ADMIN_USER = os.environ.get("CHALKBOX_ADMIN_USER") or DEMO_USER
ADMIN_PASS = os.environ.get("CHALKBOX_ADMIN_PASS") or DEMO_PASS
IS_DEMO_LOGIN = (ADMIN_USER, ADMIN_PASS) == (DEMO_USER, DEMO_PASS)
SESSIONS = set()          # live session tokens, in memory (cleared on restart)

# ThreadingHTTPServer runs each request in its own thread, so two commands can
# execute at once. Two things they must not do concurrently:
#   1. contextlib.redirect_stdout swaps the PROCESS-global sys.stdout, so
#      concurrent captures clobber each other's output.
#   2. the engine's state.json read-modify-write (inside cmd_*) can lose a
#      write if two run at once.
# Both are "two threads at the same moment" problems with one choke point:
# _capture. Serialize it. At classroom scale the lock costs nothing next to the
# docker exec it guards -- but note it DOES span that exec, so commands run one
# at a time. The lock-free fix is refactoring cmd_* to return instead of print;
# that's the real cure, deferred on purpose. Read-only endpoints (/api/state,
# /api/admin/overview) don't take the lock -- atomic _save_state keeps their
# reads whole.
_LOCK = threading.RLock()

# ---- "Open terminal" button (local desktop) -----------------------------
# The web UI runs on the same laptop as the desktop, so instead of putting a
# terminal in the page it pops a real terminal window (Konsole on KDE) that is
# already inside the student's container. Tried in order; first one found wins.
# Each entry: (binary, args that come before the command to run).
_TERMINALS = [
    ("konsole",             ["--separate", "-e"]),   # KDE
    ("x-terminal-emulator", ["-e"]),                 # Debian's default-terminal alternative
    ("gnome-terminal",      ["--"]),
    ("xfce4-terminal",      ["-x"]),
    ("xterm",               ["-e"]),
]


def _terminal():
    """(binary, prefix-args) for the first terminal emulator found, or None.
    Needs a graphical session (DISPLAY / WAYLAND_DISPLAY)."""
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None
    for name, pre in _TERMINALS:
        path = shutil.which(name)
        if path:
            return path, pre
    return None


def _open_terminal(pack, student):
    """Open a desktop terminal window inside this session's container, as the
    student. The command is built only from the recorded session (never from
    request text), so the page can't make it run anything else.
    Returns {ok, log}."""
    term = _terminal()
    if not term:
        return {"ok": False, "log": "no terminal emulator found (install konsole), "
                                    "or no graphical session. Use the copy-command instead."}
    s = cb._load_state()["sessions"].get(cb._sid(pack or "", student or ""))
    if not s:
        return {"ok": False, "log": "no such session"}
    if not cb._container_running(s["container"]):
        return {"ok": False, "log": f"container {s['container']} is not running. "
                                    "Ask the teacher to stop it and start it again."}
    binary, pre = term
    subprocess.Popen(
        [binary, *pre, "docker", "exec", "-it",
         "-u", s["user"], "-w", s["workdir"], s["container"], "bash"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    return {"ok": True, "log": f"opened {os.path.basename(binary)} as {s['user']} "
                               f"(type 'exit' there when done)"}


def _clean_name(raw):
    """Server-side mirror of the page's cbName(): lowercase, map any run of
    disallowed chars to '-', trim leading/trailing separators, cap at 31.
    Idempotent -- cleaning an already-clean name is a no-op, so the web session
    id (pack:name) stays identical whether the page cleaned it or we did. This
    makes a raw POST to /api/start as forgiving as the UI; the engine's
    _valid_name still has the final say."""
    s = re.sub(r"^[-_]+|[-_]+$", "", re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()))
    return s[:31]


def _capture(fn, **kw):
    """Run a chalkbox cmd_* with a faked args namespace, capture its
    printed output, strip ANSI colors. Returns {ok, log}."""
    buf = io.StringIO()
    args = SimpleNamespace(**kw)
    with _LOCK:
        with contextlib.redirect_stdout(buf):
            try:
                rc = fn(args)
            except Exception as e:  # never let a cmd crash the server
                print(f"error: {e}")
                rc = 1
    return {"ok": rc == 0, "log": ANSI.sub("", buf.getvalue()).strip()}


def _running_set():
    """Names of running containers -- one `docker ps` for the whole dashboard."""
    try:
        rc, out, _ = cb._run(["docker", "ps", "--format", "{{.Names}}"], timeout=10)
    except Exception:
        return set()
    return set(out.split()) if rc == 0 else set()


def _packs_list():
    """Packs available to start a session from."""
    out = []
    for n in cb._list_packs():
        try:
            spec = cb._load_pack(n)
            out.append({"name": n, "description": spec["description"],
                        "stages": spec["stages"]})
        except cb.PackError as e:
            out.append({"name": n, "broken": str(e)})
    return out


def _session_rows(state, running):
    rows = []
    for sid, s in state["sessions"].items():
        try:
            stages = cb._load_pack(s["pack"])["stages"]
        except cb.PackError:
            stages = []
        rows.append({
            "sid": sid, "pack": s["pack"], "student": s["student"],
            "user": s["user"], "container": s["container"],
            "stages": stages, "current": s["current"], "done": s["done"],
            "started_at": s.get("started_at"),
            "running": s["container"] in running,
        })
    return rows


def _state_json(sid=None):
    """Student dashboard for ONE viewer: all sessions, packs to start, and the
    brief for the session this browser has selected (passed as ?sid=). Selection
    is per-browser client state now, not a server-global `active`, so two
    browsers can view two different sessions at once."""
    state = cb._load_state()
    if sid not in state["sessions"]:
        sid = None
    brief = None
    if sid:
        s = state["sessions"][sid]
        try:
            spec = cb._load_pack(s["pack"])
        except cb.PackError as e:
            spec = None
            brief = {"slug": "broken-pack", "idx": 0, "total": 0,
                     "md": f"## This pack is broken\n\n{e}", "complete": False}
        idx = s["current"]
        if spec is None:
            pass
        elif idx < len(spec["stages"]):
            slug = spec["stages"][idx]
            with open(_brief_path(s["pack"], slug), encoding="utf-8", newline="") as f:
                md = f.read()
            brief = {"slug": slug, "idx": idx, "total": len(spec["stages"]),
                     "md": md, "complete": False}
        else:
            brief = {"complete": True, "total": len(spec["stages"])}
    return {"active": sid, "sessions": _session_rows(state, _running_set()),
            "packs": _packs_list(), "brief": brief,
            "terminal": _terminal() is not None, "here": cb.HERE}


def _overview():
    """Teacher dashboard: the same session rows, no brief."""
    state = cb._load_state()
    return {"active": state.get("active"),
            "sessions": _session_rows(state, _running_set()),
            "packs": _packs_list()}


def _brief_path(pack, slug):
    """Resolve a brief.md path ONLY for a known pack+stage. Returns None for
    anything unknown -- this is the guard against path traversal on write."""
    if pack not in cb._list_packs():
        return None
    try:
        spec = cb._load_pack(pack)
    except cb.PackError:
        return None
    if slug not in spec["stages"]:
        return None
    return os.path.join(cb._pack_dir(pack), "stages", slug, "brief.md")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def _authed(self):
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return "cbsession" in c and c["cbsession"].value in SESSIONS

    # ---- GET -------------------------------------------------------------
    def do_GET(self):
        u = urlparse(self.path)
        path, q = u.path, parse_qs(u.query)
        if path == "/" or path.startswith("/index"):
            # only advertise the demo credentials when they're the real ones
            hint = (f'Demo credentials: <span class="mono">{DEMO_USER} / {DEMO_PASS}</span>'
                    if IS_DEMO_LOGIN else "Use the teacher credentials from setup.")
            return self._send(200, PAGE.replace("__LOGIN_HINT__", hint), "text/html")
        if path == "/api/state":
            return self._send(200, _state_json((q.get("sid") or [None])[0] or None))
        if path == "/api/doctor":
            return self._send(200, _capture(cb.cmd_doctor))
        if path == "/api/me":
            return self._send(200, {"authed": self._authed()})
        if path == "/api/admin/overview":
            if not self._authed():
                return self._send(401, {"error": "login required"})
            return self._send(200, _overview())
        if path == "/api/admin/brief":
            if not self._authed():
                return self._send(401, {"error": "login required"})
            p = _brief_path((q.get("pack") or [""])[0], (q.get("slug") or [""])[0])
            if not p:
                return self._send(404, {"error": "no such pack/stage"})
            with open(p, encoding="utf-8", newline="") as f:
                return self._send(200, {"md": f.read()})
        return self._send(404, {"error": "not found"})

    # ---- POST ------------------------------------------------------------
    def do_POST(self):
        b = self._body()
        if self.path == "/api/login":
            u_ok = secrets.compare_digest(str(b.get("user") or ""), ADMIN_USER)
            p_ok = secrets.compare_digest(str(b.get("pass") or ""), ADMIN_PASS)
            if u_ok and p_ok:
                tok = secrets.token_hex(16)
                SESSIONS.add(tok)
                cookie = f"cbsession={tok}; Path=/; HttpOnly; SameSite=Strict"
                return self._send(200, {"ok": True}, extra=[("Set-Cookie", cookie)])
            return self._send(401, {"ok": False, "error": "wrong username or password"})

        if self.path == "/api/logout":
            c = SimpleCookie(self.headers.get("Cookie", ""))
            if "cbsession" in c:
                SESSIONS.discard(c["cbsession"].value)
            clear = "cbsession=; Path=/; Max-Age=0"
            return self._send(200, {"ok": True}, extra=[("Set-Cookie", clear)])

        # student-side actions (open): start (no force) and check.
        if self.path == "/api/start":
            # normalize the typed name to a valid username (same rule as the
            # page's cbName); force rebuilds/destroys a container -- teacher only.
            name = _clean_name(b.get("name") or "demo") or "demo"
            return self._send(200, _capture(cb.cmd_start, pack=b.get("pack"),
                                            as_name=name,
                                            force=bool(b.get("force")) and self._authed()))
        if self.path == "/api/check":
            return self._send(200, _capture(cb.cmd_check, pack=b.get("pack"),
                                            as_name=b.get("student")))
        if self.path == "/api/shell":
            return self._send(200, _open_terminal(b.get("pack"), b.get("student")))

        # destructive: tearing down / resetting a session needs the teacher.
        if self.path == "/api/stop":
            if not self._authed():
                return self._send(401, {"ok": False, "error": "teacher only"})
            return self._send(200, _capture(cb.cmd_stop, pack=b.get("pack"),
                                            as_name=b.get("student"),
                                            reset=bool(b.get("reset"))))

        # teacher-side action (gated): publish an edited brief
        if self.path == "/api/admin/brief":
            if not self._authed():
                return self._send(401, {"ok": False, "error": "login required"})
            p = _brief_path(b.get("pack", ""), b.get("slug", ""))
            if not p:
                return self._send(404, {"ok": False, "error": "no such pack/stage"})
            # newline="" so Python does NOT translate \n -> \r\n on Windows,
            # which would silently rewrite every line ending on publish.
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(b.get("md", ""))
            return self._send(200, {"ok": True, "log": f"published {b['pack']}/{b['slug']}"})

        return self._send(404, {"error": "not found"})


def serve(port=8765, open_browser=True):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"chalkbox web UI -> {url}  (Ctrl+C to stop)")
    if IS_DEMO_LOGIN:
        print(f"teacher login: {ADMIN_USER} / {ADMIN_PASS}")
    else:
        print(f"teacher login: {ADMIN_USER} / (from CHALKBOX_ADMIN_PASS)")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


# --------------------------------------------------------------------------
# the page: one self-contained HTML string. markdown is rendered client-side
# over the small subset the briefs use (headings, fences, inline code, bold,
# ordered/unordered lists).
# --------------------------------------------------------------------------
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Chalkbox</title>
<style>
:root{
  --bg:#f5f6f7; --panel:#ffffff; --ink:#141414; --muted:#5f6368;
  --line:#e3e4e6; --accent:#2563eb; --accent-ink:#ffffff; --accent-weak:#e8f0fe;
  --ok:#1d7d52; --bad:#c2402e; --code:#f1f2f4; color-scheme:light;
  /* corner geometry: nested corners share one centre, so every outer radius
     is the inner radius PLUS the (uniform) gap between the two edges. */
  --bw:1px;                                   /* card / pack border width */
  --gap:16px;                                 /* card padding, same on all sides */
  --r-in:10px;                                /* boxes sitting inside a card */
  --r-card:calc(var(--r-in) + var(--gap) + var(--bw));        /* = 27px */
  --pack-pad:12px; --r-bar:3px;
  --r-pack:calc(var(--r-bar) + var(--pack-pad) + var(--bw));  /* bar nests in the pack: 16px */
}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){
  --bg:#0a0a0b; --panel:#161618; --ink:#f2f3f5; --muted:#9a9aa0;
  --line:#2a2a2e; --accent:#3b82f6; --accent-ink:#ffffff; --accent-weak:#16233a;
  --ok:#49c187; --bad:#f0806b; --code:#1b1b1e; color-scheme:dark;
}}
:root[data-theme=dark]{
  --bg:#0a0a0b; --panel:#161618; --ink:#f2f3f5; --muted:#9a9aa0;
  --line:#2a2a2e; --accent:#3b82f6; --accent-ink:#ffffff; --accent-weak:#16233a;
  --ok:#49c187; --bad:#f0806b; --code:#1b1b1e; color-scheme:dark;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font:15px/1.55 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
header{display:flex;align-items:center;gap:12px;padding:14px 24px;
  border-bottom:1px solid var(--line);background:var(--panel);position:sticky;top:0;z-index:5}
header .brand{display:flex;align-items:baseline;gap:10px}
header h1{font-size:18px;margin:0;letter-spacing:.2px;color:var(--accent)}
header .sub{color:var(--muted);font-size:13px}
header .spacer{flex:1}
.wrap{display:flex}
aside{width:270px;flex:none;border-right:1px solid var(--line);padding:16px;
  display:flex;flex-direction:column;gap:6px;min-height:calc(100vh - 57px)}
aside h2{font-size:11px;text-transform:uppercase;letter-spacing:.12em;
  color:var(--muted);margin:4px 2px 6px}
.pack{text-align:left;width:100%;background:none;border:var(--bw) solid transparent;
  border-radius:var(--r-pack);padding:var(--pack-pad);cursor:pointer;color:inherit;font:inherit}
.pack:hover{background:var(--bg)}
.pack.active{background:var(--accent-weak);border-color:var(--accent)}
.pack .nm{font-weight:600;display:flex;justify-content:space-between;gap:8px}
.pack .ct{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums}
.pack .desc{font-size:12px;color:var(--muted);margin-top:2px}
.bar{height:5px;border-radius:var(--r-bar);background:var(--line);margin-top:8px;overflow:hidden}
.bar>span{display:block;height:100%;background:var(--accent);transition:width .3s}
main{flex:1;padding:26px 30px;max-width:1280px;margin-inline:auto;width:100%}
.card{background:var(--panel);border:var(--bw) solid var(--line);border-radius:var(--r-card);
  padding:var(--gap);margin-bottom:16px}
.eyebrow{font-size:12px;color:var(--muted);text-transform:uppercase;
  letter-spacing:.1em;margin-bottom:6px}
.brief h1,.brief h2{font-size:20px;margin:.2em 0 .5em}
.brief h3{font-size:16px;margin:1em 0 .4em}
.brief p{margin:.6em 0}
.brief ul,.brief ol{margin:.5em 0;padding-left:1.4em}
.brief li{margin:.25em 0}
.brief code{background:var(--code);padding:1px 6px;border-radius:5px;
  font:13px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.brief pre{background:var(--code);border-radius:var(--r-in);padding:13px 15px;overflow:auto}
.brief pre code{background:none;padding:0}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
button.btn{font:inherit;font-weight:600;border:1px solid var(--line);
  background:var(--panel);color:var(--ink);border-radius:var(--r-in);padding:9px 15px;cursor:pointer}
button.btn:hover{border-color:var(--accent)}
button.btn.primary{background:var(--accent);color:var(--accent-ink);border-color:var(--accent)}
button.btn.small{padding:6px 11px;font-size:13px}
button.btn[disabled]{opacity:.5;cursor:default}
input[type=text],input[type=password],select,textarea{font:inherit;padding:9px 12px;
  border:1px solid var(--line);border-radius:var(--r-in);background:var(--bg);color:var(--ink)}
textarea{width:100%;min-height:340px;resize:vertical;
  font:13px/1.5 ui-monospace,Consolas,monospace}
label.chk{font-size:13px;color:var(--muted);display:flex;gap:6px;align-items:center}
.log{white-space:pre-wrap;font:12.5px/1.5 ui-monospace,Consolas,monospace;
  background:var(--code);border-radius:var(--r-in);padding:12px 14px;margin-top:10px}
.log.ok{box-shadow:inset 0 0 0 1px var(--ok)} .log.bad{box-shadow:inset 0 0 0 1px var(--bad)}
.pill{font-size:12px;padding:2px 9px;border-radius:999px;border:1px solid var(--line);color:var(--muted);white-space:nowrap}
.pill.on{color:var(--ok);border-color:var(--ok)} .pill.off{color:var(--bad);border-color:var(--bad)}
.steps{list-style:none;padding:0;margin:14px 0 0;font-size:13px}
.steps li{padding:5px 0;color:var(--muted);display:flex;gap:9px}
.steps li.done{color:var(--ok)} .steps li.cur{color:var(--ink);font-weight:600}
.mono{font:13px/1.4 ui-monospace,Consolas,monospace;background:var(--code);padding:3px 8px;border-radius:6px}
.muted{color:var(--muted)} .linkish{color:var(--accent);cursor:pointer}
table.tbl{width:100%;border-collapse:collapse;font-size:14px}
table.tbl th{text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.08em;
  color:var(--muted);padding:8px 10px;border-bottom:1px solid var(--line)}
table.tbl td{padding:10px;border-bottom:1px solid var(--line);vertical-align:middle}
table.tbl td.row{flex-wrap:nowrap}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}
@media (max-width:820px){.grid2{grid-template-columns:1fr}aside{width:220px}}
.center{max-width:380px;margin:60px auto}
.preview{border-left:1px solid var(--line);padding:0 0 0 var(--gap);overflow:auto;max-height:420px}
@media (max-width:820px){.preview{border-left:0;border-top:1px solid var(--line);padding:var(--gap) 0 0}}
</style>
</head>
<body>
<header>
  <div class="brand"><h1>Chalkbox</h1><span class="sub" id="hsub">lab environments</span></div>
  <span class="spacer"></span>
  <button class="btn small" id="themeBtn">Theme</button>
  <button class="btn small" id="doctorBtn">Doctor</button>
  <button class="btn small" id="teacherBtn">Teacher</button>
</header>
<div class="wrap">
  <aside id="sidebar"><h2>Sessions</h2><div id="packs"></div></aside>
  <main id="main"></main>
</div>

<script>
const $ = s => document.querySelector(s);
let S = null, mode = 'student', busy = false, authed = false;

/* ---------- selected session: per-browser, persisted (no server global) ---------- */
let ACTIVE = null;
try{ ACTIVE = localStorage.getItem('cb-active') || null; }catch(e){}
function setActive(sid){
  ACTIVE = sid || null;
  try{ ACTIVE ? localStorage.setItem('cb-active', ACTIVE) : localStorage.removeItem('cb-active'); }catch(e){}
}
// normalize any typed name into a valid student username: lowercase, only
// [a-z0-9_-], no leading/trailing separators, max 31 chars. "Aryan Kumar" -> "aryan-kumar".
function cbName(v){ return (v||'').trim().toLowerCase().replace(/[^a-z0-9_-]+/g,'-').replace(/^[-_]+|[-_]+$/g,'').slice(0,31); }
async function openShell(active){
  const r=await (await fetch('/api/shell',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pack:active.pack,student:active.student})})).json();
  const t=$('#term'); if(t) t.innerHTML=result(r);
}

/* ---------- theme (blue, light/dark, persisted) ---------- */
const TKEY = 'cb-theme';
function sysDark(){ return matchMedia('(prefers-color-scheme:dark)').matches; }
function curTheme(){ return document.documentElement.getAttribute('data-theme') || (sysDark()?'dark':'light'); }
function applyTheme(t){ if(t==='light'||t==='dark') document.documentElement.setAttribute('data-theme',t); else document.documentElement.removeAttribute('data-theme'); }
(function(){ try{ applyTheme(localStorage.getItem(TKEY)); }catch(e){} })();
function toggleTheme(){ const next = curTheme()==='dark'?'light':'dark'; applyTheme(next); try{localStorage.setItem(TKEY,next);}catch(e){} setThemeLabel(); }
function setThemeLabel(){ $('#themeBtn').textContent = curTheme()==='dark' ? 'Light' : 'Dark'; }

/* ---------- markdown (subset the briefs use) ---------- */
function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function inline(s){ s=esc(s); s=s.replace(/`([^`]+)`/g,'<code>$1</code>'); s=s.replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>'); return s; }
function md(src){
  const blocks=[];
  src=(src||'').replace(/```([\s\S]*?)```/g,(m,c)=>{blocks.push(c.replace(/^\n/,''));return '\u0000'+(blocks.length-1)+'\u0000';});
  const out=[]; let list=null;
  const closeList=()=>{ if(list){ out.push('</'+list+'>'); list=null; } };
  for(const ln of src.split('\n')){
    const ph=ln.match(/^\u0000(\d+)\u0000$/);
    if(ph){ closeList(); out.push('<pre><code>'+esc(blocks[+ph[1]])+'</code></pre>'); continue; }
    if(/^\s*$/.test(ln)){ closeList(); continue; }
    const h=ln.match(/^(#{1,4})\s+(.*)$/);
    if(h){ closeList(); const l=h[1].length; out.push('<h'+l+'>'+inline(h[2])+'</h'+l+'>'); continue; }
    const ul=ln.match(/^\s*[-*]\s+(.*)$/);
    if(ul){ if(list!=='ul'){ closeList(); list='ul'; out.push('<ul>'); } out.push('<li>'+inline(ul[1])+'</li>'); continue; }
    const ol=ln.match(/^\s*\d+\.\s+(.*)$/);
    if(ol){ if(list!=='ol'){ closeList(); list='ol'; out.push('<ol>'); } out.push('<li>'+inline(ol[1])+'</li>'); continue; }
    closeList(); out.push('<p>'+inline(ln)+'</p>');
  }
  closeList(); return out.join('\n');
}

/* ---------- fetch helpers ---------- */
async function getJSON(u){ return (await fetch(u)).json(); }
async function post(path, body){
  busy=true; render();
  const r=await (await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})})).json();
  busy=false;
  if(mode==='teacher') await loadOverview(); else await loadState();
  return r;
}
async function loadState(){
  S=await getJSON('/api/state?sid='+encodeURIComponent(ACTIVE||''));
  if(S.active!==ACTIVE) setActive(S.active);   // sync to the server-validated sid (clears a stale one)
  render();
}
async function loadOverview(){ S=await getJSON('/api/admin/overview'); if(S.error){ mode='login'; } render(); }

function result(r){ if(!r||!r.log) return ''; return `<div class="log ${r.ok?'ok':'bad'}">${esc(r.log)}</div>`; }

/* ---------- sidebar: one entry per session ---------- */
function sideList(){
  const el=$('#packs'); el.innerHTML='';
  if(mode!=='student'){ $('#sidebar').style.display='none'; return; }
  $('#sidebar').style.display='flex';
  for(const s of (S.sessions||[])){
    const b=document.createElement('button');
    b.className='pack'+((s.sid===S.active&&!S._new)?' active':'');
    const pct=s.stages.length?Math.round(s.done.length/s.stages.length*100):0;
    b.innerHTML=`<div class="nm"><span>${esc(s.student)}</span><span class="ct">${s.done.length}/${s.stages.length}</span></div>`+
      `<div class="desc">${esc(s.pack)}</div><div class="bar"><span style="width:${pct}%"></span></div>`;
    b.onclick=()=>{ S._new=false; setActive(s.sid); loadState(); };
    el.appendChild(b);
  }
  const nb=document.createElement('button');
  nb.className='pack'; nb.style.borderStyle='dashed'; nb.style.borderColor='var(--line)';
  nb.innerHTML=`<div class="nm"><span>+ New session</span></div>`;
  nb.onclick=()=>{ S._new=true; render(); };
  el.appendChild(nb);
}

/* ---------- student dashboard ---------- */
function startForm(m){
  const opts=(S.packs||[]).filter(p=>!p.broken).map(p=>`<option value="${esc(p.name)}">${esc(p.name)} (${p.stages.length} stages)</option>`).join('');
  m.innerHTML=`<div class="card"><div class="eyebrow">Start a session</div>
    <h2 style="margin:.1em 0 .5em">Spin up a lab</h2>
    <div class="row">
      <select id="spack">${opts}</select>
      <input type="text" id="who" placeholder="your name" style="width:160px">
      <button class="btn primary" id="startBtn" ${busy?'disabled':''}>${busy?'Starting…':'Start'}</button></div>
    <p class="muted" style="margin-top:12px">Creates a non-root <code>student_&lt;name&gt;</code> user with sudo. Needs Docker running.</p>
    <div id="out"></div></div>`;
  $('#startBtn').onclick=async()=>{
    const name=cbName($('#who').value);   // normalize -> always a valid username
    if(!name){ $('#out').innerHTML=result({ok:false,log:'enter a name (letters or digits)'}); return; }
    $('#who').value=name;                 // show them what name was actually used
    S._new=false;
    setActive($('#spack').value+':'+name);   // view this session once it's up
    $('#out').innerHTML=result(await post('/api/start',{pack:$('#spack').value,name}));
  };
}

function renderStudent(){
  sideList();
  const m=$('#main');
  const active=(S.sessions||[]).find(s=>s.sid===S.active);
  if(S._new || !active){ startForm(m); return; }

  const br=S.brief;
  const steps=active.stages.map((s,i)=>{const c=i<active.current?'done':(i===active.current?'cur':'');const k=i<active.current?'✓':(i===active.current?'>':'·');return `<li class="${c}"><span>${k}</span><span>${esc(s)}</span></li>`;}).join('');
  const briefCard = (br&&br.complete)
    ? `<div class="card"><div class="eyebrow">Done</div><h2>All ${br.total} stages passed</h2><p class="muted">Nothing left in this pack.</p></div>`
    : `<div class="card"><div class="eyebrow">Stage ${br.idx+1} of ${br.total} · ${esc(br.slug)}</div><div class="brief">${md(br.md)}</div></div>`;
  const shellCmd=`cd '${S.here}' && python3 chalkbox.py shell ${active.pack} --as ${active.student}`;
  // a terminal emulator was found (Konsole on KDE): one click opens a window
  // already inside the container. The copy-command is always there as a fallback.
  const termBtn = S.terminal
    ? `<div class="row"><button class="btn primary" id="shellBtn" ${active.running?'':'disabled'}>Open terminal</button>
         <span class="muted" style="font-size:13px">${active.running?'opens a Konsole window inside your lab, as '+esc(active.user):'container is down ... ask the teacher to start it'}</span></div>
       <div id="term"></div>
       <p class="muted" style="margin:14px 0 6px;font-size:13px">Or paste this into any terminal:</p>`
    : `<p class="muted" style="margin-top:0">Open a terminal (Konsole) and drop into your lab:</p>`;
  const workBody = termBtn +
    `<div class="row"><span class="mono" style="overflow-wrap:anywhere">${esc(shellCmd)}</span><button class="btn small" id="copyBtn">Copy</button></div>`;
  m.innerHTML=`
    <div class="row" style="margin-bottom:14px"><strong>${esc(active.pack)}</strong>
      <span class="muted">· ${esc(active.student)}</span>
      <span class="pill ${active.running?'on':'off'}">${active.running?'container running':'container down'}</span>
      <span class="muted mono">${esc(active.user)}</span></div>
    ${briefCard}
    <div class="card"><div class="eyebrow">Do the work</div>
      ${workBody}
      <div class="row" style="margin-top:16px">
        <button class="btn primary" id="checkBtn" ${busy?'disabled':''}>${busy?'Checking…':'Check this stage'}</button></div>
      <p class="muted" style="margin-top:10px;font-size:13px">Need to stop or reset this session? Ask your teacher — it's managed from the teacher panel.</p>
      <div id="out"></div></div>
    <div class="card"><div class="eyebrow">Progress</div><ol class="steps">${steps}</ol></div>`;
  const sb=$('#shellBtn'); if(sb) sb.onclick=()=>openShell(active);
  $('#copyBtn').onclick=()=>{ navigator.clipboard?.writeText(shellCmd); $('#copyBtn').textContent='Copied'; setTimeout(()=>$('#copyBtn').textContent='Copy',1200); };
  $('#checkBtn').onclick=async()=>{ $('#out').innerHTML=result(await post('/api/check',{pack:active.pack,student:active.student})); };
}

/* ---------- teacher login ---------- */
function renderLogin(){
  $('#sidebar').style.display='none';
  $('#main').innerHTML=`<div class="card center"><div class="eyebrow">Teacher panel</div>
    <h2 style="margin:.1em 0 .6em">Sign in</h2>
    <div class="row" style="flex-direction:column;align-items:stretch;gap:10px">
      <input type="text" id="u" placeholder="username" autocomplete="username">
      <input type="password" id="p" placeholder="password" autocomplete="current-password">
      <button class="btn primary" id="loginBtn">Sign in</button></div>
    <p class="muted" style="margin-top:14px;font-size:13px">__LOGIN_HINT__</p>
    <div id="out"></div></div>`;
  const go=async()=>{
    const r=await (await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({user:$('#u').value,pass:$('#p').value})})).json();
    if(r.ok){ authed=true; mode='teacher'; await loadOverview(); } else { $('#out').innerHTML=result({ok:false,log:r.error||'login failed'}); }
  };
  $('#loginBtn').onclick=go;
  $('#p').onkeydown=e=>{ if(e.key==='Enter') go(); };
}

/* ---------- teacher panel ---------- */
function renderTeacher(){
  $('#sidebar').style.display='none';
  const rows=(S.sessions||[]).map(s=>{
    const pct=s.stages.length?Math.round(s.done.length/s.stages.length*100):0;
    const prog=`${s.done.length}/${s.stages.length}<div class="bar" style="width:120px"><span style="width:${pct}%"></span></div>`;
    const status=s.running?'<span class="pill on">running</span>':'<span class="pill off">down</span>';
    return `<tr><td><strong>${esc(s.student)}</strong><div class="muted mono" style="font-size:12px">${esc(s.user)}</div></td>
      <td>${esc(s.pack)}</td><td>${prog}</td><td>${status}</td>
      <td class="row">
        <button class="btn small" data-act="stop" data-pack="${esc(s.pack)}" data-student="${esc(s.student)}">Stop</button>
        <button class="btn small" data-act="reset" data-pack="${esc(s.pack)}" data-student="${esc(s.student)}">Reset</button></td></tr>`;
  }).join('') || `<tr><td colspan="5" class="muted">No sessions yet — start one below.</td></tr>`;

  const opts=(S.packs||[]).filter(p=>!p.broken).map(p=>`<option value="${esc(p.name)}">${esc(p.name)}</option>`).join('');
  $('#main').innerHTML=`
    <div class="row" style="justify-content:space-between;margin-bottom:12px">
      <div><div class="eyebrow">Teacher panel</div><h2 style="margin:.1em 0">Everyone at a glance</h2></div>
      <button class="btn small" id="logoutBtn">Sign out</button></div>
    <div class="card"><table class="tbl"><thead><tr>
      <th>Student</th><th>Pack</th><th>Progress</th><th>Status</th><th>Manage</th></tr></thead>
      <tbody>${rows}</tbody></table>
      <div class="row" style="margin-top:14px">
        <select id="npack">${opts}</select>
        <input type="text" id="nname" placeholder="student name" style="width:150px">
        <button class="btn small primary" id="startSession">Start session</button></div>
      <div id="out"></div></div>
    <div class="card"><div class="eyebrow">Publish a brief</div>
      <h3 style="margin:.2em 0 .6em">Edit the task students see</h3>
      <div class="row">
        <select id="epack">${opts}</select>
        <select id="estage"></select>
        <button class="btn small" id="reloadBrief">Reload</button>
        <button class="btn small primary" id="saveBrief">Publish</button>
        <span id="savemsg" class="muted" style="font-size:13px"></span></div>
      <div class="grid2" style="margin-top:12px">
        <textarea id="ebrief" spellcheck="false" placeholder="brief.md…"></textarea>
        <div class="brief preview" id="epreview"></div></div>
    </div>`;

  // manage + start-session actions
  $('#main').querySelectorAll('[data-act]').forEach(b=>b.onclick=async()=>{
    $('#out').innerHTML=result(await post('/api/stop',{pack:b.dataset.pack,student:b.dataset.student,reset:b.dataset.act==='reset'}));
  });
  $('#startSession').onclick=async()=>{
    const name=cbName($('#nname').value);   // normalize -> always a valid username
    if(!name){ $('#out').innerHTML=result({ok:false,log:'enter a student name (letters or digits)'}); return; }
    $('#nname').value=name;
    $('#out').innerHTML=result(await post('/api/start',{pack:$('#npack').value,name}));
  };
  $('#logoutBtn').onclick=async()=>{ await fetch('/api/logout',{method:'POST'}); authed=false; mode='student'; await loadState(); };

  // brief editor
  function fillStages(){
    const p=(S.packs||[]).find(x=>x.name===$('#epack').value);
    $('#estage').innerHTML=(p?p.stages:[]).map(s=>`<option value="${esc(s)}">${esc(s)}</option>`).join('');
  }
  async function loadBrief(){
    const r=await getJSON(`/api/admin/brief?pack=${encodeURIComponent($('#epack').value)}&slug=${encodeURIComponent($('#estage').value)}`);
    $('#ebrief').value=r.md||''; preview();
  }
  const preview=()=>{ $('#epreview').innerHTML=md($('#ebrief').value); };
  $('#epack').onchange=()=>{ fillStages(); loadBrief(); };
  $('#estage').onchange=loadBrief;
  $('#reloadBrief').onclick=loadBrief;
  $('#ebrief').oninput=preview;
  $('#saveBrief').onclick=async()=>{
    const r=await (await fetch('/api/admin/brief',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pack:$('#epack').value,slug:$('#estage').value,md:$('#ebrief').value})})).json();
    $('#savemsg').textContent=r.ok?'published':(r.error||'failed');
    setTimeout(()=>$('#savemsg').textContent='',2500);
  };
  fillStages(); loadBrief();
}

/* ---------- router ---------- */
function render(){
  $('#hsub').textContent = mode==='teacher' ? 'teacher panel' : (mode==='login'?'teacher sign-in':'lab environments');
  $('#teacherBtn').textContent = (mode==='teacher'||mode==='login') ? 'Student' : 'Teacher';
  setThemeLabel();
  if(mode==='student') renderStudent();
  else if(mode==='login') renderLogin();
  else renderTeacher();
}

$('#themeBtn').onclick=toggleTheme;
$('#teacherBtn').onclick=async()=>{
  if(mode==='student'){ const me=await getJSON('/api/me'); authed=me.authed; if(authed){ mode='teacher'; await loadOverview(); } else { mode='login'; render(); } }
  else { mode='student'; await loadState(); }
};
$('#doctorBtn').onclick=async()=>{
  $('#sidebar').style.display='none';
  $('#main').innerHTML=`<div class="card"><div class="eyebrow">Doctor</div><p class="muted">Running…</p></div>`;
  const r=await getJSON('/api/doctor');
  $('#main').innerHTML=`<div class="card"><div class="eyebrow">Doctor</div><h2 style="margin:.1em 0 .5em">Environment check</h2>${result(r)}
    <p class="muted" style="margin-top:14px"><span class="linkish" id="back">← back</span></p></div>`;
  $('#back').onclick=()=>{ mode='student'; loadState(); };
};

loadState();
</script>
</body>
</html>"""


def _selftest():
    assert ANSI.sub("", "\033[91mred\033[0m x") == "red x"
    assert _capture(lambda a: (print("hi"), 0)[1]) == {"ok": True, "log": "hi"}
    st = _state_json()
    assert set(st) >= {"active", "sessions", "packs", "brief", "terminal", "here"}, st
    ov = _overview()
    assert set(ov) >= {"active", "sessions"} and isinstance(ov["sessions"], list), ov
    assert _brief_path("no-such-pack", "x") is None          # traversal guard
    assert _brief_path("linux-basics", "../../etc/passwd") is None
    assert _open_terminal("no-such-pack", "y")["ok"] is False  # unknown session refused
    print("selftest ok")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="chalkbox browser UI")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        _selftest()
    else:
        serve(a.port, open_browser=not a.no_browser)
