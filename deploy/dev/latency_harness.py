"""Run a real API and worker for the 30 dev replay environments.

Dev-only utility: it uses the embedded Postgres development dependency and the blind dev export.
It never reads the locked export or a sealed answer key. The API key is written only to the caller's
chosen file, with mode 0600, so the latency CLI can read it without printing it.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import socket
import tempfile
from pathlib import Path

import pixeltable_pgserver
import uvicorn

from sre_agent.api.app import create_app
from sre_agent.db.migrate import migrate
from sre_agent.db.pool import open_pool
from sre_agent.db.tenants import add_environment, create_tenant, issue_key
from sre_agent.settings import Settings
from sre_agent.telemetry.replay import load_case
from sre_agent.worker.main import Worker

ROOT = Path(__file__).resolve().parents[2]


class _EventServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = asyncio.Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready.set()


def _write_key(path: Path, key: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key)
    os.chmod(path, 0o600)


async def run(port: int, key_file: Path) -> None:
    folders = sorted(path for path in (ROOT / ".data" / "blind" / "dev").iterdir() if path.is_dir())
    if len(folders) != 30:
        raise RuntimeError("expected exactly 30 blind dev cases; export the dev split first")
    with tempfile.TemporaryDirectory(prefix="sre-dev-latency-") as folder:
        pg = pixeltable_pgserver.get_server(Path(folder), cleanup_mode="stop")  # type: ignore[attr-defined]
        dsn = pg.get_uri()
        await migrate(dsn)
        settings = Settings(database_url=dsn, poll_seconds=0.02, lease_seconds=5, db_connections=20)
        async with (
            open_pool(dsn, max_size=20) as pool,
            pool.connection() as conn,
            conn.transaction(),
        ):
            tenant = await create_tenant(conn, "dev-latency")
            key = await issue_key(conn, tenant, actor="latency-commander", role="commander")
            for case_folder in folders:
                case = load_case(case_folder)
                await add_environment(
                    conn,
                    tenant,
                    case_folder.name,
                    adapter="replay",
                    config={"folder": str(case_folder)},
                    inventory=case.inventory,
                )
        await asyncio.to_thread(_write_key, key_file, key)

        server = _EventServer(
            uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning")
        )
        worker = Worker(settings, name="dev-latency-worker")
        stopping = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, stopping.set)
        server_task = asyncio.create_task(server.serve())
        worker_task = asyncio.create_task(worker.run())
        try:
            await server.ready.wait()
            print(f"DEV_READY port={port} key_file={key_file}", flush=True)
            await stopping.wait()
        finally:
            worker.stop()
            server.should_exit = True
            await asyncio.gather(server_task, worker_task, return_exceptions=True)
            pg.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--key-file", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    asyncio.run(run(args.port, args.key_file))


if __name__ == "__main__":
    main()
