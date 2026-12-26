"""Only local configuration and Docker's own IDs select operations."""

import asyncio
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp

PROJECT = "com.docker.compose.project"
SERVICE = "com.docker.compose.service"


@dataclass
class Container:
    id: str
    name: str
    service: str
    state: str
    bad: bool | None

    @classmethod
    def read(cls, item):
        labels = item.get("Labels") or {}
        service = labels.get(PROJECT, "") + "/" + labels.get(SERVICE, "")
        state, status = item["State"], item["Status"]
        identity = item["Id"]
        if not re.fullmatch("[a-f0-9]{64}", identity) or not state:
            raise ValueError
        bad = None
        if state in ("exited", "dead", "restarting"):
            bad = True
        elif state == "running" and status and "(health: starting)" not in status:
            bad = status.endswith("(unhealthy)")
        # Legacy links add /parent/alias entries in arbitrary order.
        names = [s[1:] for s in item["Names"] if re.fullmatch("/[^/]+", s)]
        if len(names) != 1 and state != "dead":
            raise ValueError
        return cls(identity, names[0] if len(names) == 1 else "", service, state, bad)


class Sources:
    def __init__(self, config, session):
        self.config = config
        self.session = session
        self.base = config["docker"].rstrip("/") + "/v1.47/containers/"

    async def inventory(self):
        async with self.session.get(self.base + "json?all=1", allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError
            return [Container.read(item) for item in await response.json()]

    async def check(self, check, fleet):
        """True means broken. None means no reliable reading."""
        if "container" in check:
            return next((c.bad for c in fleet if c.name == check["container"]), None)
        if "http" in check:
            try:
                async with self.session.get(check["http"], allow_redirects=False) as response:
                    return not 200 <= response.status < 300
            except aiohttp.ClientConnectorError as exc:
                return True if isinstance(exc.os_error, ConnectionRefusedError) else None
        url = check["prometheus"].rstrip("/") + "/api/v1/query"
        async with self.session.get(url, params={"query": check["query"]}, allow_redirects=False) as response:
            if response.status != 200:
                return None
            body = await response.json()
            if body["status"] != "success" or body.get("warnings"):
                return None
            data = body["data"]
            if data["resultType"] != "vector" or not isinstance(data["result"], list):
                return None
            for item in data["result"]:
                if not isinstance(item["metric"], dict) or item["value"][1] != "1":
                    return None
            return bool(data["result"])

    def plan(self, steps, fleet):
        """Validate the whole list before reserving the first operation."""
        plan = []
        protected = self.config["never"]
        for step in steps:
            verb, value = next(iter(step.items()))
            if verb in ("post", "command"):
                target = urlsplit(value).hostname if verb == "post" else value
                if target in protected:
                    return []
                plan.append((verb, value))
                continue
            targets = [c for c in fleet if (c.name if verb == "restart" else c.service) == value]
            if not targets:
                return []
            for c in sorted(targets, key=lambda c: c.name):
                if not c.name or c.name in protected or c.service.split("/")[-1] in protected:
                    return []
                plan.append(("restart", c.id))
        return plan

    async def act(self, verb, value):
        if verb == "command":
            sink = asyncio.subprocess.DEVNULL
            child = await asyncio.create_subprocess_exec(
                *self.config["commands"][value], stdin=sink, stdout=sink, stderr=sink,
                env={"PATH": "/usr/bin:/bin"})
            try:
                return await asyncio.wait_for(child.wait(), timeout=30) == 0
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
        url = self.base + value + "/restart" if verb == "restart" else value
        async with self.session.post(url, allow_redirects=False) as response:
            return 200 <= response.status < 300

    async def notify(self, message):
        async with self.session.post(self.config["notify"], json={"message": message},
                                     allow_redirects=False) as response:
            return 200 <= response.status < 300


def matches(match, body):
    if not isinstance(body, dict):
        return False
    if "alertmanager" in match:
        alerts = body.get("alerts")
        return isinstance(alerts, list) and any(
            isinstance(alert, dict) and alert.get("status") == "firing"
            and isinstance(alert.get("labels"), dict)
            and match["alertmanager"].items() <= alert["labels"].items()
            for alert in alerts)
    if "kuma" in match:
        monitor, beat = body.get("monitor"), body.get("heartbeat")
        return (isinstance(monitor, dict) and monitor.get("name") == match["kuma"]
                and isinstance(beat, dict) and type(beat.get("status")) is int and beat["status"] == 0)
    return body.get("endpoint") == match["gatus"] and body.get("status") == "TRIGGERED"


UNAVAILABLE = (aiohttp.ClientError, TimeoutError, OSError, ValueError, KeyError,
               TypeError, IndexError, AttributeError)
