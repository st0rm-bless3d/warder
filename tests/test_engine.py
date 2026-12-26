import asyncio
import secrets
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from warder.config import parse
from warder.engine import Engine
from warder.sources import Container


def box(index, name, bad=False, service="/"):
    return Container(f"{index:064x}", name, service, "exited" if bad else "running", bad)


class EngineCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = parse({
            "token": secrets.token_hex(20),
            "docker": "http://proxy",
            "trial": False,
            "notify": "https://example.org/hook",
            "waits": [10, 30],
            "faults": {"Search": {
                "check": {"container": "index"},
                "steps": [{"restart": "index"}],
            }},
        })
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "history.db"
        self.fleet = [box(1, "index", True, "shop/index"), box(2, "web"), box(3, "worker")]
        self.steps = self.config["faults"]["Search"]["steps"]
        self.act = AsyncMock(return_value=True)
        self.notify = AsyncMock(return_value=True)
        self.start()

    def start(self):
        engine = Engine(self.config, self.path, None)
        self.addCleanup(engine.db.close)
        engine.source.inventory = AsyncMock(return_value=self.fleet)
        engine.source.act = self.act
        engine.source.notify = self.notify
        self.engine = engine

    def rows(self, query):
        return [tuple(row) for row in self.engine.db.execute(query)]


class Polling(EngineCase):
    async def test_same_container_must_stay_bad_for_an_interval(self):
        self.config["interval"] = 10
        with patch("warder.engine.time", wraps=time) as clock:
            for second in (0, 9, 10, 20, 30, 40, 50, 60, 69):
                clock.monotonic.return_value = second
                self.engine.source.inventory.side_effect = OSError if second == 40 else None
                self.fleet[0].bad = {10: None, 30: False}.get(second, True)
                if second == 60:
                    self.fleet[0] = box(4, "index", True)
                await self.engine.tick()
                self.act.assert_not_awaited()
            clock.monotonic.return_value = 70
            await self.engine.tick()
        self.act.assert_awaited_once_with("restart", self.fleet[0].id)

    async def test_live_recheck_replaces_trial_status(self):
        self.engine.trigger("Search")
        self.engine.status("Search", "would run")
        self.engine.db.close()
        self.start()
        await self.engine.tick()
        self.assertEqual(self.rows("SELECT status FROM faults"), [("checking",)])
        self.act.assert_not_awaited()

    async def test_unknown_is_neither_fault_nor_recovery(self):
        self.fleet[0].bad = None
        await self.engine.tick()
        self.assertEqual(self.rows("SELECT name FROM faults"), [])
        self.act.assert_not_awaited()


