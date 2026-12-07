import hashlib
import json
import os
import re
import secrets
import sqlite3
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from domain import METHODS, Problem, cents, clean, editable, form_from, normalize_document, now

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get('WORKSTEAD_DATA', ROOT / 'data'))
DEFAULT_BUSINESS = dict(name='Home Helpers of Northern Mi', phone='231-413-1089',
                        email='homehelpersofnorthernmi@gmail.com', address='', logo='',
                        primary='#002E63', secondary='#7BD6A8')
AUTH_SCHEMA = '''
CREATE TABLE IF NOT EXISTS users (
 email TEXT PRIMARY KEY, business_id TEXT NOT NULL, salt BLOB NOT NULL, password BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
 token TEXT PRIMARY KEY, email TEXT NOT NULL REFERENCES users, expires INTEGER NOT NULL
);
'''


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def key(value):
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise Problem('Invalid record identifier.')


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024 * 1024)


@contextmanager
def connect(path, write=False, initialize=None):
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if initialize is None and not path.is_file():
        raise Problem('Business storage is unavailable.', 503)
    db = sqlite3.connect(path, timeout=10)
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        if initialize:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(initialize)
        else:
            db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY
                              if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH)
                              else sqlite3.SQLITE_OK)
        db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        yield db
        db.commit()
    finally:
        db.close()


def auth_db(write=False, initialize=False):
    return connect(DATA / 'accounts.sqlite3', write, AUTH_SCHEMA if initialize else None)


def business_db(business_id, write=False, initialize=False):
    return connect(DATA / (key(business_id) + '.sqlite3'), write,
                   (ROOT / 'schema.sql').read_text() if initialize else None)


def provision(business_id, email, password, create=False):
    email = clean(email, 254).lower()
    if '@' not in email or not 12 <= len(password) <= 256:
        raise Problem('Use an email address and a password between 12 and 256 characters.')
    salt = secrets.token_bytes(16)
    with auth_db(write=True, initialize=True) as auth:
        registered = auth.execute('SELECT 1 FROM users WHERE business_id=?', (business_id,)).fetchone()
        if create == bool(registered):
            raise Problem('Business already exists.' if create else 'Business does not exist.')
        if auth.execute('SELECT 1 FROM users WHERE email=?', (email,)).fetchone():
            raise Problem('This email already has access to a business.')
        with business_db(business_id, write=True, initialize=create) as db:
            if create:
                db.execute('INSERT INTO business(id,data) VALUES (1,?)', (encode(DEFAULT_BUSINESS),))
        auth.execute('INSERT INTO users VALUES (?,?,?,?)',
                     (email, business_id, salt, password_hash(password, salt)))


def get(db, table, identifier):
    row = db.execute(f'SELECT * FROM {table} WHERE id=?', (key(identifier),)).fetchone()
    if not row:
        raise Problem('Record not found.', 404)
    return unpack(row)


def unpack(row):
    value = dict(row)
    for field in ('data', 'snapshot'):
        if field in value:
            value[field] = json.loads(value[field])
    return value


def settings(db):
    return json.loads(db.execute('SELECT data FROM business WHERE id=1').fetchone()[0])


def customer_save(db, identifier, body):
    previous = db.execute('SELECT * FROM customers WHERE id=?', (identifier,)).fetchone()
    if previous and previous['version'] != body.get('version'):
        raise Problem('This customer changed on another device. Reopen the customer to retry.', 409)
    fields = dict(name=200, phone=80, address=500, email=254, notes=8000)
    data = {field: clean(body.get(field, ''), limit) for field, limit in fields.items()}
    if not data['name']:
        raise Problem('Enter the customer name.')
    properties = body.get('properties', [])
    if not isinstance(properties, list) or len(properties) > 100 or (properties and not previous):
        raise Problem('Additional properties can be added after creating the customer.')
    data['properties'] = [address for item in properties if (address := clean(item, 500))]
    def name(value):
        normalized = unicodedata.normalize('NFKC', value).casefold()
        return ''.join(character for character in normalized if character.isalnum())

    def phone(value):
        digits = re.sub(r'\D', '', value)
        return digits.removeprefix('1') if len(digits) == 11 else digits
    old = unpack(previous)['data'] if previous else {}
    identity_changed = (name(old.get('name', '')), phone(old.get('phone', ''))) != (name(data['name']), phone(data['phone']))
    if identity_changed and not body.get('allow_duplicate'):
        for row in db.execute('SELECT * FROM customers WHERE id<>?', (identifier,)):
            other = unpack(row)['data']
            if name(other['name']) == name(data['name']) or (
                    phone(data['phone']) and phone(other['phone']) == phone(data['phone'])):
                raise Problem('A customer with a similar name or phone exists. Save anyway?', 409, duplicate=True)
    if previous:
        db.execute('UPDATE customers SET data=?,version=version+1 WHERE id=?', (encode(data), identifier))
    else:
        db.execute('INSERT INTO customers(id,data) VALUES (?,?)', (identifier, encode(data)))
    return get(db, 'customers', identifier)


