# internship-bot as a container: the scheduler half of deploy/ for a host
# that runs Docker (the TrueNAS box) instead of systemd user timers.
#
#   docker build -t internship-bot:local .
#
# The image carries the runtime only -- Python, the pip dependencies, tzdata
# and supercronic. The source is NOT copied in: the checkout is bind-mounted
# at /app at runtime, so a `git pull` on the host updates the code with no
# rebuild. Rebuild only when requirements.txt changes.
#
# docs/design-notes.md "Running on the NAS" has the run command and the one-host rule.
FROM python:3.12-slim

# Pinned. The release page publishes SHA1 only; this SHA256 was computed from
# a download that matched the published SHA1
# (e63c11a9726b775a6a11801e81af4f3fb926aa68), 2026-09-26. Bump both together.
ARG SUPERCRONIC_VERSION=v0.2.49
ARG SUPERCRONIC_SHA256=a53ae236602c7338aba3fbaff40bda6300eae3b9fedb8261eb06cfe3724430c1

# Every date in this system is Sydney-local by design ("closes in 3 days",
# the `since` watermark, first_seen) -- the same Environment=TZ the units
# set. supercronic reads TZ, so deploy/crontab is in Sydney time too.
ENV TZ=Australia/Sydney \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL -o /usr/local/bin/supercronic \
      "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-amd64" \
 && echo "${SUPERCRONIC_SHA256}  /usr/local/bin/supercronic" | sha256sum -c - \
 && chmod +x /usr/local/bin/supercronic

# Only requirements.txt enters the build context (see .dockerignore); the
# rest of the tree arrives by bind mount.
COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt && rm /tmp/requirements.txt

WORKDIR /app

# -passthrough-logs: job output goes to stdout as-is rather than being wrapped
# in supercronic's own log lines. container-run.sh already stamps each line
# and appends it to data/logs/<unit>.log, so `docker logs` and the file agree.
CMD ["supercronic", "-passthrough-logs", "/app/deploy/crontab"]
