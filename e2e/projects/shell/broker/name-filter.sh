#!/bin/sh
# The `name` filter of the volume, network and container lists through the broker matches the names the run gave, as
# Docker matches it: a regular expression found anywhere in the name, a container's also as `/name`.
set -u

number=0
found() { # name expected command...
    number=$((number + 1))
    title=$1 expected=$2
    shift 2
    got=$("$@" 2>&1 | sort | tr '\n' ' ')
    if [ "$got" = "$expected" ]; then
        echo "ok $number - $title"
    else
        echo "not ok $number - $title"
        echo "# expected: $expected"
        printf '# got: %s\n' "$got"
    fi
}

volumes() { docker volume ls --format '{{.Name}}' --filter "name=$1"; }
networks() { docker network ls --format '{{.Name}}' --filter "name=$1"; }
containers() { docker ps -a --format '{{.Names}}' --filter "name=$1"; }

echo "1..12"
docker pull -q alpine:latest > /dev/null
for name in e2ename e2ename-old my-e2ename; do
    docker volume create "$name" > /dev/null
    docker create --cpus 0.25 --memory 64m --name "$name" alpine:latest true > /dev/null
done
docker network create e2ename > /dev/null

found "volumes: ^name\$ finds the one volume" "e2ename " volumes '^e2ename$'
found "volumes: ^name finds what starts with it" "e2ename e2ename-old " volumes '^e2ename'
found "volumes: name\$ finds what ends with it" "e2ename my-e2ename " volumes 'e2ename$'
found "volumes: a substring finds all" "e2ename e2ename-old my-e2ename " volumes 'e2ename'
found "volumes: an anchor in a group" "e2ename my-e2ename " volumes '(^|-)e2ename$'
found "volumes: quoted text" "e2ename-old " volumes '^\Qe2ename-\E'
found "volumes: text of the hidden prefix finds none" "" volumes '^pg-'
found "networks: ^name\$ finds the one network" "e2ename " networks '^e2ename$'
found "networks: the name in \$PROGON_NETWORK is found" "net " networks "^$PROGON_NETWORK\$"
found "containers: ^name\$ finds the one container" "e2ename " containers '^e2ename$'
found "containers: ^/name\$ finds it too" "e2ename " containers '^/e2ename$'
found "containers: ^/?name finds what starts with it" "e2ename e2ename-old " containers '^/?e2ename'

docker rm e2ename e2ename-old my-e2ename > /dev/null
docker volume rm e2ename e2ename-old my-e2ename > /dev/null
docker network rm e2ename > /dev/null
