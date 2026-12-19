import json
import time
import unittest
from datetime import timedelta
from unittest.mock import Mock
from string import Formatter

from bot import Bot, Lane, Store, available_trains, parse_date, today
from i18n import TEXT


def response(trains):
    return {'data': {'directions': {'forward': {'trains': trains}}}}


def train(number='762', seats=3):
    return {'number': number, 'departureDate': '20.12.2026 06:10', 'brand': 'Afrosiyob',
            'cars': [{'freeSeats': seats}]}


class BotTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.tg = Mock()
        self.bot = Bot(self.store, self.tg, {1})
        self.railway = Mock()
        self.bot.lanes = [Lane('direct', self.railway, 0)]  # unlimited budget for these tests
        self.bot.stop = Mock()
        self.bot.stop.is_set.return_value = False
        self.date = (today() + timedelta(days=1)).isoformat()

    def check(self):
        self.bot.results.clear()
        self.bot.check_due()

    def test_parse_date_and_api_data(self):
        d = today() + timedelta(days=2)
        self.assertEqual(parse_date(d.strftime('%d.%m.%Y')), d.isoformat())
        with self.assertRaises(ValueError): parse_date((today() - timedelta(days=1)).isoformat())
        with self.assertRaises(ValueError): available_trains({'message': 'blocked'})
        self.assertEqual(available_trains({'data': {'directions': {}}, 'error': None}), {})
        with self.assertRaises(ValueError): available_trains({'data': {'directions': {}}, 'error': 'failed'})
        self.assertEqual(len(available_trains(response([train(seats=0), train('2', 4)]))), 1)

    def test_duplicate_watches_and_delete_ownership(self):
        self.assertTrue(self.store.add(10, '2900000', '2900700', self.date))
        self.assertFalse(self.store.add(10, '2900000', '2900700', self.date))
        wid = self.store.list(10)[0]['id']
        self.assertFalse(self.store.delete(11, wid))
        self.assertTrue(self.store.delete(10, wid))

    def test_deduped_search_and_alert_on_new_availability(self):
        for uid in (10, 11):
            self.store.add(uid, '2900000', '2900700', self.date)
            self.store.set_notify_mode(uid, 'tickets')
        seats = available_trains(response([train()]))
        self.railway.search.return_value = seats
        self.check()
        self.railway.search.assert_called_once()
        self.assertEqual(self.tg.send.call_count, 2)
        for uid in (10, 11): self.store.update(self.store.list(uid)[0]['id'], seats, 0)
        self.check()
        self.assertEqual(self.tg.send.call_count, 2)
        self.railway.search.return_value = {}
        for uid in (10, 11): self.store.update(self.store.list(uid)[0]['id'], seats, 0)
        self.check()
        for uid in (10, 11): self.store.update(self.store.list(uid)[0]['id'], [], 0)
        self.railway.search.return_value = seats
        self.check()
        self.assertEqual(self.tg.send.call_count, 4)

    def test_failure_preserves_keys_and_retries(self):
        self.store.add(10, '2900000', '2900700', self.date)
        wid = self.store.list(10)[0]['id']
        self.store.update(wid, ['old'], 0)
        self.railway.search.side_effect = RuntimeError('unavailable')
        self.check()
        watch = self.store.list(10)[0]
        self.assertEqual(json.loads(watch['last_keys']), ['old'])
        self.assertGreater(watch['next_check'], 0)
        self.assertIn('Could not check', self.tg.send.call_args.args[1])

    def test_notification_modes_and_errors(self):
        for uid in (10, 11):
            self.store.add(uid, '2900000', '2900700', self.date)
        self.store.set_notify_mode(11, 'tickets')
        self.railway.search.return_value = {}
        self.check()
        self.assertEqual(self.tg.send.call_count, 1)
        self.assertIn('No tickets found', self.tg.send.call_args.args[1])
        for uid in (10, 11): self.store.update(self.store.list(uid)[0]['id'], [], 0)
        self.railway.search.side_effect = RuntimeError('site unavailable')
        self.check()
        self.assertEqual(self.tg.send.call_count, 3)
        self.assertTrue(all('Could not check' in call.args[1] for call in self.tg.send.call_args_list[1:]))

    def test_named_users_and_admin_receive_free_fast_access(self):
        def message(uid, username):
            return {'message': {'chat': {'type': 'private'}, 'from': {'id': uid, 'username': username}, 'text': '/start'}}
        self.bot.handle(message(10, 'DoksBroo'))
        self.bot.handle(message(11, 'usmanov_saidakbar'))
        self.bot.handle(message(12, 'someone_else'))
        self.assertTrue(self.store.free_fast(1))
        self.assertTrue(self.store.free_fast(10))
        self.assertTrue(self.store.free_fast(11))
        self.assertFalse(self.store.free_fast(12))
        self.bot.create_invoice(10, 'day')
        self.assertIn(f'free {self.bot.fast_interval}-second', self.tg.send.call_args.args[1])
        self.store.add(10, '2900000', '2900700', self.date)
        self.railway.search.return_value = {}
        self.check()
        delay = self.store.list(10)[0]['next_check'] - time.time()
        self.assertGreater(delay, self.bot.fast_interval - 2)
        self.assertLessEqual(delay, self.bot.fast_interval)
        self.bot.handle(message(10, 'new_username'))
        self.assertFalse(self.store.free_fast(10))

    def test_only_admin_can_grant_premium(self):
        def message(uid, text):
            return {'message': {'chat': {'type': 'private'}, 'from': {'id': uid}, 'text': text}}
        self.bot.handle(message(2, '/grant 10'))
        self.assertFalse(self.store.premium(10))
        self.bot.handle(message(1, '/grant 10'))
        self.assertTrue(self.store.premium(10))
        self.bot.handle(message(1, '/revoke 10'))
        self.assertFalse(self.store.premium(10))

    def test_failed_send_does_not_consume_alert(self):
        self.store.add(10, '2900000', '2900700', self.date)
        self.railway.search.return_value = available_trains(response([train()]))
        self.tg.send.side_effect = RuntimeError('delivery failed')
        self.check()
        self.assertEqual(json.loads(self.store.list(10)[0]['last_keys']), [])

    def test_payment_validation_and_idempotent_extensions(self):
        payload = self.store.new_invoice(10, 10, 1)
        self.assertFalse(self.store.invoice_valid(11, payload, 'XTR', 10))
        self.assertFalse(self.store.invoice_valid(10, payload, 'XTR', 100))
        self.assertFalse(self.store.invoice_valid(10, payload, 'USD', 10))
        payment = {'invoice_payload': payload, 'currency': 'XTR', 'total_amount': 10,
                   'telegram_payment_charge_id': 'charge-1'}
        self.assertTrue(self.store.apply_payment(10, payment))
        first = self.store.db.execute('SELECT premium_until FROM users WHERE id=10').fetchone()[0]
        self.assertGreater(first, time.time() + 86000)
        self.assertFalse(self.store.apply_payment(10, payment))
        self.assertEqual(first, self.store.db.execute('SELECT premium_until FROM users WHERE id=10').fetchone()[0])
        second = self.store.new_invoice(10, 100, 30)
        self.store.apply_payment(10, {'invoice_payload': second, 'currency': 'XTR', 'total_amount': 100,
                                     'telegram_payment_charge_id': 'charge-2'})
        expiry = self.store.db.execute('SELECT premium_until FROM users WHERE id=10').fetchone()[0]
        self.assertEqual(expiry, first + 30 * 86400)
        self.assertTrue(self.store.premium(10))

    def test_checkout_and_package_invoice(self):
        self.bot.create_invoice(10, 'day')
        invoice_args = self.tg.call.call_args.kwargs
        self.assertEqual(invoice_args['prices'][0]['amount'], 10)
        query = {'id': 'q1', 'from': {'id': 10}, 'invoice_payload': invoice_args['payload'],
                 'currency': 'XTR', 'total_amount': 10}
        self.bot.handle({'pre_checkout_query': query})
        self.assertTrue(self.tg.call.call_args.kwargs['ok'])
        query['total_amount'] = 1
        self.bot.handle({'pre_checkout_query': query})
        self.assertFalse(self.tg.call.call_args.kwargs['ok'])

    def test_language_selection_and_confirmation(self):
        self.bot.handle({'message': {'chat': {'type': 'private'}, 'from': {'id': 10}, 'text': '/start'}})
        self.assertIn('Tilni tanlang', self.tg.send.call_args.args[1])
        self.bot.handle({'callback_query': {'id': 'c1', 'from': {'id': 10},
                                           'message': {'chat': {'id': 10}}, 'data': 'lang:uz'}})
        self.assertEqual(self.store.language(10), 'uz')
        self.assertIn('Poyezd', self.tg.send.call_args.args[1])
        self.bot.states[10] = {'step': 'date', 'origin': '2900000', 'destination': '2900700'}
        self.bot.save_date(10, self.date)
        self.assertIn('2 daqiqada', self.tg.send.call_args.args[1])
        self.assertEqual(self.tg.send.call_args.args[2][0][0]['callback_data'], 'premium')
        self.bot.handle({'callback_query': {'id': 'c2', 'from': {'id': 10},
                                           'message': {'chat': {'id': 10}}, 'data': 'lang:ru'}})
        self.assertEqual(self.store.language(10), 'ru')
        self.assertIn('Отслеживание', self.tg.send.call_args.args[1])
        self.assertEqual(self.bot.station(10, '2900000'), 'Ташкент')

    def test_translation_placeholders_match(self):
        for key, translations in TEXT.items():
            fields = [{field for _, field, _, _ in Formatter().parse(value) if field}
                      for value in translations]
            self.assertEqual(fields[0], fields[1], key)
            self.assertEqual(fields[0], fields[2], key)


if __name__ == '__main__': unittest.main()
