#!/bin/zsh
# Install (or remove) the Trading Agent launchd services.
#
#   infra/install_launchd.sh install | uninstall | status              # user LaunchAgents (post-login)
#   sudo infra/install_launchd.sh install-daemon | uninstall-daemon    # system LaunchDaemons (pre-login boot)
#
# System LaunchDaemons (/Library/LaunchDaemons) boot before GUI login on cold
# boot and power-loss recovery, running as the owning user (UserName/GroupName)
# so data/logs and ~/.cloudflared/ stay user-owned and writable.
#
# ---------------------------------------------------------------------------
# RUNNING WHILE THE MAC IS ASLEEP / POWER RECOVERY
#
#   sudo pmset -a autorestart 1 sleep 0 displaysleep 10 womp 1
#   sudo pmset repeat wakeorpoweron MTWRF 18:40:00
#
# Verify with `pmset -g` / `pmset -g sched`, and ensure `fdesetup status` is Off
# on Apple Silicon so macOS boots unattended past pre-boot disk lock.
# ---------------------------------------------------------------------------
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
AGENTS=(com.tradingagent.clickhouse com.tradingagent.mongod com.tradingagent.api com.tradingagent.nightly com.tradingagent.intraday com.tradingagent.cloudflared)

TARGET_USER="${SUDO_USER:-$(id -un)}"
TARGET_GROUP="$(id -gn "$TARGET_USER")"
TARGET_UID="$(id -u "$TARGET_USER")"
TARGET_HOME="$(dscl . -read "/Users/$TARGET_USER" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
[ -n "$TARGET_HOME" ] || TARGET_HOME="$HOME"

USER_DEST="$TARGET_HOME/Library/LaunchAgents"
DAEMON_DEST="/Library/LaunchDaemons"
PB="/usr/libexec/PlistBuddy"

_wait_unloaded() {
  local domain="$1" label="$2"
  launchctl bootout "$domain/$label" 2>/dev/null
  for _ in {1..30}; do
    launchctl print "$domain/$label" >/dev/null 2>&1 || break
    sleep 1
  done
}

_render_plist() {
  local src="$1" dst="$2" as_daemon="$3"
  sed -e "s|/Users/msuhi00/Projects/trading-agent|$ROOT|g" -e "s|/Users/msuhi00|$TARGET_HOME|g" "$src" > "$dst"
  $PB -c "Print :EnvironmentVariables" "$dst" >/dev/null 2>&1 || $PB -c "Add :EnvironmentVariables dict" "$dst" >/dev/null
  $PB -c "Set :EnvironmentVariables:HOME $TARGET_HOME" "$dst" 2>/dev/null || $PB -c "Add :EnvironmentVariables:HOME string $TARGET_HOME" "$dst" >/dev/null
  if [ "$as_daemon" = "1" ]; then
    $PB -c "Set :UserName $TARGET_USER" "$dst" 2>/dev/null || $PB -c "Add :UserName string $TARGET_USER" "$dst" >/dev/null
    $PB -c "Set :GroupName $TARGET_GROUP" "$dst" 2>/dev/null || $PB -c "Add :GroupName string $TARGET_GROUP" "$dst" >/dev/null
  fi
}

case "${1:-status}" in
install)
  if [ "$(id -u)" = "0" ]; then
    echo "Refusing to install user LaunchAgents as root. Use: sudo $0 install-daemon" >&2
    exit 1
  fi
  mkdir -p "$USER_DEST" "$ROOT/data/logs"
  for a in $AGENTS; do
    src="$ROOT/infra/launchd/$a.plist"
    [ -f "$src" ] || { echo "  skip   $a (no plist)"; continue; }
    _render_plist "$src" "$USER_DEST/$a.plist" "0"
    plutil -lint "$USER_DEST/$a.plist" >/dev/null || { echo "  FAIL   $a: malformed plist"; continue; }
    _wait_unloaded "gui/$TARGET_UID" "$a"
    ok=0; err=""
    for _ in 1 2 3; do
      if err=$(launchctl bootstrap "gui/$TARGET_UID" "$USER_DEST/$a.plist" 2>&1); then ok=1; break; fi
      sleep 2
    done
    if [ "$ok" = 1 ]; then
      echo "  ok     $a (gui/$TARGET_UID)"
    else
      echo "  FAIL   $a: ${err:-unknown error} (see: launchctl print gui/$TARGET_UID/$a)"
    fi
  done
  ;;
