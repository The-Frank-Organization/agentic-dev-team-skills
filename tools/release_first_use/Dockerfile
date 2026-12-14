# Debian trixie. Base pull date: 2026-12-14.
FROM debian:trixie@sha256:3cda3ca472ce45507a5109c6a3907093e24d9ae67d55954c9a07a45665dafba2
RUN apt-get update \
    && apt-get install -y --no-install-recommends sudo git python3 openssh-client procps \
    && rm -rf /var/lib/apt/lists/* \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' git)" ge 2.47 \
    && python3 -c 'import sys; assert sys.version_info[:2] == (3, 13)' \
    && useradd --create-home --shell /bin/bash --groups sudo walker
ENV PYTHONDONTWRITEBYTECODE=1 LANG=C.UTF-8
WORKDIR /home/walker
# The disposable container receives a fresh password on stdin at launch.
# Only the unprivileged account runs the mounted walk.
ENTRYPOINT ["/bin/bash", "-ec", "read -r pw; printf 'walker:%s\\n' \"$pw\" | chpasswd; uid=$(stat -c %u /walk-out); test \"$uid\" -gt 0; if [ \"$(id -u walker)\" != \"$uid\" ]; then usermod -u \"$uid\" walker; fi; printf '%s\\n' \"$pw\" | runuser -u walker -- env HOME=/home/walker python3 -B /walk.py"]
