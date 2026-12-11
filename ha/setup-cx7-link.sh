#!/bin/bash
# Richtet die ConnectX-7-Direktverbindung zwischen zwei AI TOP ATOM ein.
#
#   sudo ./setup-cx7-link.sh --iface enp1s0f0np0 --ip 10.10.10.1/30 [--mtu 9000]
#
# Auf der Gegenseite dasselbe mit 10.10.10.2/30. Das Script macht die Adresse
# persistent (nmcli, falls NetworkManager laeuft; sonst systemd-networkd).
set -euo pipefail

IFACE=""
IPCIDR=""
MTU=9000

while [ $# -gt 0 ]; do
    case "$1" in
        --iface) IFACE="${2:-}"; shift 2 ;;
        --ip)    IPCIDR="${2:-}"; shift 2 ;;
        --mtu)   MTU="${2:-}"; shift 2 ;;
        -h|--help) sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unbekannte Option: $1" >&2; exit 2 ;;
    esac
done

die() { echo "FEHLER: $*" >&2; exit 1; }
[ "$(id -u)" = "0" ] || die "mit sudo starten"
[ -n "$IFACE" ] || die "--iface fehlt"
[ -n "$IPCIDR" ] || die "--ip fehlt (z.B. 10.10.10.1/30)"
ip link show "$IFACE" >/dev/null 2>&1 || die "Interface $IFACE existiert nicht"

echo "== Interface pruefen"
ip -d link show "$IFACE" | sed -n '1,3p'
# Hinweis, wenn es kein Mellanox/CX-7 ist
if ! ethtool -i "$IFACE" 2>/dev/null | grep -qi mellanox; then
    echo "WARNUNG: $IFACE meldet keinen Mellanox-Treiber - ist das wirklich der CX-7-Port?" >&2
    ethtool -i "$IFACE" 2>/dev/null | sed -n '1,3p' || true
fi

echo "== Link hochsetzen, MTU $MTU"
ip link set "$IFACE" up mtu "$MTU"

echo "== Adresse setzen"
ip addr replace "$IPCIDR" dev "$IFACE"
ip -br addr show "$IFACE"

echo "== Persistenz"
if command -v nmcli >/dev/null && nmcli -t -f RUNNING general 2>/dev/null | grep -q running; then
    CON=$(nmcli -t -f NAME,DEVICE connection show | awk -F: -v d="$IFACE" '$2==d{print $1; exit}')
    if [ -n "${CON:-}" ]; then
        nmcli connection modify "$CON" ipv4.addresses "$IPCIDR" ipv4.method manual \
            ipv4.never-default yes 802-3-ethernet.mtu "$MTU"
        nmcli connection up "$CON" >/dev/null
        echo "nmcli: $CON aktualisiert (kein Default-Gateway auf dem Link)"
    else
        echo "WARNUNG: keine nmcli-Verbindung fuer $IFACE - Adresse ist nur bis zum Reboot aktiv" >&2
    fi
else
    mkdir -p /etc/systemd/network
    NAME="10-cx7-$(echo "$IFACE" | tr -c 'a-z0-9' '-')"
    cat > "/etc/systemd/network/$NAME.network" <<EOF
[Match]
Name=$IFACE

[Network]
Address=$IPCIDR
ConfigureWithoutCarrier=yes

[Link]
MTUBytes=$MTU
EOF
    systemctl enable --now systemd-networkd >/dev/null 2>&1 || true
    echo "systemd-networkd: /etc/systemd/network/$NAME.network"
fi

PEER=$(echo "$IPCIDR" | sed -E 's#^([0-9.]+)\.([0-9]+)/30$#\1.\2#')
cat <<EOF

Fertig. Naechster Schritt:

  ping $(echo "$IPCIDR" | awk -F'[./]' '{print $1"."$2"."$3"."(($4==1)?2:1)}')
  iperf3 -s                                   # auf der Gegenseite
  iperf3 -c <peer-ip> -t 10 -P 4              # erwartet 170-190 Gb/s

Modell-Sync ueber den Link (Beispiel):
  rsync -a --info=progress2 ~/cohere-asr/model/ <peer>:~/cohere-asr/model/
EOF
