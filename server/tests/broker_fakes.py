"""Doubles for the broker tests: an in-memory Docker Engine API, a fake native preparation side, a grant root."""

import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import socket
import tempfile
import threading
import urllib.parse
from pathlib import Path

from progon_server import dockerfile, store
from progon_server.broker.docker_api import DockerClient

GID = "0123456789abcdef0123456789abcdef"
OWNER = "alice"
PREFIX = "pg-0123456789ab-"
RUNNER_IMAGE = "python:3.12.16-bookworm"
MIB = 1024 * 1024


def image_id(char):
    return "sha256:" + char * 64


def make_root(cpu=2.0, memory_mib=2048, disk_mib=1024, state="running", containers=(), spec=None, run_container=None):
    root = Path(tempfile.mkdtemp(prefix="progon-broker-test-")).resolve()
    from tests.support import SERVER_TOML
    # image_check_seconds: the default, 3600; the image store (the disk ledger) inside the temporary root
    (root / "server.toml").write_text("image_store = %s\n%s" % (json.dumps(str(root / "image-store")), SERVER_TOML))
    (root / "state" / "grants").mkdir(parents=True)
    for name in ("repo", "results", "home"):
        (root / "runs" / GID / name).mkdir(parents=True)
    store.make_private_dirs(root / "proxies" / GID)
    write_grant(root, cpu=cpu, memory_mib=memory_mib, disk_mib=disk_mib, state=state, containers=containers,
                spec=spec, run_container=run_container)
    return root


def write_grant(root, *, cpu=2.0, memory_mib=2048, disk_mib=1024, state="running", containers=(), spec=None,
                run_container=None, gid=GID):
    record = {"grant_id": gid, "owner": OWNER, "cpu": cpu, "memory_mib": memory_mib, "disk_mib": disk_mib,
              "task": "unit", "request_key_hash": "0" * 64, "created_at": "2026-11-16T00:00:00Z", "token_hash": "0" * 64, "project": "demo",
              "request_fingerprint": "0" * 64, "activation_deadline": None, "state": state, "containers": list(containers), "run_container": run_container,
              "workdir": str(Path(root) / "runs" / gid),
              "spec": spec if spec is not None else {"image": RUNNER_IMAGE}}
    (Path(root) / "state" / "grants" / f"{gid}.json").write_text(json.dumps(record))
    return record


def remove_root(root):
    shutil.rmtree(root, ignore_errors=True)


def own_labels():
    return {"progon.grant": GID, "progon.owner": OWNER}


def foreign_labels():
    return {"progon.grant": "f" * 32, "progon.owner": "mallory"}


# The daemon's base capability set (moby daemon/pkg/oci/caps/defaults.go, `DefaultCapabilities`).
DAEMON_DEFAULT_CAPS = ("CHOWN", "DAC_OVERRIDE", "FSETID", "FOWNER", "MKNOD", "NET_RAW", "SETGID", "SETUID", "SETFCAP",
                       "SETPCAP", "NET_BIND_SERVICE", "SYS_CHROOT", "KILL", "AUDIT_WRITE")


def go_clean(path):
    """Go's `path.Clean` for an absolute path, as the daemon cleans a mount's Destination."""
    return "/" + posixpath.normpath(path).lstrip("/")


def effective_caps(host_config):
    """The capabilities the daemon gives a container (moby `caps.TweakCapabilities`, not privileged): CapDrop
    ALL leaves CapAdd only; else the default set minus CapDrop, plus CapAdd."""
    def names(values):
        return {value.upper().removeprefix("CAP_") for value in values or []}

    drop, add = names(host_config.get("CapDrop")), names(host_config.get("CapAdd"))
    if "ALL" in drop:
        return add
    return (set(DAEMON_DEFAULT_CAPS) - drop) | add


