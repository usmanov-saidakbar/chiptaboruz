#!/usr/bin/env python3
"""Uzbekistan Railways ticket alerts, using Python's standard library only."""
import json
import logging
import os
import queue
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar
from i18n import translate

BASE = 'https://eticket.uzrailpass.uz'
BOOKING = BASE + '/uz/pages/trains-page'
CONTACT = 'https://t.me/usmanov_saidakbar'
PACKAGES = {'day': (10, 1), 'month': (100, 30)}
FREE_FAST_USERNAMES = {'usmanov_saidakbar', 'doksbroo', 'odlljonov', 'abdulboriyzokirov', 'shakhri16'}
NORMAL_INTERVAL = 120        # seconds between checks for free users (the texts say "2 minutes")
DEFAULT_FAST_INTERVAL = 60   # seconds between checks for paid users; FAST_INTERVAL_SECONDS overrides
DEFAULT_PER_MIN = 1          # railway searches per minute per IP; RAILWAY_MAX_PER_MIN overrides.
                             # Measured 2026-12-19: 3/min got the IP blocked after ~7 min, 2/min held 10 min.
MIN_PER_MIN = 0.5            # a block never lowers a lane's budget below this
RECOVER_EVERY = 3600         # after a block, each quiet hour raises the budget 10% back towards the setting
BLOCK_COOLDOWN = 600         # first pause after a block; the measured ban lasts 4-8 min. Doubles on repeats
MAX_BLOCK_COOLDOWN = 3600
ERROR_COOLDOWN = 120         # pause after a non-block failure (e.g. no session cookie)
STATS_EVERY = 600            # log request statistics this often (seconds)
DEFAULT_CHANNEL = '@chiptabor_channel'  # ALERT_CHANNEL / REQUIRED_CHANNEL override
DEFAULT_SCAN_DAYS = 2        # the channel scan covers today and the next days; CHANNEL_SCAN_DAYS overrides
SCAN_SHARE = 0.5             # the scan may use at most this share of the request budget, and only spare budget
SCAN_FRESH = 300             # skip scanning a route a user search covered this recently (seconds)
QUIET_FOR = 86400            # a station pair with no trains at all on every scanned date is skipped this long
MEMBER_CACHE = 600           # trust a confirmed channel membership this long (seconds)
CHANNEL_POST_GAP = 3         # seconds between channel posts (Telegram allows ~20 a minute per chat)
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


class Trains(dict):
    """Trains with free seats, keyed number|departure. `total` counts every train that day, sold out or not."""
    total = None


def available_trains(payload):
    """Reject malformed/error responses instead of mistaking them for no tickets."""
    try:
        directions = payload['data']['directions']
        # The railway currently returns an empty directions object for some
        # searches with no forward results, instead of an empty trains list.
        if directions == {} and payload.get('error') is None:
            empty = Trains()
            empty.total = 0
            return empty
        trains = directions['forward']['trains']
        if not isinstance(trains, list):
            raise ValueError('trains is not a list')
        result = Trains()
        result.total = len(trains)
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
    def __init__(self, proxy=None):
        self.jar = CookieJar()
        handlers = [urllib.request.HTTPCookieProcessor(self.jar)]
        if proxy:
            handlers.append(urllib.request.ProxyHandler({'http': proxy, 'https': proxy}))
        self.opener = urllib.request.build_opener(*handlers)
        self.requests = 0  # HTTP requests sent, so callers can pace them.
        self.headers = {'User-Agent': 'Mozilla/5.0 (compatible; TicketAlertBot/1.0)',
                        'Accept-Language': 'uz', 'Accept': 'application/json',
                        'device-type': 'BROWSER', 'X-Custom-Language': 'uz'}

    def open(self, req, timeout):
        self.requests += 1
        return self.opener.open(req, timeout=timeout)

    def bootstrap(self):
        self.jar.clear()
        for path in ('/uz/home', '/api/v1/line-runner'):
            with self.open(urllib.request.Request(BASE + path, headers=self.headers), timeout=20) as res:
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
            with self.open(req, timeout=25) as res:
                return available_trains(json.load(res))
        except urllib.error.HTTPError as exc:
            if exc.code == 403:
                # Re-establish the ordinary session on the next scheduled attempt.
                self.jar.clear()
            raise


