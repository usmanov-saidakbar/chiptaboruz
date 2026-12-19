"""Request saving: shared results, request budget, paid priority, lanes and blocks."""
import time
import unittest
import urllib.error
import urllib.request
from datetime import timedelta
from unittest.mock import Mock

import bot
from bot import Bot, Lane, Store, available_trains, parse_lanes, today

ROUTE_A = ('2900000', '2900700')
ROUTE_B = ('2900000', '2900800')


def trains(number='762'):
    return available_trains({'data': {'directions': {'forward': {'trains': [
        {'number': number, 'departureDate': '20.12.2026 06:10', 'brand': 'Afrosiyob', 'cars': [{'freeSeats': 3}]}]}}}})


def http_error(code, retry_after=None):
    return urllib.error.HTTPError(bot.BASE, code, 'blocked', {'Retry-After': retry_after} if retry_after else {}, None)


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.tg = Mock()
        self.railway = Mock()
        self.railway.search.return_value = trains()
        self.lane = Lane('direct', self.railway, 0)
        self.bot = Bot(self.store, self.tg, set(), lanes=[self.lane])
        self.bot.stop = Mock()
        self.bot.stop.is_set.return_value = False
        self.date = (today() + timedelta(days=1)).isoformat()

    def watch(self, uid, route=ROUTE_A, premium=False, next_check=0):
        self.store.add(uid, route[0], route[1], self.date)
        if premium: self.store.set_premium(uid, True)
        wid = [w for w in self.store.list(uid) if (w['origin'], w['destination']) == route][0]['id']
        self.store.db.execute('UPDATE watches SET next_check=? WHERE id=?', (next_check, wid))
        self.store.db.commit()
        return wid

    def next_check(self, wid):
        return self.store.db.execute('SELECT next_check FROM watches WHERE id=?', (wid,)).fetchone()[0]

    # 1. One search per route per interval, shared by everyone

    def test_paid_and_free_watchers_share_one_search(self):
        self.watch(10, premium=True)
        free = self.watch(11, next_check=time.time() + 5)   # not due together with the paid watch
        self.bot.check_due()
        self.assertEqual(self.railway.search.call_count, 1)
        self.store.db.execute('UPDATE watches SET next_check=0 WHERE id=?', (free,)); self.store.db.commit()
        self.bot.check_due()
        self.assertEqual(self.railway.search.call_count, 1, 'free watch reuses the fresh paid result')
        self.assertEqual(self.tg.send.call_count, 2, 'both users were still notified')
        self.assertAlmostEqual(self.next_check(free), time.time() + bot.NORMAL_INTERVAL, delta=2)

    def test_new_watch_reuses_recent_result(self):
        self.watch(10)
        self.bot.check_due()
        self.watch(12)
        self.bot.check_due()
        self.assertEqual(self.railway.search.call_count, 1)

    def test_stale_result_is_searched_again(self):
        free = self.watch(10)
        self.bot.check_due()
        route = (*ROUTE_A, self.date)
        self.bot.results[route] = (time.time() - bot.NORMAL_INTERVAL / 2 - 1, trains())
        self.store.db.execute('UPDATE watches SET next_check=0 WHERE id=?', (free,)); self.store.db.commit()
        self.bot.check_due()
        self.assertEqual(self.railway.search.call_count, 2)

    # 2. Request budget, spread evenly, paid routes first

    def test_budget_spaces_searches_and_serves_paid_first(self):
        self.lane.per_min = 6   # one search every 10 s
        self.watch(10, ROUTE_A, next_check=time.time() - 20)                # free, waiting longest
        self.watch(11, ROUTE_B, premium=True, next_check=time.time() - 10)  # paid
        self.assertTrue(self.bot.check_due(), 'second route waits for budget')
        self.assertEqual(self.railway.search.call_args.args[:2], ROUTE_B)
        self.assertAlmostEqual(self.lane.next_free, time.time() + 10, delta=1)
        self.bot.check_due()
        self.assertEqual(self.railway.search.call_count, 1, 'no burst: still inside the 10 s gap')
        self.tg.send.assert_called_once()   # the waiting free user got no error message
        self.lane.next_free = 0
        self.assertFalse(self.bot.check_due())
        self.assertEqual(self.railway.search.call_args.args[:2], ROUTE_A)

    def test_late_free_route_is_not_starved_by_paid_routes(self):
        self.lane.per_min = 6
        self.watch(10, ROUTE_A, next_check=time.time() - bot.NORMAL_INTERVAL - 5)   # free, a full interval late
        self.watch(11, ROUTE_B, premium=True, next_check=time.time() - 1)
        self.bot.check_due()
        self.assertEqual(self.railway.search.call_args.args[:2], ROUTE_A)

    def test_new_free_watch_does_not_jump_paid_routes(self):
        self.lane.per_min = 6
        self.watch(10, ROUTE_A, next_check=0)                              # brand-new free watch
        self.watch(11, ROUTE_B, premium=True, next_check=time.time() - 1)
        self.bot.check_due()
        self.assertEqual(self.railway.search.call_args.args[:2], ROUTE_B)

    def test_session_requests_count_against_budget(self):
        railway = Mock(requests=0)

        def search(*route):
            railway.requests += 3   # new session: two page loads plus the search
            return {}
        railway.search.side_effect = search
        lane = Lane('direct', railway, 6)
        started = time.time()
        lane.search(*ROUTE_A, self.date)
        self.assertAlmostEqual(lane.next_free, started + 30, delta=1)

    def test_scheduler_sleeps_until_budget_frees(self):
        self.assertEqual(self.bot.pause(False), 2)
        self.lane.next_free = time.time() + 1
        self.assertAlmostEqual(self.bot.pause(True), 1, delta=0.1)

    # 3/5. Blocks: retry on another lane, back off exponentially, lower the budget

    def test_block_moves_search_to_other_lane(self):
        blocked = Mock(); blocked.search.side_effect = http_error(403)
        blocked_lane = Lane('direct', blocked, 6)
        self.bot.lanes = [blocked_lane, self.lane]
        self.watch(10)
        self.bot.check_due()
        self.railway.search.assert_called_once()
        self.assertNotIn('Could not check', self.tg.send.call_args.args[1])
        self.assertAlmostEqual(blocked_lane.blocked_until, time.time() + bot.BLOCK_COOLDOWN, delta=2)
        self.assertEqual(blocked_lane.per_min, 4.8)
        blocked_lane.blocked_until = blocked_lane.next_free = 0
        self.assertTrue(blocked_lane.failed(http_error(403), time.time()))
        self.assertAlmostEqual(blocked_lane.blocked_until, time.time() + 2 * bot.BLOCK_COOLDOWN, delta=2)
        blocked_lane.succeeded()
        self.assertEqual(blocked_lane.strikes, 0)

    def test_all_lanes_blocked_reports_error_and_honours_retry_after(self):
        self.railway.search.side_effect = http_error(429, '900')
        wid = self.watch(10)
        other = self.watch(11, ROUTE_B)
        self.bot.check_due()
        self.assertEqual(self.railway.search.call_count, 1, 'blocked IP is not hit again for the next route')
        self.assertEqual(self.tg.send.call_count, 2)
        self.assertIn('15 minute', self.tg.send.call_args.args[1])
        for w in (wid, other):
            self.assertAlmostEqual(self.next_check(w), time.time() + 900, delta=2)

    def test_route_error_does_not_pause_the_ip(self):
        def search(origin, dest, date):
            if (origin, dest) == ROUTE_A: raise ValueError('Unexpected railway response')
            return trains()
        self.railway.search.side_effect = search
        bad = self.watch(10, ROUTE_A)
        self.watch(11, ROUTE_B)
        self.bot.check_due()
        self.assertEqual(self.railway.search.call_count, 2)
        self.assertTrue(self.lane.ready(time.time()))
        self.assertAlmostEqual(self.next_check(bad), time.time() + bot.ERROR_COOLDOWN, delta=2)

    def test_timeout_counts_as_a_block(self):
        # The railway's firewall blocks by silently dropping connections.
        self.lane.per_min = self.lane.configured = 1
        self.railway.search.side_effect = urllib.error.URLError('timed out')
        self.watch(10)
        self.bot.check_due()
        self.assertAlmostEqual(self.lane.blocked_until, time.time() + bot.BLOCK_COOLDOWN, delta=2)
        self.assertEqual(self.lane.strikes, 1)
        self.assertEqual(self.lane.per_min, 0.8)
        self.assertIn('Could not check', self.tg.send.call_args.args[1])

    def test_session_failure_is_a_short_pause(self):
        self.railway.search.side_effect = RuntimeError('Railway did not provide a search session')
        self.watch(10)
        self.bot.check_due()
        self.assertAlmostEqual(self.lane.blocked_until, time.time() + bot.ERROR_COOLDOWN, delta=2)
        self.assertEqual(self.lane.strikes, 0)

    def test_budget_recovers_after_quiet_hours(self):
        lane = Lane('direct', Mock(), 1)
        lane.failed(urllib.error.URLError('timed out'), time.time())
        self.assertEqual(lane.per_min, 0.8)
        lane.succeeded()
        self.assertEqual(lane.per_min, 0.8, 'no recovery right after a block')
        lane.succeeded(time.time() + bot.RECOVER_EVERY + 1)
        self.assertEqual(lane.per_min, 0.9)
        lane.succeeded(time.time() + 2 * bot.RECOVER_EVERY + 2)
        self.assertEqual(lane.per_min, 1)
        lane.succeeded(time.time() + 9 * bot.RECOVER_EVERY)
        self.assertEqual(lane.per_min, 1, 'never above the configured budget')

    def test_parse_lanes(self):
        lanes = parse_lanes('direct, http://user:pw@100.64.0.2:8080', 5)
        self.assertEqual([l.name for l in lanes], ['direct', '100.64.0.2:8080'])
        proxies = [h for h in lanes[1].railway.opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(proxies[0].proxies['https'], 'http://user:pw@100.64.0.2:8080')
        self.assertEqual([l.per_min for l in lanes], [5, 5])
        self.assertEqual([l.name for l in parse_lanes('', 5)], ['direct'])
        with self.assertRaises(ValueError): parse_lanes('socks5://127.0.0.1:9050', 5)

    # 4. Paid interval is configurable and the texts follow it

    def test_fast_interval_drives_schedule_and_texts(self):
        self.bot.fast_interval = 45
        wid = self.watch(10, premium=True)
        self.bot.check_due()
        self.assertAlmostEqual(self.next_check(wid), time.time() + 45, delta=2)
        self.assertEqual(self.bot.tr(10, 'premium_button'), '⚡ 45-second tracking')
        self.store.set_language(10, 'ru')
        self.assertIn('каждые 45 сек.', self.bot.tr(10, 'fast_confirmation'))
        self.store.set_language(10, 'uz')
        self.assertIn('har 45 soniyada', self.bot.tr(10, 'fast_confirmation'))


class RunLoopTests(unittest.TestCase):
    def test_broken_update_is_skipped_and_dead_thread_exits(self):
        tg = Mock()
        b = Bot(Store(':memory:'), tg, set(), lanes=[Lane('direct', Mock(), 0)])
        b.scheduler = lambda: b.stop.wait()          # a healthy background thread
        calls = {'n': 0}

        def call(method, **kw):
            calls['n'] += 1
            if calls['n'] <= 3: return [{'update_id': 7, 'message': {}}]   # same broken update 3 times
            if calls['n'] == 4:
                self.assertEqual(kw['offset'], 8, 'broken update skipped after 3 tries')
                return [{'update_id': 8, 'message': {}}]
            raise KeyboardInterrupt
        tg.call.side_effect = call
        b.handle = Mock(side_effect=lambda u: (_ for _ in ()).throw(RuntimeError('bug')) if u['update_id'] == 7 else None)
        original_sleep = bot.time.sleep
        bot.time.sleep = lambda s: None
        try: b.run()
        finally: bot.time.sleep = original_sleep
        self.assertEqual(b.handle.call_count, 4)

    def test_dead_background_thread_exits_for_restart(self):
        b = Bot(Store(':memory:'), Mock(), set(), lanes=[Lane('direct', Mock(), 0)])
        b.scheduler = lambda: None                    # thread ends immediately
        original_sleep = bot.time.sleep
        b.tg.call.side_effect = lambda *a, **k: (original_sleep(0.2), [])[1]
        with self.assertRaises(SystemExit): b.run()


if __name__ == '__main__': unittest.main()
