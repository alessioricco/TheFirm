#!/usr/bin/env bash
# Install the paper-run systemd user unit on a Linux box (see deploy/README.md).
#
#   scripts/install_paper_service.sh <name>     e.g. crypto
#
# Writes ~/.config/systemd/user/firm-paper@.service and firm-bus.service (this
# checkout's path filled in; they run its .venv, so `uv sync` first) and, if missing, ~/.config/firm/paper-<name>.conf from the
# example (mode 600). Starts nothing: that stays a manual step.
set -euo pipefail

name="${1:?usage: $0 <name>   (e.g. crypto)}"
case "$name" in *[!a-z0-9_-]*) echo "name: lowercase letters, digits, - and _ only" >&2; exit 2 ;; esac
[ "$(uname -s)" = Linux ] || { echo "systemd units are for the Linux box" >&2; exit 2; }
command -v systemctl >/dev/null || { echo "no systemctl" >&2; exit 2; }

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[ -x "$repo/.venv/bin/firm" ] || { echo "no $repo/.venv/bin/firm: run 'uv sync' in the checkout first" >&2; exit 2; }
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
conf_dir="$HOME/.config/firm"
conf="$conf_dir/paper-$name.conf"

mkdir -p "$units" "$conf_dir"
for unit in firm-paper@.service firm-bus.service firm-data-retention.service firm-data-retention.timer \
    firm-data-update.service firm-data-update.timer firm-alert@.service \
    firm-dashboard.service; do
    sed -e "s|@REPO@|$repo|g" \
        "$repo/deploy/systemd/$unit" > "$units/$unit"
done
if [ ! -e "$conf" ]; then
    (umask 077; cp "$repo/deploy/paper-run.conf.example" "$conf")
    echo "wrote $conf: fill it in before starting"
else
    echo "kept $conf"
fi
systemctl --user daemon-reload
echo "installed firm-paper@.service, firm-bus.service, firm-data-{retention,update}.{service,timer}, firm-alert@.service, firm-dashboard.service in $units"
cat <<NEXT

Next (deploy/README.md):
  1. edit $conf
  2. try it in the foreground for a few minutes:
       set -a; . $conf; set +a; cd $repo
       uv run firm paper run --strategy "\$FIRM_STRATEGY" --verdict "\$FIRM_VERDICT" \\
         --market "\$FIRM_MARKET" --venue "\$FIRM_VENUE" --instrument "\$FIRM_INSTRUMENT" \\
         --tf "\$FIRM_TF" --hours 0.1
  3. sudo loginctl enable-linger $USER     # keep running when logged out
  4. systemctl --user enable --now firm-bus firm-paper@$name
  5. journalctl --user -u firm-paper@$name -f
NEXT