class Lane:
    """One outgoing IP (direct or through a proxy) with its own request budget and block state."""

    def __init__(self, name, railway, per_min):
        self.name, self.railway = name, railway
        self.per_min = float(per_min)  # 0 or less means unlimited
        self.configured = self.per_min  # a block lowers per_min; quiet hours raise it back to this
        self.last_trouble = 0.0
        self.next_free = 0.0       # earliest time the budget allows the next search
        self.blocked_until = 0.0   # set after a block or failure
        self.strikes = 0           # consecutive blocks, for exponential cool-down

    def spacing(self):
        return 60.0 / self.per_min if self.per_min > 0 else 0.0

    def ready(self, now):
        return now >= self.next_free and now >= self.blocked_until

    def blocked(self, now):
        return now < self.blocked_until

    def search(self, origin, destination, date):
        before = getattr(self.railway, 'requests', 0)
        started = time.time()
        try:
            return self.railway.search(origin, destination, date)
        finally:
            # A search that had to open a new session sends 3 requests, not 1: count them all.
            after = getattr(self.railway, 'requests', 0)
            made = after - before if isinstance(after, int) and isinstance(before, int) else 1
            self.next_free = started + self.spacing() * max(1, made)

    def succeeded(self, now=None):
        now = now or time.time()
        self.strikes = 0
        if 0 < self.per_min < self.configured and now - self.last_trouble > RECOVER_EVERY:
            # A quiet hour since the last block: step the budget back up towards the configured one.
            self.per_min = min(self.configured, round(self.per_min + self.configured * 0.1, 2))
            self.last_trouble = now
            LOG.info('Lane %s budget back up to %g searches/min', self.name, self.per_min)

    def failed(self, exc, now):
        """Cool this lane down. Returns True if the failure looks like an IP block.

        The railway's firewall blocks silently: connections just time out. So a timeout or dropped
        connection is treated exactly like HTTP 403/429, not as a passing glitch."""
        code = exc.code if isinstance(exc, urllib.error.HTTPError) else None
        if code in (403, 429) or (code is None and isinstance(exc, OSError)):
            self.strikes += 1
            cooldown = min(BLOCK_COOLDOWN * 2 ** (self.strikes - 1), MAX_BLOCK_COOLDOWN)
            try: cooldown = max(cooldown, int(exc.headers.get('Retry-After', '0')))
            except (ValueError, TypeError, AttributeError): pass
            if self.per_min > 0:
                # The budget was too high for this IP: go lower, recover slowly once it is quiet.
                self.per_min = max(MIN_PER_MIN, round(self.per_min * 0.8, 2))
            self.blocked_until = now + cooldown
            self.last_trouble = now
            LOG.warning('Lane %s blocked (%s); pausing it %ss, budget now %s', self.name,
                        f'HTTP {code}' if code else type(exc).__name__, cooldown,
                        f'{self.per_min:g} searches/min' if self.per_min > 0 else 'unlimited')
            return True
        self.blocked_until = now + ERROR_COOLDOWN  # e.g. the site would not open a session
        return False


