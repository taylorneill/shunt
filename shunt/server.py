"""The sampling loop and the two web servers (camp Wi-Fi and outside)."""

import asyncio
import logging
import time
from collections import deque
from pathlib import Path

import aiohttp
from aiohttp import web

from .alerts import AlertEngine
from . import backup
from .auth import COOKIE, SESSION_SECONDS, Auth
from .config import Config
from .inbox import MOST
from .metrics import expected
from .simulator import Simulator
from .store import Store
from .summary import Summary

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
RANGES = (24, 72, 168, 720)
SUMMARY_SECONDS = 300
BACKUP_CHECK_SECONDS = 600
BACKFILL_SECONDS = 3 * 86400
BACKFILL_STEP = 120
PUBLIC = {"/login", "/style.css"}
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


class Monitor:
    """Owns the readings: takes them, stores them, and checks for alerts."""

    def __init__(self, config: Config):
        self.config = config
        Path(config.data_dir).mkdir(parents=True, exist_ok=True)
        self.store = Store(config.database)
        latest = self.store.latest()
        if config.source == "simulator":
            self.source = Simulator(config, {name: value for name, (_, value) in latest.items()})
        else:
            from .camp import Camp  # only load the device libraries if they are used

            self.source = Camp(config, latest)
        self.started = time.time()
        self.last = max((ts for ts, _ in latest.values()), default=0)
        self.summary = Summary(config, self.store, self.source)
        self.alerts = AlertEngine(config, self.store, self.source.simulated)
        self.backup_ok: bool | None = None  # unknown until the first try
        self._charted = frozenset(expected(config))
        # Waiting to be stored. Normally emptied at once; kept while the disk refuses.
        self._samples: deque = deque(maxlen=20_000)
        self._raw: deque = deque(maxlen=MOST)

    def backfill(self, now: float) -> None:
        """Give the simulated camp a past, and cover any time the app was off."""
        ts = max(self.last, now - BACKFILL_SECONDS) + BACKFILL_STEP
        batches = []
        while ts < now:
            batches.append((ts, self.source.step(ts, BACKFILL_STEP)))
            ts += BACKFILL_STEP
        self.store.add(batches)
        self.store.summarize(self.config.tz)
        self.last = ts - BACKFILL_STEP

    def sample(self, now: float) -> None:
        elapsed = min(max(0.0, now - self.last), BACKFILL_STEP)
        self._collect(now, self.source.step(now, elapsed))
        self.last = now
        self.store.record(list(self._samples), list(self._raw))
        self._samples.clear()
        self._raw.clear()
        # After a start, give real devices time to report before calling them silent.
        if self.source.simulated or now - self.started > self.config.stale_seconds:
            self.alerts.update(self.summary.now(now), now, self.backup_ok)

    def _collect(self, now: float, latest: dict[str, float]) -> None:
        def charted(readings: dict[str, float]) -> dict[str, float]:
            return {name: value for name, value in readings.items() if name in self._charted}

        self._samples.append((now, charted(latest)))
        if self.source.simulated:
            self._raw.append((now, latest))
            return
        for ts, readings, late in self.source.take():
            self._raw.append((ts, readings))
            if late:  # it was never the latest, but belongs in the charts
                self._samples.append((ts, charted(readings)))

    def back_up(self, now: float) -> None:
        if backup.is_due(self.config, now):
            try:
                log.info("Backed up to %s", backup.back_up(self.config, now))
                self.backup_ok = True
            except Exception as error:
                log.warning("Could not back up, will retry: %s", error)
                self.backup_ok = False

    def state(self) -> dict:
        state = self.summary.now(time.time())
        state["alerts"] = [
            {"key": key, **alert} for key, alert in self.store.active_alerts().items()
        ]
        state["unsent"] = len(self.store.unsent())
        return state

    async def sample_forever(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.sample, time.time())
            except Exception:
                log.exception("Could not take readings")
            await asyncio.sleep(self.config.sample_seconds)

    async def summarize_forever(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.store.summarize, self.config.tz)
            except Exception:
                log.exception("Could not sum up the readings")
            await asyncio.sleep(SUMMARY_SECONDS)

    async def back_up_forever(self) -> None:
        while True:
            await asyncio.to_thread(self.back_up, time.time())
            await asyncio.sleep(BACKUP_CHECK_SECONDS)

    async def send_forever(self) -> None:
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    await self.alerts.send_pending(session, time.time())
                except Exception:
                    log.exception("Could not send alerts")
                await asyncio.sleep(30)


