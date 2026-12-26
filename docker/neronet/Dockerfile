FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    DISPLAY=:99 \
    NERONET_UPDATE_CHECK=0

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl xz-utils gosu procps \
    xvfb fluxbox x11vnc novnc websockify \
    fonts-wqy-microhei dbus-x11 \
    libnss3 libatk1.0-0t64 libatk-bridge2.0-0t64 libcups2t64 libdrm2 \
    libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 \
    libgbm1 libasound2t64 libpango-1.0-0 libcairo2 libgtk-3-0t64 \
    libsecret-1-0 libvips42t64 \
    && rm -rf /var/lib/apt/lists/*

# Install verified local LinuxQQ, Node 24, and NeroNet 2.1.2
COPY vendor/linuxqq.deb /tmp/linuxqq.deb
RUN apt-get update && apt-get install -y --no-install-recommends /tmp/linuxqq.deb \
    && rm -f /tmp/linuxqq.deb \
    && rm -rf /var/lib/apt/lists/*

COPY vendor/node.tar.xz /tmp/node.tar.xz
COPY vendor/neronet.tar.gz /tmp/neronet.tar.gz
RUN mkdir -p /opt/node /opt/neronet \
    && tar -xJf /tmp/node.tar.xz -C /opt/node --strip-components=1 \
    && tar -xzf /tmp/neronet.tar.gz -C /opt/neronet --strip-components=1 \
    && rm -f /tmp/node.tar.xz /tmp/neronet.tar.gz \
    && chmod -R a+rX /opt/node /opt/neronet

# Create non-root user (UID 1000) required by NeroNet + LinuxQQ
RUN if id -u ubuntu >/dev/null 2>&1; then userdel -r ubuntu || true; fi \
    && groupadd -g 1000 fish || true \
    && useradd -m -u 1000 -g 1000 -s /bin/bash fish \
    && mkdir -p /home/fish/neronet /home/fish/.config/QQ /home/fish/run \
    && chown -R fish:fish /home/fish

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && chmod +x /usr/local/bin/entrypoint.sh

EXPOSE 5100 6080

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -fsS http://127.0.0.1:5100/status >/dev/null || exit 1

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
