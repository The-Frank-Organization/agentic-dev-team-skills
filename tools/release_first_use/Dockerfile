# Debian trixie. Base pull date: 2026-12-14.
FROM debian:trixie@sha256:3cda3ca472ce45507a5109c6a3907093e24d9ae67d55954c9a07a45665dafba2
RUN apt-get update \
    && apt-get install -y --no-install-recommends sudo git python3 openssh-client procps curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' git)" ge 2.47 \
    && python3 -c 'import sys; assert sys.version_info[:2] == (3, 13)' \
    && useradd --create-home --shell /bin/bash --groups sudo walker
ENV PYTHONDONTWRITEBYTECODE=1 LANG=C.UTF-8
ENV CLAUDE_VERSION=2.1.347
ENV CLAUDE_SHA256=4e4eea994ca6eb684ac161b897e1871aa286d900b57cd7a0a813c96cdc394fb9
ENV DISABLE_AUTOUPDATER=1
RUN curl -fsSL "https://downloads.claude.ai/claude-code-releases/$CLAUDE_VERSION/linux-x64/claude" -o /usr/local/bin/claude \
    && echo "$CLAUDE_SHA256  /usr/local/bin/claude" | sha256sum -c - \
    && chmod 0755 /usr/local/bin/claude \
    && version="$(runuser -u walker -- claude --version)" \
    && echo "$version" \
    && test "${version%% *}" = "$CLAUDE_VERSION"
WORKDIR /home/walker
# The disposable container receives a fresh password on stdin at launch.
# Only the unprivileged account runs the mounted walk.
ENTRYPOINT ["/bin/bash", "-ec", "read -r pw; printf 'walker:%s\\n' \"$pw\" | chpasswd; uid=$(stat -c %u /walk-out); test \"$uid\" -gt 0; if [ \"$(id -u walker)\" != \"$uid\" ]; then usermod -u \"$uid\" walker; fi; printf '%s\\n' \"$pw\" | runuser -u walker -- env HOME=/home/walker python3 -B /walk.py"]