def make_app(monitor: Monitor, auth: Auth | None = None) -> web.Application:
    """The dashboard. With `auth`, every page except the login needs a session."""

    @web.middleware
    async def guard(request: web.Request, handler):
        if auth and request.path not in PUBLIC:
            if not auth.valid_session(request.cookies.get(COOKIE)):
                if request.path.startswith("/api/"):
                    raise web.HTTPUnauthorized()
                raise web.HTTPSeeOther("/login")
        return await handler(request)

    async def add_headers(_request, response) -> None:
        response.headers.update(HEADERS)

    def page(name: str):
        async def handler(_request):
            return web.FileResponse(STATIC / name)

        return handler

    async def state(_request):
        return web.json_response(await asyncio.to_thread(monitor.state))

    async def history(request):
        hours = request.query.get("hours", "24")
        if hours not in map(str, RANGES):
            raise web.HTTPBadRequest(text=f"hours must be one of {RANGES}")
        return web.json_response(
            await asyncio.to_thread(monitor.summary.history, time.time(), int(hours))
        )

    async def login(request):
        form = await request.post()
        result = await auth.check(str(form.get("password", "")))
        if result is None:
            raise web.HTTPTooManyRequests(text="Too many tries. Wait a minute.")
        if not result:
            raise web.HTTPSeeOther("/login#wrong")
        response = web.HTTPSeeOther("/")
        response.set_cookie(
            COOKIE,
            auth.new_session(),
            max_age=SESSION_SECONDS,
            httponly=True,
            samesite="Lax",
            secure=request.headers.get("X-Forwarded-Proto") == "https",
        )
        raise response

    app = web.Application(middlewares=[guard], client_max_size=4096)
    app.on_response_prepare.append(add_headers)
    app.router.add_get("/", page("index.html"))
    app.router.add_get("/api/state", state)
    app.router.add_get("/api/history", history)
    for name in ("style.css", "app.js", "chart.js"):
        app.router.add_get(f"/{name}", page(name))
    if auth:
        app.router.add_get("/login", page("login.html"))
        app.router.add_post("/login", login)
    return app


def password_file(config: Config) -> Path:
    return Path(config.data_dir) / "password"


async def serve(config: Config) -> None:
    monitor = Monitor(config)
    if monitor.source.simulated:
        await asyncio.to_thread(monitor.backfill, time.time())
    runners = []

    async def start(app: web.Application, host: str, port: int) -> None:
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        runners.append(runner)
        await web.TCPSite(runner, host, port).start()

    try:
        await start(make_app(monitor), config.local_host, config.local_port)
        log.info("Camp dashboard: http://localhost:%d", config.local_port)
        if password_file(config).exists():
            auth = Auth(password_file(config))
            await start(make_app(monitor, auth), config.remote_host, config.remote_port)
            log.info("Outside view, with login: port %d", config.remote_port)
        else:
            log.info("Outside view is off. Run `python -m shunt set-password` to allow it.")
        jobs = [monitor.sample_forever(), monitor.send_forever(), monitor.summarize_forever()]
        if config.backup.folder:
            jobs.append(monitor.back_up_forever())
        else:
            log.info("Backups are off. Set a folder under [backup] in config.toml.")
        if not monitor.source.simulated:
            jobs.append(monitor.source.run())
        await asyncio.gather(*jobs)
    finally:
        for runner in runners:
            await runner.cleanup()
        monitor.store.close()
