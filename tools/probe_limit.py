#!/usr/bin/env python3
"""Find the railway site's request limit for this machine's IP.

Searches one route with the bot's own Railway class, starting slow and speeding
up stage by stage. Stops at the first block (HTTP 403/429 or a dropped
connection), then checks with growing gaps until the block lifts, to measure
how long it lasts. Writes one line per request to stdout.

    python3 tools/probe_limit.py                 # 60,30,20,15,10 s stages, 10 min each
    python3 tools/probe_limit.py --stages 30,15 --stage-minutes 5

Run it from the same machine/IP the bot uses, with the bot stopped, or the
bot's own requests will be counted against the same limit.
"""
import argparse
import os
import sys
import time
import urllib.error
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from bot import Railway  # noqa: E402


def log(msg):
    print(time.strftime('%H:%M:%S'), msg, flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--stages', default='60,30,20,15,10', help='seconds between searches, per stage')
    p.add_argument('--stage-minutes', type=float, default=10)
    p.add_argument('--origin', default='2900000')
    p.add_argument('--dest', default='2900700')
    p.add_argument('--date', default=(date.today() + timedelta(days=3)).isoformat())
    p.add_argument('--max-block-minutes', type=float, default=90)
    a = p.parse_args()

    railway = Railway()
    http = {'n': 0}
    real_open = railway.opener.open

    def counting_open(*args, **kw):
        http['n'] += 1
        return real_open(*args, **kw)
    railway.opener.open = counting_open

    def attempt():
        started = time.monotonic()
        try:
            trains = railway.search(a.origin, a.dest, a.date)
            return True, f'ok {len(trains)} trains with seats', time.monotonic() - started
        except urllib.error.HTTPError as exc:
            return False, f'HTTP {exc.code}', time.monotonic() - started
        except Exception as exc:
            return False, f'{type(exc).__name__}: {exc}', time.monotonic() - started

    t0 = time.monotonic()
    searches = 0
    log(f'route {a.origin}->{a.dest} {a.date}; stages {a.stages}s x {a.stage_minutes} min')
    for interval in [float(x) for x in a.stages.split(',')]:
        stage_end = time.monotonic() + a.stage_minutes * 60
        log(f'--- stage: every {interval:g}s')
        while time.monotonic() < stage_end:
            tick = time.monotonic()
            ok, info, took = attempt()
            searches += 1
            log(f'search #{searches} every={interval:g}s http_total={http["n"]} {took:.2f}s {info}')
            if not ok:
                elapsed = (time.monotonic() - t0) / 60
                log(f'BLOCKED at stage {interval:g}s after {searches} searches / {http["n"]} HTTP requests '
                    f'in {elapsed:.1f} min')
                measure_block(attempt, a.max_block_minutes)
                return
            time.sleep(max(0, interval - (time.monotonic() - tick)))
    log(f'NO BLOCK: {searches} searches / {http["n"]} HTTP requests in {(time.monotonic() - t0) / 60:.1f} min')


def measure_block(attempt, max_minutes):
    blocked_at = time.monotonic()
    gap = 60
    while (time.monotonic() - blocked_at) / 60 < max_minutes:
        time.sleep(gap)
        ok, info, _ = attempt()
        mins = (time.monotonic() - blocked_at) / 60
        log(f'block check +{mins:.1f} min: {info}')
        if ok:
            log(f'UNBLOCKED within {mins:.1f} min (previous check {gap // 60} min earlier was still blocked)')
            return
        gap = min(gap * 2, 600)
    log(f'STILL BLOCKED after {max_minutes:g} min')


if __name__ == '__main__':
    main()
