#!/bin/sh
# A container the run creates through the broker shows its image as the create named it, as Docker shows it:
# `Config.Image` of inspect and `Image` of the list; a compose stack started twice keeps its container.
set -u
dir=$(mktemp -d)

point() { # number name output expected
    if [ "$3" = "$4" ]; then
        echo "ok $1 - $2"
    else
        echo "not ok $1 - $2"
        echo "# expected: $4"
        printf '%s\n' "$3" | sed 's/^/# got: /'
    fi
}

echo "1..4"
docker pull -q alpine:latest > /dev/null
id=$(docker image inspect -f '{{.Id}}' alpine:latest)
digest=$(docker image inspect -f '{{range .RepoDigests}}{{println .}}{{end}}' alpine:latest | sed -n 's/^[^@]*@//p' | head -n 1)
ref="alpine:latest@$digest"
echo "e2e-image-ref: $ref ($id)"

docker create --name ref-pinned "$ref" true > /dev/null
point 1 "inspect shows the tag@digest the create gave" "$(docker inspect -f '{{.Config.Image}}' ref-pinned 2>&1)" "$ref"
point 2 "the list shows the tag@digest the create gave" \
    "$(docker ps -a --no-trunc --filter name=ref-pinned --format '{{.Image}}' 2>&1)" "$ref"
docker rm ref-pinned > /dev/null

docker create --name ref-id "$id" true > /dev/null
point 3 "a container created by the image id shows the id" "$(docker inspect -f '{{.Config.Image}}' ref-id 2>&1)" "$id"
docker rm ref-id > /dev/null

cat > "$dir/compose.yaml" <<EOF
services:
  app:
    image: "$ref"
    command: ["sleep", "300"]
networks:
  default:
    name: "\${PROGON_NETWORK}"
    external: true
EOF
ups=""
for n in 1 2; do
    if docker compose -p e2eref -f "$dir/compose.yaml" up -d > "$dir/up$n.log" 2>&1; then
        ups="$ups $(docker compose -p e2eref -f "$dir/compose.yaml" ps -q app)"
    else
        ups="$ups (up $n failed: $(tail -n 3 "$dir/up$n.log" | tr '\n' ' '))"
    fi
done
set -- $ups
if [ $# -eq 2 ] && [ -n "$1" ]; then
    point 4 "compose up a second time succeeds and keeps the container" "$2" "$1"
else
    echo "not ok 4 - compose up a second time succeeds and keeps the container"
    echo "# got:$ups"
fi
docker compose -p e2eref -f "$dir/compose.yaml" down -t 1 > /dev/null 2>&1
