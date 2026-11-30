#!/bin/sh
# `docker rmi <id>` of the run's own images through the broker, answered as Docker answers an unforced removal by id.
# None of these is a broker refusal: the kind has broker_refusal = "fail", which would stop the run.
set -u
dir=$(mktemp -d)
n=0

build() { # tag... ; a FROM scratch image of its own content, its id on stdout
    n=$((n + 1))
    echo "e2e-rmi $$ $n" > "$dir/f"
    printf 'FROM scratch\nCOPY f /f\n' > "$dir/Dockerfile"
    args=""
    for tag in "$@"; do args="$args -t $tag"; done
    # shellcheck disable=SC2086
    docker build $args "$dir" > "$dir/build.log" 2>&1 || { cat "$dir/build.log" >&2; return 1; }
    docker image inspect -f '{{.Id}}' "$1"
}

point() { # number name output pattern
    case "$3" in
        *$4*) echo "ok $1 - $2" ;;
        *) echo "not ok $1 - $2"; printf '%s\n' "$3" | sed 's/^/# /' ;;
    esac
}

echo "1..5"

id=$(build rmi-one:1)
point 1 "rmi by id untags the run's name and deletes the image" "$(docker rmi "$id" 2>&1)" \
    "Untagged: rmi-one:1*Deleted: $id"

id=$(build rmi-short:1)
short=$(echo "$id" | sed 's/^sha256://' | cut -c1-12)
point 2 "rmi by short id does the same" "$(docker rmi "$short" 2>&1)" "Untagged: rmi-short:1*Deleted: $id"

id=$(build rmi-a:1 rmi-b:1)
point 3 "rmi by id of an image under two names is Docker's conflict" "$(docker rmi "$id" 2>&1; \
    docker image inspect -f 'still {{.Id}}' rmi-a:1 rmi-b:1 2>&1)" \
    "image is referenced in multiple repositories*still $id*still $id"
docker rmi rmi-a:1 rmi-b:1 > /dev/null

id=$(build rmi-used:1)
docker create --name rmi-used rmi-used:1 /f > /dev/null
by_name=$(docker rmi rmi-used:1 2>&1)
case "$by_name" in
    *pg-*) echo "not ok 4 - rmi of the run's name of an image a container uses names it as the run did"
        printf '%s\n' "$by_name" | sed 's/^/# /' ;;
    *) point 4 "rmi of the run's name of an image a container uses names it as the run did" "$by_name" \
        "unable to delete rmi-used:1 (must be forced) - container * is using its referenced image" ;;
esac
point 5 "rmi by id of an image a container uses is Docker's conflict, then goes once it is free" \
    "$(docker rmi "$id" 2>&1; docker rm rmi-used > /dev/null; docker rmi "$id" 2>&1)" \
    "image is being used by stopped container*Untagged: rmi-used:1*Deleted: $id"
