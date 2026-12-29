#!/bin/sh
set -eu

local_name="$(hostname)"
if ! awk -v host="$local_name" '
    $1 == "127.0.0.1" {
        for (i = 2; i <= NF; i++) if ($i == host) present = 1
    }
    END { exit !present }
' /etc/hosts; then
    printf '127.0.0.1 %s\n' "$local_name" >> /etc/hosts
fi

chown rabbitmq:rabbitmq /var/lib/rabbitmq
exec su-exec rabbitmq /usr/local/bin/docker-entrypoint.sh "$@"