def lane_problem(exc):
    """True when a failure is about the IP/connection (block, timeout, refused), not one route."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (403, 429)
    # Timeouts and dropped connections (a silent firewall block looks like this too), or the
    # site refusing to open a session.
    return isinstance(exc, (OSError, RuntimeError))


def parse_lanes(value, per_min):
    """RAILWAY_PROXIES: comma-separated 'direct' and/or http://host:port entries, one lane each."""
    lanes = []
    for entry in (value or 'direct').split(','):
        entry = entry.strip()
        if not entry: continue
        if entry.lower() == 'direct':
            lanes.append(Lane('direct', Railway(), per_min))
        elif entry.startswith(('http://', 'https://')):
            parts = urllib.parse.urlsplit(entry)  # name lanes host:port, never with credentials
            lanes.append(Lane(f'{parts.hostname}:{parts.port}', Railway(entry), per_min))
        else:
            raise ValueError('RAILWAY_PROXIES entries must be "direct" or http://host:port, got ' + repr(entry))
    if not lanes: raise ValueError('RAILWAY_PROXIES is empty')
    return lanes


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
            CREATE TABLE IF NOT EXISTS channel_state (
              origin TEXT NOT NULL, destination TEXT NOT NULL, date TEXT NOT NULL, keys TEXT NOT NULL,
              PRIMARY KEY(origin, destination, date));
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
            self.db.execute('DELETE FROM channel_state WHERE date < ?', (today().isoformat(),))
            self.db.commit()
            return self.db.execute('''SELECT watches.*, users.notify_mode, (users.premium OR users.free_fast OR users.premium_until > ?) AS premium FROM watches
                JOIN users ON users.id=watches.user_id WHERE next_check<=? ORDER BY next_check''', (time.time(), time.time())).fetchall()

    def channel_swap(self, route, keys):
        """Save a route's trains with seats for the channel; return the previous set, or None the first time."""
        with self.lock:
            row = self.db.execute('SELECT keys FROM channel_state WHERE origin=? AND destination=? AND date=?',
                                  route).fetchone()
            self.db.execute('INSERT OR REPLACE INTO channel_state VALUES (?,?,?,?)', (*route, json.dumps(sorted(keys))))
            self.db.commit()
            return None if row is None else set(json.loads(row['keys']))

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
    def __init__(self, store, telegram, admins, lanes=None, fast_interval=DEFAULT_FAST_INTERVAL,
                 channel=None, required_channel=None, scan_days=0, channel_language='uz'):
        self.db, self.tg, self.admins = store, telegram, admins
        self.states = {}
        self.lanes = lanes or [Lane('direct', Railway(), DEFAULT_PER_MIN)]
        self.fast_interval = fast_interval
        self.results = {}  # (origin, destination, date) -> (time, trains): one search serves every watcher
        self.stats = {'searches': 0, 'cached': 0, 'blocks': 0, 'errors': 0, 'deferred': 0}
        self.stats_since = time.time()
        self.channel, self.required_channel = channel, required_channel
        self.channel_language = channel_language
        self.members = {}      # user id -> time channel membership was last confirmed
        self.posts = queue.Queue()
        self.scan_days = scan_days
        self.scan_queue = []   # (origin, destination, date) still to scan in this round
        self.scan_next = 0.0
        self.quiet = {}        # (origin, destination) -> skip until; pairs with no trains at all
        self.empty = {}        # (origin, destination) -> dates found with no trains
        self.stop = threading.Event()
        for admin in admins:
            self.db.set_free_fast(admin, True)

    def tr(self, uid, key, **values):
        values.setdefault('fast', self.fast_interval)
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

    def member(self, uid, fresh=False):
        """Whether the user has joined the required channel. Needs the bot to be an admin there."""
        if not self.required_channel or uid in self.admins: return True
        seen = self.members.get(uid)
        if seen and not fresh and time.time() - seen < MEMBER_CACHE: return True
        try:
            info = self.tg.call('getChatMember', chat_id=self.required_channel, user_id=uid)
            joined = info['status'] in ('creator', 'administrator', 'member') or \
                (info['status'] == 'restricted' and info.get('is_member'))
        except Exception as exc:
            # Never lock every user out because of a setup problem; the log says what to fix.
            LOG.warning('Could not check membership in %s (is the bot an admin there?): %s', self.required_channel, exc)
            return True
        if joined: self.members[uid] = time.time()
        else: self.members.pop(uid, None)
        return bool(joined)

    def join_prompt(self, uid, key='join_required'):
        self.tg.send(uid, self.tr(uid, key), [
            [button(self.tr(uid, 'join_button'), url='https://t.me/' + self.required_channel.lstrip('@'))],
            [button(self.tr(uid, 'joined_button'), 'check_join')]])

    def start(self, uid):
        self.states.pop(uid, None)
        self.db.user(uid)
        if not self.member(uid):
            self.join_prompt(uid)
            return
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
            if data == 'check_join':
                if self.member(uid, fresh=True): self.start(uid)
                else: self.join_prompt(uid, 'not_joined')
                return
            if not (data.startswith('lang:') or data == 'language') and not self.member(uid):
                self.join_prompt(uid)
                return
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
        if command not in ('/start', '/language', '/myid', '/paysupport') and not self.member(uid):
            self.join_prompt(uid)
            return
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
            self.tg.send(uid, f"{'Enabled' if enabled else 'Disabled'} {self.fast_interval}-second tracking for {target}.")
            try: self.tg.send(target, self.tr(target, 'interval'))
            except Exception: LOG.warning('Could not notify user %s about interval change', target)
        elif self.states.get(uid, {}).get('step') == 'date': self.save_date(uid, text)
        else: self.tg.send(uid, self.tr(uid, 'help'))

    def interval(self, watch):
        return self.fast_interval if watch['premium'] else NORMAL_INTERVAL

    def check_due(self):
        """Serve every due watch, spending as few railway requests as possible.

        Returns True if some searches had to wait for the request budget."""
        now = time.time()
        self.results = {k: v for k, v in self.results.items() if now - v[0] < 2 * NORMAL_INTERVAL}
        groups = {}
        for w in self.db.due():
            groups.setdefault((w['origin'], w['destination'], w['date']), []).append(w)
        # When the budget is short, paid watches go first, then whichever has waited longest. A free
        # route that is a whole interval late is served like a paid one, so it can never starve.
        def urgent(watches):  # (new watches have next_check 0: not "late", just first in line among free)
            return any(w['premium'] or 0 < w['next_check'] < now - NORMAL_INTERVAL for w in watches)
        order = sorted(groups.items(), key=lambda kv: (not urgent(kv[1]), min(w['next_check'] for w in kv[1])))
        deferred = False
        for route, watches in order:
            if self.stop.is_set(): break
            cached = self.results.get(route)
            # A result fetched for one watcher is reused by others on the same route while it is
            # younger than half their own interval, so a route costs one search per interval.
            if cached and all(time.time() - cached[0] <= self.interval(w) / 2 for w in watches):
                self.stats['cached'] += 1
                self.deliver(route, watches, cached[1])
                continue
            status, value = self.fetch(route)
            if status == 'wait':
                deferred = True
            elif status == 'failed':
                self.fail(route, watches, value)
            else:
                self.deliver(route, watches, value)
        if deferred: self.stats['deferred'] += 1
        elif not self.stop.is_set(): self.scan()
        self.log_stats()
        return deferred

    def channel_update(self, route, trains):
        """Queue a channel post when seats newly appear on a train (sold out before, or a new train)."""
        if not self.channel: return
        try:
            previous = self.db.channel_swap(route, set(trains))
        except Exception:
            LOG.exception('Could not save channel state'); return
        if previous is None: return  # first sighting: remember silently, so startup never floods the channel
        new = sorted(set(trains) - previous)
        if new: self.posts.put((route, {k: trains[k] for k in new}))

    def channel_text(self, route, trains):
        origin, dest, date = route
        lang = self.channel_language
        names = RUSSIAN_STATIONS if lang == 'ru' else STATIONS
        lines = [translate(lang, 'alert', origin=names.get(origin, origin), destination=names.get(dest, dest)),
                 translate(lang, 'date', date=date)]
        lines += [translate(lang, 'seats', **t) for t in trains.values()]
        lines.append('\n' + translate(lang, 'alert_end'))
        return '\n'.join(lines)[:4000]

    def channel_sender(self):
        while not self.stop.is_set():
            try: route, trains = self.posts.get(timeout=1)
            except queue.Empty: continue
            for attempt in range(3):
                try:
                    self.tg.send(self.channel, self.channel_text(route, trains),
                                 [[button(translate(self.channel_language, 'book'), url=BOOKING)]])
                    break
                except Exception as exc:  # any error: log, wait, retry; never let the thread die
                    LOG.warning('Could not post to %s (is the bot an admin there?): %s', self.channel, exc)
                    if self.stop.wait(30 * (attempt + 1)): return
            self.stop.wait(CHANNEL_POST_GAP)

    def scan_spacing(self):
        budgets = [l.per_min for l in self.lanes]
        if any(b <= 0 for b in budgets): return 0.0
        return 60.0 / (sum(budgets) * SCAN_SHARE)

    def scan(self):
        """Search every station pair for the channel, using only budget the users' watches left over."""
        if not self.channel or self.scan_days <= 0: return
        now = time.time()
        if now < self.scan_next: return
        while self.scan_queue and self.quiet.get(self.scan_queue[0][:2], 0) > now:
            self.scan_queue.pop(0)
        if not self.scan_queue:
            dates = [(today() + timedelta(days=n)).isoformat() for n in range(self.scan_days)]
            rank = {code: i for i, code in enumerate(STATIONS)}  # busiest stations first, Toshkent at the top
            pairs = sorted(((o, d) for o in STATIONS for d in STATIONS if o != d and self.quiet.get((o, d), 0) <= now),
                           key=lambda p: (min(rank[p[0]], rank[p[1]]), max(rank[p[0]], rank[p[1]]), rank[p[0]]))
            self.scan_queue = [(o, d, date) for o, d in pairs for date in dates]
            if not self.scan_queue: return
        route = self.scan_queue[0]
        cached = self.results.get(route)
        if cached and now - cached[0] < SCAN_FRESH:
            self.scan_queue.pop(0)  # a user's watch already searched it (and fed the channel)
            return
        status, value = self.fetch(route)
        if status == 'wait' or (status == 'failed' and all(l.blocked(time.time()) for l in self.lanes)):
            return  # try the same route again when an IP is free
        self.scan_queue.pop(0)
        self.scan_next = time.time() + self.scan_spacing()
        total = getattr(value, 'total', None) if status == 'ok' else None
        pair = route[:2]
        if total == 0:
            empty = self.empty.setdefault(pair, set())
            empty.add(route[2])
            if len(empty) >= self.scan_days:
                self.quiet[pair] = time.time() + QUIET_FOR
                self.empty.pop(pair, None)
        elif total:
            self.empty.pop(pair, None)

    def fetch(self, route):
        """Search one route on a lane with budget left.

        Returns ('ok', trains), ('wait', None) when every usable lane is out of budget,
        or ('failed', retry_delay)."""
        while True:
            now = time.time()
            ready = sorted((l for l in self.lanes if l.ready(now)), key=lambda l: l.next_free)
            if not ready:
                if all(l.blocked(now) for l in self.lanes):
                    return 'failed', max(60, min(l.blocked_until for l in self.lanes) - now)
                return 'wait', None
            lane = ready[0]
            try:
                trains = lane.search(*route)
            except Exception as exc:
                LOG.warning('Railway check failed for %s → %s on %s via %s: %s', *route, lane.name, exc)
                if not lane_problem(exc):
                    # A server error or odd answer for this route: the IP is fine, retry the route later.
                    self.stats['errors'] += 1
                    return 'failed', ERROR_COOLDOWN
                self.stats['blocks' if lane.failed(exc, time.time()) else 'errors'] += 1
                continue  # Retry the same route on another lane, if one is free.
            lane.succeeded()
            self.stats['searches'] += 1
            self.results[route] = (time.time(), trains)
            self.channel_update(route, trains)
            return 'ok', trains

    def fail(self, route, watches, delay):
        # Preserve the last known availability and tell users when we retry.
        origin, dest, date = route
        for w in watches:
            try:
                self.tg.send(w['user_id'], self.tr(w['user_id'], 'check_error',
                    origin=self.station(w['user_id'], origin), destination=self.station(w['user_id'], dest),
                    date=date, minutes=max(1, int(delay + 59) // 60)))
            except Exception: LOG.warning('Could not send check error to user %s', w['user_id'])
            self.db.update(w['id'], json.loads(w['last_keys']), delay)

    def deliver(self, route, watches, trains):
        origin, dest, date = route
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
                self.db.update(w['id'], current, self.interval(w))
            except Exception as exc:
                LOG.warning('Notification failed for user %s: %s', w['user_id'], exc)
                self.db.update(w['id'], old, self.interval(w))

    def log_stats(self):
        if time.time() - self.stats_since < STATS_EVERY: return
        minutes = (time.time() - self.stats_since) / 60
        s = self.stats
        LOG.info('Railway last %.0f min: %d searches (%.1f/min), %d served from cache, %d blocks, %d errors, '
                 '%d checks waited for budget; lanes: %s', minutes, s['searches'], s['searches'] / minutes, s['cached'],
                 s['blocks'], s['errors'], s['deferred'],
                 ', '.join(f'{l.name} {l.per_min:g}/min' + (' blocked' if l.blocked(time.time()) else '')
                           for l in self.lanes))
        self.stats = dict.fromkeys(s, 0)
        self.stats_since = time.time()

    def pause(self, deferred):
        """How long the scheduler sleeps: until the next lane has budget if work is waiting."""
        if not deferred: return 2
        soonest = min(max(l.next_free, l.blocked_until) for l in self.lanes)
        return min(2, max(0.2, soonest - time.time()))

    def scheduler(self):
        while not self.stop.is_set():
            deferred = False
            try: deferred = self.check_due()
            except Exception: LOG.exception('Scheduler failed')
            self.stop.wait(self.pause(deferred))

    def run(self):
        workers = [threading.Thread(target=self.scheduler, daemon=True, name='scheduler')]
        if self.channel:
            workers.append(threading.Thread(target=self.channel_sender, daemon=True, name='channel'))
        for worker in workers: worker.start()
        worker = workers[0]
        offset = 0
        failures = {}  # update id -> failed attempts
        LOG.info('Bot started')
        try:
            while True:
                dead = [w.name for w in workers if not w.is_alive()]
                if dead:
                    # Should never happen (both loops catch everything), but if it does, exit so the
                    # process supervisor (Docker restart policy, systemd) starts a fresh bot.
                    LOG.critical('Background thread %s stopped; exiting for a restart', ', '.join(dead))
                    raise SystemExit(1)
                try:
                    updates = self.tg.call('getUpdates', offset=offset, timeout=25,
                                           allowed_updates=['message', 'callback_query', 'pre_checkout_query'])
                    for update in updates:
                        try:
                            self.handle(update)
                            offset = update['update_id'] + 1
                        except Exception:
                            failures[update['update_id']] = failures.get(update['update_id'], 0) + 1
                            if failures[update['update_id']] >= 3:
                                # One broken update must not hold up every other user's messages.
                                LOG.exception('Skipping Telegram update %s after 3 failures', update['update_id'])
                                offset = update['update_id'] + 1
                                failures.clear()
                                continue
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
                if key.strip() in ('TELEGRAM_BOT_TOKEN', 'ADMIN_USER_IDS', 'DATABASE_PATH', 'LOG_LEVEL', 'TELEGRAM_TEST_MODE',
                                   'RAILWAY_MAX_PER_MIN', 'FAST_INTERVAL_SECONDS', 'RAILWAY_PROXIES',
                                   'ALERT_CHANNEL', 'REQUIRED_CHANNEL', 'CHANNEL_SCAN_DAYS', 'CHANNEL_LANGUAGE'):
                    os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    logging.basicConfig(level=os.getenv('LOG_LEVEL', 'INFO'), format='%(asctime)s %(levelname)s %(message)s')
    token = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
    if not token: raise SystemExit('Set TELEGRAM_BOT_TOKEN before starting the bot.')
    try: admins = {int(x.strip()) for x in os.getenv('ADMIN_USER_IDS', '').split(',') if x.strip()}
    except ValueError: raise SystemExit('ADMIN_USER_IDS must contain numeric Telegram user IDs.')
    test_mode = os.getenv('TELEGRAM_TEST_MODE', '').lower() in ('1', 'true', 'yes')
    try:
        per_min = float(os.getenv('RAILWAY_MAX_PER_MIN') or DEFAULT_PER_MIN)
        fast = int(os.getenv('FAST_INTERVAL_SECONDS') or DEFAULT_FAST_INTERVAL)
        if per_min <= 0 or not 5 <= fast <= NORMAL_INTERVAL: raise ValueError
    except ValueError:
        raise SystemExit(f'RAILWAY_MAX_PER_MIN must be a positive number and FAST_INTERVAL_SECONDS '
                         f'a whole number from 5 to {NORMAL_INTERVAL}.')
    try: lanes = parse_lanes(os.getenv('RAILWAY_PROXIES', ''), per_min)
    except ValueError as exc: raise SystemExit(str(exc))
    LOG.info('Railway lanes: %s; budget %g searches/min each; paid interval %ss',
             ', '.join(l.name for l in lanes), per_min, fast)
    channel = os.getenv('ALERT_CHANNEL', DEFAULT_CHANNEL).strip() or None
    required = os.getenv('REQUIRED_CHANNEL', DEFAULT_CHANNEL).strip() or None
    language = os.getenv('CHANNEL_LANGUAGE', 'uz').strip()
    try: scan_days = int(os.getenv('CHANNEL_SCAN_DAYS') or DEFAULT_SCAN_DAYS)
    except ValueError: raise SystemExit('CHANNEL_SCAN_DAYS must be a whole number (0 turns the scan off).')
    if required and not required.startswith('@'):
        raise SystemExit('REQUIRED_CHANNEL must be the channel @username, so users get a join link.')
    if language not in ('uz', 'ru', 'en'): raise SystemExit('CHANNEL_LANGUAGE must be uz, ru or en.')
    LOG.info('Channel posts: %s (scan %s days); join required: %s', channel or 'off', scan_days, required or 'no')
    Bot(Store(os.getenv('DATABASE_PATH', 'tickets.sqlite3')), Telegram(token, test_mode), admins,
        lanes=lanes, fast_interval=fast, channel=channel, required_channel=required,
        scan_days=scan_days, channel_language=language).run()


if __name__ == '__main__': main()
