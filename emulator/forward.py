"""Listen on 127.0.0.1:9297 and pass every connection on to the emulator container.

The emulator's certificate is only valid for localhost / 127.0.0.1. Each dashboard
container has its own network namespace, so dashyard runs this beside it (in the same
namespace) and the dashboard can use https://127.0.0.1:9297 like anything on the host does.
"""

import asyncio
import sys


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except OSError:
        pass
    finally:
        writer.close()


async def main(target: str, port: int):
    async def handle(reader, writer):
        try:
            up_reader, up_writer = await asyncio.open_connection(target, port)
        except OSError:
            writer.close()
            return
        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))

    server = await asyncio.start_server(handle, "127.0.0.1", port)
    async with server:
        await server.serve_forever()


asyncio.run(main(sys.argv[1], int(sys.argv[2])))