def payments(db, identifier):
    return [dict(row) for row in db.execute(
        'SELECT * FROM payment_credits WHERE document_id=? ORDER BY created_at', (identifier,))]


def document(db, identifier):
    doc = get(db, 'documents', identifier)
    doc['payments'] = payments(db, identifier)
    doc['checkout_pending'] = db.execute(
        "SELECT 1 FROM stripe_attempts WHERE document_id=? AND state='pending'", (identifier,)).fetchone() is not None
    stripe_ids = {row[0] for row in db.execute(
        "SELECT id FROM stripe_attempts WHERE document_id=? AND state='paid'", (identifier,))}
    for payment in doc['payments']:
        payment['stripe'] = payment['id'] in stripe_ids
    doc['received'] = sum(p['credited'] for p in doc['payments'])
    remaining = doc['data']['total'] - doc['received']
    doc['balance'] = max(0, remaining)
    doc['overpaid'] = max(0, -remaining)
    doc['payment_under_review'] = any(p['dispute_status'] == 'Dispute open' or p['refund_pending']
                                      for p in doc['payments'])
    doc['editable'] = editable(doc) and not doc['checkout_pending']
    linked = db.execute('SELECT id FROM documents WHERE source_id=?', (identifier,)).fetchone()
    doc['invoice_id'] = linked['id'] if linked else None
    if doc['kind'] == 'estimate':
        doc['status'] = 'Approved' if doc['approved_at'] else ('Sent' if doc['sent_at'] else 'Pending')
    else:
        doc['status'] = ('Payment disputed' if any(p['dispute_status'] == 'Dispute open' for p in doc['payments'])
                         else 'Refund pending' if any(p['refund_pending'] for p in doc['payments'])
                         else 'Paid' if doc['balance'] == 0 else 'Partially paid' if doc['received']
                         else 'Payment reversed' if any(p['dispute_lost'] for p in doc['payments'])
                         else 'Refunded' if any(p['refunded'] for p in doc['payments'])
                         else 'Sent' if doc['sent_at'] else 'Unpaid')
    return doc


def history(db, customer_id):
    entries = []
    for row in db.execute('SELECT id FROM documents WHERE customer_id=?', (customer_id,)):
        doc = document(db, row['id'])
        description = ', '.join(item['description'] for item in doc['data']['items'])
        entries.append(dict(id=doc['id'], kind=doc['kind'], date=doc['created_at'],
                            amount=doc['data']['total'], description=description, status=doc['status']))
        entries.extend(dict(id=doc['id'], kind='payment', date=p['created_at'],
                            amount=p['amount'], description=description,
                            status='Corrected' if p['version'] > 1 else 'Recorded') for p in doc['payments'])
    for row in db.execute('SELECT * FROM drafts WHERE customer_id=?', (customer_id,)):
        draft = unpack(row)
        items = draft['data']['items']
        try:
            total = normalize_document(draft['data'])['total']
        except Problem:
            total = None
        entries.append(dict(id=draft['id'], kind=draft['kind'], date=draft['created_at'],
                            amount=total, description=', '.join(i['description'] for i in items if i['description']),
                            status='Edit draft' if draft['original_id'] else 'Draft', draft=True))
    return sorted(entries, key=lambda item: item['date'], reverse=True)


