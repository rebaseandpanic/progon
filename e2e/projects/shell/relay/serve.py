# A TCP server for relay/parallel.sh, run in a container of the run: each connection is held until its line
# arrives and answered with "ok <line>"; the accept queue takes the whole burst.
import socket
import threading


def answer(conn):
    with conn:
        data = b""
        while not data.endswith(b"\n"):
            part = conn.recv(1024)
            if not part:
                return
            data += part
        conn.sendall(b"ok " + data)


listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(("0.0.0.0", 8000))
listener.listen(1024)
while True:
    conn, _ = listener.accept()
    threading.Thread(target=answer, args=(conn,), daemon=True).start()