class Repairs(EngineCase):
    def setUp(self):
        super().setUp()
        self.config["faults"]["Search"]["match"] = {"gatus": "index"}
        self.engine.trigger("Search")

    async def test_trial_by_default(self):
        raw = self.config.copy()
        del raw["trial"]
        self.assertTrue(parse(raw)["trial"])
        self.config["trial"] = True
        await self.engine.tick()
        await self.engine.tick()
        self.assertEqual(self.rows("SELECT result FROM attempts"), [("trial",)])
        self.act.assert_not_awaited()
        self.notify.assert_not_awaited()

    async def test_protected_replica_blocks_entire_plan(self):
        self.config["never"] = ["index"]
        self.steps[:] = [{"restart": "web"}, {"compose": "shop/index"}]
        await self.engine.tick()
        self.act.assert_not_awaited()

    async def test_never_includes_compose_service(self):
        self.config["never"] = ["index"]
        self.fleet[1].service = "shop/index"
        self.steps[:] = [{"restart": "web"}]
        await self.engine.tick()
        self.act.assert_not_awaited()

    async def test_protected_target_cannot_be_reached_by_another_step_kind(self):
        self.config["never"] = ["protected"]
        for step in [{"post": "http://protected:8000/reload"}, {"command": "protected"}]:
            self.steps[:] = [step]
            await self.engine.tick()
            self.act.assert_not_awaited()

    async def test_docker_link_cannot_hide_protected_replica(self):
        self.fleet.append(Container.read({
            "Id": "a" * 64, "Names": ["/frontend/cache", "/protected"],
            "State": "running", "Status": "Up", "Labels": {
                "com.docker.compose.project": "shop", "com.docker.compose.service": "cache"}
        }))
        self.config["never"] = ["protected"]
        self.steps[:] = [{"compose": "shop/cache"}]
        await self.engine.tick()
        self.act.assert_not_awaited()

    async def test_unknown_docker_health_blocks_recovery(self):
        item = {"Id": "d" * 64, "Names": ["/index"], "State": "running", "Status": "Up (health: starting)"}
        self.fleet[0] = Container.read(item)
        self.engine.trigger("Search")
        await self.engine.tick()
        self.assertEqual(self.rows("SELECT status FROM faults"), [("unknown",)])
        self.act.assert_not_awaited()

    def test_pause_counts_current_failures_only(self):
        sick = Container.read({"Id": "a" * 64, "Names": ["/api"], "State": "running",
                               "Status": "Up (unhealthy)"})
        looping = Container.read({"Id": "b" * 64, "Names": ["/db"], "State": "restarting",
                                  "Status": "Restarting"})
        _, web, worker = self.fleet
        self.assertFalse(Engine.paused([self.fleet[0], web]))
        self.assertFalse(Engine.paused([sick, web]))
        jobs = [box(i, f"job-{i}", True) for i in range(5, 15)]
        self.assertFalse(Engine.paused([*jobs, web, worker]))
        self.assertTrue(Engine.paused([*jobs, sick, looping, web, worker]))
        self.assertFalse(Engine.paused([sick, looping, web, worker, box(4, "other")]))

    async def test_engine_unavailable_blocks_http_and_commands(self):
        self.engine.source.inventory.side_effect = OSError
        self.engine.source.check = AsyncMock(return_value=True)
        self.config["faults"]["Search"]["check"] = {"http": "http://example.org"}
        self.steps[:] = [{"post": "http://example.org"}]
        await self.engine.tick()
        self.act.assert_not_awaited()
        self.notify.assert_not_awaited()

    async def test_engine_loss_between_steps(self):
        self.steps.append({"restart": "worker"})
        self.engine.source.inventory.side_effect = [self.fleet, OSError()]
        await self.engine.tick()
        self.act.assert_awaited_once_with("restart", self.fleet[0].id)

    async def test_order_and_retry_after_failure(self):
        self.steps[:] = [{"compose": "shop/index"}, {"restart": "worker"}, {"restart": "web"}]
        self.act.side_effect = [True, False]
        await self.engine.tick()
        self.assertEqual([call.args[1] for call in self.act.await_args_list], [self.fleet[0].id, self.fleet[2].id])
        self.assertEqual(self.rows("SELECT result FROM attempts"), [("failed",)])

    async def test_full_history_pauses_worker_until_it_can_reserve(self):
        db = self.engine.db
        size = db.execute("PRAGMA page_size").fetchone()[0]
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        with db:
            db.execute("INSERT INTO attempts VALUES ('Prior',0,zeroblob(?),'trial')", (size - 60,))
        db.execute(f"PRAGMA max_page_count={pages}")
        worker = asyncio.create_task(self.engine.run())
        try:
            await asyncio.sleep(0)
            self.act.assert_not_awaited()
            self.assertEqual(self.rows("SELECT tries FROM faults"), [(0,)])
            self.assertEqual(self.engine.deadline, 0)
            db.execute(f"PRAGMA max_page_count={pages + 4}")
            self.engine.wake.set()
            async with asyncio.timeout(2):
                while not self.act.await_count:
                    await asyncio.sleep(.01)
            self.act.assert_awaited_once()
            self.assertEqual(self.rows("SELECT tries FROM faults"), [(1,)])
        finally:
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker

    async def test_ambiguous_action_reserved_across_restart(self):
        self.act.side_effect = TimeoutError
        await self.engine.tick()
        self.engine.db.close()
        self.start()
        await self.engine.tick()
        self.act.assert_awaited_once()
        self.assertEqual(self.rows("SELECT tries FROM faults"), [(1,)])

    async def test_duplicates_and_concurrent_calls_share_attempt(self):
        self.engine.trigger("Search")
        self.engine.trigger("Search")
        await asyncio.gather(self.engine.tick(), self.engine.tick())
        self.act.assert_awaited_once()

    async def test_rolling_global_budget(self):
        self.config["hourly"] = 1
        self.config["faults"]["Second"] = self.config["faults"]["Search"]
        self.engine.trigger("Second")
        await self.engine.tick()
        self.assertEqual(self.rows("SELECT status FROM faults WHERE name='Second'"), [("hourly limit",)])
        self.act.assert_awaited_once()

    async def test_clock_adjustment_does_not_release_or_extend_a_slot(self):
        self.config["hourly"] = 1
        with patch("warder.engine.time", wraps=time) as clock:
            start = time.monotonic()
            clock.monotonic.return_value = start
            await self.engine.tick()
            clock.time.return_value = time.time() + 7200
            clock.monotonic.return_value = start + 1
            await self.engine.tick()
            self.act.assert_awaited_once()
            clock.time.return_value = time.time() - 7200
            clock.monotonic.return_value = start + 3601
            await self.engine.tick()
            self.assertEqual(self.act.await_count, 2)

    async def test_backoff_one_escalation_and_one_recovery(self):
        now = time.monotonic()
        with patch("warder.engine.time", wraps=time) as clock:
            for delta in [0, 9, 10, 39]:
                clock.monotonic.return_value = now + delta
                await self.engine.tick()
            self.assertEqual(self.act.await_count, 2)
            self.notify.assert_not_awaited()
            clock.monotonic.return_value = now + 40
            await self.engine.tick()
            self.engine.trigger("Search")
            await self.engine.tick()
            self.notify.assert_awaited_once()
            self.assertIn("restart index", self.notify.await_args.args[0])
            self.fleet[0].bad = None
            await self.engine.tick()
            self.notify.assert_awaited_once()
            self.fleet[0].bad = False
            await self.engine.tick()
            await self.engine.tick()
            self.assertEqual(self.notify.await_count, 2)
            self.assertEqual(self.notify.await_args.args, ("Search recovered",))

    async def test_restart_preserves_unsent_failure_before_recovery(self):
        self.config["waits"] = [1]
        self.notify.return_value = False
        await self.engine.tick()
        self.engine.db.execute("UPDATE faults SET due=0")
        await self.engine.tick()
        self.notify.assert_awaited_once()
        self.engine.db.close()
        self.start()
        self.notify.return_value = True
        self.fleet[0].bad = False
        await self.engine.tick()
        messages = [call.args[0] for call in self.notify.await_args_list]
        self.assertEqual(messages[0], messages[1])
        self.assertEqual(messages[2], "Search recovered")
        self.assertEqual(self.rows("SELECT count(*) FROM notices"), [(0,)])

    async def test_only_last_attempt_marked_fixed(self):
        await self.engine.tick()
        self.engine.db.execute("UPDATE faults SET due=0")
        await self.engine.tick()
        self.fleet[0].bad = False
        await self.engine.tick()
        self.assertEqual(self.rows("SELECT result FROM attempts ORDER BY rowid"), [("unresolved",), ("fixed",)])
        self.notify.assert_not_awaited()

    async def test_only_named_container_and_fixed_id(self):
        self.steps[:] = [{"restart": "ind"}]
        await self.engine.tick()
        self.act.assert_not_awaited()
