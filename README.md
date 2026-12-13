# Chalkbox

Reproducible, self-verifying lab environments for teaching technical subjects.
One command spins up an identical Linux container for a student, walks them
through ordered stages, and **verifies each stage before letting them advance**.

Every stage ships a `check.sh` that runs inside the container and gates progress
on its exit code, so a stage can't be skipped or faked.

> New here? The step-by-step install for a **Debian / KDE laptop** is in
> [SETUP.md](SETUP.md). This file is the reference: what it is, every command,
> and how a pack is built.

---

## The idea

A subject-agnostic **engine** (`chalkbox.py`) that knows nothing about Linux,
networking, or anything else. It only knows how to:

- spin a container from a *pack* definition,
- show the current task,
- run a stage's `check.sh` inside the container and advance on exit `0`.

The subject lives entirely in pluggable **lab packs** on disk. Want a new course?
Drop in a new pack folder — no engine changes.

```
chalkbox.py (engine)  ──spins──►  Docker container (per student)
      │                                   ▲
      │ runs stages/NN/check.sh ──────────┘  exit 0 = pass → advance
      ▼
  packs/<subject>/   ← the only thing that changes per course
```

---

## The three packs that ship

| Pack | Stages | Covers |
|------|--------|--------|
| **linux-basics** | 8 | navigation, creating files, copy/move, viewing & counting, permissions, find & filter, sudo / root-above-you, shell scripting |
| **networking-basics** | 6 | interfaces, `/etc/hosts`, name resolution, ping, firewall drop & remove (needs `NET_ADMIN`) |
| **os-process-management** | 6 | backgrounding, signals, process states, priority, targeted kills — every check reads process-table state |

---

## Requirements

- **Docker** (running daemon)
- **Python 3**
- **PyYAML** (`python3 -m pip install pyyaml`, or `sudo apt install python3-yaml`)

That's the whole dependency list for local use. The browser UI uses only the
Python standard library.

---

## Quick start

```bash
# 1. install Docker + PyYAML and build the base image (once)
./setup-local.sh

# 2. sanity check — should end with "ready to teach"
python3 chalkbox.py doctor

# 3. run a lab
python3 chalkbox.py start linux-basics --as rahul
python3 chalkbox.py brief
python3 chalkbox.py shell        # do the work, then type `exit`
python3 chalkbox.py check        # pass = advance to the next stage
```

---

## Command reference

```bash
python3 chalkbox.py list                       # list available packs
python3 chalkbox.py start <pack> --as <name>   # spin an env as student_<name>
python3 chalkbox.py brief                       # show the current task
python3 chalkbox.py shell                        # drop into the lab as the student
python3 chalkbox.py check                        # verify current stage; pass = advance
python3 chalkbox.py status                       # progress across stages
python3 chalkbox.py stop [--reset]               # tear down container (+ wipe progress)
python3 chalkbox.py report --format md|json      # export everyone's progress
python3 chalkbox.py install <git-url>            # add a pack from a repo (asks first)
python3 chalkbox.py scaffold                     # starter check.sh from current files
python3 chalkbox.py doctor                       # check docker, packs, base image
python3 chalkbox.py web [--port N] [--no-browser]# browser UI (see below)
```

### How the verbs pick a session

Each `(pack, student)` pair is its own **session** with its own container
(`chalkbox-<pack>-<student>`) and progress, so several students can run the same
pack at once. `start` selects the session it creates; `brief`, `check`, `status`,
`shell`, and `stop` act on the **last one started** unless you name another
explicitly:

```bash
python3 chalkbox.py brief networking-basics --as priya
```

### `--as <name>`

Sets who the student is inside the container: the user becomes `student_<name>`,
non-root, with passwordless sudo. Root sits above them on purpose — the
permission lessons need a user who isn't root and a root who is. Names are
lowercase letters/digits/`_`/`-`, starting alphanumeric, max 31 chars.

### Sharing, reporting, scaffolding

- **`install <git-url>`** clones a repo and copies any pack(s) it finds into
  `packs/`. A pack's `check.sh` runs **as root** in the container and its
  `pack.yaml` can grant capabilities, so `install` prints every `check.sh` and
  the caps each pack asks for, then waits for a typed `yes`. Installing a pack
  means trusting a stranger's root scripts — read them. (`--yes` skips the
  prompt for automation.)
- **`report`** dumps per-session progress as JSON or a Markdown table, straight
  from the state file — the same data the teacher panel shows.
- **`scaffold`** lists the files the student created and prints a `test -f`
  starter `check.sh` to stdout. It only sees files, so process-state or signal
  tasks still need a hand-written check. Redirect it:
  `chalkbox scaffold > packs/<pack>/stages/NN-slug/check.sh`.

