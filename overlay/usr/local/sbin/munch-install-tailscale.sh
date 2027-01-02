#!/bin/bash
# Trixie only. No remote shell scripts, auth keys or changes to the input policy.
set -euo pipefail
KEY_URL=https://pkgs.tailscale.com/stable/debian/trixie.noarmor.gpg
KEYRING=/usr/share/keyrings/tailscale-archive-keyring.gpg
FINGERPRINT=2596A99EAAB33821893C0A79458CA832957F5868
SOURCE=/etc/apt/sources.list.d/tailscale.list
REPO="deb [signed-by=$KEYRING] https://pkgs.tailscale.com/stable/debian trixie main"
NFT=/etc/nftables.conf
ROUTE=172.16.42.0/24
FORWARD='iifname "tailscale0" oifname "usb0" ip daddr 172.16.42.0/24 accept'
RULE='iifname "tailscale0" tcp dport { 22, 5900, 8090 } accept'

die() { echo "tailscale: $*" >&2; exit 1; }

apt_get() {
    timeout 120s apt-get -o Acquire::Retries=0 -o Acquire::http::Timeout=15 \
        -o Acquire::https::Timeout=15 "$@" ||
        die "APT failed; connect Wi-Fi or restore 5G data first (USB-only has no public egress)"
}

# Require an active rule in the input chain. Ignore commented examples.
check_input() {
    awk '
        { sub(/#.*/, ""); gsub(/[[:space:]]/, "") }
        $0 == "chaininput{" { inside=1; drop=0; allow=0; next }
        inside && /policydrop;/ { drop=1 }
        inside && /^iifname"tailscale0"tcpdport\{22,5900,8090\}accept;?$/ { allow=1 }
        inside && $0 == "}" { if (allow && drop) ok=1; inside=0 }
        END { exit !ok }
    '
}

verify_config() {
    [[ -r "$NFT" ]] && check_input < "$NFT" ||
        die "require input policy drop and $RULE in $NFT"
}

check_key() {
    awk -F: -v expected="$FINGERPRINT" '
        $1 == "pub" { keys++; primary=1 }
        $1 == "fpr" && primary { primary=0; if ($10 == expected) matched=1 }
        END { exit !(keys == 1 && matched) }
    '
}

self_test() {
    local sample
    sample=$(printf 'chain input {\n type filter hook input priority filter; policy drop;\n %s\n}' "$RULE")
    check_input <<< "$sample" || die 'valid rule rejected'
    if check_input <<< "${sample/policy drop/policy accept}" ||
        check_input <<< "${sample/5900/5901}" ||
        check_input <<< "${sample/iifname/#iifname}" ||
        check_input <<< "${sample/chain input/chain forward}"; then
        die 'invalid firewall accepted'
    fi
    check_key <<< "pub:::::::::
fpr:::::::::$FINGERPRINT:" || die 'key rejected'
    if check_key <<< "pub:::::::::
fpr:::::::::$FINGERPRINT:
pub:::::::::"; then
        die 'extra public key accepted'
    fi
    echo "munch-install-tailscale self-test: PASS"
}

tune() {
    local dev
    command -v ethtool >/dev/null || return 0
    for dev in rmnet_data0 usb0; do
        [[ -d "/sys/class/net/$dev" ]] || continue
        if ethtool -k "$dev" 2>/dev/null | grep -Eq '^rx-udp-gro-forwarding: (off|on)$'; then
            ethtool -K "$dev" rx-udp-gro-forwarding on ||
                echo "GRO forwarding unavailable on $dev" >&2
        fi
    done
}

forward() {
    local rules
    rules=$(nft -n list chain inet filter forward)
    grep -Fq 'policy drop;' <<< "$rules" || die 'expected forward policy drop'
    sysctl -w net.ipv4.ip_forward=1
    if ! grep -Fq "$FORWARD" <<< "$rules"; then
        nft add rule inet filter forward "$FORWARD"
    fi
    tune
}

dry=0
router=0
mode=install
for arg in "$@"; do
    case "$arg" in
        --self-test) self_test; exit 0 ;;
        --dry-run) dry=1 ;;
        --enable-subnet-router) router=1 ;;
        --status) mode=status ;;
        --apply-forwarding) mode=forward ;;
        -h|--help)
            echo "Usage: $0 [--dry-run] [--enable-subnet-router] | --status | --self-test"
            exit 0 ;;
        *) die "unknown option $arg" ;;
    esac
done

if ((dry)); then
    if [[ -r "$NFT" ]]; then verify_config; fi
    echo "Check $NFT for policy drop and $RULE"
    echo "Verify $KEY_URL ($FINGERPRINT) -> $KEYRING"
    echo "$REPO"
    echo "apt-get install tailscale; systemctl enable --now tailscaled; tailscale up"
    if ((router)); then
        echo "net.ipv4.ip_forward=1; $FORWARD"
        echo "ethtool -K rmnet_data0 rx-udp-gro-forwarding on (if supported)"
        echo "tailscale set --advertise-routes=$ROUTE"
    fi
    exit 0
fi

verify_config
if [[ $mode == status ]]; then
    command -v tailscale >/dev/null || die 'Tailscale is not installed; connect Wi-Fi or restore 5G data, then run the installer'
    systemctl is-active tailscaled || true
    sysctl net.ipv4.ip_forward
    tailscale status
    exit 0
fi
(( EUID == 0 )) || die 'run as root'
nft -n list chain inet filter input | check_input || die 'check live nftables input chain'
if [[ $mode == forward ]]; then
    forward
    exit 0
fi
grep -Eq '^VERSION_CODENAME="?trixie"?$' /etc/os-release || die 'Debian 13 trixie required'
if ((router)); then
    [[ -f /etc/systemd/system/munch-tailscale-router.service ]] || die 'install the ops overlay first'
fi

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
mkdir -m 700 "$tmp/gnupg"
apt_get update
apt_get install -y --no-install-recommends curl ca-certificates gpg
curl --proto '=https' --proto-redir '=https' -fsSL --connect-timeout 10 --max-time 30 \
    "$KEY_URL" -o "$tmp/key.gpg" ||
    die "cannot download the Tailscale key; connect Wi-Fi or restore 5G data first"
gpg --homedir "$tmp/gnupg" --batch --with-colons --show-keys "$tmp/key.gpg" |
    check_key || die 'unexpected Tailscale signing key, verify rotation manually'
printf '%s\n' "$REPO" > "$tmp/list"
install -D -m 0644 "$tmp/key.gpg" "$KEYRING"
install -m 0644 "$tmp/list" "$SOURCE"
apt_get update
apt_get install -y --no-install-recommends tailscale
systemctl enable --now tailscaled.service
tailscale up --timeout=20s ||
    die 'login incomplete; open the authentication URL above, then rerun: tailscale up'
if ((router)); then
    apt-get install -y --no-install-recommends ethtool
    systemctl daemon-reload
    systemctl enable munch-tailscale-router.service
    systemctl restart munch-tailscale-router.service
    tailscale set --advertise-routes="$ROUTE"
    echo "Approve $ROUTE in the Tailscale admin console. Keep subnet SNAT enabled."
fi
