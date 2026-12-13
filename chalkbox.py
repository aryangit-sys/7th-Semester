#!/usr/bin/env python3
"""
chalkbox.py - reproducible lab environments for the classroom.

A subject-agnostic engine: it spins a container from a pack definition,
walks a student through ordered stages, and runs each stage's check.sh
in the container, advancing only on exit 0.

Packs live on disk:

  packs/<name>/
    pack.yaml            # name, base image, caps, workdir, ordered stages
    stages/NN-slug/
      brief.md           # the task shown to the student
      check.sh           # exit 0 if done right, non-zero otherwise
"""

import os
import re
import sys
import json
import glob
import shutil
import tempfile
import argparse
import subprocess
from datetime import datetime

try:
    import yaml
except ImportError:
    sys.stderr.write(
        "\033[91m[!] PyYAML is not installed. Chalkbox needs it to read pack.yaml.\n"
        "    Fix:  pip install pyyaml   (or:  sudo apt install python3-yaml)\033[0m\n"
    )
    sys.exit(1)


# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------
HERE       = os.path.dirname(os.path.abspath(__file__))
PACKS_DIR  = os.path.join(HERE, "packs")
STATE_DIR  = os.path.expanduser("~/.chalkbox")
STATE_FILE = os.path.join(STATE_DIR, "state.json")

BASE_IMAGE_DEFAULT = "chalkbox-base"


# --------------------------------------------------------------------------
# colored output
# --------------------------------------------------------------------------
class C:
    RED     = "\033[91m"
    GREEN   = "\033[92m"
    YELLOW  = "\033[93m"
    BLUE    = "\033[94m"
    MAGENTA = "\033[95m"
    CYAN    = "\033[96m"
    WHITE   = "\033[97m"
    BOLD    = "\033[1m"
    DIM     = "\033[2m"
    RESET   = "\033[0m"


def ok(msg):   print(f"{C.GREEN}  ✓ {msg}{C.RESET}")
def fail(msg): print(f"{C.RED}  ✗ {msg}{C.RESET}")
def warn(msg): print(f"{C.YELLOW}  ⚠ {msg}{C.RESET}")
def info(msg): print(f"{C.CYAN}  → {msg}{C.RESET}")
def step(msg): print(f"{C.MAGENTA}  ● {msg}{C.RESET}")


def head(msg):
    w = 56
    print(f"\n{C.BOLD}{C.BLUE}╔{'='*w}╗")
    print(f"║  {msg:<{w-2}}║")
    print(f"╚{'='*w}╝{C.RESET}")


# --------------------------------------------------------------------------
# subprocess helper
# --------------------------------------------------------------------------
def _run(cmd, capture=True, timeout=300):
    """Run a command. Returns (returncode, stdout, stderr)."""
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            timeout=timeout, text=True,
        )
        return result.returncode, result.stdout or "", result.stderr or ""
    except subprocess.TimeoutExpired:
        return 1, "", f"Timeout after {timeout}s"
    except FileNotFoundError:
        return 1, "", f"Not found: {cmd[0]}"
    except Exception as e:
        return 1, "", str(e)


# --------------------------------------------------------------------------
# state  (host-side, global). One entry per SESSION = (pack, student), so
# several students can run the same pack at once, each with their own
# container and progress.
#
# {
#   "active": "linux-basics:demo",     # session id, or null
#   "sessions": {
#     "linux-basics:demo": {
#       "pack": "linux-basics", "student": "demo",
#       "user": "student_demo",
#       "container": "chalkbox-linux-basics-demo",
#       "workdir": "/home/student_demo",
#       "current": 2,                  # index into the stage list
#       "done": ["01-navigation", "02-files"]
#     }
#   }
# }
# --------------------------------------------------------------------------
def _sid(pack, student):
    return f"{pack}:{student}"


def _load_state():
    state = {"active": None, "sessions": {}}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                state = json.load(f)
        except Exception:
            pass
    state.setdefault("active", None)
    # migrate pre multi-student state (keyed by pack) to sessions
    if "sessions" not in state:
        state["sessions"] = {}
        for pack, ps in state.pop("packs", {}).items():
            student = ps.get("user", "student_demo").replace("student_", "", 1)
            state["sessions"][_sid(pack, student)] = {**ps, "pack": pack, "student": student}
        state["active"] = None
    return state