State lives in `~/.chalkbox/state.json`.

---

## Browser UI

```bash
python3 chalkbox.py web          # opens http://127.0.0.1:8765
```

A local web front end for the same engine (standard library only). Two sides:

- **Student dashboard** (open): the left column lists sessions; pick yours (or
  *+ New session*), read the brief, run the check, watch progress. Typed names
  are auto-normalized to a valid username (`Aryan Kumar` → `aryan-kumar`) and the
  box updates to show the name actually used. Blue theme, light/dark toggle.
- **Teacher panel** (click *Teacher*, demo login `sample` / `password123`): one
  row per session — student, pack, progress, container status — plus start /
  stop / reset for any of them, and a brief editor with live preview that
  publishes straight to the stage's `brief.md` (students see it on next load).

Destructive actions (**stop**, **reset**, and force-rebuild on start) require the
teacher login; students can only start and check. For the interactive shell,
the dashboard has an **Open terminal** button that pops a Konsole window already
inside the student's container (it falls back to other terminals if Konsole
isn't installed), plus the exact command to copy into any terminal.

**Security:** this is a *local* tool bound to `127.0.0.1`. The teacher login is a
demo gate, not real auth — one credential (default `sample` / `password123`, override with `CHALKBOX_ADMIN_USER` / `CHALKBOX_ADMIN_PASS`), sessions in memory. Don't
expose the port to a network as-is. The brief editor only writes `brief.md` for
known pack+stage pairs (no path traversal) and preserves line endings exactly.


---

## How a pack is built

```
packs/<name>/
  pack.yaml
  stages/
    01-slug/
      brief.md      # the task, shown to the student
      check.sh      # exits 0 if done right, non-zero if not
    02-slug/
      ...
```

`pack.yaml`:

```yaml
name: linux-basics
description: One line shown in `list`.
base_image: chalkbox-base     # optional, defaults to chalkbox-base
caps: []                      # docker --cap-add list, e.g. [NET_ADMIN]
workdir: /home/{user}         # student's cwd and check.sh's cwd; {user} substituted
memory: 512m                  # optional per-container limits (defaults shown)
cpus: "1.0"
pids_limit: 256
stages:                       # ordered; each name matches a folder under stages/
  - 01-navigation
  - 02-create-files
```

### The `check.sh` contract

This is the whole product. Get it right and the engine is mechanical.

- Runs **as root** inside the container (so it can inspect the student's files,
  the process table, network state), non-interactive, `cwd = workdir`.
- Takes no arguments. It inspects the container to decide pass/fail.
- **Exit 0 = pass. Any non-zero = fail.**
- On fail, whatever it prints is shown to the student as the hint. Write real hints.
- The engine injects these environment variables — use them instead of
  hardcoding paths or usernames:
  - `CHALKBOX_USER` — the student's username (`student_<name>`)
  - `CHALKBOX_HOME` — their working directory
  - `CHALKBOX_PACK`, `CHALKBOX_STAGE` — current pack and stage slug

### The one rule that actually matters

**A stage is only valid if completing it leaves durable, inspectable state** — a
file, file contents, a permission bit, a process-table entry, a firewall rule.
Anything `check.sh` can read back after the fact. Tasks that leave no trace ("run
`ps`", "send a signal") aren't checkable as-is; redesign them so the action
produces durable state (e.g. not "send SIGSTOP to X" → "stop X so it sits in the
`T` state", then read it with `ps -o stat=`). The os-process-management pack is
the worked example.

### Adding a pack (60 seconds)

```bash
mkdir -p packs/git-basics/stages/01-init
# write packs/git-basics/pack.yaml (copy an existing one)
# write stages/01-init/brief.md and check.sh
python3 chalkbox.py doctor                 # validates the pack is well-formed
python3 chalkbox.py start git-basics --as demo
```

If your pack needs a tool the base image lacks, add it to
`docker/Dockerfile.base` and re-run `./docker/build-base.sh`.

---

## Notes for real Docker

- **Base image** is `ubuntu:24.04`; everything on top is small.
- **Containers run with `--init`** so a real init (tini) reaps dead processes —
  without it, killed student processes pile up as zombies and break the process
  pack's kill/cleanup stages over a long session.
- **`nohup`/survives-logout** (process pack): a backgrounded process must survive
  the student's `shell` session closing, because `check` runs as a separate
  `docker exec`. `nohup … &` handles it.
- **iptables** (networking stages 5–6) uses the container's `iptables`, which on
  Ubuntu 24.04 is the nft backend; `iptables -C` works with it.