def make_draft(db, body):
    identifier = key(body.get('id'))
    customer_id = key(body.get('customer_id'))
    customer = get(db, 'customers', customer_id)['data']
    mode = body.get('mode', 'new')
    kind = body.get('kind')
    original = source = revision = None
    addresses = list(dict.fromkeys(filter(None, [customer['address'], *customer['properties']])))
    data = dict(property=addresses[0] if len(addresses) == 1 else '', notes='',
                items=[dict(description='', price='', quantity='1', rated=False)])
    existing = db.execute('SELECT id FROM drafts WHERE id=?', (identifier,)).fetchone()
    if existing:
        return get(db, 'drafts', identifier)
    saved = db.execute('SELECT document_id FROM saves WHERE draft_id=?', (identifier,)).fetchone()
    if saved:
        return {'saved_id': saved['document_id']}
    if mode in ('edit', 'convert', 'duplicate'):
        doc = document(db, key(body.get('document_id')))
        if doc['customer_id'] != customer_id:
            raise Problem('Document belongs to a different customer.')
        kind = doc['kind']
        data = form_from(doc['data'])
        if mode == 'edit':
            if not doc['editable']:
                raise Problem('This document is permanently locked.', 409)
            original, revision = doc['id'], doc['revision']
        elif mode == 'convert':
            if kind != 'estimate' or not doc['approved_at']:
                raise Problem('Approve the estimate before converting it.')
            if doc['invoice_id']:
                return {'saved_id': doc['invoice_id']}
            kind, source = 'invoice', doc['id']
        elif kind != 'invoice':
            raise Problem('Only saved invoices can be duplicated.')
    elif mode != 'new':
        raise Problem('Invalid draft action.')
    if kind not in ('estimate', 'invoice'):
        raise Problem('Choose estimate or invoice.')
    existing = db.execute('SELECT id FROM drafts WHERE original_id=? OR source_id=?', (original, source)).fetchone()
    if existing:
        return get(db, 'drafts', existing['id'])
    seed_property = data['property'] if mode == 'duplicate' else ''
    db.execute('''INSERT INTO drafts(id,customer_id,kind,created_at,data,original_id,source_id,base_revision,seed_property)
                  VALUES (?,?,?,?,?,?,?,?,?)''', (identifier, customer_id, kind, now(), encode(data),
                                                  original, source, revision, seed_property))
    return get(db, 'drafts', identifier)


def update_draft(db, identifier, body):
    draft = get(db, 'drafts', identifier)
    if draft['version'] != body.get('version'):
        raise Problem('This draft changed on another device. Reopen it to continue.', 409)
    if draft['source_id']:
        raise Problem('Approved estimate details are locked.', 409)
    data = body.get('data')
    if not isinstance(data, dict):
        raise Problem('Invalid draft.')
    items = data.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= 100 or not all(isinstance(i, dict) for i in items):
        raise Problem('Add between 1 and 100 services.')
    def raw(value, limit):
        if not isinstance(value, str) or len(value) > limit:
            raise Problem('A draft field is too long.')
        return value
    data = dict(property=raw(data.get('property', ''), 500), notes=raw(data.get('notes', ''), 4000),
                items=[dict(description=raw(i.get('description', ''), 500), price=raw(i.get('price', ''), 32),
                            quantity=raw(i.get('quantity', ''), 32), rated=i.get('rated') is True) for i in items])
    db.execute('UPDATE drafts SET data=?,version=version+1 WHERE id=?', (encode(data), identifier))
    return get(db, 'drafts', identifier)


def preview(db, draft):
    if draft['original_id'] or draft['source_id']:
        origin = document(db, draft['original_id'] or draft['source_id'])
        snapshot = origin['snapshot']
    else:
        customer = get(db, 'customers', draft['customer_id'])['data']
        snapshot = dict(business=settings(db), customer={k: customer[k] for k in ('name', 'phone', 'email')})
        origin = None
    data = normalize_document(draft['data'])
    if not draft['source_id']:
        customer = get(db, 'customers', draft['customer_id'])['data']
        allowed = set(filter(None, [customer['address'], *customer['properties']]))
        if draft['original_id'] and origin['data']['property']:
            allowed.add(origin['data']['property'])
        selected = data['property']
        if allowed and selected not in allowed:
            # A duplicate can keep the historical property even if the customer removed it.
            seed = draft['seed_property']
            if not selected or selected != seed:
                raise Problem('Select the service property.')
    return dict(id=draft['id'], kind=draft['kind'], data=data, snapshot=snapshot,
                created_at=origin['created_at'] if draft['original_id'] else draft['created_at'],
                number=origin['number'] if draft['original_id'] else None, received=0,
                balance=data.get('total'), locked=bool(draft['source_id']))


