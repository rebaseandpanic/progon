# relay/parallel.sh's client: opens COUNT connections to HOST:PORT and holds them all open, then sends a line on
# each and reads each answer, all within one deadline. Prints how many connections were opened and how many were
# answered, then the first errors.
import socket
import sys
import time

READY_SECONDS = 60
LOAD_SECONDS = 120

host, port, count = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])


def remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("the deadline passed")
    return min(left, 30)


# The relay listens once it has seen the container's published port: wait for the first connection to be answered.
deadline = time.monotonic() + READY_SECONDS
ready, last = False, None
while not ready and time.monotonic() < deadline:
    try:
        with socket.create_connection((host, port), timeout=5) as probe:
            probe.sendall(b"probe\n")
            ready = probe.recv(64).startswith(b"ok probe")
    except OSError as error:
        last = error
    if not ready:
        time.sleep(0.5)
if not ready:
    print("opened 0 answered 0")
    print("# the relay never answered within %d s: %s" % (READY_SECONDS, last))
    sys.exit(0)

deadline = time.monotonic() + LOAD_SECONDS
socks, errors = [], []
answered = 0
try:
    for _ in range(count):
        try:
            socks.append(socket.create_connection((host, port), timeout=remaining(deadline)))
        except OSError as error:
            errors.append("connect: %s" % error)
    for index, sock in enumerate(socks):
        try:
            sock.settimeout(remaining(deadline))
            sock.sendall(b"%d\n" % index)
            data = b""
            while not data.endswith(b"\n"):
                sock.settimeout(remaining(deadline))
                part = sock.recv(64)
                if not part:
                    break
                data += part
            if data == b"ok %d\n" % index:
                answered += 1
            else:
                errors.append("connection %d: %r" % (index, data))
        except OSError as error:
            errors.append("connection %d: %s" % (index, error))
finally:
    for sock in socks:
        sock.close()
print("opened %d answered %d" % (len(socks), answered))
for line in errors[:5]:
    print("# " + line)
