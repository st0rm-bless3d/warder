import asyncio
import os
import secrets
import tempfile
import time
import unittest
from pathlib import Path

import aiohttp

import warder
from warder.config import parse
from warder.engine import Engine


@unittest.skipUnless(os.getenv("DRILL_URL"), "requires the isolated Docker test proxy")
class DockerDrill(unittest.IsolatedAsyncioTestCase):
    async def test_stopped_container_recovers(self):
        url = os.environ["DRILL_URL"].rstrip("/")
        target = os.environ["DRILL_TARGET"]
        self.assertRegex(target, rf"^{warder.__name__}-test-[a-zA-Z0-9_.-]+\Z")
        config = parse({
            "token": secrets.token_hex(24),
            "docker": url,
            "interval": 1,
            "trial": False,
            "faults": {
                "Sample": {
                    "check": {"container": target},
                    "steps": [{"restart": target}],
                },
            },
        })
        directory = self.enterContext(tempfile.TemporaryDirectory())
        database = Path(os.getenv("DRILL_DB", Path(directory) / "test.db"))
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(url + "/version") as response:
                self.assertEqual(response.status, 403)

            async def state():
                async with session.get(url + "/v1.47/containers/json?all=1") as response:
                    response.raise_for_status()
                    containers = await response.json()
                return next((c["State"] for c in containers if "/" + target in c["Names"]), None)

            self.assertEqual(await state(), "exited")
            engine = Engine(config, database, session)
            self.addCleanup(engine.db.close)
            await engine.tick()
            self.assertEqual(await state(), "exited")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                await asyncio.sleep(0.5)
                await engine.tick()
                if engine.db.execute("SELECT count(*) FROM faults").fetchone()[0] == 0:
                    break
            self.assertEqual(await state(), "running")
            attempts = engine.db.execute("SELECT result FROM attempts").fetchall()
            self.assertEqual([row[0] for row in attempts], ["fixed"])
            self.assertEqual(engine.db.execute("SELECT count(*) FROM faults").fetchone()[0], 0)
