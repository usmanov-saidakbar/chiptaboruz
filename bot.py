#!/usr/bin/env python3
"""Uzbekistan Railways ticket alerts, using Python's standard library only."""
import json
import logging
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar
from i18n import translate

BASE = 'https://eticket.uzrailpass.uz'
BOOKING = BASE + '/uz/pages/trains-page'
CONTACT = 'https://t.me/usmanov_saidakbar'
PACKAGES = {'day': (10, 1), 'month': (100, 30)}
FREE_FAST_USERNAMES = {'usmanov_saidakbar', 'doksbroo'}
TZ = timezone(timedelta(hours=5), 'Asia/Tashkent')
STATIONS = {
    '2900000': 'Toshkent', '2900700': 'Samarqand', '2900800': 'Buxoro',
    '2900680': 'Andijon', '2900920': 'Margilon', '2900850': 'Guliston',
    '2900720': 'Jizzax', '2900750': 'Qarshi', '2900880': 'Qo‘qon',
    '2900940': 'Namangan', '2900930': 'Navoiy', '2900970': 'Nukus',
    '2900255': 'Termiz', '2900790': 'Urganch', '2900172': 'Xiva',
    '2900104': 'Miskin', '2900693': 'Pop',
}
RUSSIAN_STATIONS = dict(zip(STATIONS, [
    'Ташкент', 'Самарканд', 'Бухара', 'Андижан', 'Маргилан', 'Гулистан',
    'Джизак', 'Карши', 'Коканд', 'Наманган', 'Навои', 'Нукус', 'Термез',
    'Ургенч', 'Хива', 'Мискин', 'Пап']))
LOG = logging.getLogger('ticketbot')


def today():
    return datetime.now(TZ).date()


def parse_date(value):
    for fmt in ('%Y-%m-%d', '%d.%m.%Y'):
        try:
            d = datetime.strptime(value, fmt).date()
            if d < today() or d > today() + timedelta(days=365):
                raise ValueError('Date out of range')
            return d.isoformat()
        except ValueError:
            pass
    raise ValueError('Invalid date')


def available_trains(payload):
    """Reject malformed/error responses instead of mistaking them for no tickets."""
    try:
        directions = payload['data']['directions']
        # The railway currently returns an empty directions object for some
        # searches with no forward results, instead of an empty trains list.
        if directions == {} and payload.get('error') is None:
            return {}
        trains = directions['forward']['trains']
        if not isinstance(trains, list):
            raise ValueError('trains is not a list')
        result = {}
        for train in trains:
            cars = train.get('cars') or []
            seats = sum(max(0, int(c.get('freeSeats') or 0)) for c in cars)
            if seats:
                number = str(train.get('number') or '?')
                departure = str(train.get('departureDate') or '?')
                key = number + '|' + departure
                result[key] = {'number': number, 'departure': departure,
                               'brand': str(train.get('brand') or ''), 'seats': seats}
        return result
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError('Unexpected railway response') from exc


class Railway:
    def __init__(self):
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.headers = {'User-Agent': 'Mozilla/5.0 (compatible; TicketAlertBot/1.0)',
                        'Accept-Language': 'uz', 'Accept': 'application/json',
                        'device-type': 'BROWSER', 'X-Custom-Language': 'uz'}

    def bootstrap(self):
        self.jar.clear()
        for path in ('/uz/home', '/api/v1/line-runner'):
            with self.opener.open(urllib.request.Request(BASE + path, headers=self.headers), timeout=20) as res:
                res.read()
        if not any(c.name == '__Host-tass-flow' and not c.is_expired() for c in self.jar):
            raise RuntimeError('Railway did not provide a search session')

    def search(self, origin, destination, date):
        if not any(c.name == '__Host-tass-flow' and not c.is_expired() for c in self.jar):
            self.bootstrap()
        body = {'directions': {'forward': {'date': date, 'depStationCode': origin,
                                           'arvStationCode': destination}}, 'routeType': 'INTERCITY'}
        req = urllib.request.Request(BASE + '/api/v3/handbook/trains/list',
            data=json.dumps(body).encode(), headers={**self.headers, 'Content-Type': 'application/json'})
        try:
            with self.opener.open(req, timeout=25) as res:
                return available_trains(json.load(res))
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                # Re-establish the ordinary session on the next scheduled attempt.
                self.jar.clear()
            raise


