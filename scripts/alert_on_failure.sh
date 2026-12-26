#!/usr/bin/env bash
# Tell the owner on Telegram when a systemd user unit fails, one that isn't the
# firm's own included (see deploy/README.md).
#
#   scripts/alert_on_failure.sh <unit>     e.g. fdata-sync
#
# Adds one drop-in, ~/.config/systemd/user/<unit>.service.d/firm-alert.conf; the
# unit's own file isn't touched and nothing is started. Undo: delete the drop-in,
# then `systemctl --user daemon-reload`. Needs firm-alert@.service
# (scripts/install_paper_service.sh).
set -euo pipefail

unit="${1:?usage: $0 <unit>   (e.g. fdata-sync)}"
unit="${unit%.service}"
case "$unit" in
    *[!A-Za-z0-9_-]*) echo "unit: letters, digits, - and _ only" >&2; exit 2 ;;
    firm-alert*) echo "an alert can't alert on itself" >&2; exit 2 ;;
esac
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
[ -e "$units/firm-alert@.service" ] || { echo "no firm-alert@.service in $units: run scripts/install_paper_service.sh first" >&2; exit 2; }
[ -e "$units/$unit.service" ] || { echo "no $unit.service in $units" >&2; exit 2; }

mkdir -p "$units/$unit.service.d"
cat > "$units/$unit.service.d/firm-alert.conf" <<CONF
# Written by the firm's scripts/alert_on_failure.sh: a Telegram alert when this unit fails.
[Unit]
OnFailure=firm-alert@%N.service
CONF
systemctl --user daemon-reload
echo "$unit: the owner is told on Telegram when it fails ($units/$unit.service.d/firm-alert.conf)"
