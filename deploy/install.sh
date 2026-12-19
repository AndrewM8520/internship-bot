#!/usr/bin/env bash
# Install the systemd user timers (docs/plan.md s11 phase 8).
#
#   ./deploy/install.sh            install and enable
#   ./deploy/install.sh --status   show when things will next run
#   ./deploy/install.sh --remove   undo everything this script did
#
# User units, not system units: they run as you, read your ~/.env, and need
# no root. The one thing that does need a privileged step is lingering --
# see the message at the end.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNITS=(internship-ingest.service internship-ingest.timer
       internship-digest.service internship-digest.timer
       'internship-failure@.service')

status() {
    systemctl --user list-timers --all 'internship-*' || true
    echo
    for unit in internship-ingest internship-digest; do
        echo "--- ${unit}: $(systemctl --user is-enabled "${unit}.timer" 2>/dev/null || echo not-installed)"
    done
    echo
    echo "last run output:   journalctl --user -u internship-ingest -n 40"
    echo "next scheduled:    systemctl --user list-timers 'internship-*'"
}

remove() {
    for timer in internship-ingest.timer internship-digest.timer; do
        systemctl --user disable --now "$timer" 2>/dev/null || true
    done
    for unit in "${UNITS[@]}"; do rm -f "$UNIT_DIR/$unit"; done
    systemctl --user daemon-reload
    echo "removed. 'loginctl disable-linger $USER' if you also want to undo lingering."
}

install_units() {
    # Fail early rather than installing timers that will fire into a broken
    # checkout at 07:30 on a Monday.
    [[ -x "$REPO/venv/bin/python" ]] || { echo "no venv at $REPO/venv" >&2; exit 1; }
    [[ -f "$REPO/.env" ]] || { echo "no .env at $REPO/.env" >&2; exit 1; }

    mkdir -p "$UNIT_DIR"
    for unit in "${UNITS[@]}"; do
        # %h expands to the home directory, so the units are not path-pinned,
        # but the repo must actually live at ~/projects/internship-bot.
        install -m 644 "$REPO/deploy/$unit" "$UNIT_DIR/$unit"
    done

    systemctl --user daemon-reload
    systemctl --user enable --now internship-ingest.timer internship-digest.timer
    echo "installed to $UNIT_DIR"
    echo

    if [[ "$(loginctl show-user "$USER" --property=Linger --value 2>/dev/null)" != "yes" ]]; then
        cat <<'EOF'
=============================================================================
ONE STEP LEFT, and it needs sudo:

    sudo loginctl enable-linger $USER

Without lingering, your user's systemd session is torn down when you log out,
and the timers do not run until you log in again. With it, they run whenever
the machine is booted -- even sitting at the login screen.
=============================================================================
EOF
    fi
}

case "${1:-install}" in
    --status|status) status ;;
    --remove|remove) remove ;;
    *) install_units; echo; status ;;
esac
