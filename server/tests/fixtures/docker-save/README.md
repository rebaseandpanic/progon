# Docker image save fixtures

`tagged.tar.gz` and `by-id.tar.gz` come from `docker image save` of the same
one-file scratch image on Docker Engine 29.9.1 with the containerd image store.
The first archive was requested by tag and the second by image ID. The
fixtures retain the daemon's index and manifest shapes, member order and layer.
The tag, build timestamps, build history and labels are normalized, and the
affected content digests and sizes are updated. The archives have no
`repositories` member.
