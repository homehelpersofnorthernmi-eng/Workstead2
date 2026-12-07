"""Sandbox-only Checkout for Workstead invoices."""
import os
import time
from datetime import datetime, timezone
from uuid import uuid4

import stripe

import store
from domain import Problem

API_VERSION = '2026-11-18.endive'
WEBHOOK_TOLERANCE = 300
CHECKOUT_EVENTS = ('checkout.session.completed', 'checkout.session.async_payment_succeeded',
                   'checkout.session.async_payment_failed', 'checkout.session.expired')
ADJUSTMENT_EVENTS = ('refund.created', 'refund.updated', 'refund.failed', 'charge.refunded',
                     'charge.dispute.created', 'charge.dispute.updated', 'charge.dispute.closed',
                     'charge.dispute.funds_withdrawn', 'charge.dispute.funds_reinstated')


def configuration():
    key = os.getenv('WORKSTEAD_STRIPE_KEY', '')
    secret = os.getenv('WORKSTEAD_STRIPE_WEBHOOK_SECRET', '')
    if key and not key.startswith(('sk_test_', 'rk_test_')):
        raise Problem('Workstead only supports Stripe sandbox credentials.', 503)
    return key, secret


def ready():
    key, secret = configuration()
    return bool(key and secret)


def client():
    key, _ = configuration()
    if not key:
        raise Problem('Stripe sandbox credentials are not configured.', 503)
    return stripe.StripeClient(key, stripe_version=API_VERSION, max_network_retries=2,
                               http_client=stripe.RequestsClient(timeout=(5, 15)))


def connected_account(db):
    row = db.execute('SELECT account_id FROM stripe_connection WHERE id=1').fetchone()
    return row['account_id'] if row else None


def provision_account(business_id, origin):
    """Run by the Workstead host operator, with access to the business database."""
    if not origin.startswith('https://'):
        raise Problem('Configure the public HTTPS origin before onboarding a Stripe account.')
    sdk = client()
    with store.business_db(business_id, write=True) as db:
        account_id = connected_account(db)
        if not account_id:
            business = store.settings(db)
            account = sdk.v2.core.accounts.create({
                'display_name': business['name'],
                'contact_email': business['email'],
                'identity': {'country': 'us'},
                'dashboard': 'full',
                'defaults': {'responsibilities': {'fees_collector': 'stripe', 'losses_collector': 'stripe'}},
                'configuration': {'merchant': {'capabilities': {'card_payments': {'requested': True}}}},
            }, options={'idempotency_key': 'workstead-account-' + business_id})
            if account.livemode is not False:
                raise Problem('Stripe did not return a sandbox account.', 503)
            account_id = account.id
            db.execute('INSERT INTO stripe_connection VALUES(1,?)', (account_id,))
    link = sdk.v2.core.account_links.create({
        'account': account_id, 'use_case': {'type': 'account_onboarding', 'account_onboarding': {
            'refresh_url': origin + '/stripe/onboarding',
            'return_url': origin + '/stripe/onboarding',
        }},
    })
    return account_id, link.url


