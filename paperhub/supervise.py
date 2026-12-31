"""Supervise a workspace worker for the lifetime of its web server."""

import asyncio
import subprocess
import sys
from contextlib import asynccontextmanager


def supervise(app, db, module):
    base = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with base(application):

            def spawn():
                return subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        module,
                        "--db",
                        str(db.path.resolve()),
                        "--parent-pipe",
                    ],
                    stdin=subprocess.PIPE,
                )

            process = spawn()

            async def supervise():
                nonlocal process
                while True:
                    await asyncio.sleep(2)
                    if process.poll() is not None:
                        process.stdin.close()
                        process = spawn()

            monitor = asyncio.create_task(supervise())
            try:
                yield
            finally:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
                process.stdin.close()
                try:
                    await asyncio.to_thread(process.wait, timeout=3)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    await asyncio.to_thread(process.wait)

    app.router.lifespan_context = lifespan
