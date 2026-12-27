import asyncio
import logging
import os
import signal
import socket

from . import config
from .agent.llm import make_llm
from .flights.airline import make_airline
from .infra import db, telemetry
from .infra.bus import Bus
from .infra.jobs import Worker
from .workflow import HANDLERS, Deps, on_dead


async def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel("WARNING")
    telemetry.setup("triprescue-worker")
    pool, bus = await db.connect(), Bus()
    w = Worker(pool, HANDLERS, Deps(bus, make_llm(bus), make_airline(pool)), f"{socket.gethostname()}:{os.getpid()}", on_dead, config.WORKER_ROLE)
    for s in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(s, w.stop.set)
    logging.info("worker 啟動，角色=%s，LLM=%s，併發=%d", config.WORKER_ROLE, w.deps.llm.name, config.WORKER_CONCURRENCY)
    await w.run()
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
