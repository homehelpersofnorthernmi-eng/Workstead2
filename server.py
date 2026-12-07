import argparse
import base64
import getpass
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import warnings
from collections import OrderedDict
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from html import escape
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from PIL import Image
import store
import stripe_payments
from stripe import StripeError
from domain import Problem, clean, money
from pdf import filename, make_pdf

STATIC = store.ROOT / 'static'
SECURE = os.getenv('WORKSTEAD_INSECURE_HTTP') != '1'
SESSION_LENGTH = 7 * 24 * 3600
DELIVERY_LINK_LIFETIME = 30 * 24 * 3600
PUBLIC_ORIGIN = os.getenv('WORKSTEAD_DOCUMENT_ORIGIN', '').rstrip('/')
if PUBLIC_ORIGIN and not re.fullmatch(r'https://[A-Za-z0-9.-]+(?::[0-9]+)?', PUBLIC_ORIGIN):
    raise ValueError('WORKSTEAD_DOCUMENT_ORIGIN must be an HTTPS origin without a path.')
ATTEMPTS = OrderedDict()
ATTEMPT_LOCK = threading.Lock()
PASSWORD_SLOTS = threading.BoundedSemaphore(4)
LOGO_MAX_PIXELS = 12_000_000
LOGO_MAX_BYTES = 1_000_000


def check_rate(ip, email):
    timestamp = time.monotonic()
    with ATTEMPT_LOCK:
        while ATTEMPTS and timestamp - next(iter(ATTEMPTS.values()))[0] >= 600:
            ATTEMPTS.popitem(last=False)
        keys = [(('ip', ip), 30), (('account', email), 10)]
        for key, limit in keys:
            start, count = ATTEMPTS.get(key, (timestamp, 0))
            if count >= limit:
                raise Problem('Too many sign-in attempts. Try again in ten minutes.', 429)
        for key, _ in keys:
            start, count = ATTEMPTS.get(key, (timestamp, 0))
            ATTEMPTS[key] = start, count + 1
        while len(ATTEMPTS) > 4096:
            ATTEMPTS.popitem(last=False)


def update_settings(db, body):
    data = {field: clean(body.get(field, ''), limit) for field, limit in
            dict(name=200, phone=80, email=254, address=500, primary=7, secondary=7, logo=1500000).items()}
    if not data['name'] or any(not re.fullmatch(r'#[a-fA-F0-9]{6}', data[k]) for k in ('primary', 'secondary')):
        raise Problem('Enter a business name and two valid colors.')
    current = store.settings(db)
    if data['logo'] and data['logo'] != current['logo']:
        match = re.fullmatch(r'data:image/(png|jpeg|webp);base64,([a-zA-Z0-9+/=]+)', data['logo'])
        try:
            if not match:
                raise ValueError()
            raw = base64.b64decode(match[2], validate=True)
            if len(raw) > LOGO_MAX_BYTES:
                raise ValueError()
            image_format = match[1].upper()
            with warnings.catch_warnings():
                warnings.simplefilter('error', Image.DecompressionBombWarning)
                with Image.open(BytesIO(raw), formats=[image_format]) as img:
                    if img.width * img.height > LOGO_MAX_PIXELS or getattr(img, 'n_frames', 1) != 1:
                        raise ValueError()
                    img.verify()
                with Image.open(BytesIO(raw), formats=[image_format]) as img:
                    img.load()
        except (ValueError, OSError, SyntaxError, Image.DecompressionBombWarning, Image.DecompressionBombError):
            raise Problem('Upload a single-frame PNG, JPEG or WebP under 1 MB and 12 megapixels.')
    db.execute('UPDATE business SET data=? WHERE id=1', (store.encode(data),))
    return data