class FakeDocker(DockerClient):
    """In-memory Docker Engine API with just the routes the broker uses. Records every request."""

    def __init__(self):
        super().__init__("/nonexistent/docker.sock")
        self.requests = []
        self.containers = {}
        self.images = {}
        self.networks = {}
        self.volumes = {}
        self.execs = {}
        # True: a removal that takes the image's last name answers only `Untagged`, though the image is gone (as Moby's
        # source reads for a removal by name on the containerd store; Docker 29.9.1 on a VM answered `Deleted` too).
        self.untag_answers_only = False
        self.before_image_delete = None  # callable run as an image removal reaches the daemon
        # callable(archive) -> (connection, response): how the daemon answers a save of that whole archive instead of
        # sending it whole (one cut short, broken, or held open)
        self.save_answer = None
        self.info = {"ID": "HOST-ID", "Name": "vm1.internal", "DockerRootDir": "/var/lib/docker",
                     "Labels": ["site=secret"], "NCPU": 64, "MemTotal": 512 * 1024**3, "Containers": 99,
                     "Images": 500, "ServerVersion": "27.1.1", "OSType": "linux", "Architecture": "x86_64",
                     "RegistryConfig": {"Mirrors": ["https://mirror.internal"]}, "HttpProxy": "http://proxy:3128"}
        self.api_version = "1.47"
        self.config_blobs = {}  # image id -> its config blob, for an image whose id is that blob's digest
        self.add_image(RUNNER_IMAGE, "a")
        self._counter = 0

    # -------------------------------------------------------- seeding

    def _new_id(self):
        self._counter += 1
        return format(self._counter, "064x")

    def add_image(self, ref, char, os_name="linux", architecture="amd64"):
        image = {"Id": image_id(char), "RepoTags": [ref], "Os": os_name, "Architecture": architecture,
                 "Config": {"User": "", "ExposedPorts": {}, "Volumes": None}}
        self.images[ref] = image
        return image

    def add_config_image(self, ref, config):
        """An image named by the digest of its config blob, as a daemon names an image: `config` its `Config`."""
        blob = json.dumps({"architecture": "amd64", "os": "linux", "config": config,
                           "rootfs": {"type": "layers", "diff_ids": []}}, sort_keys=True).encode()
        iid = "sha256:" + hashlib.sha256(blob).hexdigest()
        self.config_blobs[iid] = blob
        image = {"Id": iid, "RepoTags": [ref], "Os": "linux", "Architecture": "amd64", "Config": config}
        self.images[ref] = image
        return image

    def config_blob(self, image):
        return self.config_blobs.get(image["Id"]) or json.dumps(
            {"architecture": image.get("Architecture", "amd64"), "os": image.get("Os", "linux"),
             "config": image.get("Config") or {},
             "rootfs": {"type": "layers", "diff_ids": []}}, sort_keys=True).encode()

    def add_container(self, name, labels, state="running", cpu=1.0, memory=256 * MIB, image=RUNNER_IMAGE,
                      networks=None, ports=None):
        cid = self._new_id()
        self.containers[cid] = {
            "Id": cid, "Name": "/" + name, "Image": self.images[image]["Id"],
            "Config": {"Labels": dict(labels), "User": "", "Image": image},
            "HostConfig": {"NanoCpus": int(cpu * 1e9), "Memory": memory, "NetworkMode": "default"},
            "State": {"Status": state, "Running": state == "running", "Paused": state == "paused"},
            "NetworkSettings": {"Networks": networks or {}, "Ports": ports or {}},
        }
        return cid

    def add_network(self, name, labels, subnet="172.30.0.0/24", gateway="172.30.0.1"):
        nid = self._new_id()
        self.networks[nid] = {"Id": nid, "Name": name, "Driver": "bridge", "Labels": dict(labels),
                              "IPAM": {"Config": [{"Subnet": subnet, "Gateway": gateway}]}, "Containers": {}}
        return nid

    # -------------------------------------------------------- lookups

    def _container(self, ref):
        for container in self.containers.values():
            if ref in (container["Id"], container["Name"].lstrip("/")) or (
                    len(ref) >= 12 and container["Id"].startswith(ref)):
                return container
        return None

    def _image(self, ref):
        """The image a reference names, as the daemon resolves it: a tag (a key), its id, its id without `sha256:` or
        a unique prefix of that, or `name[:tag]@sha256:...` by the image's RepoDigests."""
        if ref in self.images:
            return self.images[ref]
        if "@" not in ref and ":" not in ref.rsplit("/", 1)[-1] and ref + ":latest" in self.images:
            return self.images[ref + ":latest"]  # a name without a tag is its `latest`, before any id
        for image in self.images.values():
            if ref == image["Id"]:
                return image
        if "@" in ref:
            name, _, digest = ref.partition("@")
            if ":" in name.rsplit("/", 1)[-1]:
                name = name.rsplit(":", 1)[0]
            return next((image for image in self.images.values()
                         if f"{name}@{digest}" in (image.get("RepoDigests") or ())), None)
        if re.fullmatch(r"[0-9a-f]{4,64}", ref):  # a shorter one is a name to the daemon (`1a:latest`)
            found = {image["Id"]: image for image in self.images.values() if image["Id"][7:].startswith(ref)}
            return next(iter(found.values())) if len(found) == 1 else None
        return None

    def _tags(self, iid):
        """Every tag of the image `iid`, as RepoTags reports them (a `<untagged...>` key is no tag)."""
        return [ref for ref, image in self.images.items() if image["Id"] == iid and not ref.startswith("<untagged")]

    def _shown_image(self, image):
        """The image as inspect and the list give it: RepoTags every tag of it, RepoDigests also `<repo>@<digest>` of
        each tag's repository, as the containerd image store reports a local image (the digest here its id)."""
        tags = self._tags(image["Id"])
        digests = list(image.get("RepoDigests") or [])
        for tag in tags:
            repo = tag.rsplit(":", 1)[0] if ":" in tag.rsplit("/", 1)[-1] else tag
            if not any(digest.startswith(repo + "@") for digest in digests):
                digests.append(f"{repo}@{image['Id']}")
        return dict(json.loads(json.dumps(image)), RepoTags=tags, RepoDigests=digests)

    def _delete_image(self, ref):
        """DELETE /images/{ref} as Docker 29 answers it unforced (the answers taken from a real daemon): a tag is
        untagged, an id removes its one tag; an image of several tags by id, or one a container uses, is a conflict."""
        if self.before_image_delete:
            self.before_image_delete()  # something else happening while the removal is on its way
        image = self._image(ref)
        if image is None:
            return 404, {"message": f"No such image: {ref}"}
        iid = image["Id"]
        tags = self._tags(iid)
        users = [c for c in self.containers.values() if c["Image"] == iid]
        by_name = ref in tags
        if not by_name and len(tags) > 1:
            return 409, {"message": f"conflict: unable to delete {iid[7:19]} (must be forced) - image is referenced in "
                                    "multiple repositories"}
        if users and (not by_name or len(tags) == 1):
            running = [c for c in users if c["State"]["Running"]]
            if by_name:
                return 409, {"message": f"conflict: unable to delete {ref} (must be forced) - container "
                                        f"{(running or users)[0]['Id'][:12]} is using its referenced image {iid[7:19]}"}
            kind, hard = ("running", "cannot") if running else ("stopped", "must")
            return 409, {"message": f"conflict: unable to delete {iid[7:19]} ({hard} be forced) - image is being used "
                                    f"by {kind} container {(running or users)[0]['Id'][:12]}"}
        answer = []
        for tag in [ref] if by_name else tags:
            del self.images[tag]
            answer.append({"Untagged": tag})
        if not self._tags(iid):
            for key in [key for key, value in self.images.items() if value["Id"] == iid]:
                del self.images[key]
            if not self.untag_answers_only:
                answer.append({"Deleted": iid})
        return 200, answer

    def _network(self, ref):
        for network in self.networks.values():
            if ref in (network["Id"], network["Name"]):
                return network
        return None

    @staticmethod
    def _label_filter(query):
        filters = json.loads(query.get("filters", ["{}"])[0] or "{}")
        selectors = filters.get("label", [])
        # `key=value` matches that value, a bare `key` any value of it (as Docker's label filter does)
        return lambda labels: all(
            (labels or {}).get(s.partition("=")[0]) == s.partition("=")[2] if "=" in s else s in (labels or {})
            for s in selectors)

    @staticmethod
    def _name_filter(query):
        """Docker's `name` filter: any pattern found anywhere in any of the object's names; a malformed one finds
        nothing."""
        patterns = json.loads(query.get("filters", ["{}"])[0] or "{}").get("name")

        def found(pattern, name):
            try:
                return re.search(pattern, name) is not None
            except re.error:
                return False

        return lambda *names: not patterns or any(found(p, name) for p in patterns for name in names)

    def summary(self, container):
        return {"Id": container["Id"], "Names": [container["Name"]], "Labels": container["Config"]["Labels"],
                "Image": container["Config"]["Image"],
                "State": container["State"]["Status"], "ImageID": container["Image"],
                "Ports": [{"PublicPort": int(b["HostPort"]), "Type": port.split("/")[1]}
                          for port, bindings in (container["NetworkSettings"].get("Ports") or {}).items()
                          for b in bindings or [] if b.get("HostPort")],
                "HostConfig": {"NetworkMode": container["HostConfig"].get("NetworkMode")},
                "NetworkSettings": {"Networks": container["NetworkSettings"]["Networks"]},
                "Mounts": container.get("Mounts") or []}

    # -------------------------------------------------------- API

    def call(self, method, path, body=None, *, raw=None, content_type="application/json", timeout=None):
        self.requests.append((method, path, body))
        parsed = urllib.parse.urlsplit(path)
        route = re.sub(r"^/v[0-9.]+", "", parsed.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        route = urllib.parse.unquote(route)
        missing = (404, {"message": "No such object"})

        if method == "GET" and route == "/info":
            return 200, dict(self.info)
        if method == "GET" and route == "/version":
            return 200, {"Version": self.info["ServerVersion"], "ApiVersion": self.api_version}
        if method == "GET" and route == "/containers/json":
            selected = self._label_filter(query)
            named = self._name_filter(query)
            include_all = query.get("all", ["0"])[0] in ("1", "true")
            return 200, [self.summary(c) for c in self.containers.values()
                         if selected(c["Config"]["Labels"]) and named(c["Name"], c["Name"].removeprefix("/"))
                         and (include_all or c["State"]["Running"])]
        if method == "POST" and route == "/containers/create":
            if self._image(body.get("Image", "")) is None:
                return 404, {"message": "No such image"}
            name = query.get("name", [""])[0]
            if self._container(name):
                return 409, {"message": "Conflict. The container name is already in use"}
            cid = self._new_id()
            self.containers[cid] = {
                "Id": cid, "Name": "/" + name, "Image": self._image(body["Image"])["Id"], "Created": body,
                "Config": {"Labels": body.get("Labels") or {}, "User": body.get("User", ""), "Image": body["Image"]},
                "HostConfig": self._stored_host_config(body.get("HostConfig") or {}),
                "State": {"Status": "created", "Running": False, "Paused": False},
                "NetworkSettings": {"Networks": {}, "Ports": {}},
                # Like the daemon: the mounts of HostConfig.Mounts, a bind under its host path, a volume under its
                # name and its mountpoint.
                "Mounts": [self._mount_point(m) for m in (body.get("HostConfig") or {}).get("Mounts") or []],
            }
            return 201, {"Id": cid, "Warnings": []}
        match = re.fullmatch(r"/containers/([^/]+)(/[a-z]+)?", route)
        if match:
            container = self._container(match.group(1))
            if container is None:
                return missing
            tail = match.group(2) or ""
            if method == "GET" and tail == "/json":
                return 200, json.loads(json.dumps(container))
            if method == "POST" and tail in ("/start", "/restart"):
                refused = self._subpath_refusal(container)
                if refused:
                    return 400, {"message": refused}
                container["State"] = {"Status": "running", "Running": True, "Paused": False}
                return 204, None
            if method == "POST" and tail in ("/stop", "/kill"):
                container["State"] = {"Status": "exited", "Running": False, "Paused": False}
                return 204, None
            if method == "DELETE" and tail == "":
                del self.containers[container["Id"]]
                return 204, None
            if method == "POST" and tail == "/exec":
                exec_id = self._new_id()
                self.execs[exec_id] = {"ID": exec_id, "ContainerID": container["Id"]}
                return 201, {"Id": exec_id}
            if method == "POST" and tail == "/rename":
                container["Name"] = "/" + query["name"][0]
                return 204, None
        match = re.fullmatch(r"/exec/([^/]+)/json", route)
        if match and method == "GET":
            return (200, self.execs[match.group(1)]) if match.group(1) in self.execs else missing
        if method == "GET" and route == "/images/json":
            return 200, [self._shown_image(image) for image in {i["Id"]: i for i in self.images.values()}.values()]
        match = re.fullmatch(r"/images/(.+)/json", route)
        if match and method == "GET":
            image = self._image(match.group(1))
            return (200, self._shown_image(image)) if image else missing
        match = re.fullmatch(r"/images/(.+)", route)
        if match and method == "DELETE":
            return self._delete_image(match.group(1))
        if method == "GET" and route == "/networks":
            selected = self._label_filter(query)
            named = self._name_filter(query)
            return 200, [dict(n) for n in self.networks.values() if selected(n["Labels"]) and named(n["Name"])]
        if method == "POST" and route == "/networks/create":
            if self._network(body["Name"]):
                return 409, {"message": "network exists"}
            nid = self.add_network(body["Name"], body.get("Labels") or {})
            if body.get("IPAM"):
                self.networks[nid]["IPAM"] = body["IPAM"]
            if body.get("Internal"):
                self.networks[nid]["Internal"] = True
            return 201, {"Id": nid, "Warning": ""}
        match = re.fullmatch(r"/networks/([^/]+)(/(connect|disconnect))?", route)
        if match:
            network = self._network(match.group(1))
            if network is None:
                return missing
            if method == "GET" and not match.group(2):
                return 200, json.loads(json.dumps(network))
            if method == "DELETE":
                del self.networks[network["Id"]]
                return 204, None
            if method == "POST":
                return 200, None
        if method == "GET" and route == "/volumes":
            selected = self._label_filter(query)
            named = self._name_filter(query)
            return 200, {"Volumes": [dict(v) for v in self.volumes.values()
                                     if selected(v["Labels"]) and named(v["Name"])], "Warnings": []}
        if method == "POST" and route == "/volumes/create":
            if body["Name"] in self.volumes:  # like the daemon: a create of an existing name answers that volume
                return 201, dict(self.volumes[body["Name"]])
            volume = {"Name": body["Name"], "Driver": "local", "Labels": body.get("Labels") or {},
                      "Options": dict(body.get("DriverOpts") or {}) or None,
                      "Mountpoint": "/var/lib/docker/volumes/" + body["Name"] + "/_data"}
            self.volumes[body["Name"]] = volume
            return 201, dict(volume)
        match = re.fullmatch(r"/volumes/([^/]+)", route)
        if match:
            volume = self.volumes.get(match.group(1))
            if volume is None:
                return missing
            if method == "DELETE":
                del self.volumes[volume["Name"]]
                return 204, None
            return 200, dict(volume)
        return 404, {"message": "page not found"}

    def open_stream(self, method, path, raw, content_type, timeout, opened=None):
        """`GET /images/get` (`names`) and `GET /images/{name}/get` answered with an archive as `docker save` writes
        one (`saved_archive`), 404 for a name the daemon does not have; recorded like a call. Any other stream is the
        real client's, which finds no daemon here."""
        parsed = urllib.parse.urlsplit(path)
        route = urllib.parse.unquote(re.sub(r"^/v[0-9.]+", "", parsed.path))
        match = re.fullmatch(r"/images/(?:(.+)/)?get", route)
        if method != "GET" or match is None:
            return super().open_stream(method, path, raw, content_type, timeout, opened)
        self.requests.append((method, path, None))
        names = [match.group(1)] if match.group(1) else urllib.parse.parse_qs(parsed.query).get("names", [])
        found = []
        for name in names:
            image = self._image(name)
            if image is None:
                return FakeStreamConnection(), FakeStreamResponse(
                    404, json.dumps({"message": f"No such image: {name}"}).encode())
            found.append((name, image))
        archive = self.saved_archive(found)
        if self.save_answer is not None:
            connection, response = self.save_answer(archive)
        else:
            connection, response = FakeStreamConnection(), FakeStreamResponse(200, archive)
        if opened is not None:
            opened(connection)
        return connection, response

    def saved_archive(self, found):
        """A containerd-style docker save: a name is annotated, while a save by ID has null RepoTags."""
        members = [("blobs/", "dir", b""), ("blobs/sha256/", "dir", b"")]
        entries, manifest, blobs = [], [], set()
        for name, image in found:
            config = self.config_blob(image)
            config_digest = "sha256:" + hashlib.sha256(config).hexdigest()
            blob = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                               "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                                          "digest": config_digest, "size": len(config)},
                               "layers": []}).encode()
            digest = "sha256:" + hashlib.sha256(blob).hexdigest()
            for data, data_digest in ((config, config_digest), (blob, digest)):
                if data_digest not in blobs:
                    blobs.add(data_digest)
                    members.append(("blobs/sha256/" + data_digest[7:], "file", data))
            descriptor = {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": digest,
                          "size": len(blob)}
            tags = [name] if name in self._tags(image["Id"]) else None
            if tags:
                normalized = dockerfile.normalize_reference(name)
                descriptor["annotations"] = {"io.containerd.image.name": normalized,
                                             "org.opencontainers.image.ref.name": normalized.rsplit(":", 1)[-1]}
            entries.append(descriptor)
            manifest.append({"Config": "blobs/sha256/" + config_digest[7:], "RepoTags": tags, "Layers": []})
        index = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": entries}
        members += [("oci-layout", "file", b'{"imageLayoutVersion":"1.0.0"}'),
                    ("index.json", "file", json.dumps(index).encode()),
                    ("manifest.json", "file", json.dumps(manifest).encode())]
        return tar_bytes(members)

    @staticmethod
    def _stored_host_config(host):
        """HostConfig as inspect gives it back, as Go encodes it: `Mounts` (`[]mount.Mount`, `omitempty`) is left out
        when empty; in each `mount.Mount` the `omitempty` fields are left out at their zero value: `ReadOnly` when
        false, `Source` and `Consistency` when "", the pointers `BindOptions` and `VolumeOptions` when nil (an empty
        object they point to stays `{}`)."""
        host = json.loads(json.dumps(host))
        mounts = host.get("Mounts")
        if isinstance(mounts, list) and not mounts:
            del host["Mounts"]
        elif isinstance(mounts, list):
            zero = {"ReadOnly": False, "Source": "", "Consistency": "", "BindOptions": None, "VolumeOptions": None}
            host["Mounts"] = [{key: value for key, value in mount.items()
                               if not (key in zero and value == zero[key] and type(value) is type(zero[key]))}
                              for mount in mounts]
        return host

    def _mount_point(self, mount):
        # A `MountPoint` of inspect: Type, Source, Destination, Mode, RW and Propagation are always there (Name and
        # Driver only for a volume); a bind made through HostConfig.Mounts has Mode "" and Propagation "rprivate", a
        # local volume Mode "z" (Moby's default for it on Linux) and Propagation "".
        if mount["Type"] == "volume":
            volume = self.volumes.get(mount["Source"]) or {}
            return {"Type": "volume", "Name": mount["Source"], "Source": volume.get("Mountpoint", ""),
                    "Destination": go_clean(mount["Target"]), "Driver": "local", "Mode": "z",
                    "RW": not mount.get("ReadOnly"), "Propagation": ""}
        return {"Type": mount["Type"], "Source": mount["Source"], "Destination": go_clean(mount["Target"]),
                "Mode": "", "RW": not mount.get("ReadOnly"), "Propagation": "rprivate"}

    def _subpath_refusal(self, container):
        """Like the daemon at every start (moby `safepath.Join`): the volume's directory and the subpath below it
        are resolved with symlinks followed (`evaluatePath`); the result must exist and stay inside the volume's
        directory, else the start fails. A bind-type local volume (`type=none`, `o=bind`) has the directory
        `device`, which mount(2) also resolves at that moment."""
        for mount in container["HostConfig"].get("Mounts") or []:
            if mount.get("Type") != "volume":
                continue
            options = (self.volumes.get(mount["Source"]) or {}).get("Options") or {}
            if options.get("type") != "none" or options.get("o") != "bind":
                continue
            base = os.path.realpath(options["device"])
            subpath = (mount.get("VolumeOptions") or {}).get("Subpath") or ""
            combined = os.path.realpath(os.path.join(base, subpath))
            if not os.path.exists(combined):
                return "cannot access path %s" % combined
            if base != "/" and combined != base and not combined.startswith(base + "/"):
                return "path %s is outside of the volume root %s" % (subpath, base)
        return None

    def effective_caps(self, ref):
        return effective_caps(self._container(ref)["HostConfig"])

    def last_create(self):
        """The body of the last container create the daemon received."""
        creates = [body for method, path, body in self.requests
                   if method == "POST" and urllib.parse.urlsplit(path).path.endswith("/containers/create")]
        return creates[-1] if creates else None

    def created_name(self):
        paths = [path for method, path, _ in self.requests
                 if method == "POST" and urllib.parse.urlsplit(path).path.endswith("/containers/create")]
        return urllib.parse.parse_qs(urllib.parse.urlsplit(paths[-1]).query)["name"][0]


