#!/bin/sh
# Send a burst larger than the relay's requested kernel backlog to one published port, then check every reply.
# A relay refusal stops the run: the kind has broker_refusal = "fail".
set -u
here=$(dirname "$0")
count=320
name="2 - a burst of $count connections to one mapped port is answered"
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
        "opened $count answered $count"*) echo "ok $name"
            printf '%s\n' "$out" | sed -e '1s/^/# /' ;;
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
