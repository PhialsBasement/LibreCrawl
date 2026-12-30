#!/bin/sh
# Ensure /app/data is writable by the librecrawl user, then drop privileges.
#
# When ./data is bind-mounted from the host and doesn't exist yet, the Docker
# daemon creates it as root:root, so the non-root app can't create users.db.
set -e

DATA_DIR=/app/data

# The mount is caller-controlled and may be huge. Own the directory itself
# and these known paths only — never walk or recurse into the tree.
# -h: a symlink is retargeted by chowning the link, not whatever it points at.
if [ "$(id -u)" = "0" ]; then
    mkdir -p "$DATA_DIR"
    chown -h librecrawl:librecrawl "$DATA_DIR"
    for rel in users.db users.db-wal users.db-shm users.db-journal archives; do
        path="$DATA_DIR/$rel"
        if [ -L "$path" ] || [ -e "$path" ]; then
            chown -h librecrawl:librecrawl "$path"
        fi
    done
    export HOME=/home/librecrawl
    exec gosu librecrawl "$@"
fi

exec "$@"
