"""Free premium usernames, channel posts, the all-route channel scan and the join gate."""
import time
import unittest
import urllib.error
from datetime import timedelta
from unittest.mock import Mock

import bot
from bot import Bot, Lane, Store, available_trains, today

CHANNEL = '@chiptabor_channel'


def trains(*numbers, total=None):
    rows = [{'number': n, 'departureDate': '20.12.2026 06:10', 'brand': 'Afrosiyob', 'cars': [{'freeSeats': 3}]}
            for n in numbers]
    rows += [{'number': 'sold', 'departureDate': '20.12.2026 09:00', 'cars': [{'freeSeats': 0}]}] * ((total or 0) - len(numbers))
    return available_trains({'data': {'directions': {'forward': {'trains': rows}}}})


def message(uid, text, username=None):
    return {'message': {'chat': {'type': 'private'}, 'from': {'id': uid, 'username': username}, 'text': text}}


def callback(uid, data):
    return {'callback_query': {'id': 'c', 'from': {'id': uid}, 'message': {'chat': {'id': uid}}, 'data': data}}


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.tg = Mock()
        self.railway = Mock()
        self.railway.search.return_value = trains('762')
        self.lane = Lane('direct', self.railway, 0)
        self.bot = Bot(self.store, self.tg, {1}, lanes=[self.lane], channel=CHANNEL, scan_days=2)
        self.bot.stop = Mock()
        self.bot.stop.is_set.return_value = False
        self.date = (today() + timedelta(days=1)).isoformat()
        self.route = ('2900000', '2900700', self.date)

    def posts(self):
        out = []
        while not self.bot.posts.empty(): out.append(self.bot.posts.get())
        return out

    def test_new_free_premium_usernames(self):
        for uid, name in ((20, 'ODlLJONOV'), (21, 'AbdulboriyZokirov'), (22, 'shakhri16')):
            self.bot.handle(message(uid, '/start', name))
            self.assertTrue(self.store.premium(uid), name)

    def test_channel_posts_only_newly_available_trains(self):
        self.bot.channel_update(self.route, trains('762'))
        self.assertEqual(self.posts(), [], 'first sighting is remembered silently')
        self.bot.channel_update(self.route, trains('762'))
        self.assertEqual(self.posts(), [], 'same seats: no repeat post')
        self.bot.channel_update(self.route, trains('762', '764'))
        [(route, new)] = self.posts()
        self.assertEqual((route, list(new)), (self.route, ['764|20.12.2026 06:10']))
        self.bot.channel_update(self.route, trains())                 # sold out ...
        self.bot.channel_update(self.route, trains('762'))            # ... and back
        self.assertEqual(len(self.posts()), 1)

    def test_channel_state_survives_restart(self):
        self.bot.channel_update(self.route, trains('762'))
        again = Bot(self.store, self.tg, set(), lanes=[self.lane], channel=CHANNEL)
        again.channel_update(self.route, trains('762'))
        self.assertTrue(again.posts.empty())

    def test_channel_text_and_sender(self):
        text = self.bot.channel_text(self.route, trains('762'))
        self.assertIn('Toshkent → Samarqand', text)
        self.assertIn('762 Afrosiyob', text)
        self.bot.stop = Mock()
        self.bot.stop.is_set.side_effect = [False, True]
        self.bot.stop.wait.return_value = False
        self.bot.posts.put((self.route, trains('762')))
        self.bot.channel_sender()
        chat, sent, keyboard = self.tg.send.call_args.args
        self.assertEqual(chat, CHANNEL)
        self.assertEqual(keyboard[0][0]['url'], bot.BOOKING)

    def test_user_search_feeds_channel(self):
        self.bot.scan_days = 0
        self.store.add(10, *self.route)
        self.bot.check_due()
        self.store.db.execute('UPDATE watches SET next_check=0'); self.store.db.commit()
        self.bot.results.clear()
        self.railway.search.return_value = trains('762', '764')
        self.bot.check_due()
        self.assertEqual(len(self.posts()), 1)

    def test_scan_covers_every_pair_with_spare_budget_only(self):
        self.bot.check_due()                       # no watches: the scan takes the spare slot
        self.railway.search.assert_called_once()
        first = self.railway.search.call_args.args
        self.assertEqual(first[2], today().isoformat())
        self.assertEqual(len(self.bot.scan_queue), 17 * 16 * 2 - 1)
        self.lane.per_min = 6
        self.lane.next_free = 0
        self.bot.scan_next = 0
        self.store.add(10, '2900800', '2900000', self.date)   # a user's watch now needs the slot
        self.store.add(11, '2900930', '2900000', self.date)
        self.bot.check_due()
        self.assertEqual(self.railway.search.call_args.args[:2], ('2900800', '2900000'))
        self.assertEqual(self.railway.search.call_count, 2, 'second user route waits; scan waits too')

    def test_scan_starts_with_toshkent_pairs(self):
        self.bot.check_due()
        pairs = [r[:2] for r in [self.railway.search.call_args.args] + self.bot.scan_queue]
        self.assertTrue(all('2900000' in p for p in list(dict.fromkeys(pairs))[:32]))

    def test_scan_is_paced_to_half_the_budget(self):
        self.lane.per_min = 6
        self.bot.check_due()
        self.assertAlmostEqual(self.bot.scan_next, time.time() + 20, delta=1)   # 3 scans/min max
        self.lane.next_free = 0
        self.bot.check_due()
        self.railway.search.assert_called_once()

    def test_pairs_without_trains_are_skipped(self):
        self.railway.search.return_value = trains(total=0)
        for _ in range(2):                         # both scan days empty for the first pair
            self.bot.scan_next = 0
            self.bot.check_due()
        pair = self.railway.search.call_args.args[:2]
        self.assertGreater(self.bot.quiet[pair], time.time() + 3600)
        self.bot.scan_queue = []
        self.bot.scan_next = 0
        self.bot.check_due()
        self.assertNotEqual(self.railway.search.call_args.args[:2], pair)
        self.assertFalse(any(r[:2] == pair for r in self.bot.scan_queue))

    def test_scan_retries_same_route_when_ip_blocked(self):
        self.railway.search.side_effect = urllib.error.HTTPError(bot.BASE, 403, 'blocked', {}, None)
        self.bot.check_due()
        route = self.railway.search.call_args.args
        self.assertEqual(self.bot.scan_queue[0], route)
        self.tg.send.assert_not_called()

    # join gate

    def gated(self, status):
        self.bot.required_channel = CHANNEL
        self.tg.call.side_effect = lambda method, **kw: {'status': status} if method == 'getChatMember' else True

    def test_non_member_must_join_first(self):
        self.gated('left')
        self.bot.handle(message(10, '/new'))
        text, keyboard = self.tg.send.call_args.args[1:]
        self.assertIn('join our channel', text)
        self.assertEqual(keyboard[0][0]['url'], 'https://t.me/chiptabor_channel')
        self.assertEqual(keyboard[1][0]['callback_data'], 'check_join')
        self.assertNotIn(10, self.bot.states)
        self.bot.handle(callback(10, 'new'))
        self.assertIn('join our channel', self.tg.send.call_args.args[1])
        self.bot.handle(message(10, '/start'))          # language choice is still allowed
        self.assertIn('Tilni tanlang', self.tg.send.call_args.args[1])
        self.bot.handle(callback(10, 'lang:en'))
        self.assertIn('join our channel', self.tg.send.call_args.args[1])
        self.bot.handle(callback(10, 'check_join'))
        self.assertIn('haven’t joined', self.tg.send.call_args.args[1])

    def test_member_and_admin_pass(self):
        self.gated('member')
        self.bot.handle(callback(10, 'check_join'))
        self.assertIn('Train ticket tracker', self.tg.send.call_args.args[1])
        self.bot.handle(message(10, '/new'))
        self.assertEqual(self.bot.states[10]['step'], 'origin')
        self.gated('left')
        self.bot.handle(message(1, '/new'))                 # admin is exempt
        self.assertEqual(self.bot.states[1]['step'], 'origin')

    def test_membership_check_failure_does_not_lock_users_out(self):
        self.bot.required_channel = CHANNEL
        self.tg.call.side_effect = urllib.error.HTTPError('x', 400, 'member list is inaccessible', {}, None)
        self.assertTrue(self.bot.member(10))


if __name__ == '__main__': unittest.main()
