#!/bin/sh
# The mapped-port relay under a parallel load: a container of the run publishes a port, and the runner holds 200
# connections to `<gateway>:<mapped port>` open at once (the relay reset every one beyond 32 before), then each one
# is answered. A relay refusal would stop the run: the kind has broker_refusal = "fail".
set -u
here=$(dirname "$0")
count=200

echo "1..2"
docker pull -q python:latest > /dev/null
docker run -d --name relay-server --network "$PROGON_NETWORK" -p 8000 python:latest \
    python3 -c "$(cat "$here/serve.py")" > /dev/null
gateway=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.Gateway}}{{end}}' relay-server)
port=$(docker port relay-server 8000/tcp | head -n 1 | sed 's/.*://')
echo "e2e-relay: $gateway:$port"
if [ -n "$gateway" ] && [ -n "$port" ]; then
    echo "ok 1 - the server's port is published and its gateway known"
else
    echo "not ok 1 - the server's port is published and its gateway known"
    echo "# gateway '$gateway' port '$port'"
fi

out=$(python3 "$here/hold.py" "$gateway" "$port" "$count" 2>&1)
case "$out" in
    "opened $count answered $count"*) echo "ok 2 - $count connections held open at once through the relay are all answered" ;;
    *) echo "not ok 2 - $count connections held open at once through the relay are all answered"
        printf '%s\n' "$out" | sed 's/^/# /' ;;
esac
docker rm -f relay-server > /dev/null
