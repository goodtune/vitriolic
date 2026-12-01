"""
A soak of the scoreboard page under a profiler. Not part of the suite: it is
skipped unless SOAK_OUT names a file to write its measurements to.

    SOAK_OUT=/tmp/soak.json SOAK_SECONDS=240 SOAK_JITTER_MS=300 SOAK_CPU=4

SOAK_VIDEO names a directory to record the page to.
"""

import asyncio
import datetime
import json
import os
import random
import threading
import time

import pytest
from django.urls import reverse
from django.utils import timezone

from tests.e2e.test_compops import tournament  # noqa: F401
from tournamentcontrol.competition.models import Division, Match

OUT = os.environ.get("SOAK_OUT")
SECONDS = int(os.environ.get("SOAK_SECONDS", "180"))
JITTER_MS = int(os.environ.get("SOAK_JITTER_MS", "0"))
CPU = float(os.environ.get("SOAK_CPU", "1"))
# How long before the end of the run the period ends.
TAIL = int(os.environ.get("SOAK_TAIL", "10"))
VIDEO = os.environ.get("SOAK_VIDEO")

pytestmark = pytest.mark.skipif(not OUT, reason="SOAK_OUT is not set")


class JitterProxy:
    """
    A TCP proxy that holds each chunk from the server for a random time, in
    order, as a poor network does. The browser's requests are passed at once.
    """

    def __init__(self, host, port, jitter_ms):
        self.target = (host, port)
        self.jitter = jitter_ms / 1000
        self.loop = asyncio.new_event_loop()
        self.port = None
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.random = random.Random(7)

    def run(self):
        asyncio.set_event_loop(self.loop)
        server = self.loop.run_until_complete(
            asyncio.start_server(self.handle, "127.0.0.1", 0)
        )
        self.port = server.sockets[0].getsockname()[1]
        self.ready.set()
        self.loop.run_forever()

    async def pipe(self, reader, writer, delayed):
        try:
            while data := await reader.read(65536):
                if delayed and self.jitter:
                    # Mostly quick, now and then slow.
                    await asyncio.sleep(self.random.betavariate(1, 3) * self.jitter)
                writer.write(data)
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    async def handle(self, reader, writer):
        try:
            up_reader, up_writer = await asyncio.open_connection(*self.target)
        except OSError:
            writer.close()
            return
        # Held here until both are done: the loop keeps no hold on a task.
        await asyncio.gather(
            self.pipe(reader, up_writer, False), self.pipe(up_reader, writer, True)
        )

    def start(self):
        self.thread.start()
        self.ready.wait(5)
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)


PROBE = """
(() => {
  const log = (window.__soak = {changes: [], long: [], gaps: [], syncs: []});
  // What the clock reads at each frame the browser paints, when it changes.
  log.ticks = 0;
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) log.long.push([e.startTime, e.duration]);
    }).observe({entryTypes: ["longtask"]});
  } catch (e) {}
  // How late frames are: a gap between two animation frames over 34ms.
  let prev = performance.now();
  const frame = (t) => {
    if (t - prev > 34) log.gaps.push([t, t - prev]);
    prev = t;
    const el = document.getElementById("sb-time");
    const text = el ? el.textContent : null;
    if (text !== log.lastText) {
      log.lastText = text;
      log.changes.push([Date.now(), performance.now(), text]);
    }
    requestAnimationFrame(frame);
  };
  requestAnimationFrame(frame);
})();
"""


def test_scoreboard_soak(page, browser, asgi_live_server, tournament):  # noqa: F811
    if VIDEO:
        # A page of its own: the suite's pages are not recorded.
        size = {"width": 1280, "height": 720}
        recorded = browser.new_context(
            viewport=size, record_video_dir=VIDEO, record_video_size=size
        )
        page = recorded.new_page()
    match = tournament["match"]
    division = match.stage.division
    period_minutes = 40
    Division.objects.filter(pk=division.pk).update(
        periods=2, period_minutes=period_minutes, break_minutes=5
    )
    # The first period ends TAIL seconds before the run does.
    ends = timezone.now() + datetime.timedelta(seconds=SECONDS - TAIL)
    started = ends - datetime.timedelta(minutes=period_minutes)
    Match.objects.filter(pk=match.pk).update(clock_started_at=started)
    ends_ms = ends.timestamp() * 1000

    proxy = JitterProxy(asgi_live_server.host, asgi_live_server.port, JITTER_MS)
    base = proxy.start()
    names = {"competition": "pacific-cup", "season": "pc26", "ground": "field-1"}

    cdp = page.context.new_cdp_session(page)
    cdp.send("Performance.enable")
    cdp.send("HeapProfiler.enable")
    if CPU > 1:
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": CPU})
    page.add_init_script(PROBE)

    requests = []
    page.on(
        "request",
        lambda request: requests.append(
            [time.time(), request.url.replace(base, ""), request.resource_type]
        ),
    )
    page.goto(base + reverse("compops:scoreboard", kwargs=names), wait_until="commit")
    page.wait_for_selector("#sb-time")

    def metrics():
        cdp.send("HeapProfiler.collectGarbage")
        wanted = {
            "Nodes",
            "JSEventListeners",
            "JSHeapUsedSize",
            "Documents",
            "LayoutCount",
            "RecalcStyleCount",
            "ScriptDuration",
            "LayoutDuration",
            "RecalcStyleDuration",
            "TaskDuration",
        }
        got = {
            m["name"]: m["value"]
            for m in cdp.send("Performance.getMetrics")["metrics"]
            if m["name"] in wanted
        }
        got["scripts"] = page.evaluate("document.scripts.length")
        got["elements"] = page.evaluate("document.getElementsByTagName('*').length")
        got["at"] = time.time()
        return got

    samples = [metrics()]
    began = time.time()
    profile = None
    profiling = False
    while time.time() - began < SECONDS:
        page.wait_for_timeout(15000)
        samples.append(metrics())
        # Profile the last minute of the period.
        if not profiling and ends.timestamp() - time.time() < 75:
            cdp.send("Profiler.enable")
            cdp.send("Profiler.setSamplingInterval", {"interval": 500})
            cdp.send("Profiler.start")
            profiling = True
    if profiling:
        profile = cdp.send("Profiler.stop")["profile"]

    log = page.evaluate(
        "({changes: __soak.changes, long: __soak.long, gaps: __soak.gaps})"
    )
    proxy.stop()
    if VIDEO:
        # The recording is written when its page is closed.
        recorded.close()

    # Self time by function, from the profile's samples.
    top = []
    if profile:
        nodes = {node["id"]: node for node in profile["nodes"]}
        spent = {}
        for node_id, delta in zip(profile["samples"], profile["timeDeltas"]):
            frame = nodes[node_id]["callFrame"]
            key = "{}  {}:{}".format(
                frame["functionName"] or "(anonymous)",
                frame["url"].rsplit("/", 1)[-1],
                frame["lineNumber"],
            )
            spent[key] = spent.get(key, 0) + delta
        total = sum(spent.values())
        top = [
            [name, round(micros / 1000, 1), round(100 * micros / total, 2)]
            for name, micros in sorted(spent.items(), key=lambda kv: -kv[1])[:25]
        ]

    with open(OUT, "w") as handle:
        json.dump(
            {
                "seconds": SECONDS,
                "jitter_ms": JITTER_MS,
                "cpu": CPU,
                "ends_ms": ends_ms,
                "samples": samples,
                "requests": requests,
                "changes": log["changes"],
                "long": log["long"],
                "gaps": log["gaps"],
                "profile_top": top,
            },
            handle,
        )