class Handler(BaseHTTPRequestHandler):
    timeout = 15
    server_version = 'Workstead'
    sys_version = ''

    def log_request(self, code='-', size='-'):
        path = urlsplit(self.path).path
        if path.startswith('/shared/'):
            path = '/shared/[redacted]'
        logging.info('%s %s %s', self.command, path, code)

    def log_error(self, format, *args):
        logging.warning('HTTP request rejected by the listener')

    def respond(self, status, raw, content_type, extra=()):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        checkout_form = urlsplit(self.path).path.startswith('/shared/') and urlsplit(self.path).path.endswith('/pay')
        form_target = ' https://checkout.stripe.com' if checkout_form else ''
        self.send_header('Content-Security-Policy',
                         "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                         f"connect-src 'self'; base-uri 'none'; form-action 'self'{form_target}; frame-ancestors 'none'")
        if SECURE:
            self.send_header('Strict-Transport-Security', 'max-age=31536000')
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def result(self, data, status=200, extra=()):
        self.respond(status, store.encode(data).encode(), 'application/json; charset=utf-8', extra)

    def request_body(self):
        lengths = self.headers.get_all('Content-Length', [])
        if (self.headers.get('Transfer-Encoding') or len(lengths) != 1
                or not re.fullmatch(r'[0-9]{1,8}', lengths[0])):
            raise Problem('Invalid request framing.', 400)
        length = int(lengths[0])
        if not 0 < length <= 2_000_000:
            raise Problem('Invalid request size.', 413)
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise Problem('Incomplete request.', 400)
        return raw

    def json_body(self):
        if (self.headers.get_content_type() != 'application/json'
                or self.headers.get('X-Workstead-Request') != '1'
                or self.headers.get('Sec-Fetch-Site') not in (None, 'same-origin', 'none')):
            raise Problem('Invalid request origin or content type.', 403)
        try:
            data = json.loads(self.request_body())
        except (ValueError, UnicodeError):
            raise Problem('Invalid JSON.')
        if not isinstance(data, dict):
            raise Problem('Expected a JSON object.')
        return data

    def session_cookie(self):
        try:
            token = SimpleCookie(self.headers.get('Cookie', ''))[self.session_cookie_name()].value
            return token if re.fullmatch(r'[A-Za-z0-9_-]{43}', token) else ''
        except (CookieError, KeyError):
            return ''

    @staticmethod
    def session_cookie_name():
        return '__Host-workstead' if SECURE else 'workstead'

    def cookie(self, value, age):
        return ('Set-Cookie', f'{self.session_cookie_name()}={value}; Max-Age={age}; Path=/; HttpOnly; SameSite=Strict'
                + ('; Secure' if SECURE else ''))

    def login(self, body):
        email = clean(body.get('email', ''), 254).lower()
        password = body.get('password')
        if not isinstance(password, str) or len(password) > 256:
            raise Problem('Invalid email or password.', 401)
        check_rate(self.client_address[0], email)
        with store.auth_db() as db:
            user = db.execute('SELECT * FROM users WHERE email=?', (email,)).fetchone()
        if not PASSWORD_SLOTS.acquire(blocking=False):
            raise Problem('Sign-in is busy. Try again shortly.', 429)
        try:
            candidate = store.password_hash(password, user['salt'] if user else bytes(16))
        finally:
            PASSWORD_SLOTS.release()
        if not user or not hmac.compare_digest(candidate, user['password']):
            raise Problem('Invalid email or password.', 401)
        with ATTEMPT_LOCK:
            ATTEMPTS.pop(('account', email), None)
        token = secrets.token_urlsafe(32)
        with store.auth_db(write=True) as db:
            timestamp = int(time.time())
            db.execute('DELETE FROM sessions WHERE expires<=? OR token=?',
                       (timestamp, store.hash_token(self.session_cookie())))
            db.execute('INSERT INTO sessions VALUES (?,?,?)',
                       (store.hash_token(token), email, timestamp + SESSION_LENGTH))
        self.result({'ok': True}, extra=[self.cookie(token, SESSION_LENGTH)])

    def authenticate(self):
        token = self.session_cookie()
        if not token:
            raise Problem('Sign in to continue.', 401)
        with store.auth_db() as db:
            user = db.execute('''SELECT users.email,users.business_id FROM sessions
                                 JOIN users USING(email) WHERE token=? AND expires>?''',
                              (store.hash_token(token), int(time.time()))).fetchone()
        if not user:
            raise Problem('Sign in to continue.', 401)
        return user

    def shared_pdf(self, route):
        match = re.fullmatch(r'/shared/([0-9a-f-]{36})/([A-Za-z0-9_-]{43})', route)
        if not match:
            raise Problem('This document link is invalid or expired.', 404)
        business, token = match.groups()
        try:
            with store.business_db(business) as db:
                result = db.execute(
                    'SELECT filename,pdf FROM delivery_links WHERE token_hash=? AND expires>?',
                    (store.hash_token(token), int(time.time()))).fetchone()
        except Problem as error:
            if error.status not in (400, 503):
                raise
            result = None
        if not result:
            raise Problem('This document link is invalid or expired.', 404)
        self.respond(200, result['pdf'], 'application/pdf', [
            ('Content-Disposition', f'inline; filename="{result["filename"]}"'),
            ('X-Robots-Tag', 'noindex, nofollow, noarchive'),
        ])

    def payment_page(self, route):
        match = re.fullmatch(r'/shared/([0-9a-f-]{36})/([A-Za-z0-9_-]{43})/pay', route)
        if not match or not PUBLIC_ORIGIN or not stripe_payments.ready():
            raise Problem('This payment link is unavailable.', 404)
        business_id, token = match.groups()
        try:
            with store.business_db(business_id) as db:
                link = db.execute("""
                    SELECT document_id, revision FROM stripe_payment_links JOIN delivery_links USING(token_hash)
                    WHERE token_hash=? AND expires>?
                """, (store.hash_token(token), int(time.time()))).fetchone()
                if not link:
                    raise Problem('This payment link is invalid or expired.', 404)
                doc = store.document(db, link['document_id'])
        except Problem as error:
            if error.status in (400, 503):
                raise Problem('This payment link is unavailable.', 404)
            raise
        if doc['revision'] != link['revision']:
            raise Problem('This invoice changed. Ask the business for an updated link.', 409)
        if self.command == 'POST':
            if self.headers.get('Sec-Fetch-Site') not in (None, 'same-origin', 'none'):
                raise Problem('Open this payment link directly to start Checkout.', 403)
            location = stripe_payments.checkout(business_id, doc['id'], link['revision'], PUBLIC_ORIGIN + route)
            return self.respond(303, b'', 'text/plain', [('Location', location)])
        pdf_path = escape(route.removesuffix('/pay'))
        balance = money(doc['balance'])
        returned = parse_qs(urlsplit(self.path).query).get('checkout') == ['returned']
        status = (escape(doc['status']) if doc['payment_under_review'] else
                  'This invoice is paid.' if not doc['balance'] else
                  'Stripe is confirming your payment. Refresh this page to check the balance.' if returned else
                  f'Balance due {balance}')
        form = ('<form method="post"><button>Open Stripe Checkout</button></form>'
                if doc['balance'] and not returned and not doc['payment_under_review'] else '')
        page = f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Workstead invoice</title><link rel="stylesheet" href="/style.css">
<main class="frame stack"><h1>Invoice #{doc['number']}</h1>
<p>{escape(doc['snapshot']['business']['name'])}</p><p>{status}</p>
<p>Stripe sandbox. No real payment is collected.</p>{form}
<p><a href="{pdf_path}">View invoice PDF</a></p></main></html>"""
        self.respond(200, page.encode(), 'text/html; charset=utf-8',
                     [('X-Robots-Tag', 'noindex, nofollow, noarchive')])

    def create_delivery_link(self, db, business_id, identifier, body, payment_only=False):
        doc = store.document(db, identifier)
        can_pay = (PUBLIC_ORIGIN and stripe_payments.ready() and stripe_payments.connected_account(db)
                   and doc['kind'] == 'invoice' and doc['balance'] > 0 and not doc['payment_under_review'])
        if (doc['delivery_version'] != body.get('delivery_version') or
                (payment_only and not can_pay) or
                (not payment_only and (doc['sent_at'] or doc['payment_ever']))):
            raise Problem('This document changed or can no longer be sent. Reopen it to continue.', 409)
        timestamp = int(time.time())
        token = secrets.token_urlsafe(32)
        db.execute('DELETE FROM delivery_links WHERE expires<=?', (timestamp,))
        db.execute('INSERT INTO delivery_links VALUES (?,?,?,?,?,?)', (
            store.hash_token(token), identifier, doc['delivery_version'], timestamp + DELIVERY_LINK_LIFETIME,
            filename(doc), make_pdf(doc)))
        url = f'{PUBLIC_ORIGIN}/shared/{business_id}/{token}'
        result = {'url': url}
        if can_pay:
            db.execute('INSERT INTO stripe_payment_links VALUES (?,?)', (store.hash_token(token), doc['revision']))
            result['pay_url'] = url + '/pay'
        return result

    def dispatch(self):
        route = urlsplit(self.path).path
        if route == '/api/stripe/webhook' and self.command == 'POST':
            stripe_payments.webhook(self.request_body(), self.headers.get('Stripe-Signature', ''))
            return self.result({'received': True})
        if route.startswith('/shared/') and route.endswith('/pay'):
            return self.payment_page(route)
        if route == '/stripe/onboarding' and self.command == 'GET':
            return self.respond(200, b'Check your account in Stripe. If the onboarding link expired, request a fresh link from your Workstead administrator.',
                                'text/plain; charset=utf-8')
        if self.command == 'GET' and route.startswith('/shared/'):
            return self.shared_pdf(route)
        if self.command == 'GET' and not route.startswith('/api/'):
            assets = {'/app.js': ('app.js', 'text/javascript'), '/style.css': ('style.css', 'text/css')}
            if route in assets:
                file, mime = assets[route]
            elif route == '/' or re.fullmatch(r'/(?:settings|customers(?:/[a-z0-9/-]+)?|drafts/[a-z0-9/-]+|documents/[a-z0-9/-]+)', route):
                file, mime = 'index.html', 'text/html'
            else:
                raise Problem('Page not found.', 404)
            self.respond(200, (STATIC / file).read_bytes(), mime + '; charset=utf-8')
            return
        write = self.command == 'POST'
        body = self.json_body() if write else {}
        if write and route == '/api/login':
            return self.login(body)
        user = self.authenticate()
        if write and route == '/api/logout':
            with store.auth_db(write=True) as db:
                db.execute('DELETE FROM sessions WHERE token=?', (store.hash_token(self.session_cookie()),))
            return self.result({'ok': True}, extra=[self.cookie('', 0)])
        with store.business_db(user['business_id'], write=write) as db:
            link = re.fullmatch(r'/api/documents/([0-9a-f-]{36})/(delivery-link|payment-link)', route)
            if write and link:
                data = self.create_delivery_link(db, user['business_id'], link[1], body, link[2] == 'payment-link')
            else:
                data = self.api(db, route.split('/')[2:], body, write)
        if isinstance(data, tuple):
            raw, name = data
            return self.respond(200, raw, 'application/pdf',
                                [('Content-Disposition', f'attachment; filename="{name}"')])
        self.result(data)

    def api(self, db, parts, body, write):
        match parts:
            case ['settings']:
                return update_settings(db, body) if write else store.settings(db)
            case ['customers'] if not write:
                records = map(store.unpack, db.execute('SELECT id,data FROM customers'))
                return [dict(id=record['id'], data={k: record['data'][k]
                            for k in ('name', 'phone', 'address', 'properties')}) for record in records]
            case ['customers', identifier]:
                identifier = store.key(identifier)
                if write:
                    return store.customer_save(db, identifier, body)
                return dict(customer=store.get(db, 'customers', identifier), history=store.history(db, identifier))
            case ['suggestions'] if not write:
                suggestions = {}
                for row in db.execute('SELECT data FROM documents ORDER BY created_at DESC'):
                    for item in json.loads(row['data'])['items']:
                        suggestions.setdefault(item['description'].casefold(),
                                               dict(description=item['description'], price=item['price']))
                return list(suggestions.values())
            case ['drafts'] if write:
                return store.make_draft(db, body)
            case ['drafts', identifier] if write:
                return store.update_draft(db, store.key(identifier), body)
            case ['drafts', identifier] if not write:
                return store.get(db, 'drafts', identifier)
            case ['drafts', identifier, 'preview'] if not write:
                return store.preview(db, store.get(db, 'drafts', identifier))
            case ['drafts', identifier, 'save'] if write:
                return store.save_draft(db, store.key(identifier), body)
            case ['drafts', identifier, 'discard'] if write:
                draft = store.get(db, 'drafts', identifier)
                if draft['version'] != body.get('version'):
                    raise Problem('The draft changed. Reopen it to discard the current version.', 409)
                db.execute('DELETE FROM drafts WHERE id=?', (draft['id'],))
                return {'ok': True}
            case ['documents', identifier] if not write:
                doc = store.document(db, store.key(identifier))
                doc['online_payment_available'] = bool(
                    PUBLIC_ORIGIN and stripe_payments.ready() and stripe_payments.connected_account(db)
                    and doc['kind'] == 'invoice' and doc['balance'] > 0 and not doc['payment_under_review'])
                return doc
            case ['documents', identifier, 'pdf'] if not write:
                doc = store.document(db, store.key(identifier))
                version = parse_qs(urlsplit(self.path).query).get('delivery_version')
                if version is not None and version != [str(doc['delivery_version'])]:
                    raise Problem('This document changed. Reopen it to download the current PDF.', 409)
                return make_pdf(doc), filename(doc)
            case ['documents', identifier, action] if write and action in ('approve', 'send'):
                return store.lifecycle(db, store.key(identifier), action, body)
            case ['documents', identifier, 'payments'] if write:
                return store.payment_save(db, store.key(identifier), body)
            case ['documents', identifier, 'payments', payment_id] if write:
                return store.payment_save(db, store.key(identifier), body, store.key(payment_id))
        raise Problem('Page not found.', 404)

    def handle_request(self):
        try:
            self.dispatch()
        except Problem as error:
            self.result(dict(error=str(error), **error.details), error.status)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except StripeError as error:
            logging.warning('Stripe request failed (%s, HTTP %s)', type(error).__name__, error.http_status)
            self.result({'error': 'Stripe could not finish the sandbox request. Try again or check your Stripe setup.'}, 503)
        except sqlite3.IntegrityError:
            logging.exception('Database integrity check failed')
            self.result({'error': 'The record could not be saved because it conflicts with another change.'}, 409)
        except Exception:
            logging.exception('Request failed')
            self.result({'error': 'Workstead could not finish the request. Try again.'}, 503)

    do_GET = do_POST = handle_request


class Server(ThreadingHTTPServer):
    def __init__(self, address, handler):
        super().__init__(address, handler)
        self.connections = threading.BoundedSemaphore(64)

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=3000)
    commands = parser.add_subparsers(dest='command')
    commands.add_parser('create-business').add_argument('email')
    add = commands.add_parser('add-user')
    add.add_argument('business_id')
    add.add_argument('email')
    commands.add_parser('stripe-onboard').add_argument('business_id')
    commands.add_parser('revoke-sessions').add_argument('email')
    revoke_links = commands.add_parser('revoke-document-links')
    revoke_links.add_argument('business_id')
    revoke_links.add_argument('document_id')
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == 'stripe-onboard':
        identifier, url = stripe_payments.provision_account(store.key(args.business_id), PUBLIC_ORIGIN)
        print(f'Stripe sandbox account: {identifier}\nOnboarding URL: {url}')
    elif args.command == 'revoke-sessions':
        with store.auth_db(write=True) as db:
            count = db.execute('DELETE FROM sessions WHERE email=?', (args.email.strip().lower(),)).rowcount
        print(f'Revoked sessions: {count}')
    elif args.command == 'revoke-document-links':
        with store.business_db(args.business_id, write=True) as db:
            count = db.execute('DELETE FROM delivery_links WHERE document_id=?',
                               (store.key(args.document_id),)).rowcount
        print(f'Revoked document links: {count}')
    elif args.command:
        password = getpass.getpass('Password: ')
        if password != getpass.getpass('Confirm password: '):
            raise SystemExit('Passwords differ.')
        identifier = str(uuid4()) if args.command == 'create-business' else store.key(args.business_id)
        try:
            store.provision(identifier, args.email, password, args.command == 'create-business')
        except Problem as error:
            raise SystemExit(str(error))
        print(f'Business ID: {identifier}')
    else:
        stripe_payments.configuration()
        logging.basicConfig(level=logging.INFO)
        logging.getLogger('stripe').setLevel(logging.WARNING)
        with store.auth_db(write=True, initialize=True) as db:
            businesses = [row[0] for row in db.execute('SELECT DISTINCT business_id FROM users')]
        for identifier in businesses:
            with store.business_db(identifier, write=True, initialize=True):
                pass
        Server((args.host, args.port), Handler).serve_forever()


if __name__ == '__main__':
    main()