class Store:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, premium INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS watches (
              id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, origin TEXT NOT NULL,
              destination TEXT NOT NULL, date TEXT NOT NULL, last_keys TEXT NOT NULL DEFAULT '[]',
              next_check REAL NOT NULL DEFAULT 0, UNIQUE(user_id, origin, destination, date));
            CREATE TABLE IF NOT EXISTS invoices (
              payload TEXT PRIMARY KEY, user_id INTEGER NOT NULL, stars INTEGER NOT NULL,
              days INTEGER NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS payments (
              charge_id TEXT PRIMARY KEY, payload TEXT NOT NULL, user_id INTEGER NOT NULL,
              stars INTEGER NOT NULL, paid_at REAL NOT NULL);
        ''')
        columns = {row['name'] for row in self.db.execute('PRAGMA table_info(users)')}
        if 'premium_until' not in columns:
            self.db.execute('ALTER TABLE users ADD COLUMN premium_until REAL NOT NULL DEFAULT 0')
        if 'language' not in columns:
            self.db.execute("ALTER TABLE users ADD COLUMN language TEXT NOT NULL DEFAULT 'en'")
        if 'free_fast' not in columns:
            self.db.execute('ALTER TABLE users ADD COLUMN free_fast INTEGER NOT NULL DEFAULT 0')
        if 'notify_mode' not in columns:
            self.db.execute("ALTER TABLE users ADD COLUMN notify_mode TEXT NOT NULL DEFAULT 'all'")
        self.db.commit()

    def user(self, uid):
        with self.lock:
            self.db.execute('INSERT OR IGNORE INTO users(id) VALUES (?)', (uid,))
            self.db.commit()

    def premium(self, uid):
        with self.lock:
            row = self.db.execute('SELECT premium, premium_until, free_fast FROM users WHERE id=?', (uid,)).fetchone()
            return bool(row and (row['premium'] or row['free_fast'] or row['premium_until'] > time.time()))

    def free_fast(self, uid):
        with self.lock:
            row = self.db.execute('SELECT free_fast FROM users WHERE id=?', (uid,)).fetchone()
            return bool(row and row['free_fast'])

    def set_free_fast(self, uid, enabled):
        with self.lock:
            self.user(uid)
            row = self.db.execute('SELECT free_fast FROM users WHERE id=?', (uid,)).fetchone()
            if bool(row['free_fast']) != enabled:
                self.db.execute('UPDATE users SET free_fast=? WHERE id=?', (int(enabled), uid))
                self.db.execute('UPDATE watches SET next_check=0 WHERE user_id=?', (uid,))
                self.db.commit()

    def set_notify_mode(self, uid, mode):
        if mode not in ('all', 'tickets'): raise ValueError('Unsupported notification mode')
        with self.lock:
            self.user(uid)
            self.db.execute('UPDATE users SET notify_mode=? WHERE id=?', (mode, uid))
            self.db.commit()

    def language(self, uid):
        with self.lock:
            row = self.db.execute('SELECT language FROM users WHERE id=?', (uid,)).fetchone()
            return row['language'] if row else 'en'

    def set_language(self, uid, language):
        if language not in ('uz', 'ru', 'en'): raise ValueError('Unsupported language')
        with self.lock:
            self.user(uid)
            self.db.execute('UPDATE users SET language=? WHERE id=?', (language, uid))
            self.db.commit()

    def new_invoice(self, uid, stars, days):
        payload = 'fast_' + uuid.uuid4().hex
        with self.lock:
            self.db.execute('INSERT INTO invoices VALUES (?,?,?,?,?)', (payload, uid, stars, days, time.time()))
            self.db.commit()
        return payload

    def invoice_valid(self, uid, payload, currency, amount):
        with self.lock:
            row = self.db.execute('SELECT * FROM invoices WHERE payload=?', (payload,)).fetchone()
            used = self.db.execute('SELECT 1 FROM payments WHERE payload=?', (payload,)).fetchone()
            return bool(row and not used and row['user_id'] == uid and currency == 'XTR' and row['stars'] == amount)

    def apply_payment(self, uid, payment):
        payload = payment.get('invoice_payload', '')
        charge = payment.get('telegram_payment_charge_id', '')
        with self.lock:
            if not charge:
                raise ValueError('Missing charge ID')
            if self.db.execute('SELECT 1 FROM payments WHERE charge_id=?', (charge,)).fetchone():
                return False
            if not self.invoice_valid(uid, payload, payment.get('currency'), payment.get('total_amount')):
                raise ValueError('Payment does not match an unpaid invoice')
            invoice = self.db.execute('SELECT * FROM invoices WHERE payload=?', (payload,)).fetchone()
            self.user(uid)
            try:
                self.db.execute('INSERT INTO payments VALUES (?,?,?,?,?)', (charge, payload, uid, invoice['stars'], time.time()))
                self.db.execute('UPDATE users SET premium_until=MAX(premium_until, ?) + ? WHERE id=?',
                                (time.time(), invoice['days'] * 86400, uid))
                self.db.execute('UPDATE watches SET next_check=0 WHERE user_id=?', (uid,))
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
            return True

    def set_premium(self, uid, value):
        with self.lock:
            self.user(uid)
            self.db.execute('UPDATE users SET premium=? WHERE id=?', (int(value), uid))
            self.db.execute('UPDATE watches SET next_check=0 WHERE user_id=?', (uid,))
            self.db.commit()

    def add(self, uid, origin, dest, date):
        with self.lock:
            self.user(uid)
            cur = self.db.execute('INSERT OR IGNORE INTO watches(user_id,origin,destination,date) VALUES(?,?,?,?)', (uid, origin, dest, date))
            self.db.commit()
            return bool(cur.rowcount)

    def list(self, uid):
        with self.lock:
            return self.db.execute('SELECT * FROM watches WHERE user_id=? ORDER BY id', (uid,)).fetchall()

    def delete(self, uid, wid):
        with self.lock:
            cur = self.db.execute('DELETE FROM watches WHERE id=? AND user_id=?', (wid, uid))
            self.db.commit()
            return bool(cur.rowcount)

    def due(self):
        with self.lock:
            self.db.execute('DELETE FROM watches WHERE date < ?', (today().isoformat(),))
            self.db.commit()
            return self.db.execute('''SELECT watches.*, users.notify_mode, (users.premium OR users.free_fast OR users.premium_until > ?) AS premium FROM watches
                JOIN users ON users.id=watches.user_id WHERE next_check<=? ORDER BY next_check''', (time.time(), time.time())).fetchall()

    def update(self, wid, keys, delay):
        with self.lock:
            self.db.execute('UPDATE watches SET last_keys=?, next_check=? WHERE id=?',
                            (json.dumps(sorted(keys)), time.time() + delay, wid))
            self.db.commit()


class Telegram:
    def __init__(self, token, test_mode=False):
        self.url = 'https://api.telegram.org/bot' + token + ('/test/' if test_mode else '/')

    def call(self, method, **params):
        req = urllib.request.Request(self.url + method, data=json.dumps(params).encode(),
                                     headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=40) as res:
            result = json.load(res)
        if not result.get('ok'):
            raise RuntimeError('Telegram API error')
        return result['result']

    def send(self, chat, text, keyboard=None):
        args = {'chat_id': chat, 'text': text, 'disable_web_page_preview': True}
        if keyboard is not None:
            args['reply_markup'] = {'inline_keyboard': keyboard}
        return self.call('sendMessage', **args)


def button(text, data=None, url=None):
    return {'text': text, **({'url': url} if url else {'callback_data': data})}


class Bot:
    def __init__(self, store, telegram, admins):
        self.db, self.tg, self.admins = store, telegram, admins
        self.states = {}
        self.railway = Railway()
        self.stop = threading.Event()
        for admin in admins:
            self.db.set_free_fast(admin, True)

    def tr(self, uid, key, **values):
        return translate(self.db.language(uid), key, **values)

    def station(self, uid, code):
        names = RUSSIAN_STATIONS if self.db.language(uid) == 'ru' else STATIONS
        return names.get(code, code)

    def language_menu(self, uid):
        self.states.pop(uid, None)
        self.db.user(uid)
        self.tg.send(uid, '🌐 Tilni tanlang / Выберите язык / Choose a language:', [
            [button('🇺🇿 O‘zbekcha', 'lang:uz')], [button('🇷🇺 Русский', 'lang:ru')],
            [button('🇬🇧 English', 'lang:en')]])

    def start(self, uid):
        self.states.pop(uid, None)
        self.db.user(uid)
        welcome = self.tr(uid, 'welcome')
        if self.db.free_fast(uid):
            welcome += '\n\n' + self.tr(uid, 'free_fast_active')
        self.tg.send(uid, welcome, [
            [button(self.tr(uid, 'new'), 'new')], [button(self.tr(uid, 'list_button'), 'list')],
            [button(self.tr(uid, 'premium_button'), 'premium')],
            [button(self.tr(uid, 'notifications'), 'notifications')],
            [button(self.tr(uid, 'language'), 'language')], [button(self.tr(uid, 'contact'), url=CONTACT)]])

    def notification_menu(self, uid):
        self.tg.send(uid, self.tr(uid, 'notifications_prompt'), [
            [button(self.tr(uid, 'notify_all'), 'notify:all')],
            [button(self.tr(uid, 'notify_tickets'), 'notify:tickets')]])

    def premium_menu(self, uid):
        if self.db.free_fast(uid):
            self.tg.send(uid, self.tr(uid, 'free_fast_active'))
            return
        self.tg.send(uid, self.tr(uid, 'premium_menu'), [
                         [button(self.tr(uid, 'day'), 'buy:day')],
                         [button(self.tr(uid, 'month'), 'buy:month')],
                         [button(self.tr(uid, 'contact'), url=CONTACT)]])

    def create_invoice(self, uid, package):
        if self.db.free_fast(uid):
            self.tg.send(uid, self.tr(uid, 'free_fast_active'))
            return
        if package not in PACKAGES: return
        stars, days = PACKAGES[package]
        payload = self.db.new_invoice(uid, stars, days)
        self.tg.call('sendInvoice', chat_id=uid, title=self.tr(uid, 'invoice_title', days=days),
                     description=self.tr(uid, 'invoice_desc', days=days),
                     payload=payload, currency='XTR', prices=[{'label': self.tr(uid, 'invoice_label'), 'amount': stars}],
                     provider_token='', start_parameter='fast-tracking')

    def stations(self, uid, step):
        self.states[uid] = {'step': step} if step == 'origin' else self.states[uid]
        self.states[uid]['step'] = step
        items = [button(self.station(uid, code), 'station:' + code) for code in STATIONS]
        keyboard = [items[i:i+2] for i in range(0, len(items), 2)]
        keyboard.append([button(self.tr(uid, 'cancel'), 'cancel')])
        self.tg.send(uid, self.tr(uid, step), keyboard)

    def dates(self, uid):
        self.states[uid]['step'] = 'date'
        days = [today() + timedelta(days=n) for n in range(14)]
        buttons = [button(d.strftime('%d.%m'), 'date:' + d.isoformat()) for d in days]
        self.tg.send(uid, self.tr(uid, 'date_prompt'),
                     [buttons[i:i+2] for i in range(0, len(buttons), 2)] + [[button(self.tr(uid, 'cancel'), 'cancel')]])

    def save_date(self, uid, value):
        state = self.states.get(uid)
        if not state or state.get('step') != 'date':
            self.tg.send(uid, self.tr(uid, 'new_again'))
            return
        try:
            date = parse_date(value)
        except ValueError:
            self.tg.send(uid, self.tr(uid, 'invalid_date'))
            return
        added = self.db.add(uid, state['origin'], state['destination'], date)
        self.states.pop(uid, None)
        message = self.tr(uid, 'tracking' if added else 'already', origin=self.station(uid, state['origin']),
                          destination=self.station(uid, state['destination']), date=date) + '\n\n'
        if self.db.premium(uid):
            message += self.tr(uid, 'fast_confirmation')
            keyboard = None
        else:
            message += self.tr(uid, 'normal_confirmation')
            keyboard = [[button(self.tr(uid, 'get_fast'), 'premium')]]
        self.tg.send(uid, message + '\n\n' + self.tr(uid, 'manage') + '\n' + self.tr(uid, 'notifications_hint'), keyboard)

    def show_list(self, uid):
        watches = self.db.list(uid)
        if not watches:
            self.tg.send(uid, self.tr(uid, 'no_watches'))
            return
        self.tg.send(uid, self.tr(uid, 'watches'), [
            [button(f"❌ {self.station(uid, w['origin'])} → {self.station(uid, w['destination'])} · {w['date']}", 'delete:' + str(w['id']))]
            for w in watches])

    def handle(self, update):
        msg = update.get('message')
        cb = update.get('callback_query')
        checkout = update.get('pre_checkout_query')
        sender = (checkout or cb or msg or {}).get('from')
        if sender and 'id' in sender:
            username = (sender.get('username') or '').casefold()
            self.db.set_free_fast(sender['id'], sender['id'] in self.admins or username in FREE_FAST_USERNAMES)
        if checkout:
            valid = not self.db.free_fast(checkout['from']['id']) and self.db.invoice_valid(checkout['from']['id'], checkout.get('invoice_payload', ''),
                                          checkout.get('currency'), checkout.get('total_amount'))
            args = {'pre_checkout_query_id': checkout['id'], 'ok': valid}
            if not valid: args['error_message'] = self.tr(checkout['from']['id'], 'checkout_error')
            self.tg.call('answerPreCheckoutQuery', **args)
            return
        if msg and msg.get('successful_payment'):
            uid = msg['from']['id']
            try:
                applied = self.db.apply_payment(uid, msg['successful_payment'])
            except ValueError:
                LOG.exception('Payment needs manual review for user %s', uid)
                for admin in self.admins:
                    try: self.tg.send(admin, f'Payment for user {uid} needs manual review. Check the logs and Telegram payment records.')
                    except Exception: LOG.warning('Could not alert admin %s', admin)
                self.tg.send(uid, self.tr(uid, 'payment_review'))
                return
            if applied:
                try: self.tg.send(uid, self.tr(uid, 'payment_ok'))
                except Exception: LOG.warning('Could not send payment confirmation to %s', uid)
            return
        if cb:
            self.tg.call('answerCallbackQuery', callback_query_id=cb['id'])
            uid = cb['from']['id']
            if cb.get('message', {}).get('chat', {}).get('id') != uid:
                return
            data = cb.get('data', '')
            state = self.states.get(uid)
            if data.startswith('lang:') and data[5:] in ('uz', 'ru', 'en'):
                self.db.set_language(uid, data[5:]); self.start(uid)
            elif data == 'language': self.language_menu(uid)
            elif data == 'new': self.stations(uid, 'origin')
            elif data == 'cancel': self.states.pop(uid, None); self.tg.send(uid, self.tr(uid, 'cancelled'))
            elif data == 'list': self.show_list(uid)
            elif data == 'premium': self.premium_menu(uid)
            elif data == 'notifications': self.notification_menu(uid)
            elif data in ('notify:all', 'notify:tickets'):
                mode = data.split(':', 1)[1]
                self.db.set_notify_mode(uid, mode)
                self.tg.send(uid, self.tr(uid, 'notify_all_saved' if mode == 'all' else 'notify_tickets_saved'))
            elif data.startswith('buy:'): self.create_invoice(uid, data[4:])
            elif data.startswith('delete:') and data[7:].isdigit():
                self.tg.send(uid, self.tr(uid, 'stopped' if self.db.delete(uid, int(data[7:])) else 'not_found'))
            elif data.startswith('station:') and state and state.get('step') in ('origin', 'destination'):
                code = data[8:]
                if code not in STATIONS: return
                if state['step'] == 'origin':
                    state['origin'] = code
                    self.stations(uid, 'destination')
                elif code == state['origin']:
                    self.tg.send(uid, self.tr(uid, 'different'))
                else:
                    state['destination'] = code
                    self.dates(uid)
            elif data.startswith('date:'): self.save_date(uid, data[5:])
            return
        if not msg or msg.get('chat', {}).get('type') != 'private' or not msg.get('text'): return
        uid = msg['from']['id']
        text = msg['text'].strip()
        command = text.split()[0].split('@')[0].lower()
        if command in ('/start', '/language'): self.language_menu(uid)
        elif command == '/help': self.start(uid)
        elif command == '/new': self.stations(uid, 'origin')
        elif command == '/list': self.show_list(uid)
        elif command == '/cancel': self.states.pop(uid, None); self.tg.send(uid, self.tr(uid, 'cancelled'))
        elif command == '/myid': self.tg.send(uid, self.tr(uid, 'id', id=uid))
        elif command == '/premium': self.premium_menu(uid)
        elif command == '/notifications': self.notification_menu(uid)
        elif command == '/paysupport': self.tg.send(uid, self.tr(uid, 'pay_support'), [[button(self.tr(uid, 'contact'), url=CONTACT)]])
        elif command in ('/grant', '/revoke') and uid in self.admins:
            parts = text.split()
            if len(parts) != 2 or not parts[1].isdigit():
                self.tg.send(uid, 'Usage: /grant USER_ID or /revoke USER_ID')
                return
            target = int(parts[1]); enabled = command == '/grant'
            self.db.set_premium(target, enabled)
            self.tg.send(uid, f"{'Enabled' if enabled else 'Disabled'} 10-second tracking for {target}.")
            try: self.tg.send(target, self.tr(target, 'interval'))
            except Exception: LOG.warning('Could not notify user %s about interval change', target)
        elif self.states.get(uid, {}).get('step') == 'date': self.save_date(uid, text)
        else: self.tg.send(uid, self.tr(uid, 'help'))

    def check_due(self):
        groups = {}
        for w in self.db.due():
            groups.setdefault((w['origin'], w['destination'], w['date']), []).append(w)
        for index, ((origin, dest, date), watches) in enumerate(groups.items()):
            if self.stop.is_set(): break
            try:
                trains = self.railway.search(origin, dest, date)
            except Exception as exc:
                LOG.warning('Railway check failed for %s → %s on %s: %s', origin, dest, date, exc)
                # Preserve last known availability. Back off if blocked or unavailable.
                delay = 300
                if isinstance(exc, urllib.error.HTTPError):
                    try: delay = max(delay, int(exc.headers.get('Retry-After', '0')))
                    except (ValueError, TypeError, AttributeError): pass
                for w in watches:
                    try:
                        self.tg.send(w['user_id'], self.tr(w['user_id'], 'check_error',
                            origin=self.station(w['user_id'], origin), destination=self.station(w['user_id'], dest),
                            date=date, minutes=max(1, (delay + 59) // 60)))
                    except Exception: LOG.warning('Could not send check error to user %s', w['user_id'])
                    self.db.update(w['id'], json.loads(w['last_keys']), delay)
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 429):
                    # A block can apply to the whole IP, not just this route.
                    for pending in list(groups.values())[index + 1:]:
                        for w in pending:
                            try:
                                self.tg.send(w['user_id'], self.tr(w['user_id'], 'check_error',
                                    origin=self.station(w['user_id'], w['origin']), destination=self.station(w['user_id'], w['destination']),
                                    date=w['date'], minutes=max(1, (delay + 59) // 60)))
                            except Exception: LOG.warning('Could not send check error to user %s', w['user_id'])
                            self.db.update(w['id'], json.loads(w['last_keys']), delay)
                    break
                continue
            for w in watches:
                old = set(json.loads(w['last_keys']))
                fresh = set(trains) - old
                current = set(trains)
                try:
                    if fresh or w['notify_mode'] == 'all':
                        uid = w['user_id']
                        reported = set(trains) if w['notify_mode'] == 'all' else fresh
                        lines = [self.tr(uid, 'alert' if reported else 'no_tickets', origin=self.station(uid, origin), destination=self.station(uid, dest)),
                                 self.tr(uid, 'date', date=date)]
                        for key in sorted(reported):
                            t = trains[key]
                            lines.append(self.tr(uid, 'seats', **t))
                        if reported:
                            lines.append('\n' + self.tr(uid, 'alert_end'))
                            keyboard = [[button(self.tr(uid, 'book'), url=BOOKING)]]
                        else:
                            keyboard = None
                        self.tg.send(uid, '\n'.join(lines)[:4000], keyboard)
                    self.db.update(w['id'], current, 10 if w['premium'] else 120)
                except Exception as exc:
                    LOG.warning('Notification failed for user %s: %s', w['user_id'], exc)
                    self.db.update(w['id'], old, 10 if w['premium'] else 120)
            self.stop.wait(1)  # Space out different searches against the railway service.

    def scheduler(self):
        while not self.stop.is_set():
            try: self.check_due()
            except Exception: LOG.exception('Scheduler failed')
            self.stop.wait(2)

    def run(self):
        worker = threading.Thread(target=self.scheduler, daemon=True)
        worker.start()
        offset = 0
        LOG.info('Bot started')
        try:
            while True:
                try:
                    updates = self.tg.call('getUpdates', offset=offset, timeout=25,
                                           allowed_updates=['message', 'callback_query', 'pre_checkout_query'])
                    for update in updates:
                        try:
                            self.handle(update)
                            offset = update['update_id'] + 1
                        except Exception:
                            LOG.exception('Could not handle Telegram update; retrying')
                            time.sleep(2)
                            break
                except Exception:
                    LOG.exception('Telegram polling failed; retrying')
                    time.sleep(5)
        except KeyboardInterrupt:
            LOG.info('Stopping')
        finally:
            self.stop.set()
            worker.join(timeout=30)


def main():
    # Environment variables take precedence over an optional local .env file.
    if os.path.isfile('.env'):
        with open('.env', encoding='utf-8') as config:
            for raw in config:
                line = raw.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                if key.strip() in ('TELEGRAM_BOT_TOKEN', 'ADMIN_USER_IDS', 'DATABASE_PATH', 'LOG_LEVEL', 'TELEGRAM_TEST_MODE'):
                    os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    logging.basicConfig(level=os.getenv('LOG_LEVEL', 'INFO'), format='%(asctime)s %(levelname)s %(message)s')
    token = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
    if not token: raise SystemExit('Set TELEGRAM_BOT_TOKEN before starting the bot.')
    try: admins = {int(x.strip()) for x in os.getenv('ADMIN_USER_IDS', '').split(',') if x.strip()}
    except ValueError: raise SystemExit('ADMIN_USER_IDS must contain numeric Telegram user IDs.')
    test_mode = os.getenv('TELEGRAM_TEST_MODE', '').lower() in ('1', 'true', 'yes')
    Bot(Store(os.getenv('DATABASE_PATH', 'tickets.sqlite3')), Telegram(token, test_mode), admins).run()


if __name__ == '__main__': main()
