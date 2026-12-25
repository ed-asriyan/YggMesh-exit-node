#!/bin/sh
# Clearnet exit for YggMesh nodes: Yggdrasil-ng with Crypto-Key Routing.
#
# A YggMesh node sends the IPv4 packets of its Wi-Fi clients over Yggdrasil to
# the public key of this exit, from the node's own IPv4 address: 100.64.0.0/10
# plus the last 22 bits of the node's public key. This exit derives the same
# address from the key of every node it lets in and accepts a node's packets
# only from that address (CKR checks the sender's key), then masquerades them to
# the Internet.
#
# The nodes let themselves in with an access link, see controller.py. This
# script sets up the firewall and starts it; it runs Yggdrasil-ng.
#
# Environment:
#   YGG_PEERS     space-separated Yggdrasil peer URIs
#   YGG_LISTEN    space-separated listen URIs, e.g. tls://0.0.0.0:443 (optional)
#   YGG_PRIV_KEY  private key of this exit, 128 hex digits (optional: generated
#                 at the first start and kept in /data)
#   EXIT_USERS    space-separated public keys (64 hex digits) of nodes allowed
#                 to use this exit without an access link (optional)
set -e

DEV="ygg0"
POOL="100.64.0.0/10"

nft -f - <<EOF
table inet yggexit
delete table inet yggexit
table inet yggexit {
  set private4 {
    type ipv4_addr; flags interval
    elements = { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/3 }
  }
  chain input {
    type filter hook input priority filter; policy accept;
    # The nodes use the exit as a router only, not the container itself
    iifname "$DEV" meta nfproto ipv4 drop
  }
  chain forward {
    type filter hook forward priority filter; policy accept;
    # The nodes must not reach the Docker host, its networks or each other
    iifname "$DEV" ip daddr @private4 drop
    # Only IPv4 leaves through the exit
    iifname "$DEV" meta nfproto ipv6 drop
    tcp flags syn tcp option maxseg size set rt mtu
  }
  chain postrouting {
    type nat hook postrouting priority srcnat; policy accept;
    ip saddr $POOL oifname != "$DEV" masquerade
  }
}
EOF

exec yggmesh-ctl run