def _save_state(state):
    # atomic: write a sibling temp file then rename over the target, so a
    # crash mid-write can never leave a half-written (corrupt) state.json.
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


# student name becomes a Linux username and part of a container name, and it
# flows into a `bash -c` provision string. Validate it explicitly instead of
# relying on docker's --name rules to reject bad input as a side effect.
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,30}$")


def _valid_name(name):
    return bool(name) and bool(_NAME_RE.match(name))


# --------------------------------------------------------------------------
# docker preflight
# --------------------------------------------------------------------------
def _docker_ok():
    if not shutil.which("docker"):
        fail("docker is not installed or not on PATH")
        return False
    rc, _, _ = _run(["docker", "info"], timeout=15)
    if rc != 0:
        fail("docker is installed but the daemon isn't reachable")
        info("start it (e.g. `sudo systemctl start docker`) and retry")
        return False
    return True


def _container_running(name):
    rc, out, _ = _run(["docker", "ps", "-q", "-f", f"name=^{name}$"])
    return rc == 0 and out.strip() != ""


def _container_exists(name):
    rc, out, _ = _run(["docker", "ps", "-aq", "-f", f"name=^{name}$"])
    return rc == 0 and out.strip() != ""


# --------------------------------------------------------------------------
# pack loading  (disk is the single source of truth)
# --------------------------------------------------------------------------
class PackError(Exception):
    pass


def _pack_dir(name):
    return os.path.join(PACKS_DIR, name)


def _load_pack(name):
    """Load and validate a pack. Returns a dict. Raises PackError."""
    pdir = _pack_dir(name)
    yml = os.path.join(pdir, "pack.yaml")
    if not os.path.isfile(yml):
        raise PackError(f"no pack named '{name}' (looked in {pdir})")

    try:
        with open(yml) as f:
            spec = yaml.safe_load(f) or {}
    except Exception as e:
        raise PackError(f"pack.yaml for '{name}' is not valid YAML: {e}")

    if "stages" not in spec or not spec["stages"]:
        raise PackError(f"pack '{name}' lists no stages in pack.yaml")

    spec.setdefault("name", name)
    spec.setdefault("description", "")
    spec.setdefault("base_image", BASE_IMAGE_DEFAULT)
    spec.setdefault("caps", [])
    spec.setdefault("workdir", "/home/{user}")
    # per-container resource ceilings; override in pack.yaml if a pack needs more
    spec.setdefault("memory", "512m")
    spec.setdefault("cpus", "1.0")
    spec.setdefault("pids_limit", 256)

    # every listed stage must have a folder with brief.md + check.sh
    for slug in spec["stages"]:
        sdir = os.path.join(pdir, "stages", slug)
        if not os.path.isdir(sdir):
            raise PackError(f"pack '{name}': stage folder missing: stages/{slug}")
        if not os.path.isfile(os.path.join(sdir, "brief.md")):
            raise PackError(f"pack '{name}': stages/{slug}/brief.md missing")
        if not os.path.isfile(os.path.join(sdir, "check.sh")):
            raise PackError(f"pack '{name}': stages/{slug}/check.sh missing")

    return spec


def _list_packs():
    if not os.path.isdir(PACKS_DIR):
        return []
    out = []
    for n in sorted(os.listdir(PACKS_DIR)):
        if os.path.isfile(os.path.join(PACKS_DIR, n, "pack.yaml")):
            out.append(n)
    return out


def _resolve_workdir(spec, user):
    return spec["workdir"].replace("{user}", user)


# --------------------------------------------------------------------------
# verb: list
# --------------------------------------------------------------------------
def cmd_list(args):
    head("Available lab packs")
    packs = _list_packs()
    if not packs:
        warn(f"no packs found in {PACKS_DIR}")
        return 0
    for n in packs:
        try:
            spec = _load_pack(n)
            desc = spec["description"] or "(no description)"
            print(f"  {C.BOLD}{n}{C.RESET}  {C.DIM}({len(spec['stages'])} stages){C.RESET}")
            print(f"    {C.DIM}{desc}{C.RESET}")
        except PackError as e:
            print(f"  {C.BOLD}{n}{C.RESET}  {C.RED}[broken: {e}]{C.RESET}")
    return 0


