#!/bin/sh
# buildkit = true in a kind whose image is built from .progon/images/buildkit: `docker buildx build` of a small context
# goes to the run's own BuildKit daemon and exports what its RUN step wrote.
set -u
dir=$(mktemp -d)
mkdir -p "$dir/context"
printf 'FROM busybox:latest\nRUN echo e2e-buildkit > /built.txt\n' > "$dir/context/Dockerfile"
echo "1..2"
if out=$(docker buildx build --output "type=local,dest=$dir/out" "$dir/context" 2>&1); then
  echo "ok 1 - docker buildx build passes"
else
  echo "not ok 1 - docker buildx build passes"
  printf '%s\n' "$out" | tail -n 20 | sed 's/^/# /'
fi
got=$(cat "$dir/out/built.txt" 2>&1)
if [ "$got" = e2e-buildkit ]; then
  echo "ok 2 - the build's output holds the file its RUN step wrote"
else
  echo "not ok 2 - the build's output holds the file its RUN step wrote"
  echo "# got: $got"
fi
