#!/bin/bash
# Χειρισμός της μόνιμης γέφυρας "Door": status | test | ring | log | restart | stop | start
L=com.example.dx482-homekit
PL="$HOME/Library/LaunchAgents/$L.plist"
G="gui/$(id -u)"
LOG="$HOME/dx471s-homekit-bridge/bridge.log"
running() { launchctl print "$G/$L" 2>/dev/null | grep -q "state = running"; }
case "$1" in
  status) if running; then echo "Η γέφυρα τρέχει."; else echo "Η γέφυρα ΔΕΝ τρέχει."; fi; tail -5 "$LOG" ;;
  test) running || { echo "Η γέφυρα ΔΕΝ τρέχει."; exit 1; }
        N=$(wc -l < "$LOG"); launchctl kill SIGUSR1 "$G/$L"
        for _ in $(seq 1 70); do sleep 1; [ "$(tail -n +$((N+1)) "$LOG" | grep -cE "ΕΛΕΓΧΟΣ ΟΚ|ΑΠΟΤΥΧΙΑ|παραλείπεται")" -ge 2 ] && break; done
        tail -n +$((N+1)) "$LOG" ;;
  ring) running && launchctl kill SIGUSR2 "$G/$L" && sleep 1 && tail -1 "$LOG" ;;
  log) tail -n 40 -f "$LOG" ;;
  restart) launchctl kickstart -k "$G/$L" && echo "Έγινε επανεκκίνηση της γέφυρας." ;;
  stop) launchctl bootout "$G/$L" && launchctl disable "$G/$L" && echo "Σταμάτησε και δεν θα ξαναξεκινά μόνη της." ;;
  start) launchctl enable "$G/$L"; launchctl bootstrap "$G" "$PL" && echo "Ξεκίνησε." ;;
  *) echo "Χρήση: bridge.sh status | test | ring | log | restart | stop | start" ;;
esac
