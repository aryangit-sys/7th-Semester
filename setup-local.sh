#!/usr/bin/env bash
#
# setup-local.sh - one-time setup of Chalkbox on a Debian laptop (KDE Plasma).
# Run it as YOUR normal user (not with sudo); it asks for your password when
# it needs root:
#
#   ./setup-local.sh
#
# It installs Docker + PyYAML, lets you use docker without sudo, builds the
# chalkbox-base image, and adds "Chalkbox" to the KDE application menu.
# Safe to re-run.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"

if [ "$(id -u)" -eq 0 ]; then
  echo "Run this as your normal user, not root:  ./setup-local.sh" >&2
  exit 1
fi

echo "==> [1/5] installing packages (docker.io, python3-yaml, git, konsole)"
sudo apt-get update
sudo apt-get install -y docker.io python3 python3-yaml git
command -v konsole >/dev/null || sudo apt-get install -y konsole

echo "==> [2/5] starting Docker (and on every boot)"
sudo systemctl enable --now docker

echo "==> [3/5] letting $USER use docker without sudo"
if id -nG "$USER" | tr ' ' '\n' | grep -qx docker; then
  echo "    already in the docker group"
  NEED_RELOGIN=0
else
  sudo usermod -aG docker "$USER"
  NEED_RELOGIN=1
fi

echo "==> [4/5] building the chalkbox-base image (a few minutes the first time)"
chmod +x docker/*.sh chalkbox.py packs/*/stages/*/check.sh
if docker info >/dev/null 2>&1; then
  ./docker/build-base.sh
else
  # group membership only applies after a new login, so use sudo this once
  sudo ./docker/build-base.sh
fi

echo "==> [5/5] adding Chalkbox to the KDE application menu"
APPS="$HOME/.local/share/applications"
mkdir -p "$APPS"
cat > "$APPS/chalkbox.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Chalkbox
Comment=Lab environments in the browser (close the terminal window to stop)
Exec=python3 "$HERE/chalkbox.py" web
Path=$HERE
Icon=utilities-terminal
Terminal=true
Categories=Education;Development;
EOF
command -v kbuildsycoca6 >/dev/null && kbuildsycoca6 >/dev/null 2>&1 || true
command -v kbuildsycoca5 >/dev/null && kbuildsycoca5 >/dev/null 2>&1 || true

echo
echo "================================================================"
echo " Chalkbox is set up in: $HERE"
if [ "$NEED_RELOGIN" = 1 ]; then
  echo
  echo " IMPORTANT: log out of KDE and log back in (or reboot) once,"
  echo " so you can use docker without sudo."
fi
echo
echo " Then either:"
echo "   - open the app menu and search for  Chalkbox,  or"
echo "   - in Konsole:  cd $HERE && python3 chalkbox.py web"
echo
echo " Health check:  python3 chalkbox.py doctor"
echo " Teacher login: sample / password123"
echo "================================================================"
