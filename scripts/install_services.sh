#!/usr/bin/env sh
# Run AnkiScribe (and AivisSpeech, if installed) in the background at login, as systemd user services,
# and add an `ankiscribe` command and an entry in the application menu.
#   scripts/install_services.sh            install and start (run it again after updating)
#   scripts/install_services.sh --remove   stop and remove
# AivisSpeech is looked for in ~/opt/AivisSpeech-Engine (set AIVIS_DIR to use another folder).
# Set ANKISCRIBE_PORT to use a port other than 8977.
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
UNITS="$HOME/.config/systemd/user"
AIVIS_DIR="${AIVIS_DIR:-$HOME/opt/AivisSpeech-Engine}"
PORT="${ANKISCRIBE_PORT:-8977}"
LAUNCHER="$HOME/.local/bin/ankiscribe"
DESKTOP="${XDG_DATA_HOME:-$HOME/.local/share}/applications/ankiscribe.desktop"
MARK="# ankiscribe-launcher"
UNIT_MARK="# ankiscribe-unit"
ALL_UNITS="ankiscribe.service aivisspeech-proxy.socket aivisspeech-proxy.service aivisspeech.service"

case "$PORT" in ''|*[!0-9]*) echo "ANKISCRIBE_PORT is not a port number: $PORT" >&2; exit 1 ;; esac
command -v systemctl >/dev/null 2>&1 || { echo "This needs Linux with systemd. Start AnkiScribe with ./run.sh instead." >&2; exit 1; }

marked() { [ -f "$1" ] && grep -qF "$MARK" "$1"; }
foreign() { { [ -e "$1" ] || [ -L "$1" ]; } && ! marked "$1"; }
# units this script wrote (older versions had no marker line)
our_unit() {
  [ -f "$1" ] && grep -qe "^$UNIT_MARK" -e "^Description=AnkiScribe (AI bulk-add editor" \
    -e "^Description=AivisSpeech on-demand" -e "started on demand by aivisspeech-proxy$" "$1"
}

if [ "$1" = "--remove" ]; then
  for unit in $ALL_UNITS; do
    if our_unit "$UNITS/$unit"; then
      systemctl --user disable --now "$unit" 2>/dev/null || true
      rm -f "$UNITS/$unit"
      echo "Removed $UNITS/$unit"
    elif [ -e "$UNITS/$unit" ]; then
      echo "Left $UNITS/$unit alone: this script didn't write it."
    fi
  done
  systemctl --user daemon-reload
  for file in "$LAUNCHER" "$DESKTOP"; do
    if marked "$file"; then rm -f "$file"; echo "Removed $file"
    elif [ -e "$file" ]; then echo "Left $file alone: this script didn't write it."; fi
  done
  exit 0
fi

# make sure the venv works (run.sh creates or repairs it)
if ! "$ROOT/.venv/bin/python" -c 'import edge_tts' >/dev/null 2>&1; then "$ROOT/run.sh" --help >/dev/null; fi