# --------------------------------------------------------------------------
# verb: start
# --------------------------------------------------------------------------
def cmd_start(args):
    if not _docker_ok():
        return 1
    if not _valid_name(args.as_name):
        fail("invalid student name: use lowercase letters, digits, '_' or '-' "
             "(max 31 chars, must start alphanumeric)")
        return 1
    try:
        spec = _load_pack(args.pack)
    except PackError as e:
        fail(str(e))
        return 1

    user = f"student_{args.as_name}"
    container = f"chalkbox-{spec['name']}-{args.as_name}"
    workdir = _resolve_workdir(spec, user)

    head(f"Starting pack: {spec['name']}  (student {args.as_name})")

    if _container_exists(container):
        if args.force:
            info(f"removing existing container {container}")
            _run(["docker", "rm", "-f", container])
        else:
            warn(f"container {container} already exists")
            info("resume with `chalkbox brief`, or re-run with --force to rebuild")
            return 1

    # spin the container, idle forever so it stays up for exec.
    # --init puts a real init (tini) at PID 1 so dead/orphaned processes
    # get reaped. Without it, `sleep infinity` as PID 1 never reaps
    # anything and killed student processes pile up as zombies -- which
    # breaks the process-management pack's kill/cleanup stages.
    run_cmd = ["docker", "run", "-d", "--init", "--name", container,
               "--memory", str(spec["memory"]),
               "--cpus", str(spec["cpus"]),
               "--pids-limit", str(spec["pids_limit"])]
    for cap in spec["caps"]:
        run_cmd += ["--cap-add", cap]
    run_cmd += [spec["base_image"], "sleep", "infinity"]

    step(f"spinning container from {spec['base_image']}")
    rc, _, err = _run(run_cmd)
    if rc != 0:
        fail("could not start container")
        if "No such image" in err or "not found" in err.lower():
            info(f"base image '{spec['base_image']}' is missing. build it:")
            info("  ./docker/build-base.sh")
        else:
            print(f"{C.DIM}{err.strip()}{C.RESET}")
        return 1

    # create the student user (non-root, passwordless sudo) inside it.
    # root sits ABOVE them on purpose: the permissions lessons need a
    # user who is not root and a root who is.
    step(f"creating user {user} (non-root, sudo-capable)")
    provision = (
        f"id {user} >/dev/null 2>&1 || useradd -m -s /bin/bash {user}; "
        f"echo '{user} ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/chalkbox; "
        f"chmod 440 /etc/sudoers.d/chalkbox; "
        f"mkdir -p {workdir}; chown {user}:{user} {workdir}"
    )
    rc, _, err = _run(["docker", "exec", container, "bash", "-c", provision])
    if rc != 0:
        fail("could not provision the student user")
        print(f"{C.DIM}{err.strip()}{C.RESET}")
        _run(["docker", "rm", "-f", container])
        return 1

    # record state. `stop` (without --reset) promises "progress kept; re-start
    # to resume", so carry over current/done from an existing session record.
    sid = _sid(spec["name"], args.as_name)
    state = _load_state()
    prev = state["sessions"].get(sid) or {}
    state["active"] = sid
    state["sessions"][sid] = {
        "pack": spec["name"],
        "student": args.as_name,
        "user": user,
        "container": container,
        "workdir": workdir,
        "current": min(int(prev.get("current", 0)), len(spec["stages"])),
        "done": list(prev.get("done", [])),
        "started_at": prev.get("started_at") or datetime.now().isoformat(timespec="seconds"),
    }
    _save_state(state)

    ok(f"environment ready as {C.BOLD}{user}{C.RESET}")
    if prev.get("done"):
        info(f"resuming at stage {state['sessions'][sid]['current']+1} "
             f"(progress kept; `chalkbox stop --reset` to start over)")
    info(f"you are NOT root in here. root is above you (try: id, then sudo id)")
    print()
    info("next:  chalkbox brief      show the first task")
    info("       chalkbox shell      drop into the lab as the student")
    info("       chalkbox check      verify the current stage")
    return 0


