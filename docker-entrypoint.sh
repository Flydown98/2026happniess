#!/bin/sh
set -eu

if [ "$(id -u)" -eq 0 ]; then
    # A platform-mounted volume replaces the directory owned by the app in the image.
    chown 10001:10001 /app/data
    exec setpriv --reuid=10001 --regid=10001 --clear-groups --no-new-privs "$@"
fi

exec "$@"
