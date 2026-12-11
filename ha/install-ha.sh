#!/bin/bash
# Installiert HAProxy + keepalived fuer die Cohere-Diktat-Lane auf EINEM Knoten.
#
#   sudo ./install-ha.sh --role master|backup \
#        --self-lan 192.168.188.21 --peer-lan 192.168.188.22 \
#        --vip 192.168.188.50 --iface end0
#
# Ohne --self-lan/--peer-lan/--vip bricht das Script ab: die Adressen werden
# bewusst NICHT geraten. Idempotent, kann zum Nachziehen erneut laufen.
set -euo pipefail

DIR=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
ROLE=""
SELF_LAN=""
PEER_LAN=""
VIP=""
LAN_IFACE=""
ASR_PORT=8000

usage() {
    sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --role)      ROLE="${2:-}"; shift 2 ;;
        --self-lan)  SELF_LAN="${2:-}"; shift 2 ;;
        --peer-lan)  PEER_LAN="${2:-}"; shift 2 ;;
        --vip)       VIP="${2:-}"; shift 2 ;;
        --iface)     LAN_IFACE="${2:-}"; shift 2 ;;
        --port)      ASR_PORT="${2:-}"; shift 2 ;;
        -h|--help)   usage 0 ;;
        *) echo "Unbekannte Option: $1" >&2; usage 2 ;;
    esac
done

die() { echo "FEHLER: $*" >&2; exit 1; }
say() { printf '\n== %s\n' "$*"; }

[ "$(id -u)" = "0" ] || die "mit sudo starten"
case "$ROLE" in master|backup) ;; *) die "--role master|backup fehlt" ;; esac
[ -n "$SELF_LAN" ] || die "--self-lan fehlt (LAN-IP dieses Knotens)"
[ -n "$PEER_LAN" ] || die "--peer-lan fehlt (LAN-IP des anderen Knotens)"
[ -n "$VIP" ]      || die "--vip fehlt (gemeinsame Adresse fuer die Clients)"
[ -n "$LAN_IFACE" ] || die "--iface fehlt (LAN-Interface, z.B. end0)"
ip link show "$LAN_IFACE" >/dev/null 2>&1 || die "Interface $LAN_IFACE existiert nicht"

case "$ROLE" in
    master) STATE=MASTER; PRIORITY=150 ;;
    backup) STATE=BACKUP; PRIORITY=100 ;;
esac
ROUTER_ID="asr-$(hostname -s)"

say "Pakete"
command -v haproxy    >/dev/null || apt-get install -y --no-install-recommends haproxy
command -v keepalived >/dev/null || apt-get install -y --no-install-recommends keepalived
haproxy -v | head -1
keepalived --version 2>&1 | head -1

say "sysctl"
cat > /etc/sysctl.d/60-asr-ha.conf <<'EOF'
# HAProxy soll die VIP auch auf dem Backup-Knoten binden koennen.
net.ipv4.ip_nonlocal_bind = 1
EOF
sysctl --system >/dev/null

say "VRRP-Passwort"
PASSFILE=/etc/keepalived/asr-vrrp.pass
mkdir -p /etc/keepalived
if [ -f "$PASSFILE" ]; then
    VRRP_PASS=$(cat "$PASSFILE")
    echo "vorhanden"
else
    # 8 Zeichen, weil keepalived bei auth_type PASS nicht mehr zulaesst.
    VRRP_PASS=$(head -c 64 /dev/urandom | tr -dc 'A-Za-z0-9' | head -c 8)
    echo "$VRRP_PASS" > "$PASSFILE"
    chmod 600 "$PASSFILE"
    echo "neu erzeugt ($PASSFILE)"
fi
echo "Hinweis: auf dem ZWEITEN Knoten dieselbe Datei verwenden, sonst kein VRRP-Peering."

say "HAProxy-Konfiguration"
sed -e "s|@VIP@|$VIP|g" \
    -e "s|@NODE_A_IP@|$SELF_LAN|g" \
    -e "s|@NODE_B_IP@|$PEER_LAN|g" \
    "$DIR/haproxy.cfg.in" > /etc/haproxy/haproxy.cfg
haproxy -c -f /etc/haproxy/haproxy.cfg

say "keepalived-Konfiguration"
sed -e "s|@ROUTER_ID@|$ROUTER_ID|g" \
    -e "s|@STATE@|$STATE|g" \
    -e "s|@PRIORITY@|$PRIORITY|g" \
    -e "s|@LAN_IFACE@|$LAN_IFACE|g" \
    -e "s|@SELF_LAN@|$SELF_LAN|g" \
    -e "s|@PEER_LAN@|$PEER_LAN|g" \
    -e "s|@VIP@|$VIP|g" \
    -e "s|@VRRP_PASS@|$VRRP_PASS|g" \
    "$DIR/keepalived.conf.in" > /etc/keepalived/keepalived.conf
chmod 600 /etc/keepalived/keepalived.conf
keepalived -t -f /etc/keepalived/keepalived.conf && echo "Syntax OK"

say "Notify-Helfer"
install -m 0755 "$DIR/asr-ha-notify" /usr/local/bin/asr-ha-notify

say "Dienste"
systemctl enable haproxy    >/dev/null
systemctl enable keepalived >/dev/null
systemctl restart haproxy
sleep 1
systemctl restart keepalived
sleep 2
systemctl --no-pager --lines=0 status haproxy keepalived || true

cat <<EOF

Fertig ($ROLE). VIP: $VIP:$ASR_PORT

  STATS   http://127.0.0.1:8404/stats
  STATUS  ip -br addr show $LAN_IFACE | grep $VIP     # VIP nur auf dem Master
  LOGS    journalctl -u haproxy -u keepalived -f
EOF