def checkout(business_id, doc_id, revision, return_url):
    if not ready():
        raise Problem('Stripe sandbox payments are not configured.', 503)
    sdk = client()
    with store.business_db(business_id) as db:
        account_id = connected_account(db)
    if not account_id:
        raise Problem('This business has not connected Stripe.', 409)
    account = sdk.v2.core.accounts.retrieve(account_id, {'include': ['configuration.merchant']})
    merchant = (account.to_dict().get('configuration') or {}).get('merchant') or {}
    card_payments = (merchant.get('capabilities') or {}).get('card_payments') or {}
    if account.livemode is not False or card_payments.get('status') != 'active':
        raise Problem('This business is not ready to receive Stripe sandbox payments.', 409)

    with store.business_db(business_id, write=True) as db:
        doc = store.document(db, doc_id)
        if doc['payment_under_review']:
            raise Problem('A Stripe refund or dispute is pending for this invoice.', 409)
        if doc['kind'] != 'invoice' or doc['revision'] != revision or doc['balance'] <= 0:
            raise Problem('This invoice changed or has no balance due.', 409)
        pending = db.execute("SELECT * FROM stripe_attempts WHERE document_id=? AND state='pending'",
                             (doc_id,)).fetchone()
        if pending:
            attempt = dict(pending)
        else:
            attempt = dict(id=str(uuid4()), account_id=account_id, amount=doc['balance'],
                           return_url=return_url, created=int(time.time()))
            db.execute('''INSERT INTO stripe_attempts(id,document_id,account_id,amount,state,return_url,created)
                          VALUES (?,?,?,?,'pending',?,?)''',
                       (attempt['id'], doc_id, account_id, attempt['amount'], return_url, attempt['created']))

    options = {'stripe_account': account_id, 'idempotency_key': 'workstead-checkout-' + attempt['id']}
    if attempt.get('checkout_url'):
        return attempt['checkout_url']
    if int(time.time()) - attempt['created'] >= 23 * 3600:
        raise Problem('This pending Checkout needs reconciliation by your administrator.', 409)
    return_url = attempt['return_url']
    try:
        session = sdk.v1.checkout.sessions.create({
            'mode': 'payment',
            'success_url': return_url + '?checkout=returned',
            'cancel_url': return_url,
            'integration_identifier': 'workstead_invoice_jrdvmbnp',
            'adaptive_pricing': {'enabled': False},
            'line_items': [{'quantity': 1, 'price_data': {
                'currency': 'usd', 'unit_amount': attempt['amount'],
                'product_data': {'name': f"Workstead invoice #{doc['number']}"},
            }}],
            'metadata': {'workstead_business': business_id, 'workstead_attempt': attempt['id']},
        }, options=options)
    except (stripe.InvalidRequestError, stripe.PermissionError, stripe.AuthenticationError) as error:
        if error.code == 'idempotency_key_in_use':
            raise Problem('Checkout is being prepared. Try again shortly.', 409)
        with store.business_db(business_id, write=True) as db:
            db.execute("UPDATE stripe_attempts SET state='closed' WHERE id=? AND session_id IS NULL",
                       (attempt['id'],))
        raise
    if session.livemode is not False or not session.url or not session.url.startswith('https://checkout.stripe.com/'):
        raise Problem('Stripe did not return a valid sandbox Checkout URL.', 503)
    with store.business_db(business_id, write=True) as db:
        db.execute('UPDATE stripe_attempts SET session_id=?,checkout_url=? WHERE id=?',
                   (session.id, session.url, attempt['id']))
    return session.url


def method_label(details):
    kind = details['type']
    if kind == 'card':
        wallet = (details['card'].get('wallet') or {}).get('type')
        return {'apple_pay': 'Apple Pay', 'google_pay': 'Google Pay'}.get(wallet, 'Card')
    return {'us_bank_account': 'ACH bank payment', 'link': 'Link', 'cashapp': 'Cash App Pay',
            'customer_balance': 'Bank transfer', 'paypal': 'PayPal'}.get(kind, kind.replace('_', ' ').title())


def reconcile_adjustments(db, attempt, sdk, kind):
    """Read current state so duplicate and out-of-order events cannot regress a payment."""
    options = {'stripe_account': attempt['account_id']}
    filters = {'payment_intent': attempt['intent_id']}
    saved = db.execute("""SELECT refunded,dispute_lost,dispute_status,refund_pending
                          FROM stripe_payment_adjustments WHERE payment_id=?""", (attempt['id'],)).fetchone()
    refunded, lost, dispute, pending = tuple(saved) if saved else (0, 0, '', 0)
    if kind == 'refund':
        refunds = [item.to_dict() for item in sdk.v1.refunds.list(filters, options=options).auto_paging_iter()]
        if any(item['currency'] != 'usd' for item in refunds):
            raise Problem('Stripe refund does not match this USD payment.', 409)
        refunded = sum(item['amount'] for item in refunds if item['status'] == 'succeeded')
        pending = sum(item['amount'] for item in refunds if item['status'] in ('pending', 'requires_action'))
    else:
        disputes = [item.to_dict() for item in sdk.v1.disputes.list(filters, options=options).auto_paging_iter()]
        if any(item['livemode'] is not False or item['currency'] != 'usd' for item in disputes):
            raise Problem('Stripe dispute does not match this sandbox payment.', 409)
        lost = sum(item['amount'] for item in disputes if item['status'] == 'lost')
        statuses = {item['status'] for item in disputes}
        dispute = ('Dispute open' if statuses.intersection({'needs_response', 'under_review', 'warning_needs_response',
                                                            'warning_under_review'})
                   else 'Dispute lost' if lost else 'Dispute won' if 'won' in statuses
                   else 'Dispute closed' if statuses else '')
    values = min(refunded, attempt['amount']), min(lost, attempt['amount']), dispute, pending
    if values == (tuple(saved) if saved else (0, 0, '', 0)):
        return
    db.execute("""INSERT INTO stripe_payment_adjustments VALUES (?,?,?,?,?)
                  ON CONFLICT(payment_id) DO UPDATE SET refunded=excluded.refunded,
                  dispute_lost=excluded.dispute_lost, dispute_status=excluded.dispute_status,
                  refund_pending=excluded.refund_pending""", (attempt['id'], *values))
    db.execute('UPDATE documents SET delivery_version=delivery_version+1 WHERE id=?', (attempt['document_id'],))


