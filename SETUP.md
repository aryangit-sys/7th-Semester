# Chalkbox — setup on a Debian / KDE Plasma laptop

Everything runs on your laptop: no server, no cloud, no accounts. Students (or
you) use the browser UI or the terminal, and each lab runs in its own Docker
container.

```
your Debian laptop
  ├─ Docker            one throwaway container per (pack, student)
  ├─ python3 + PyYAML  the engine + a small built-in web UI
  ├─ Konsole           the terminal the "Open terminal" button pops up
  └─ chalkbox/         this folder: engine, packs, docker base image
```

---

## 1. One-time setup (the quick way)

Open **Konsole** and run:

```bash
cd ~/Files/chalkbox/chalkbox
chmod +x setup-local.sh
./setup-local.sh
```

It asks for your password and then:

1. installs `docker.io`, `python3-yaml` and `git` (and `konsole` if it's missing),
2. starts Docker and sets it to start on boot,
3. adds you to the `docker` group so you don't need `sudo`,
4. builds the `chalkbox-base` image (a few minutes the first time),
5. adds **Chalkbox** to the KDE application menu.

**Then log out of KDE and log back in once** (or reboot). Docker only works
without `sudo` after a new login.

<details>
<summary>Prefer to do it by hand? Same thing, step by step.</summary>

```bash
sudo apt update
sudo apt install -y docker.io python3 python3-yaml git konsole
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
# log out and back in, then:
cd ~/Files/chalkbox/chalkbox
./docker/build-base.sh
```
</details>

---

## 2. Health check

```bash
cd ~/Files/chalkbox/chalkbox
python3 chalkbox.py doctor
```

It should be all green and end in **ready to teach**:

```
  ✓ docker on PATH
  ✓ docker daemon reachable (server 2x.x)
  ✓ PyYAML available
  ✓ base image 'chalkbox-base' built
  ✓ 3 pack(s) found: linux-basics, networking-basics, os-process-management

  ✓ ready to teach
```

If a line is red, see §6.

---

## 3. Run it in the browser (recommended)

Start it either way:

- **App menu:** press the Meta key, type **Chalkbox**, press Enter. A Konsole
  window opens running the server and your browser opens the page.
- **Konsole:** `cd ~/Files/chalkbox/chalkbox && python3 chalkbox.py web`

The page is **http://127.0.0.1:8765**. If the browser doesn't open by itself,
paste that address in.

**Student side** (the default page):

1. Pick a pack, type a name, and click **Start**. Any name works: `Aryan Kumar`
   becomes `aryan-kumar`. The container takes about 10 seconds.
2. Read the task (the brief).
3. Click **Open terminal**. A Konsole window opens *inside* your lab, logged in as
   `student_<name>`. Do the task there.
4. Click **Check this stage**. If it passes you move to the next stage. If not, it
   prints a hint.

**Teacher side:** click **Teacher** (top right) and log in with
`sample` / `password123`. You can see everyone's progress, start, stop or reset
sessions, and edit the briefs students see.

**To stop the server**, close that Konsole window or press **Ctrl+C** in it.
Student progress is saved in `~/.chalkbox/state.json` and survives restarts.

> The server only listens on `127.0.0.1`, so only your laptop can reach it.

To use your own teacher login instead of the demo one:

```bash
CHALKBOX_ADMIN_USER=teacher CHALKBOX_ADMIN_PASS='your-password' python3 chalkbox.py web
```

---

## 4. Or run it purely from the terminal

```bash
cd ~/Files/chalkbox/chalkbox
python3 chalkbox.py list                         # see the 3 packs
python3 chalkbox.py start linux-basics --as rahul
python3 chalkbox.py brief                        # read the task
python3 chalkbox.py shell                        # a shell inside the lab, as student_rahul
#   ... do the task, then:
exit
python3 chalkbox.py check                        # pass = next stage
python3 chalkbox.py status                       # checklist
```

The loop is always: **brief → shell → do the work → exit → check.**

When you're done:

```bash
python3 chalkbox.py stop            # remove the container, keep progress (start again to resume)
python3 chalkbox.py stop --reset    # remove the container and wipe progress
```

The three packs:

```bash
python3 chalkbox.py start linux-basics          --as you   # 8 stages
python3 chalkbox.py start networking-basics     --as you   # 6 stages
python3 chalkbox.py start os-process-management --as you   # 6 stages
```

---

## 5. Cheat sheet

```bash
python3 chalkbox.py list                       # what packs exist
python3 chalkbox.py start <pack> --as <name>   # begin / resume a session
python3 chalkbox.py brief                      # current task
python3 chalkbox.py shell                      # work inside the container
python3 chalkbox.py check                      # verify + advance
python3 chalkbox.py status                     # progress checklist
python3 chalkbox.py stop [--reset]             # tear down (+ wipe progress)
python3 chalkbox.py report --format md         # everyone's progress (md|json)
python3 chalkbox.py doctor                     # health check
python3 chalkbox.py web                        # browser UI
docker ps                                      # running lab containers
```

If you have several sessions, name the one you mean:
`python3 chalkbox.py check linux-basics --as rahul`.

---

## 6. Troubleshooting

**`permission denied` / `Cannot connect to the Docker daemon`.**
Run `sudo systemctl start docker`. If it still fails, you haven't logged out and
back in since setup. Do that (or reboot), then check with `groups | grep docker`.

**"base image 'chalkbox-base' not built yet".**
`cd ~/Files/chalkbox/chalkbox && ./docker/build-base.sh`

**"PyYAML missing".** `sudo apt install python3-yaml`

**"Open terminal" does nothing / says no terminal found.**
Install Konsole with `sudo apt install konsole`. You can always use the
copy-command shown under the button instead.

**"Address already in use" when starting the web UI.**
It's already running in another window. Use that one, or start a second copy on
another port: `python3 chalkbox.py web --port 9000`.

**"container … already exists".**
`python3 chalkbox.py start <pack> --as <name> --force` rebuilds it. In the
browser, the teacher can click Stop and then start it again.

**`invalid student name` (terminal only).**
Use lowercase letters, digits, `_` or `-`, for example `--as rahul`, not
`--as Rahul`. The browser cleans names up for you automatically.

**Free up disk space when you're finished.**
Run `python3 chalkbox.py stop --reset` for each session, then optionally
`docker image rm chalkbox-base` and `docker system prune`.

---

## File map

```
chalkbox/
├── SETUP.md              <- this file
├── README.md             reference: every command and how a pack is built
├── setup-local.sh        one-time installer for Debian/KDE
├── chalkbox.py           the engine (command line)
├── webui.py              the browser UI (student + teacher)
├── docker/
│   ├── Dockerfile.base   the chalkbox-base image
│   └── build-base.sh     builds it
└── packs/                the 3 lab packs (20 stages total)
```