class FakeStreamConnection:
    """The connection of a stream FakeDocker answered: no socket; `closed` once closed."""

    sock = None

    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeStreamResponse(io.BytesIO):
    """The answer of a stream FakeDocker answered: its status and its body, read like an HTTPResponse."""

    def __init__(self, status, body):
        super().__init__(body)
        self.status = status


class HeldSave:
    """A save's answer, both its connection and its response, that the daemon stops sending after `body` without
    ending it: `held` is set once the reader has taken all of `body`; the next read waits on the connection's real
    socket until it is shut (the broker's grant watch) and ends there."""

    status = 200

    def __init__(self, body):
        self._body = io.BytesIO(body)
        self.sock, self._daemon = socket.socketpair()
        self.held = threading.Event()

    def read(self, size=-1):
        data = self._body.read(size)
        if data:
            return data
        self.held.set()
        return self.sock.recv(1)  # nothing comes from the daemon's side: b"" once the socket is shut

    def close(self):
        self.sock.close()
        self._daemon.close()


class FakeProcess:
    """A finished `docker pull` stand-in that still has a real pid (the test process's child)."""

    stdout = stderr = None

    def __init__(self, exit_code, stderr=b"", stdout=b"", seconds=0):
        import subprocess
        import sys

        self._process = subprocess.Popen([sys.executable, "-c", "import sys, time; time.sleep(%r); sys.exit(%d)"
                                          % (seconds, exit_code)],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.pid = self._process.pid
        self._stderr = stderr
        self._stdout = stdout

    def communicate(self, timeout=None):
        self.wait(timeout=timeout)
        return self._stdout, self._stderr

    def wait(self, timeout=None):
        self.returncode = self._process.wait(timeout=timeout)
        return self.returncode

    def terminate(self):
        self._process.terminate()

    def kill(self):
        self._process.kill()


class FakeNative:
    """The native side of image preparation: images in memory, pulls as tiny real processes."""

    def __init__(self, docker=None, free_bytes=100 * 1024**3):
        self.docker = docker
        self.images = {}
        self.free_bytes = free_bytes
        self.free_inodes = 1_000_000  # Native.inodes_free
        self.time = 1_800_000_000.0  # Native.now
        self.eviction_docker = None  # the daemon the image store's eviction asks; None: no eviction
        self.pull_exit = 0
        self.pull_stderr = b""
        # The registry: {reference: char, or (id char, manifest char)} of what a pull of the reference gets now:
        # `image_id(id char)` the image, `sha256:<manifest char * 64>` the manifest the pull reports (`Digest:`) and the
        # image then holds; a reference not in it is up to date, or new as `c`.
        self.registry = {}
        self.pull_seconds = 0  # how long the pull's process takes
        self.pulls = []
        self.builds = []
        self.loads = []  # the archives the daemon received
        self.load_error = None  # set: the daemon refuses a load with this message
        self.build_error = None  # set: the daemon's build stream ends with this error
        # what a build writes before its end, as the classic builder: stream texts (str) and whole messages (dict)
        self.build_output = []
        self.build_parent = None  # set: the id of the built image's `Parent` (the last step under it)
        self.during_native = None  # callable run while the native operation is in progress
        self.after_pull = None  # callable run once a pull has done what it does to the daemon

    def image_inspect(self, reference):
        if self.docker is not None:
            return self.docker._image(reference)
        if reference in self.images:
            return self.images[reference]
        short = len(reference) == 12 and all(c in "0123456789abcdef" for c in reference)  # a short id, as a build says
        return next((image for image in self.images.values() if image["Id"] == reference  # by its id
                     or (short and image["Id"].startswith("sha256:" + reference))), None)

    def _store(self, reference, char, digests=None):
        """The image `char` under `reference`; the image the reference named before stays in the daemon, by its id
        (untagged), as Docker keeps it."""
        image = {"Id": image_id(char), "Os": "linux", "Architecture": "amd64", "RepoTags": [reference],
                 "Config": {}, "RepoDigests": list(digests or [])}
        images = self.docker.images if self.docker is not None else self.images
        old = images.get(reference)
        if old is not None and old["Id"] != image["Id"] and not any(
                other is not old and other["Id"] == old["Id"] for other in images.values()):
            images["<untagged>@" + old["Id"]] = dict(old, RepoTags=[])
        images[reference] = image

    def spawn_pull(self, reference, platform):
        self.pulls.append((reference, platform))
        if self.during_native:
            self.during_native()
        stdout = b""
        if self.pull_exit == 0 and reference in self.registry:
            entry = self.registry[reference]
            char, manifest = entry if isinstance(entry, tuple) else (entry, entry)
            name = reference.rsplit(":", 1)[0] if ":" in reference.rsplit("/", 1)[-1] else reference
            digest = "%s@sha256:%s" % (name, manifest * 64)
            same = next((i for i in list(self.images.values()) + list(getattr(self.docker, "images", {}).values())
                         if i.get("Id") == image_id(char)), None)
            digests = [d for d in (same or {}).get("RepoDigests") or [] if d != digest] + [digest]
            self._store(reference, char, digests)
            stdout = b"%s: Pulling from %s\nDigest: sha256:%s\nStatus: Downloaded newer image for %s\n" % (
                reference.encode(), name.encode(), manifest.encode() * 64, reference.encode())
        elif self.pull_exit == 0 and self.image_inspect(reference) is None:
            self._store(reference, "c")
        if self.after_pull:
            self.after_pull()
        return FakeProcess(self.pull_exit, self.pull_stderr, stdout, self.pull_seconds)

    def build(self, query, context, on_output, timeout):
        self.builds.append(query)
        if self.during_native:
            self.during_native()
        on_output(b'{"stream":"Step 1/1 : FROM scratch\\n"}\n')
        for line in self.build_output:
            on_output(json.dumps(line if isinstance(line, dict) else {"stream": line}).encode() + b"\n")
        if self.build_error:
            from progon_server.preparation import BuildFailed
            on_output(json.dumps({"errorDetail": {"message": self.build_error}, "error": self.build_error}).encode()
                      + b"\n")
            raise BuildFailed(self.build_error)
        self._store(query["t"], "d")
        if self.build_parent is not None:
            images = self.docker.images if self.docker is not None else self.images
            images[query["t"]]["Parent"] = self.build_parent
        return image_id("d")

    def load(self, body, timeout):
        """Receive the archive like the daemon: every image of index.json under its containerd name."""
        import io
        import tarfile

        data = b"".join(body)
        self.loads.append(data)
        if self.load_error:
            from progon_server.preparation import LoadFailed
            raise LoadFailed(self.load_error)
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            index = json.loads(archive.extractfile("index.json").read())
        for entry in index["manifests"]:
            name = entry["annotations"]["io.containerd.image.name"].removeprefix("docker.io/")
            image = {"Id": entry["digest"], "Os": "linux", "Architecture": "amd64", "RepoTags": [name], "Config": {}}
            if self.docker is not None:
                self.docker.images[name] = image
            else:
                self.images[name] = image

    def commit(self, container_id, repo, tag, pause, comment, author):
        self._store(f"{repo}:{tag}", "e")
        return image_id("e")

    def disk_free(self, path):
        return self.free_bytes

    def inodes_free(self, path):
        return self.free_inodes

    def now(self):
        return self.time

    def store_docker(self):
        """The daemon the image store's eviction asks: None (no eviction) unless a test gives one."""
        return self.eviction_docker


def lock_is_held(root):
    """True when another open file description holds the preparation flock."""
    import fcntl

    fd = os.open(Path(root) / "state" / "preparation.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def tar_bytes(members):
    """A tar of (name, kind, data) with kind file, dir, symlink, link or fifo."""
    import io
    import tarfile

    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, kind, data in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
                continue
            info.type = {"dir": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE, "link": tarfile.LNKTYPE,
                         "fifo": tarfile.FIFOTYPE}[kind]
            info.linkname = data.decode() if data else ""
            archive.addfile(info)
    return stream.getvalue()


def oci_members(names, manifest_tags=None, repositories=False, media_type="application/vnd.oci.image.index.v1+json"):
    """Members of an OCI image layout as buildx exports it: one image per entry of `names` (None: no name)."""
    import hashlib

    members = [("blobs/", "dir", b""), ("blobs/sha256/", "dir", b"")]
    entries = []
    for number, name in enumerate(names):
        blob = json.dumps({"schemaVersion": 2, "image": number}).encode()
        digest = hashlib.sha256(blob).hexdigest()
        members.append(("blobs/sha256/" + digest, "file", blob))
        entry = {"mediaType": media_type, "digest": "sha256:" + digest, "size": len(blob)}
        if name:
            entry["annotations"] = {"io.containerd.image.name": name, "org.opencontainers.image.ref.name": "1",
                                    "org.opencontainers.image.created": "2026-11-23T12:38:24Z"}
        entries.append(entry)
    index = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": entries}
    members += [("oci-layout", "file", b'{"imageLayoutVersion":"1.0.0"}'), ("index.json", "file", json.dumps(index).encode())]
    if manifest_tags is not None:
        manifest = [{"Config": "blobs/sha256/" + "0" * 64, "RepoTags": tags, "Layers": []} for tags in manifest_tags]
        members.append(("manifest.json", "file", json.dumps(manifest).encode()))
    if repositories:
        members.append(("repositories", "file", b'{"own":{"1":"abc"}}'))
    return members


def oci_archive(names, **kwargs):
    return tar_bytes(oci_members(names, **kwargs))
