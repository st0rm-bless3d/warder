import asyncio
import hmac
import json
import logging
import os
import time
from contextlib import suppress
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

import aiohttp
import yaml
from aiohttp import web

from . import NAME
from .engine import Engine
from .sources import UNAVAILABLE, matches


def page(engine):
    def table(title, columns, rows, empty):
        if not rows:
            return f"<h2>{title}</h2><p>{empty}</p>"
        header = "".join(f"<th>{key}</th>" for key in columns)
        body = ""
        for row in rows:
            cells = "".join(f'<td data-label="{key}">{escape(str(v))}</td>'
                            for key, v in zip(columns, row))
            body += f"<tr>{cells}</tr>"
        return f"<h2>{title}</h2><table><thead><tr>{header}</tr></thead><tbody>{body}</tbody></table>"

    zone = ZoneInfo(os.getenv("TZ", "America/New_York"))

    def stamp(seconds):
        return datetime.fromtimestamp(seconds, zone).strftime("%b %d, %H:%M %Z")

    faults = [(name, status, tries, stamp(since)) for name, status, tries, since in
              engine.db.execute("SELECT name,status,tries,since FROM faults ORDER BY since DESC")]
    repairs = [(name, steps, result, stamp(at)) for name, steps, result, at in
               engine.db.execute("SELECT name,steps,result,stamp FROM attempts ORDER BY rowid DESC LIMIT 12")]
    mode = "Trial mode" if engine.config["trial"] else "Live repairs"
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{NAME}</title>
<style>
*{{box-sizing:border-box}}
body{{font:1rem/1.6 system-ui,sans-serif;background:#f7f7f2;color:#192d32;margin:4% auto;padding:0 5%;max-width:66rem}}
header{{display:flex;align-items:center;justify-content:space-between;border-bottom:3px solid #174843}}
h1{{margin:.4rem 0;font:700 2.3rem Georgia,serif}}
h2{{font-size:1.3rem;margin:2rem 0 .6rem}}
strong{{color:#115e50}}
table{{border-collapse:collapse;text-align:left;width:100%;background:white}}
th,td,p{{padding:.75rem;border-bottom:1px solid #cedbd8;overflow-wrap:anywhere}}
th,p{{color:#435a5e;background:#e7eeea}}
td:first-child{{font-weight:600}}
td:last-child{{font-variant-numeric:tabular-nums;white-space:nowrap}}
@media(max-width:40rem){{
thead{{position:absolute;clip-path:inset(50%);width:1px;overflow:hidden}}
table,tbody,tr,td{{display:block}}
tr{{border-bottom:2px solid #64817b;padding:.5rem 0}}
td{{display:grid;grid-template-columns:6rem 1fr;border:none;padding:.2rem .6rem}}
td:before{{content:attr(data-label);font-weight:400;color:#435a5e}}
}}
</style><header><h1>{NAME}</h1><strong>{mode}</strong></header><main>
{table("Open faults", ["Fault","State","Tries","Since"], faults, "No open faults.")}
{table("Latest repairs", ["Fault","Steps","Result","Time"], repairs, "No attempts yet.")}
</main></html>"""


def app(config, database):
    site = web.Application(client_max_size=131072)

    async def worker(app):
        nonlocal engine, task
        timeout = aiohttp.ClientTimeout(total=25, connect=5)
        async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()) as session:
            engine = Engine(config, database, session)
            task = asyncio.create_task(engine.run())
            try:
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                engine.db.close()

    async def health(request):
        ok = not task.done() and time.monotonic() < engine.deadline
        try:
            await engine.source.inventory()
        except UNAVAILABLE:
            ok = False
        return web.Response(status=200 if ok else 503, text="ok\n" if ok else "stalled\n")

    async def metrics(request):
        lines = []
        for key, table in (("open_faults", "faults"), ("attempts_total", "attempts"),
                           ("pending_messages", "notices")):
            count = engine.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            lines.append(f"{NAME}_{key} {count}")
        return web.Response(text="\n".join(lines) + "\n")

    async def index(request):
        return web.Response(text=page(engine), content_type="text/html", headers={
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"})

    async def hook(request):
        expected = ("Bearer " + config["token"]).encode()
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), expected):
            raise web.HTTPUnauthorized()
        try:
            body = json.loads(await request.read())
        except (ValueError, RecursionError):
            raise web.HTTPBadRequest() from None
        for key, rule in config["faults"].items():
            if "match" in rule and matches(rule["match"], body):
                engine.trigger(key)
        return web.Response(status=202)

    engine = task = None
    site.cleanup_ctx.append(worker)
    site.router.add_get("/", index)
    site.router.add_get("/health", health)
    site.router.add_get("/metrics", metrics)
    site.router.add_post("/hook", hook)
    return site


def main():
    from .config import load

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        config = load("/config.yml")
    except (OSError, ValueError, AttributeError, TypeError, KeyError, yaml.YAMLError, RecursionError):
        raise SystemExit("Check the configuration and HOOK_TOKEN.") from None
    web.run_app(app(config, "/data/history.db"), host=os.getenv("BIND", "0.0.0.0"),
                port=8080, access_log=None, print=None)
