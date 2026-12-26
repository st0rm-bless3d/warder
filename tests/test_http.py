import asyncio
import secrets
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yaml
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from warder.config import load, parse
from warder.engine import Engine
from warder.sources import PROJECT, SERVICE, Sources, matches
from warder.web import app, page


class Interface(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.token = secrets.token_hex(24)
        self.headers = {"Authorization": "Bearer " + self.token}
        self.calls = []
        self.code = 503
        self.alert = {"alerts": [{"status": "firing", "labels": {"app": "search"}}]}
        self.vector = [{"metric": {}, "value": [0, "1"]}]
        server = web.Application()

        async def source(request):
            self.calls.append(request.path)
            if request.path == "/v1.47/containers/json":
                return web.json_response([
                    {"Id": str(i) * 64, "Names": ["/box" + str(i)], "State": "running",
                     "Labels": {PROJECT: "store", SERVICE: "search"}, "Status": "Up"}
                    for i in [1, 2, 3]
                ])
            if request.path == "/health":
                return web.Response(status=self.code)
            if request.path == "/api/v1/query":
                return web.json_response({"status": "success", "data": {
                    "resultType": "vector", "result": self.vector}})
            if request.path == "/redirect":
                raise web.HTTPTemporaryRedirect("/elsewhere")
            return web.Response(status=204)

        server.router.add_route("*", "/{path:.*}", source)
        self.server = await self.enterAsyncContext(TestServer(server))
        self.url = str(self.server.make_url("/")).rstrip("/")
        self.rule = {"match": {"alertmanager": {"app": "search"}},
                     "check": {"http": self.url + "/health"},
                     "steps": [{"post": self.url + "/refresh?private=yes"}]}
        self.config = parse({"token": self.token, "trial": False, "docker": self.url,
                             "faults": {"Search": self.rule}})

    async def client(self):
        return await self.enterAsyncContext(TestClient(TestServer(app(self.config, ":memory:"))))

    def test_page_uses_utc_unless_configured(self):
        engine = Engine(self.config, ":memory:", None)
        self.addCleanup(engine.db.close)
        engine.db.execute("INSERT INTO faults(name,since) VALUES ('Search',0)")
        with patch.dict("os.environ", clear=True) as env:
            self.assertIn("Jan 01, 00:00 UTC", page(engine))
            env["TZ"] = "Asia/Tokyo"
            self.assertIn("Jan 01, 09:00 JST", page(engine))

    async def test_worker_is_healthy_during_long_poll_interval(self):
        self.config["interval"] = 600
        client = await self.client()
        with patch("warder.web.time") as clock:
            clock.monotonic.return_value = time.monotonic() + 599
            self.assertEqual((await client.get("/health")).status, 200)
            clock.monotonic.return_value += 200
            self.assertEqual((await client.get("/health")).status, 503)

    async def test_authentication_and_fresh_check(self):
        client = await self.client()
        for headers in ({}, {"Authorization": "Bearer invalid"}):
            response = await client.post("/hook", json=self.alert, headers=headers)
            self.assertEqual(response.status, 401)
        self.assertEqual(self.calls, [])
        self.code = 200
        response = await client.post("/hook", json=self.alert, headers=self.headers)
        self.assertEqual(response.status, 202)
        await self.wait_for("/health")
        self.assertEqual(self.calls, ["/health"])
        self.assertEqual((await client.get("/health")).status, 200)
        self.assertIn("open_faults 0", await (await client.get("/metrics")).text())

    async def wait_for(self, path):
        async with asyncio.timeout(4):
            while path not in self.calls:
                await asyncio.sleep(.01)

    async def test_labels_are_only_compared(self):
        client = await self.client()
        for labels in ({"app": "search; touch file"}, {"app": ["search"]}, {"app": "other"}):
            body = {"alerts": [{"status": "firing", "labels": labels}]}
            self.assertEqual((await client.post("/hook", json=body, headers=self.headers)).status, 202)
        self.assertEqual(self.calls, [])
        self.alert["alerts"][0]["labels"]["url"] = self.url + "/elsewhere"
        await client.post("/hook", json=self.alert, headers=self.headers)
        await self.wait_for("/refresh")
        self.assertEqual(self.calls, ["/health", "/v1.47/containers/json", "/refresh"])
        page = await (await client.get("/")).text()
        self.assertIn("Search", page)
        self.assertNotIn("private", page)
        self.assertNotIn(self.token, page)
        self.assertNotIn(self.url, page)
        self.assertEqual((await client.post("/")).status, 405)

    async def test_fixed_commands_do_not_inherit_credentials(self):
        self.config["commands"]["probe"] = [sys.executable, "-c",
            "import os,sys;sys.exit('HOOK_TOKEN' in os.environ)"]
        with patch.dict("os.environ", {"HOOK_TOKEN": self.token}):
            self.assertTrue(await Sources(self.config, None).act("command", "probe"))

    async def test_no_redirect_and_replicas_in_name_order(self):
        async with ClientSession() as session:
            source = Sources(self.config, session)
            self.assertFalse(await source.act("post", self.url + "/redirect"))
            self.assertEqual(self.calls, ["/redirect"])
            fleet = await source.inventory()
            plan = source.plan([{"compose": "store/search"}], list(reversed(fleet)))
            self.assertEqual(plan, [("restart", c.id) for c in fleet])

    async def test_prometheus(self):
        async with ClientSession() as session:
            source = Sources(self.config, session)
            check = {"prometheus": self.url, "query": 'ALERTS{alertstate="firing"}'}
            self.assertTrue(await source.check(check, []))
            self.vector[0]["value"][1] = "0"
            self.assertIsNone(await source.check(check, []))
            self.vector.clear()
            self.assertFalse(await source.check(check, []))

    def test_sender_status_and_exact_label_subset(self):
        match = self.rule["match"]
        self.assertTrue(matches(match, self.alert))
        self.alert["alerts"][0]["status"] = "resolved"
        self.assertFalse(matches(match, self.alert))
        for kind, body in [
            ("kuma", {"monitor": {"name": "app"}, "heartbeat": {"status": 0}}),
            ("gatus", {"endpoint": "app", "status": "TRIGGERED"})
        ]:
            self.assertTrue(matches({kind: "app"}, body))
            self.assertFalse(matches({kind: "other"}, body))

    def test_reject_ambiguous_or_unsafe_config(self):
        for step in [{"command": "absent"}, {"post": "file:///tmp"},
                     {"restart": "box", "post": self.url}, {"restart": "../box"}]:
            self.rule["steps"] = [step]
            with self.assertRaises(ValueError):
                parse(self.config)
        self.assertRaises(ValueError, parse, dict(self.config, token=""))

    def test_duplicate_yaml_rejected(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        path = folder / "duplicate.yml"
        path.write_text("trial: true\ntrial: false\n")
        with self.assertRaises(ValueError):
            load(path)

    def test_readme_example(self):
        first, alerts = (yaml.safe_load(part.split("\x60\x60\x60")[0])
                         for part in Path("README.md").read_text().split("\x60\x60\x60yaml\n")[1:])
        config = parse(dict(first, token=self.token, faults=first["faults"] | alerts["faults"]))
        self.assertTrue(config["trial"])
        self.assertNotIn("notify", config.keys(), "The example must not send incidents to a sample URL")
        self.assertEqual(len(config["faults"]), 3)
