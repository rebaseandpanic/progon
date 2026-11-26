"""Images the server itself runs (the reclaim helper, the BuildKit daemon): pulled when absent from the host.

Such an image is a tag on the host that anyone may remove; the server pulls it again
(`docker pull --platform linux/amd64`, host registry credentials, bounded, no preparation
flock) and records `<event>`. A failed pull is refused with the caller's error code and
`details`: `image`, `reason` (classified from the pull's stderr, or `pull_timeout`,
`docker_unavailable`, `absent_after_pull`), `pull_error` and the bounded `stderr` when there is one.
"""

from . import grants, preparation
from .errors import ProgonError

PULL_SECONDS = 300


def ensure(ctx, grant, ref, code, what, event, timeout=PULL_SECONDS):
    """The image `ref` as `docker image inspect` shows it, pulled first when it is not on the host."""
    image = ctx.docker.image_inspect(ref)
    if image is not None:
        return image
    try:
        ctx.docker.pull(ref, preparation.PLATFORM, timeout)
    except ProgonError as exc:
        stderr = exc.details.get("stderr")
        if "timeout_seconds" in exc.details:
            reason = "pull_timeout"
        elif stderr is not None:
            reason = preparation.pull_reason(stderr.encode())
        else:
            reason = exc.code
        details = {"image": ref, "reason": reason, "pull_error": exc.message}
        if stderr is not None:
            details["stderr"] = stderr
        raise ProgonError(code, "%s is not present on the host and its pull failed" % what, details)
    image = ctx.docker.image_inspect(ref)
    if image is None:
        raise ProgonError(code, "%s is absent after a successful pull" % what,
                          {"image": ref, "reason": "absent_after_pull"})
    grants.record(ctx, grant, event, ref)
    return image
