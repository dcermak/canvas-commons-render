FROM registry.opensuse.org/opensuse/bci/nodejs:24
WORKDIR /opt/renderer
RUN zypper -n in --no-recommends chromium ffmpeg dejavu-fonts liberation-fonts \
    && zypper clean -a
ENV PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
COPY renderer/package*.json ./
# First build resolves transitive dependencies if no reviewed lock is present.
# Generate and retain package-lock.json before installing the image for agent use.
RUN if test -f package-lock.json; then npm ci --ignore-scripts --no-audit --no-fund; \
    else npm install --ignore-scripts --no-audit --no-fund; fi \
    && npm cache clean --force
COPY renderer/render.mjs renderer/entrypoint.sh ./
RUN printf 'render:x:10001:10001:Render user:/tmp:/bin/sh\n' >> /etc/passwd \
    && printf 'render:x:10001:\n' >> /etc/group \
    && chmod 0555 entrypoint.sh && test -x /usr/bin/chromium && command -v ffmpeg
ENV HOME=/tmp XDG_CACHE_HOME=/tmp/cache XDG_CONFIG_HOME=/tmp/config
USER 10001:10001
ENTRYPOINT ["/opt/renderer/entrypoint.sh"]