install-daemon)
  if [ "$(id -u)" != "0" ]; then
    echo "install-daemon requires root: run with sudo $0 install-daemon" >&2
    exit 1
  fi
  mkdir -p "$ROOT/data/logs" "$USER_DEST/.backup_tradingagent"
  chown -R "$TARGET_USER:$TARGET_GROUP" "$ROOT/data/logs"

  # 1. Remove temporary/duplicate standalone cloudflared daemon + /etc/cloudflared
  if [ -f "$DAEMON_DEST/com.cloudflare.cloudflared.plist" ] || launchctl print system/com.cloudflare.cloudflared >/dev/null 2>&1; then
    _wait_unloaded "system" "com.cloudflare.cloudflared"
    rm -f "$DAEMON_DEST/com.cloudflare.cloudflared.plist"
    echo "  clean  removed temporary system/com.cloudflare.cloudflared"
  fi
  if [ -d "/etc/cloudflared" ]; then
    rm -rf "/etc/cloudflared"
    echo "  clean  removed /etc/cloudflared"
  fi

  # 2. Unload & back up all 6 user LaunchAgents so gui/$TARGET_UID never collides on port 8000
  for a in $AGENTS; do
    _wait_unloaded "gui/$TARGET_UID" "$a"
    if [ -f "$USER_DEST/$a.plist" ]; then
      mv -f "$USER_DEST/$a.plist" "$USER_DEST/.backup_tradingagent/$a.plist"
      echo "  moved  $a -> $USER_DEST/.backup_tradingagent/"
    fi
  done
  chown -R "$TARGET_USER:$TARGET_GROUP" "$USER_DEST/.backup_tradingagent"

  # 3. Install & bootstrap all 6 plists into /Library/LaunchDaemons (root:wheel, 0644)
  for a in $AGENTS; do
    src="$ROOT/infra/launchd/$a.plist"
    dst="$DAEMON_DEST/$a.plist"
    [ -f "$src" ] || { echo "  skip   $a (no plist)"; continue; }
    _render_plist "$src" "$dst" "1"
    chown root:wheel "$dst"
    chmod 0644 "$dst"
    plutil -lint "$dst" >/dev/null || { echo "  FAIL   $a: malformed plist"; continue; }
    _wait_unloaded "system" "$a"
    ok=0; err=""
    for _ in 1 2 3; do
      if err=$(launchctl bootstrap system "$dst" 2>&1); then ok=1; break; fi
      sleep 2
    done
    if [ "$ok" = 1 ]; then
      echo "  ok     $a (system, UserName=$TARGET_USER)"
    else
      echo "  FAIL   $a: ${err:-unknown error} (see: sudo launchctl print system/$a)"
    fi
  done
  ;;
uninstall)
  for a in $AGENTS; do
    _wait_unloaded "gui/$TARGET_UID" "$a"
    rm -f "$USER_DEST/$a.plist" && echo "  stopped $a (gui/$TARGET_UID)"
  done
  ;;
uninstall-daemon)
  if [ "$(id -u)" != "0" ]; then
    echo "uninstall-daemon requires root: run with sudo $0 uninstall-daemon" >&2
    exit 1
  fi
  for a in $AGENTS; do
    _wait_unloaded "system" "$a"
    rm -f "$DAEMON_DEST/$a.plist" && echo "  stopped $a (system)"
  done
  ;;
status)
  echo "System LaunchDaemons (system):"
  for a in $AGENTS; do
    if launchctl print "system/$a" >/dev/null 2>&1; then
      state=$(launchctl print "system/$a" 2>/dev/null | awk '/state = /{print $3; exit}')
      echo "  loaded   $a  (${state:-unknown})"
    else
      echo "  absent   $a"
    fi
  done
  echo
  echo "User LaunchAgents (gui/$TARGET_UID):"
  for a in $AGENTS; do
    if launchctl print "gui/$TARGET_UID/$a" >/dev/null 2>&1; then
      state=$(launchctl print "gui/$TARGET_UID/$a" 2>/dev/null | awk '/state = /{print $3; exit}')
      echo "  loaded   $a  (${state:-unknown})"
    else
      echo "  absent   $a"
    fi
  done
  echo
  echo "scheduled power events:"
  pmset -g sched | sed 's/^/  /'
  ;;
*)
  echo "usage: $0 install|uninstall|install-daemon|uninstall-daemon|status" >&2; exit 2;;
esac
