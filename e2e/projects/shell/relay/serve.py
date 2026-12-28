# A TCP server for relay/parallel.sh, run in a container of the run: each connection is held until its line
# arrives and answered with "ok <line>". One event loop serves the whole burst within the container's task limit.
import asyncio
import contextlib


async def answer(reader, writer):
    try:
        data = await reader.readline()
        if data.endswith(b"\n"):
            writer.write(b"ok " + data)
            await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


async def serve():
    listener = await asyncio.start_server(answer, "0.0.0.0", 8000, backlog=1024)
    async with listener:
        await listener.serve_forever()


asyncio.run(serve())