# systemd: % starts a specifier, \ and " matter inside quotes. It takes no quotes in a program's own path
# ("John's folder"), so sh runs the programs; the ":" keeps systemd from expanding $ itself.
spec() { printf '%s' "$1" | sed 's/%/%%/g'; }
quoted() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g; s/%/%%/g'; }
command_line() { printf ':/bin/sh -c '\''exec "$0" "$@"'\'' "%s"' "$(quoted "$1")"; }

# the service's PATH: wherever the AI CLIs (and node, which some of them need) are now
path=""
add_path() { case ":$path:" in *":$1:"*) ;; *) path="${path:+$path:}$1" ;; esac; }
for tool in claude agy opencode node; do
  found="$(command -v "$tool" 2>/dev/null)" || continue
  case "$found" in /*) add_path "$(dirname "$found")" ;; esac
done
for dir in "$HOME/.local/bin" "$HOME/.opencode/bin" /usr/local/bin /usr/bin /bin; do add_path "$dir"; done

port_option=""
if [ "$PORT" != 8977 ]; then port_option=" --port $PORT"; fi

mkdir -p "$UNITS"
cat > "$UNITS/ankiscribe.service" <<EOF
$UNIT_MARK
[Unit]
Description=AnkiScribe (AI bulk-add editor for Anki)
After=network-online.target

[Service]
WorkingDirectory=$(spec "$ROOT")
ExecStart=$(command_line "$ROOT/.venv/bin/python") -m ankiscribe --no-browser$port_option
Environment="PATH=$(quoted "$path")"
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF
echo "Wrote $UNITS/ankiscribe.service"

aivis=""
if [ -x "$AIVIS_DIR/run" ]; then
  aivis=1
  # AivisSpeech uses ~1-3 GB of RAM, so it is not kept running: a socket listens on 10101, the first
  # request starts the engine (on 10102) through a proxy, and the proxy exits after 10 min without
  # traffic, which stops the engine again (StopWhenUnneeded).
  systemctl --user disable aivisspeech.service 2>/dev/null || true  # older installs started it at login
  cat > "$UNITS/aivisspeech.service" <<EOF
$UNIT_MARK
[Unit]
Description=AivisSpeech Engine (Japanese text-to-speech) — started on demand by aivisspeech-proxy
StopWhenUnneeded=yes

[Service]
WorkingDirectory=$(spec "$AIVIS_DIR")
ExecStart=$(command_line "$AIVIS_DIR/run") --host 127.0.0.1 --port 10102
# only report "started" once the engine answers, so the first request waits instead of failing
ExecStartPost=/bin/sh -c 'until curl -sf -o /dev/null http://127.0.0.1:10102/version; do sleep 0.3; done'
TimeoutStartSec=600
Restart=on-failure
RestartSec=5
EOF
  cat > "$UNITS/aivisspeech-proxy.socket" <<EOF
$UNIT_MARK
[Unit]
Description=AivisSpeech on-demand socket (127.0.0.1:10101)

[Socket]
ListenStream=127.0.0.1:10101

[Install]
WantedBy=sockets.target
EOF
  cat > "$UNITS/aivisspeech-proxy.service" <<EOF
$UNIT_MARK
[Unit]
Description=AivisSpeech on-demand proxy (stops the engine after 10 min idle)
Requires=aivisspeech.service aivisspeech-proxy.socket
After=aivisspeech.service aivisspeech-proxy.socket

[Service]
ExecStart=/usr/lib/systemd/systemd-socket-proxyd --exit-idle-time=10min 127.0.0.1:10102
EOF
  echo "Wrote $UNITS/aivisspeech.service, aivisspeech-proxy.socket, aivisspeech-proxy.service"
else
  echo "AivisSpeech not found in $AIVIS_DIR — skipping it (Microsoft voices will be used)."
fi

systemctl --user daemon-reload
# a copy started by hand (./run.sh) would hold the port: stop it, but nothing else
if command -v ss >/dev/null 2>&1; then
  pid=$(ss -ltnp 2>/dev/null | grep ":$PORT " | grep -o 'pid=[0-9]*' | head -1 | cut -d= -f2)
  service_pid=$(systemctl --user show -p MainPID --value ankiscribe.service 2>/dev/null || echo 0)
  if [ -n "$pid" ] && [ "$pid" != "$service_pid" ]; then
    if tr '\0' ' ' < "/proc/$pid/cmdline" | grep -qE -- '-m ankiscribe|/bin/ankiscribe( |$)'; then
      echo "Stopping the AnkiScribe started by hand (pid $pid) so the service can take over."
      kill "$pid"; sleep 1
    else
      echo "Another program listens on port $PORT; stop it, then run this again."
      exit 1
    fi
  fi
fi
systemctl --user enable ankiscribe.service
systemctl --user restart ankiscribe.service  # a running one must pick up updated code
if [ -n "$aivis" ]; then systemctl --user enable --now aivisspeech-proxy.socket; fi

# the `ankiscribe` command (the venv's python, from any folder)
shell_quoted() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
if foreign "$LAUNCHER"; then
  echo "Left $LAUNCHER alone: it isn't AnkiScribe's, so no menu entry either."
else
  mkdir -p "$(dirname "$LAUNCHER")"
  {
    printf '%s\n' '#!/usr/bin/env sh' "$MARK (written by scripts/install_services.sh)"
    if [ "$PORT" != 8977 ]; then printf '%s\n' "export ANKISCRIBE_PORT=\"\${ANKISCRIBE_PORT:-$PORT}\""; fi
    printf '%s\n' "cd $(shell_quoted "$ROOT") || exit 1" \
      "exec $(shell_quoted "$ROOT/.venv/bin/python") -m ankiscribe \"\$@\""
  } > "$LAUNCHER"
  chmod 755 "$LAUNCHER"
  echo "Wrote $LAUNCHER"

  # desktop entry values: \ is doubled; inside a quoted Exec argument " ` $ and \ are escaped again
  value() { printf '%s' "$1" | sed 's/\\/\\\\/g'; }
  argument() { printf '"%s"' "$(printf '%s' "$1" | sed 's/\\/\\\\\\\\/g; s/["`$]/\\\\&/g; s/%/%%/g')"; }
  if foreign "$DESKTOP"; then
    echo "Left $DESKTOP alone: this script didn't write it."
  else
    mkdir -p "$(dirname "$DESKTOP")"
    cat > "$DESKTOP" <<EOF
$MARK (written by scripts/install_services.sh)
[Desktop Entry]
Type=Application
Name=AnkiScribe
Comment=Paste a messy word list, get finished Anki notes
Exec=$(argument "$LAUNCHER") open
Icon=$(value "$ROOT/ankiscribe/web/icon.svg")
Terminal=false
Categories=Education;Languages;
Keywords=anki;flashcards;japanese;
Actions=add-clipboard;

[Desktop Action add-clipboard]
Name=Add clipboard
Exec=$(argument "$LAUNCHER") add --clipboard
EOF
    echo "Wrote $DESKTOP"
  fi
fi

SERVICES="ankiscribe.service"
if [ -n "$aivis" ]; then SERVICES="$SERVICES aivisspeech-proxy.socket"; fi
echo
systemctl --user --no-pager --lines=0 status $SERVICES || true
echo
echo "AnkiScribe: http://127.0.0.1:$PORT   (logs: journalctl --user -u ankiscribe -f)"
echo "Add words from anywhere: give a keyboard shortcut the command  $LAUNCHER add --clipboard"
if [ -n "$aivis" ]; then
  echo "AivisSpeech: starts on first use and stops after 10 min idle; the very first start downloads its default voice (journalctl --user -u aivisspeech -f)."
fi
