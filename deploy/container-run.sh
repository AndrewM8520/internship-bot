#!/usr/bin/env bash
# Run one scheduled job the way its systemd unit would: with the unit's
# timeout, output appended (timestamped) to data/logs/<unit>.log, and a
# failure mail on non-zero exit. Called from deploy/crontab by supercronic.
#
#   deploy/container-run.sh <unit-name> <command...>
#   deploy/container-run.sh internship-ingest python3 run_ingest.py
#
# This is the container's equivalent of TimeoutStartSec=, StandardOutput=
# journal and OnFailure=internship-failure@%n.service, in one place. It has
# no container-only assumptions -- it runs from any checkout -- which is
# what lets it be exercised outside Docker.
set -uo pipefail

if [[ $# -lt 2 ]]; then
    echo "usage: $0 <unit-name> <command...>" >&2
    exit 2
fi

unit="$1"; shift
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
log_dir="$repo/data/logs"
log="$log_dir/$unit.log"

# The same TimeoutStartSec= as the units. A run that hangs on a slow IMAP or
# SMTP connection must not sit there until the next one is due.
# INTERNSHIP_RUN_TIMEOUT overrides it, so the timeout path can be tested
# without waiting twenty minutes.
case "$unit" in
    internship-digest) limit=45m ;;
    *)                 limit=20m ;;
esac
limit="${INTERNSHIP_RUN_TIMEOUT:-$limit}"

mkdir -p "$log_dir"
cd "$repo" || exit 1

# Tells the job itself where its logs are. The digest's "stale data" and
# "source is down" boxes print a how-to-look command, and without this they
# print `journalctl --user`, which does not exist here (src/digest.py).
export INTERNSHIP_LOG_DIR="$log_dir"

# Stamp every line without a subshell per line (bash's %(...)T is a builtin).
stamp() {
    local line
    while IFS= read -r line; do
        printf '%(%Y-%m-%dT%H:%M:%S%z)T %s\n' -1 "$line"
    done
}

# From here on everything the script and the job print goes through stamp
# and tee: to the log file and to stdout, which supercronic passes through to
# `docker logs`. Redirecting rather than piping keeps the job in this shell,
# so its exit status is $? and not a subshell's.
exec > >(stamp | tee -a "$log") 2>&1
writer=$!

echo "=== $unit start: $* (timeout $limit)"
# -k: if the job ignores TERM at the deadline, KILL it 30s later. timeout
# exits 124 on the deadline, which the failure mail then reports as such.
timeout -k 30s "$limit" "$@"
status=$?
echo "=== $unit exit $status"

if [[ "$status" -ne 0 ]]; then
    # The OnFailure= equivalent. Short timeout and never fatal: this runs
    # while something is already broken, and a notifier that fails inside a
    # failure handler adds a second failure and no more information.
    INTERNSHIP_LOG_FILE="$log" timeout 3m python3 tools/report_failure.py "$unit" \
        || echo "=== $unit failure notice exited $?"
fi

# Close our end so the writer sees EOF, then wait for it to flush the last
# lines before the exit status is returned to supercronic.
exec 1>&- 2>&-
wait "$writer" 2>/dev/null
exit "$status"
