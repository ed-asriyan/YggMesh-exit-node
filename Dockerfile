FROM debian:trixie-slim

LABEL org.opencontainers.image.source="https://github.com/ed-asriyan/yggmesh-exit-node"
LABEL org.opencontainers.image.description="Clearnet exit for YggMesh nodes: Yggdrasil-ng with Crypto-Key Routing"

# Yggdrasil-ng (https://github.com/Revertron/Yggdrasil-ng), the static binary of
# the fork that changes tunnel routing at runtime (setTunnelRouting). To update
# it, change the release and both checksums, listed in its SHA256SUMS (the same
# release as YGGDRASIL_NG_RELEASE in YggMesh's scripts/common.sh).
ARG YGGDRASIL_NG_RELEASE=yggmesh-0.3.3-1
ARG TARGETARCH

RUN apt-get update \
    && apt-get install -y --no-install-recommends nftables python3 ca-certificates curl \
    && case "$TARGETARCH" in \
        amd64) sum=761cbc1856e575ee950cc469051d4d26817d0a06f84d081e155215b34ea303e4 ;; \
        arm64) sum=b3925c966494ac3beaefb0a2d78a1dd9fe56c8ee5fece39017208881d3fea1cd ;; \
        *) echo "No Yggdrasil-ng binary for $TARGETARCH" >&2; exit 1 ;; \
    esac \
    && curl -fsSL -o /usr/local/bin/yggdrasil \
        "https://github.com/ed-asriyan/Yggdrasil-ng/releases/download/${YGGDRASIL_NG_RELEASE}/yggdrasil-${TARGETARCH}" \
    && echo "$sum  /usr/local/bin/yggdrasil" | sha256sum -c - \
    && chmod 755 /usr/local/bin/yggdrasil \
    && apt-get purge -y curl \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

COPY exit.sh /usr/local/bin/exit.sh
COPY --chmod=755 controller.py /usr/local/bin/yggmesh-ctl

# The users, and the private key unless YGG_PRIV_KEY is set
VOLUME /data

ENTRYPOINT ["/bin/sh", "/usr/local/bin/exit.sh"]
