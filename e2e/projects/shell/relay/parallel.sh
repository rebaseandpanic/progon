#!/bin/sh
# The mapped-port relay under a parallel load: a container of the run publishes a port, and the runner holds 200
# connections to `<gateway>:<mapped port>` open at once (the relay reset every one beyond 32 before), then each one
# is answered. A relay refusal would stop the run: the kind has broker_refusal = "fail".
set -u
here=$(dirname "$0")
count=200
name="2 - $count connections held open at once through the relay are all answered"
log=$(mktemp)

echo "1..2"
gateway="" port="" failed=""
if ! source=$(cat "$here/serve.py"); then
    failed="cannot read serve.py"
elif ! docker pull -q python:latest > "$log" 2>&1; then
    failed="docker pull python:latest failed"
elif ! docker run -d --name relay-server --network "$PROGON_NETWORK" -p 8000 python:latest \
        python3 -c "$source" > "$log" 2>&1; then
    failed="docker run failed"
elif ! gateway=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.Gateway}}{{end}}' relay-server 2> "$log"); then
    failed="docker inspect failed"
elif ! mapped=$(docker port relay-server 8000/tcp 2> "$log"); then
    failed="docker port failed"
else
    port=$(printf '%s\n' "$mapped" | head -n 1 | sed 's/.*://')
    [ -n "$gateway" ] && [ -n "$port" ] || failed="no gateway or port: gateway '$gateway' port '$port'"
fi
if [ -z "$failed" ]; then
    echo "e2e-relay: $gateway:$port"
    echo "ok 1 - the server's port is published and its gateway known"
    out=$(python3 "$here/hold.py" "$gateway" "$port" "$count" 2>&1)
    case "$out" in
        "opened $count answered $count"*) echo "ok $name" ;;
        *) echo "not ok $name"
            printf '%s\n' "$out" | sed 's/^/# /'
            docker logs --tail 20 relay-server 2>&1 | sed 's/^/# server: /' ;;
    esac
else
    echo "not ok 1 - the server's port is published and its gateway known"
    echo "# $failed"
    sed 's/^/# /' "$log"
    echo "not ok $name # the server is not up"
fi
docker rm -f relay-server > /dev/null 2>&1
rm -f "$log"