# --------------------------------------------------------------------------
# active-session resolution (shared by brief/check/status/shell/stop)
#
# A session is (pack, student). Pass both via <pack> --as <name> to target
# one; otherwise fall back to the active session, or the only one if there's
# just one. The dashboard always passes both, so it's never ambiguous there.
# --------------------------------------------------------------------------
def _active(args):
    """Return (spec, pstate, state) for the session in play, or (None,...)."""
    state = _load_state()
    pack = getattr(args, "pack", None)
    student = getattr(args, "as_name", None)
    if pack and student:
        sid = _sid(pack, student)
    elif state.get("active"):
        sid = state["active"]
    elif len(state["sessions"]) == 1:
        sid = next(iter(state["sessions"]))
    else:
        sid = None
    if not sid or sid not in state["sessions"]:
        if not state["sessions"]:
            fail("no active session. start one:  chalkbox start <pack>")
        else:
            fail("which session? pass  <pack> --as <name>   (see: chalkbox status)")
        return None, None, None
    sess = state["sessions"][sid]
    try:
        spec = _load_pack(sess["pack"])
    except PackError as e:
        fail(str(e))
        return None, None, None
    return spec, sess, state


# --------------------------------------------------------------------------
# verb: brief
# --------------------------------------------------------------------------
def cmd_brief(args):
    spec, pstate, _ = _active(args)
    if not spec:
        return 1

    stages = spec["stages"]
    idx = pstate["current"]
    if idx >= len(stages):
        head(f"{spec['name']}: complete")
        ok("every stage passed. nothing left to brief.")
        return 0

    slug = stages[idx]
    brief_path = os.path.join(_pack_dir(spec["name"]), "stages", slug, "brief.md")
    head(f"{spec['name']}  —  stage {idx+1}/{len(stages)}: {slug}")
    with open(brief_path) as f:
        print(f.read())
    print(f"{C.DIM}  when you think it's done:  chalkbox check{C.RESET}")
    return 0


# --------------------------------------------------------------------------
# verb: check   (THE CORE: run check.sh in the container, gate on exit code)
# --------------------------------------------------------------------------
def cmd_check(args):
    if not _docker_ok():
        return 1
    spec, pstate, state = _active(args)
    if not spec:
        return 1

    container = pstate["container"]
    if not _container_running(container):
        fail(f"container {container} is not running")
        info(f"restart the pack:  chalkbox start {spec['name']} --force")
        return 1

    stages = spec["stages"]
    idx = pstate["current"]
    if idx >= len(stages):
        ok(f"{spec['name']} is already complete.")
        return 0

    slug = stages[idx]
    check_src = os.path.join(_pack_dir(spec["name"]), "stages", slug, "check.sh")
    check_dst = "/tmp/chalkbox_check.sh"

    head(f"checking stage {idx+1}/{len(stages)}: {slug}")

    # copy the check fresh every time -- disk is the source of truth, so
    # editing a check never needs a container or image rebuild.
    rc, _, err = _run(["docker", "cp", check_src, f"{container}:{check_dst}"])
    if rc != 0:
        fail("could not copy check.sh into the container")
        print(f"{C.DIM}{err.strip()}{C.RESET}")
        return 1

    # run it as root so it can inspect everything: the student's files,
    # the process table, network state. the student's identity is handed
    # in as env vars so checks never hardcode the username.
    exec_cmd = [
        "docker", "exec",
        "-e", f"CHALKBOX_USER={pstate['user']}",
        "-e", f"CHALKBOX_HOME={pstate['workdir']}",
        "-e", f"CHALKBOX_PACK={spec['name']}",
        "-e", f"CHALKBOX_STAGE={slug}",
        container, "bash", check_dst,
    ]
    code, out, err = _run(exec_cmd, timeout=60)
    out = (out + err).strip()

    if code == 0:
        ok("stage passed")
        if out:
            print(f"{C.DIM}{out}{C.RESET}")
        pstate["done"].append(slug)
        pstate["current"] = idx + 1
        _save_state(state)
        if pstate["current"] >= len(stages):
            print()
            head(f"{spec['name']}: COMPLETE")
            ok("all stages passed. nicely done.")
        else:
            info("next task:  chalkbox brief")
        return 0
    else:
        fail("not yet")
        # whatever the check prints is the hint. this is the contract.
        if out:
            for line in out.splitlines():
                print(f"{C.YELLOW}    {line}{C.RESET}")
        else:
            info("(this check gave no hint)")
        info("fix it, then:  chalkbox check")
        return 1


