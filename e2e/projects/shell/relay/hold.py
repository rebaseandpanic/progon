# relay/parallel.sh's client: starts COUNT connects to HOST:PORT in one burst and holds the sockets until it has
# checked every answer. Measures each first echo from that socket's connect completion, including client scheduling.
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


async def run_burst(deadline):
    loop = asyncio.get_running_loop()
    sockets = []

    async def exchange(index):
        sock = socket.socket()
        sockets.append(sock)
        sock.setblocking(False)
        started = time.monotonic()
        try:
            async with asyncio.timeout(remaining(deadline)):
                await loop.sock_connect(sock, (host, port))
                connected = time.monotonic()
        except TimeoutError:
            return None, None, "connection %d: TCP connect timed out" % index
        except OSError as error:
            return None, None, "connection %d: TCP connect: %s" % (index, error)

        connect_delay = connected - started
        message = b"%d\n" % index
        try:
            async with asyncio.timeout(remaining(deadline)):
                await loop.sock_sendall(sock, message)
                data = b""
                while not data.endswith(b"\n"):
                    part = await loop.sock_recv(sock, 64)
                    if not part:
                        break
                    data += part
                answered = time.monotonic()
        except TimeoutError:
            return connect_delay, None, "connection %d: first echo timed out" % index
        except OSError as error:
            return connect_delay, None, "connection %d: first echo: %s" % (index, error)
        if data != b"ok " + message:
            return connect_delay, None, "connection %d: unexpected first echo: %r" % (index, data)
        return connect_delay, answered - connected, None

    try:
        return await asyncio.gather(*(exchange(index) for index in range(count)))
    finally:
        for sock in sockets:
            sock.close()


def report_delays(label, delays):
    if delays:
        delays = sorted(delays)
        p95 = delays[(95 * len(delays) + 99) // 100 - 1]
        print("# %s ms: min=%.1f p95=%.1f max=%.1f" % (label, 1000 * delays[0], 1000 * p95, 1000 * delays[-1]))


deadline = time.monotonic() + LOAD_SECONDS
connections = asyncio.run(run_burst(deadline))
connect_delays = [delay for delay, _, _ in connections if delay is not None]
reply_delays = [delay for _, delay, _ in connections if delay is not None]
errors = [error for _, _, error in connections if error is not None]
print("opened %d answered %d" % (len(connect_delays), len(reply_delays)))
report_delays("TCP connect", connect_delays)
report_delays("first echo from TCP connect completion", reply_delays)
for line in errors[:5]:
    print("# " + line)
