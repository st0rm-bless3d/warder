"""A single writer checks faults and reserves each attempt before doing any I/O."""
import asyncio
import logging
import sqlite3
import time

from .sources import UNAVAILABLE, Sources

log = logging.getLogger(__name__)


class Engine:
    def __init__(self, config, path, session):
        self.config = config
        self.source = Sources(config, session)
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.epoch = time.time() - time.monotonic()
        self.deadline = 0
        self.first_bad = {}
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS faults(
                name TEXT PRIMARY KEY, since INTEGER, tries INTEGER DEFAULT 0,
                due INTEGER DEFAULT 0, status TEXT DEFAULT 'checking', alerted INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS attempts(
                name TEXT, stamp INTEGER, steps TEXT, result TEXT);
            CREATE TABLE IF NOT EXISTS notices(message TEXT);
        """)
        with self.db:
            if not config["trial"]:
                self.db.execute("UPDATE faults SET status='checking' WHERE status='would run'")
            for row in self.db.execute("SELECT name FROM faults").fetchall():
                if row["name"] not in config["faults"]:
                    self.db.execute("DELETE FROM faults WHERE name=?", (row["name"],))

    def now(self):
        # Keep timestamps comparable across restarts and waits steady within a run.
        return self.epoch + time.monotonic()

    def trigger(self, name, *, wake=True):
        with self.db:
            inserted = self.db.execute("INSERT OR IGNORE INTO faults(name,since) VALUES (?,?)",
                                       (name, self.now()))
        if wake and inserted.rowcount:
            self.wake.set()

    def status(self, name, status):
        with self.db:
            self.db.execute("UPDATE faults SET status=? WHERE name=?", (status, name))

    def result(self, name, result):
        self.db.execute("""UPDATE attempts SET result=? WHERE rowid=(
                        SELECT max(rowid) FROM attempts WHERE name=? AND result IN ('checking','failed'))""",
                        (result, name))

    def recovered(self, row):
        name = row["name"]
        with self.db:
            if row["alerted"]:
                self.notice(f"{name} recovered")
            if row["tries"]:
                self.result(name, "fixed")
                log.info("%s fixed after %d attempts", name, row["tries"])
            self.db.execute("DELETE FROM faults WHERE name=?", (name,))

    def notice(self, message):
        if "notify" in self.config and not self.config["trial"]:
            self.db.execute("INSERT INTO notices VALUES (?)", (message,))

    def heartbeat(self, delay=0):
        self.deadline = time.monotonic() + delay + 180

    async def deliver(self):
        if self.config["trial"] or "notify" not in self.config:
            return
        for row in self.db.execute("SELECT rowid,message FROM notices ORDER BY rowid LIMIT 8").fetchall():
            self.heartbeat()
            try:
                if not await self.source.notify(row["message"]):
                    return
            except UNAVAILABLE:
                return
            with self.db:
                self.db.execute("DELETE FROM notices WHERE rowid=?", (row["rowid"],))

    async def tick(self):
        async with self.lock:
            for name, rule in self.config["faults"].items():
                self.heartbeat()
                row = self.db.execute("SELECT * FROM faults WHERE name=?", (name,)).fetchone()
                if row is None and "match" in rule:
                    continue
                try:
                    await self.visit(name, rule, row)
                except UNAVAILABLE:
                    self.first_bad.pop(name, None)
                    self.status(name, "source unavailable")
                    log.warning("%s could not verify", name)
            await self.deliver()

    async def visit(self, name, rule, row):
        check = rule["check"]
        fleet = await self.source.inventory() if "container" in check else []
        bad = await self.source.check(check, fleet)
        if not bad:
            self.first_bad.pop(name, None)
        if bad is None:
            self.status(name, "unknown")
            return
        if not bad:
            if row:
                self.recovered(row)
            return
        if row is None:
            self.trigger(name, wake=False)
            row = self.db.execute("SELECT * FROM faults WHERE name=?", (name,)).fetchone()
        if "match" not in rule:
            current = next(c.id for c in fleet if c.name == check["container"])
            previous, ready = self.first_bad.get(name, (None, 0))
            if current != previous:
                self.first_bad[name] = current, time.monotonic() + self.config["interval"]
                return
            if time.monotonic() < ready:
                return
        tries, now = row["tries"], self.now()
        if row["alerted"]:
            self.status(name, "needs help")
            return
        if now < row["due"]:
            self.status(name, "waiting")
            return
        waits = self.config["waits"]
        if tries >= len(waits):
            with self.db:
                self.result(name, "unresolved")
                self.db.execute("UPDATE faults SET alerted=1,status='needs help' WHERE name=?", (name,))
                history = self.db.execute(
                    "SELECT steps FROM attempts WHERE name=? ORDER BY rowid DESC LIMIT ?", (name, tries))
                tried = " / ".join(r[0] for r in reversed(history.fetchall()))
                self.notice(f"{name} still failing after {tries} attempts. Tried {tried}")
            return

        if not fleet:
            fleet = await self.source.inventory()
        if self.paused(fleet):
            self.status(name, "fleet paused")
            return
        plan = self.source.plan(rule["steps"], fleet)
        if not plan:
            self.status(name, "protected or missing")
            return
        steps = ", ".join("POST" if "post" in step else f"{k} {v}"
                          for step in rule["steps"] for k, v in step.items())
        if self.config["trial"]:
            if row["status"] != "would run":
                log.info("%s would run %s", name, steps)
                with self.db:
                    self.db.execute("INSERT INTO attempts VALUES (?,?,?,'trial')", (name, now, steps))
                    self.status(name, "would run")
            return

        with self.db:
            now = self.now()
            used = self.db.execute(
                "SELECT count(*) FROM attempts WHERE stamp>? AND result!='trial'", (now - 3600,)
            ).fetchone()[0]
            if used >= self.config["hourly"]:
                self.status(name, "hourly limit")
                return
            self.result(name, "unresolved")
            self.db.execute("UPDATE faults SET tries=tries+1,due=?,status='checking' WHERE name=?",
                            (now + waits[tries], name))
            self.db.execute("INSERT INTO attempts VALUES (?,?,?,'checking')", (name, now, steps))
        log.info("%s attempt %d: %s", name, tries + 1, steps)
        for position, (verb, value) in enumerate(plan):
            self.heartbeat()
            if position:
                fleet = await self.source.inventory()
                if self.paused(fleet) or self.source.plan(rule["steps"], fleet) != plan:
                    self.status(name, "plan paused")
                    return
            if not await self.source.act(verb, value):
                with self.db:
                    self.result(name, "failed")
                break

    @staticmethod
    def paused(fleet):
        active = [c for c in fleet if c.state in ("running", "restarting")]
        failing = sum(c.bad is True for c in active)
        return failing >= 2 and failing * 2 >= len(active)

    async def run(self):
        while True:
            self.wake.clear()
            try:
                await self.tick()
                self.heartbeat(self.config["interval"])
            except sqlite3.DatabaseError as error:
                self.deadline = 0
                self.first_bad.clear()
                log.error("History unavailable: %s", error)
            try:
                await asyncio.wait_for(self.wake.wait(), self.config["interval"])
            except TimeoutError:
                pass