# --------------------------------------------------------------------------
# verb: status
# --------------------------------------------------------------------------
def cmd_status(args):
    spec, pstate, _ = _active(args)
    if not spec:
        return 1

    stages = spec["stages"]
    cur = pstate["current"]
    head(f"{spec['name']} ({pstate['student']})  —  {len(pstate['done'])}/{len(stages)} done")
    for i, slug in enumerate(stages):
        if i < cur:
            print(f"  {C.GREEN}[✓]{C.RESET} {slug}")
        elif i == cur:
            print(f"  {C.CYAN}[>]{C.RESET} {C.BOLD}{slug}{C.RESET}  {C.DIM}← you are here{C.RESET}")
        else:
            print(f"  {C.DIM}[ ] {slug}{C.RESET}")
    print()
    info(f"user: {pstate['user']}   container: {pstate['container']}")
    return 0


# --------------------------------------------------------------------------
# verb: shell   (drop into the lab AS the student)
# --------------------------------------------------------------------------
def cmd_shell(args):
    if not _docker_ok():
        return 1
    spec, pstate, _ = _active(args)
    if not spec:
        return 1
    container = pstate["container"]
    if not _container_running(container):
        fail(f"container {container} is not running")
        info(f"restart:  chalkbox start {spec['name']} --force")
        return 1
    info(f"entering {container} as {pstate['user']}  (type 'exit' to leave)")
    # run as a child, not execvp: on Windows execvp spawns and exits, so the
    # shell and docker fight over the console and input gets mangled.
    subprocess.run([
        "docker", "exec", "-it",
        "-u", pstate["user"],
        "-w", pstate["workdir"],
        container, "bash",
    ])
    return 0


# --------------------------------------------------------------------------
# verb: stop   (tear a pack's container down)
# --------------------------------------------------------------------------
def cmd_stop(args):
    spec, pstate, state = _active(args)
    if not spec:
        return 1
    container = pstate["container"]
    sid = _sid(pstate["pack"], pstate["student"])
    who = f"{pstate['pack']} ({pstate['student']})"
    step(f"stopping and removing {container}")
    _run(["docker", "rm", "-f", container])
    # keep progress unless they asked to wipe it
    if args.reset:
        state["sessions"].pop(sid, None)
        if state.get("active") == sid:
            state["active"] = None
        _save_state(state)
        ok(f"{who} torn down and progress reset")
    else:
        ok(f"{who} container removed (progress kept; re-start to resume)")
    return 0


# --------------------------------------------------------------------------
# verb: doctor  (preflight)
# --------------------------------------------------------------------------
def cmd_doctor(args):
    head("Chalkbox health check")
    issues = 0

    if shutil.which("docker"):
        ok("docker on PATH")
        rc, out, _ = _run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=15)
        if rc == 0:
            ok(f"docker daemon reachable (server {out.strip()})")
        else:
            fail("docker daemon not reachable"); issues += 1
    else:
        fail("docker not installed"); issues += 1

    try:
        import yaml  # noqa
        ok("PyYAML available")
    except ImportError:
        fail("PyYAML missing  (pip install pyyaml)"); issues += 1

    rc, out, _ = _run(["docker", "images", "-q", BASE_IMAGE_DEFAULT])
    if rc == 0 and out.strip():
        ok(f"base image '{BASE_IMAGE_DEFAULT}' built")
    else:
        warn(f"base image '{BASE_IMAGE_DEFAULT}' not built yet  (./docker/build-base.sh)")

    packs = _list_packs()
    if packs:
        ok(f"{len(packs)} pack(s) found: {', '.join(packs)}")
        for n in packs:
            try:
                _load_pack(n)
            except PackError as e:
                fail(f"pack '{n}' is broken: {e}"); issues += 1
    else:
        warn(f"no packs found in {PACKS_DIR}")

    print()
    if issues == 0:
        ok("ready to teach")
    else:
        fail(f"{issues} issue(s) to fix first")
    return 1 if issues else 0