def save_draft(db, identifier, body):
    saved = db.execute('SELECT document_id FROM saves WHERE draft_id=?', (identifier,)).fetchone()
    if saved:
        return document(db, saved['document_id'])
    draft = get(db, 'drafts', identifier)
    if draft['version'] != body.get('version'):
        raise Problem('This draft changed after preview. Reopen it before saving.', 409)
    original = document(db, draft['original_id']) if draft['original_id'] else None
    if original and (not original['editable'] or original['revision'] != draft['base_revision']):
        raise Problem('The original is now locked or has changed. This edit cannot be saved.', 409)
    view = preview(db, draft)
    if original:
        identifier_out = original['id']
        if view['data'] != original['data']:
            db.execute('INSERT INTO revisions VALUES (?,?,?,?,?)', (identifier_out, original['revision'],
                       encode(original['data']), original['sent_at'], now()))
            db.execute('''UPDATE documents SET data=?,sent_at=NULL,revision=revision+1,
                          delivery_version=delivery_version+1 WHERE id=?''', (encode(view['data']), identifier_out))
    else:
        identifier_out = identifier
        number = None
        if draft['kind'] == 'invoice':
            number = db.execute('UPDATE business SET invoice_seq=invoice_seq+1 WHERE id=1 RETURNING invoice_seq').fetchone()[0]
        db.execute('''INSERT INTO documents(id,customer_id,kind,created_at,data,snapshot,number,source_id)
                      VALUES (?,?,?,?,?,?,?,?)''', (identifier, draft['customer_id'], draft['kind'],
                      draft['created_at'], encode(view['data']), encode(view['snapshot']), number, draft['source_id']))
    db.execute('INSERT INTO saves VALUES (?,?)', (identifier, identifier_out))
    db.execute('DELETE FROM drafts WHERE id=?', (identifier,))
    return document(db, identifier_out)


def lifecycle(db, identifier, action, body):
    doc = document(db, identifier)
    if action == 'approve':
        if doc['kind'] != 'estimate' or doc['approved_at'] or doc['revision'] != body.get('revision'):
            raise Problem('This estimate can no longer be approved from this screen.', 409)
        db.execute('UPDATE documents SET approved_at=?,delivery_version=delivery_version+1 WHERE id=?', (now(), identifier))
    elif action == 'send':
        if doc['sent_at'] or doc['payment_ever'] or doc['delivery_version'] != body.get('delivery_version'):
            raise Problem('This document changed or can no longer be marked sent.', 409)
        db.execute('UPDATE documents SET sent_at=?,delivery_version=delivery_version+1 WHERE id=?', (now(), identifier))
    return document(db, identifier)


def payment_save(db, identifier, body, payment_id=None):
    doc = document(db, identifier)
    if doc['kind'] != 'invoice':
        raise Problem('Payments can only be recorded on invoices.')
    if not payment_id:
        payment_id = key(body.get('id'))
        existing = [p for p in doc['payments'] if p['id'] == payment_id]
        if existing:
            return doc
        previous = None
    else:
        previous = next((p for p in doc['payments'] if p['id'] == payment_id), None)
        if not previous or previous['version'] != body.get('version'):
            raise Problem('This payment changed. Reopen the invoice to retry.', 409)
    if doc['checkout_pending']:
        raise Problem('A Stripe checkout is pending. Wait for it to complete or expire before changing payments.', 409)
    if doc['payment_under_review']:
        raise Problem('A Stripe refund or dispute is pending. Wait for it to close before changing payments.', 409)
    if previous and previous['stripe']:
        raise Problem('Stripe payments must be managed in the connected Stripe Dashboard.', 409)
    amount, method = cents(body.get('amount')), body.get('method')
    if method not in METHODS:
        raise Problem('Choose a payment method.')
    maximum = max(0, doc['balance'] - doc['overpaid'])
    if previous:
        maximum = max(previous['amount'], maximum + previous['amount'])
    if amount > maximum or (not previous and not amount):
        raise Problem('Enter a payment within the remaining balance.')
    if previous:
        db.execute('INSERT INTO corrections VALUES (?,?,?,?,?)', (payment_id, previous['version'], now(),
                    previous['amount'], previous['method']))
        db.execute('UPDATE payments SET amount=?,method=?,version=version+1 WHERE id=?', (amount, method, payment_id))
    else:
        db.execute('INSERT INTO payments(id,document_id,created_at,amount,method) VALUES (?,?,?,?,?)',
                   (payment_id, identifier, now(), amount, method))
    return document(db, identifier)