def adjustment_webhook(event):
    account = event.get('account')
    intent = event['data']['object'].get('payment_intent')
    if not account or not intent:
        return
    with store.auth_db() as db:
        businesses = [row[0] for row in db.execute('SELECT DISTINCT business_id FROM users')]
    for business_id in businesses:
        with store.business_db(business_id) as db:
            if connected_account(db) != account:
                continue
            attempt = db.execute("SELECT * FROM stripe_attempts WHERE intent_id=? AND state='paid' AND account_id=?",
                                 (intent, account)).fetchone()
        if attempt:
            # Serialize reconciliation against overlapping webhook deliveries.
            with store.business_db(business_id, write=True) as db:
                kind = 'dispute' if event['type'].startswith('charge.dispute.') else 'refund'
                reconcile_adjustments(db, attempt, client(), kind)
            return


def webhook(raw, signature):
    _, secret = configuration()
    if not secret:
        raise Problem('Stripe webhooks are not configured.', 503)
    try:
        timestamps = [part[2:] for part in signature.split(',') if part.startswith('t=')]
        if len(timestamps) != 1 or abs(time.time() - int(timestamps[0])) > WEBHOOK_TOLERANCE:
            raise ValueError('Webhook timestamp outside the signing window')
        event = stripe.Webhook.construct_event(raw, signature, secret, tolerance=WEBHOOK_TOLERANCE).to_dict()
    except (ValueError, stripe.SignatureVerificationError):
        raise Problem('Invalid Stripe webhook signature.', 400)
    if event.get('livemode') is not False:
        raise Problem('Live Stripe events are disabled.', 400)
    if event['type'] in ADJUSTMENT_EVENTS:
        return adjustment_webhook(event)
    if event['type'] not in CHECKOUT_EVENTS:
        return
    session = event['data']['object']
    metadata = session.get('metadata') or {}
    if not metadata.get('workstead_attempt'):
        return
    business_id = store.key(metadata.get('workstead_business'))
    attempt_id = store.key(metadata['workstead_attempt'])
    with store.business_db(business_id) as db:
        row = db.execute('SELECT * FROM stripe_attempts WHERE id=?', (attempt_id,)).fetchone()
        if not row or row['account_id'] != event.get('account') or connected_account(db) != event.get('account'):
            raise Problem('Stripe account does not match this invoice payment.', 409)
        if row['session_id'] and row['session_id'] != session['id']:
            raise Problem('Stripe Checkout session does not match.', 409)
        attempt = dict(row)
    if attempt['state'] == 'paid':
        return
    if event['type'] in ('checkout.session.expired', 'checkout.session.async_payment_failed'):
        with store.business_db(business_id, write=True) as db:
            db.execute("UPDATE stripe_attempts SET state='closed',session_id=? WHERE id=? AND state='pending'",
                       (session['id'], attempt_id))
        return
    if session['payment_status'] != 'paid':
        return
    if (session.get('livemode') is not False or session.get('mode') != 'payment' or
            session['currency'] != 'usd' or session['amount_total'] != attempt['amount']):
        raise Problem('Stripe payment does not match this invoice.', 409)
    intent = client().v1.payment_intents.retrieve(session['payment_intent'], {'expand': ['latest_charge']},
                                                  options={'stripe_account': attempt['account_id']})
    if (intent.livemode is not False or intent.status != 'succeeded' or intent.currency != 'usd' or
            intent.amount_received != attempt['amount'] or not intent.latest_charge):
        raise Problem('Stripe has not confirmed the expected payment.', 409)
    charge = intent.latest_charge
    created = datetime.fromtimestamp(charge.created, timezone.utc).isoformat(timespec='milliseconds')
    with store.business_db(business_id, write=True) as db:
        row = db.execute('SELECT * FROM stripe_attempts WHERE id=?', (attempt_id,)).fetchone()
        if row['state'] == 'paid':
            return
        if row['session_id'] and row['session_id'] != session['id']:
            raise Problem('Stripe Checkout session does not match.', 409)
        doc = store.document(db, row['document_id'])
        if row['state'] != 'pending':
            raise Problem('Stripe payment needs balance reconciliation.', 409)
        db.execute('INSERT INTO payments(id,document_id,created_at,amount,method) VALUES (?,?,?,?,?)',
                   (attempt_id, doc['id'], created, row['amount'], method_label(charge.payment_method_details.to_dict())))
        db.execute("UPDATE stripe_attempts SET state='paid',session_id=?,intent_id=? WHERE id=?",
                   (session['id'], intent.id, attempt_id))
        charge_data = charge.to_dict()
        if charge_data.get('amount_refunded'):
            reconcile_adjustments(db, dict(row, intent_id=intent.id), client(), 'refund')
        if charge_data.get('disputed'):
            reconcile_adjustments(db, dict(row, intent_id=intent.id), client(), 'dispute')