# --------------------------------------------------------------------------
# verb: report  (export progress as json or markdown)
# --------------------------------------------------------------------------
def cmd_report(args):
    state = _load_state()
    rows = []
    for s in state["sessions"].values():
        try:
            total = len(_load_pack(s["pack"])["stages"])
        except PackError:
            total = len(s["done"])
        rows.append({
            "pack": s["pack"],
            "student": s["student"],
            "stages": total,
            "current": s["current"],
            "done": s["done"],
            "started_at": s.get("started_at"),
        })
    out = {"generated": datetime.now().isoformat(timespec="seconds"), "sessions": rows}
    if args.format == "md":
        print(f"# Chalkbox report ({out['generated']})\n")
        print("| pack | progress | student | started |")
        print("|------|----------|---------|---------|")
        for r in rows:
            print(f"| {r['pack']} | {len(r['done'])}/{r['stages']} | "
                  f"{r['student'] or '-'} | {r['started_at'] or '-'} |")
    else:
        print(json.dumps(out, indent=2))
    return 0


# --------------------------------------------------------------------------
# verb: install  (clone a pack from a git url into packs/)
# --------------------------------------------------------------------------
def cmd_install(args):
    if not shutil.which("git"):
        fail("git is not installed or not on PATH")
        return 1
    tmp = tempfile.mkdtemp(prefix="chalkbox-install-")
    try:
        step(f"cloning {args.url}")
        rc, _, err = _run(["git", "clone", "--depth", "1", args.url, tmp], timeout=120)
        if rc != 0:
            fail("clone failed")
            print(f"{C.DIM}{err.strip()}{C.RESET}")
            return 1

        found = []  # (root, name, meta), read pack.yaml once per pack
        for d, _dirs, files in os.walk(tmp):
            if "pack.yaml" in files and os.path.isdir(os.path.join(d, "stages")):
                try:
                    with open(os.path.join(d, "pack.yaml"), encoding="utf-8") as f:
                        meta = yaml.safe_load(f) or {}
                except Exception:
                    meta = {}
                found.append((d, meta.get("name") or os.path.basename(d), meta))
        if not found:
            fail("no pack.yaml with a stages/ folder found in that repo")
            return 1

        # SECURITY: a pack's check.sh runs as ROOT inside the container, and
        # its pack.yaml can grant capabilities. Show both and require a typed
        # yes -- installing a pack means trusting a stranger's root scripts.
        warn("review before trusting -- these run as ROOT in the container:")
        for root, name, meta in found:
            caps = meta.get("caps") or []
            print(f"\n{C.BOLD}pack: {name}{C.RESET}  "
                  f"base_image={meta.get('base_image', BASE_IMAGE_DEFAULT)}  caps={caps}")
            if caps:
                warn(f"  grants capabilities {caps} -- these widen container privilege")
            for cs in sorted(glob.glob(os.path.join(root, "stages", "*", "check.sh"))):
                print(f"\n{C.DIM}----- {os.path.relpath(cs, tmp)} -----{C.RESET}")
                with open(cs, encoding="utf-8", errors="replace") as f:
                    print(f.read().rstrip())

        if not args.yes:
            try:
                resp = input("\ninstall these pack(s)? type 'yes' to confirm: ")
            except EOFError:
                resp = ""
            if resp.strip().lower() != "yes":
                info("aborted, nothing installed")
                return 1

        installed = 0
        for root, name, _meta in found:
            dest = _pack_dir(name)
            if os.path.exists(dest):
                warn(f"pack '{name}' already installed, skipping")
                continue
            shutil.copytree(root, dest)
            try:
                _load_pack(name)
                ok(f"installed {name}")
                installed += 1
            except PackError as e:
                fail(f"pack '{name}' is broken, removing: {e}")
                shutil.rmtree(dest, ignore_errors=True)
        info("list them:  chalkbox list")
        return 0 if installed else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------
