#!/bin/sh
# The mapped-port relay under a parallel load: a container of the run publishes a port, and the runner holds 200
# connections to `<gateway>:<mapped port>` open at once (the relay reset every one beyond 32 before), then each one
# is answered. A relay refusal would stop the run: the kind has broker_refusal = "fail".
set -u
here=$(dirname "$0")
count=200
name="2 - $count connections held open at once through the relay are all answered"

echo "1..2"
setup() { # the server container, its gateway and mapped port; the first failed step on stdout
    docker pull -q python:latest > /dev/null 2>&1 || { echo "docker pull python:latest failed"; return 1; }
    docker run -d --name relay-server --network "$PROGON_NETWORK" -p 8000 python:latest \
        python3 -c "$(cat "$here/serve.py")" > /dev/null 2>&1 || { echo "docker run failed"; return 1; }
    gateway=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.Gateway}}{{end}}' relay-server) \
        || { echo "docker inspect failed"; return 1; }
    mapped=$(docker port relay-server 8000/tcp) || { echo "docker port failed"; return 1; }
    port=$(printf '%s\n' "$mapped" | head -n 1 | sed 's/.*://')
    [ -n "$gateway" ] && [ -n "$port" ] || { echo "gateway '$gateway' port '$port'"; return 1; }
}
gateway="" port=""
if failed=$(setup); then
    gateway=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.Gateway}}{{end}}' relay-server)
    port=$(docker port relay-server 8000/tcp | head -n 1 | sed 's/.*://')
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
    printf '%s\n' "$failed" | sed 's/^/# /'
    echo "not ok $name # the server is not up"
fi
docker rm -f relay-server > /dev/null 2>&1
