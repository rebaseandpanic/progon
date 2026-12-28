# relay/parallel.sh's client: starts COUNT connects to HOST:PORT in one burst and holds the sockets until it has
# checked every answer. Reports TCP connect and echo timings as seen by this client, including its scheduling.
import asyncio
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


async def connect_burst(deadline):
    loop = asyncio.get_running_loop()

    async def connect():
        sock = socket.socket()
        sock.setblocking(False)
        started = time.monotonic()
        try:
            async with asyncio.timeout(remaining(deadline)):
                await loop.sock_connect(sock, (host, port))
        except OSError as error:
            sock.close()
            return None, None, "connect: %s" % error
        return sock, time.monotonic() - started, None

    return await asyncio.gather(*(connect() for _ in range(count)))


def report_delays(label, delays):
    if delays:
        delays = sorted(delays)
        p95 = delays[(95 * len(delays) + 99) // 100 - 1]
        print("# %s ms: min=%.1f p95=%.1f max=%.1f" % (label, 1000 * delays[0], 1000 * p95, 1000 * delays[-1]))


deadline = time.monotonic() + LOAD_SECONDS
connections = asyncio.run(connect_burst(deadline))
socks = [sock for sock, _, _ in connections if sock is not None]
connect_delays = [delay for _, delay, _ in connections if delay is not None]
errors = [error for _, _, error in connections if error is not None]
reply_delays = []
try:
    for index, sock in enumerate(socks):
        try:
            sock.settimeout(remaining(deadline))
            started = time.monotonic()
            sock.sendall(b"%d\n" % index)
            data = b""
            while not data.endswith(b"\n"):
                sock.settimeout(remaining(deadline))
                part = sock.recv(64)
                if not part:
                    break
                data += part
            if data == b"ok %d\n" % index:
                reply_delays.append(time.monotonic() - started)
            else:
                errors.append("connection %d: %r" % (index, data))
        except OSError as error:
            errors.append("connection %d: %s" % (index, error))
finally:
    for sock in socks:
        sock.close()
print("opened %d answered %d" % (len(socks), len(reply_delays)))
report_delays("TCP connect", connect_delays)
report_delays("echo response", reply_delays)
for line in errors[:5]:
    print("# " + line)