# verb: scaffold  (starter check.sh from the files a student has created)
# --------------------------------------------------------------------------
def cmd_scaffold(args):
    if not _docker_ok():
        return 1
    spec, pstate, _ = _active(args)
    if not spec:
        return 1
    container = pstate["container"]
    if not _container_running(container):
        fail(f"container {container} is not running")
        return 1

    home = pstate["workdir"]
    _, out, _ = _run(["docker", "exec", "-u", pstate["user"], container, "bash", "-lc",
                      f"find {home} -maxdepth 4 -type f -not -path '*/.*' 2>/dev/null | sort"])
    files = [l.strip() for l in out.splitlines() if l.strip()]
    print(_scaffold_script(home, files))
    return 0


def _scaffold_script(home, files):
    """Build a starter check.sh asserting each file exists. Pure, so tested."""
    lines = [
        "#!/usr/bin/env bash",
        "# starter from `chalkbox scaffold` -- it only asserts files exist.",
        "# edit it to check real content, permissions, or process state.",
        "# ponytail: file-existence only. actions that leave no file (a signal,",
        "# a niceness change, a command run) can't be scaffolded -- write by hand.",
        f': "${{CHALKBOX_HOME:={home}}}"',
        "",
    ]
    if files:
        for f in files:
            rel = f.replace(home, "$CHALKBOX_HOME", 1)
            lines.append(f'test -f "{rel}" || {{ echo "missing: {f}"; exit 1; }}')
    else:
        lines.append("# no files under the student's home yet -- run after they act.")
    lines += ["", 'echo "ok"', "exit 0"]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# verb: web  (browser UI; webui reuses the functions above)
# --------------------------------------------------------------------------
def cmd_web(args):
    import webui  # local import: webui imports this module, avoid a cycle
    webui.serve(args.port, open_browser=not args.no_browser)
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(
        prog="chalkbox",
        description="Reproducible lab environments for the classroom.",
    )
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("list", help="list available lab packs")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("start", help="spin up a pack's environment")
    sp.add_argument("pack")
    sp.add_argument("--as", dest="as_name", default="demo",
                    help="student name; the user becomes student_<name> (default: demo)")
    sp.add_argument("--force", action="store_true",
                    help="rebuild even if the container already exists")
    sp.set_defaults(func=cmd_start)

    # brief/check/status/shell/stop target a session; pass <pack> --as <name>
    # to pick one, else the active session is used.
    for verb, fn, helptext in [
        ("brief",  cmd_brief,  "show the current stage's task"),
        ("check",  cmd_check,  "verify the current stage; pass = advance"),
        ("status", cmd_status, "show progress across stages"),
        ("shell",  cmd_shell,  "open a shell in the lab as the student"),
    ]:
        sp = sub.add_parser(verb, help=helptext)
        sp.add_argument("pack", nargs="?")
        sp.add_argument("--as", dest="as_name", help="student name (default: active)")
        sp.set_defaults(func=fn)

    sp = sub.add_parser("stop", help="remove a session's container")
    sp.add_argument("pack", nargs="?")
    sp.add_argument("--as", dest="as_name", help="student name (default: active)")
    sp.add_argument("--reset", action="store_true", help="also wipe recorded progress")
    sp.set_defaults(func=cmd_stop)

    sp = sub.add_parser("doctor", help="check docker, packs, base image")
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("report", help="export progress as json or markdown")
    sp.add_argument("--format", choices=["json", "md"], default="json")
    sp.set_defaults(func=cmd_report)

    sp = sub.add_parser("install", help="install a pack from a git url into packs/")
    sp.add_argument("url")
    sp.add_argument("--yes", action="store_true", help="skip the review confirmation")
    sp.set_defaults(func=cmd_install)

    sp = sub.add_parser("scaffold", help="print a starter check.sh from current files")
    sp.add_argument("pack", nargs="?")
    sp.add_argument("--as", dest="as_name", help="student name (default: active)")
    sp.set_defaults(func=cmd_scaffold)

    sp = sub.add_parser("web", help="open a browser UI for the whole flow")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--no-browser", action="store_true", help="don't auto-open the browser")
    sp.set_defaults(func=cmd_web)

    return p


def main():
    parser = build_parser()
    args = parser.parse_args()
    if not getattr(args, "cmd", None):
        parser.print_help()
        return 0
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print()
        warn("interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
