# relay/parallel.sh's client: opens COUNT connections to HOST:PORT and holds them all open, then sends a line on
# each and reads each answer. Prints how many connections were opened and how many were answered.
import socket
import sys
import time

host, port, count = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])

# The relay listens once it has seen the container's published port: wait for the first connection to be answered.
deadline = time.monotonic() + 60
while True:
    try:
        with socket.create_connection((host, port), timeout=5) as probe:
            probe.sendall(b"probe\n")
            if probe.recv(64).startswith(b"ok probe"):
                break
    except OSError:
        pass
    if time.monotonic() > deadline:
        print("opened 0 answered 0 (the relay never answered)")
        sys.exit(0)
    time.sleep(0.5)

socks, errors = [], []
for _ in range(count):
    try:
        socks.append(socket.create_connection((host, port), timeout=30))
    except OSError as error:
        errors.append("connect: %s" % error)
answered = 0
for index, sock in enumerate(socks):
    try:
        sock.sendall(b"%d\n" % index)
        data = b""
        while not data.endswith(b"\n"):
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
for sock in socks:
    sock.close()
print("opened %d answered %d" % (len(socks), answered))
for line in errors[:5]:
    print("# " + line)
