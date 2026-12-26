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


TONES = {"fixed": "good", "needs help": "bad", "unresolved": "bad", "failed": "bad", "source unavailable": "bad",
         "protected or missing": "bad"}

STYLE = """
:root{color-scheme:light dark;--back:#f5f6f4;--card:#fff;--text:#1c2526;--soft:#5b6a6b;--line:#dfe5e2;
--good:#1d7a4f;--bad:#b3372b;--busy:#8a6414}
@media(prefers-color-scheme:dark){:root{--back:#141918;--card:#1c2322;--text:#e8edeb;--soft:#9aa9a6;--line:#2d3735;
--good:#6fcf97;--bad:#f08a7e;--busy:#e0b45c}}
*{box-sizing:border-box}
body{font:1rem/1.5 system-ui,sans-serif;background:var(--back);color:var(--text);margin:0 auto;padding:1.5rem 1rem;max-width:62rem}
header{display:flex;align-items:center;justify-content:space-between}
h1{margin:0;font-size:1.6rem}
h2{font-size:1.1rem;margin:2rem 0 .6rem}
header strong{font-size:.9rem;border:1px solid var(--line);border-radius:2rem;padding:.25rem .8rem;color:var(--soft)}
table,p{width:100%;margin:0;background:var(--card);border:1px solid var(--line);border-radius:.75rem;border-spacing:0;text-align:left}
p{padding:1rem;color:var(--soft)}
th,td{padding:.7rem 1rem;overflow-wrap:anywhere}
th{font-size:.85rem;font-weight:500;color:var(--soft)}
td{border-top:1px solid var(--line)}
td:first-child{font-weight:600;min-width:11rem}
td:last-child{font-variant-numeric:tabular-nums;white-space:nowrap;color:var(--soft)}
.good{color:var(--good)}.bad{color:var(--bad)}.busy{color:var(--busy)}
.good,.bad,.busy{white-space:nowrap}
@media(max-width:40rem){
thead{position:absolute;clip-path:inset(50%);width:1px;overflow:hidden}
table,tbody,tr,td{display:block}
tr{padding:.6rem 0}
tr+tr{border-top:1px solid var(--line)}
td{display:grid;grid-template-columns:5rem 1fr;border:none;padding:.15rem 1rem}
td:before{content:attr(data-label);font-weight:400;color:var(--soft)}
}
"""


def page(engine):
    def cell(key, value):
        tone = f' class="{TONES.get(value, "busy")}"' if key in ("State", "Result") else ""
        return f'<td data-label="{key}"{tone}>{escape(str(value))}</td>'

    def table(title, columns, rows, empty):
        if not rows:
            return f"<h2>{title}</h2><p>{empty}</p>"
        header = "".join(f"<th>{key}</th>" for key in columns)
        body = "".join("<tr>" + "".join(map(cell, columns, row)) + "</tr>" for row in rows)
        return f"<h2>{title}</h2><table><thead><tr>{header}</tr></thead><tbody>{body}</tbody></table>"

    zone = ZoneInfo(os.getenv("TZ") or "UTC")

    def stamp(seconds):
        return datetime.fromtimestamp(seconds, zone).strftime("%b %d, %H:%M %Z")

    faults = [(name, status, tries, stamp(since)) for name, status, tries, since in
              engine.db.execute("SELECT name,status,tries,since FROM faults ORDER BY since DESC")]
    repairs = [(name, steps, result, stamp(at)) for name, steps, result, at in
               engine.db.execute("SELECT name,steps,result,stamp FROM attempts ORDER BY rowid DESC LIMIT 12")]
    mode = "Trial mode" if engine.config["trial"] else "Live repairs"
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{NAME.title()}</title><style>{STYLE}</style>
<header><h1>{NAME.title()}</h1><strong>{mode}</strong></header><main>
{table("Open faults", ["Fault", "State", "Tries", "Since"], faults, "Nothing is broken.")}
{table("Latest repairs", ["Fault", "Steps", "Result", "Time"], repairs, "Nothing repaired yet.")}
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
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(errors="surrogateescape"), expected):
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
