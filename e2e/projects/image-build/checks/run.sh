#!/bin/sh
# The run of the image of .progon/images/run: its ENTRYPOINT never runs its arguments and its HEALTHCHECK is disabled
# in the runner; its VOLUME /data holds the image's file and its VOLUME /work/repo/vol hides no file of
# the repository; PATH has the broker's tools first, then the profile's own directory and the one a prepare step
# named through $PROGON_ENV, whose tool runs a container through the broker.
set -u

# check <number> <name> <command...>: a TAP point, ok when the command succeeds, else its output as diagnostics
check() {
  number=$1
  name=$2
  shift 2
  if out=$("$@" 2>&1); then
    echo "ok $number - $name"
  else
    echo "not ok $number - $name"
    printf '%s\n' "$out" | sed 's/^/# /'
  fi
}

# same <expected> <command...>: the command succeeds and its stdout is exactly the expected text; its stderr is only
# shown when it does not
same() {
  expected=$1
  shift
  errors=$(mktemp)
  got=$("$@" 2>"$errors")
  status=$?
  if [ "$status" -ne 0 ] || [ "$got" != "$expected" ]; then
    echo "$*: exit $status, expected '$expected' on stdout, got '$got'; stderr:"
    cat "$errors"
    return 1
  fi
}

# through_broker: busybox is pulled through the broker first, a step of its own (the grant sees only the images it
# pulled, and a `docker run` that pulls by itself writes the pull to stderr), then the tool runs a container of it
through_broker() {
  pulled=$(docker pull busybox:latest 2>&1) || { echo "docker pull busybox:latest failed:"; echo "$pulled"; return 1; }
  same e2e-through-the-broker e2e-env-tool
}

absent() {
  [ ! -e "$1" ] || { echo "$1 is there: $(cat "$1")"; return 1; }
}

healthcheck_disabled() {
  runner=$(docker container ls --quiet --filter label=progon.role=run) || return 1
  case "$runner" in
    ''|*[!0123456789abcdef]*) echo "expected one running test container, got: $runner"; return 1 ;;
  esac
  same '["NONE"]' docker container inspect --format '{{json .Config.Healthcheck.Test}}' "$runner"
}

first_path() {
  echo "${PATH%%:*}"
}

broker_docker() {
  case $(command -v docker) in
    /work/.progon-tools/*) return 0 ;;
  esac
  echo "docker is $(command -v docker), not the broker's"
  return 1
}

echo "1..8"
check 1 "the image's ENTRYPOINT did not run" absent /tmp/e2e-entrypoint-ran
check 2 "the runner disables the image's HEALTHCHECK" healthcheck_disabled
check 3 "VOLUME /data holds the image's file" same "from the image" cat /data/image.txt
check 4 "VOLUME /work/repo/vol hides no file of the repository" same "from the repository" cat /work/repo/vol/repo.txt
check 5 "the broker's tools come first in PATH" same /work/.progon-tools first_path
check 6 "the profile's PATH directory is searched" same "e2e-profile-tool ok" e2e-profile-tool
check 7 "the tool of the directory named through \$PROGON_ENV runs a container through the broker" through_broker
check 8 "docker is the broker's" broker_docker
