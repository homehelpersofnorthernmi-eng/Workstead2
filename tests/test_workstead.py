import base64
import concurrent.futures
import hashlib
import hmac
from http.client import HTTPConnection
from io import BytesIO
import http.cookiejar
import json
import os
import shutil
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import uuid4

from PIL import Image

import backups
import server
import store
import stripe
import stripe_payments
from domain import Problem, normalize_document

PASSWORD = 'a test password with sufficient length'


def uid():
    return str(uuid4())


class Client:
    def __init__(self, address):
        self.address = address
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
                                                  urllib.request.ProxyHandler({}))

    def request(self, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = headers if headers is not None else {
            'Content-Type': 'application/json', 'X-Workstead-Request': '1'}
        request = urllib.request.Request(self.address + '/api' + path, data, headers)
        try:
            response = self.opener.open(request, timeout=12)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read()
            return response.status, raw if response.headers.get_content_type() == 'application/pdf' else json.loads(raw)

    def login(self, email):
        return self.request('/login', dict(email=email, password=PASSWORD))


class WorksteadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(setattr, store, 'DATA', store.DATA)
        self.addCleanup(setattr, server, 'SECURE', server.SECURE)
        store.DATA = Path(self.temp.name)
        server.SECURE = False
        self.tenant, other = uid(), uid()
        store.provision(self.tenant, 'office@example.com', PASSWORD, True)
        store.provision(self.tenant, 'staff@example.com', PASSWORD)
        store.provision(other, 'other@example.com', PASSWORD, True)
        self.http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        self.addCleanup(self.http.server_close)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.shutdown)
        self.address = f'http://127.0.0.1:{self.http.server_port}'
        self.client = Client(self.address)
        self.assertEqual(self.client.login('office@example.com')[0], 200)
        self.customer = uid()
        self.ok('/customers/' + self.customer,
                dict(name='Jane Doe', phone='231-555-0123', address='12 Main Street', notes='INTERNAL CUSTOMER NOTE'))

    def ok(self, path, body=None):
        status, data = self.client.request(path, body)
        self.assertEqual(status, 200, data)
        return data

    def draft(self, kind='invoice', mode='new', identifier=None, **fields):
        return self.ok('/drafts', dict(id=identifier or uid(), customer_id=self.customer, kind=kind, mode=mode, **fields))

    def fill(self, draft, price='50.00', description='Window cleaning'):
        return self.ok('/drafts/' + draft['id'], dict(version=draft['version'], data=dict(
            property='12 Main Street', notes='Thank you, Jane.', items=[
                dict(description=description, price=price, rated=True, quantity='2.5')])))

    def save(self, draft):
        return self.ok('/drafts/' + draft['id'] + '/save', dict(version=draft['version']))

    def document(self, doc, action='', body=None):
        return self.ok('/documents/' + doc['id'] + action, body)

    def test_customer_storage_and_account_isolation(self):
        customer = self.ok('/customers/' + self.customer)['customer']
        duplicate = self.client.request('/customers/' + uid(), dict(name=' JANE  DOE ', phone=''))
        self.assertEqual(duplicate[0], 409)
        self.assertTrue(duplicate[1]['duplicate'])
        self.assertEqual(self.client.request('/customers/' + uid(), dict(name='Different',phone='+1 (231) 555-0123'))[0], 409)
        self.ok('/customers/' + uid(), dict(name='Jane Doe', allow_duplicate=True))
        self.ok('/customers/' + self.customer, dict(customer['data'], version=customer['version'],
                                                    properties=['42 Second Street']))
        staff, other, anonymous = [Client(self.address) for _ in range(3)]
        self.assertEqual(staff.login('staff@example.com')[0], 200)
        self.assertEqual(other.login('other@example.com')[0], 200)
        endpoint = '/customers/' + self.customer
        self.assertEqual(staff.request(endpoint)[1]['customer']['data']['properties'], ['42 Second Street'])
        self.assertEqual(other.request(endpoint)[0], 404)
        self.assertEqual(other.request('/customers')[1], [])
        self.assertEqual(anonymous.request(endpoint)[0], 401)
        self.assertEqual(self.client.request(endpoint, dict(name='Unsafe'), {'Content-Type':'application/json'})[0], 403)
        with store.business_db(self.tenant) as db:
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("ATTACH DATABASE ':memory:' AS other")
        env = dict(os.environ, WORKSTEAD_DATA=str(store.DATA))
        output = subprocess.check_output([sys.executable, '-c',
            'import store,sys; db=store.business_db(sys.argv[1]); print(store.get(db.__enter__(),"customers",sys.argv[2])["data"]["name"])',
            self.tenant, self.customer], env=env, text=True)
        self.assertEqual(output.strip(), 'Jane Doe')

    def test_security_headers_cross_site_requests_and_host_cookie(self):
        self.assertNotIn('notes', self.ok('/customers')[0]['data'])
        headers = {'Content-Type': 'application/json', 'X-Workstead-Request': '1', 'Sec-Fetch-Site': 'cross-site'}
        self.assertEqual(self.client.request('/logout', {}, headers)[0], 403)
        with patch.object(server, 'SECURE', True):
            http = HTTPConnection('127.0.0.1', self.http.server_port, timeout=5)
            try:
                http.request('POST', '/api/login', json.dumps(dict(email='office@example.com', password=PASSWORD)),
                             {'Content-Type': 'application/json', 'X-Workstead-Request': '1'})
                with http.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    cookie = response.getheader('Set-Cookie')
                    self.assertTrue(cookie.startswith('__Host-workstead='))
                    for flag in ('Secure', 'HttpOnly', 'SameSite=Strict', 'Path=/'):
                        self.assertIn(flag, cookie)
                    self.assertNotIn('Domain=', cookie)
                    self.assertEqual(response.getheader('Cache-Control'), 'no-store')
                    self.assertIn('max-age=', response.getheader('Strict-Transport-Security'))
                    response.read()
                name_value = cookie.split(';')[0]
                for name, expected in ((name_value.replace('__Host-workstead', 'workstead'), 401), (name_value, 200)):
                    http.request('GET', '/api/customers', headers={'Cookie': name})
                    with http.getresponse() as response:
                        self.assertEqual(response.status, expected)
                        response.read()
                http.request('POST', '/api/logout', '{}', {'Cookie': name_value,
                             'Content-Type': 'application/json', 'X-Workstead-Request': '1'})
                with http.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    response.read()
                http.request('GET', '/api/customers', headers={'Cookie': name_value})
                with http.getresponse() as response:
                    self.assertEqual(response.status, 401)
            finally:
                http.close()

    def test_logo_upload_validation_and_resource_limit(self):
        settings = self.ok('/settings')
        def logo(raw, format='png'):
            return f'data:image/{format};base64,' + base64.b64encode(raw).decode()
        fixture = BytesIO()
        Image.new('RGB', (16, 16)).save(fixture, format='PNG')
        valid = logo(fixture.getvalue())
        self.ok('/settings', dict(settings, logo=valid))
        for invalid in (logo(b'<svg/>'), logo(fixture.getvalue(), 'jpeg'),
                        logo(fixture.getvalue() + bytes(1_000_000)), valid[:-5]):
            self.assertEqual(self.client.request('/settings', dict(settings, logo=invalid))[0], 400)
        self.assertEqual(self.ok('/settings')['logo'], valid)

    def test_backup_restore_preserves_records_and_revokes_sessions(self):
        invoice = self.save(self.fill(self.draft()))
        payment = self.document(invoice, '/payments', dict(id=uid(), amount='25', method='Cash'))
        base = Path(self.temp.name)
        backup = base.parent / (base.name + '-backup')
        restored = base.parent / (base.name + '-restore')
        for directory in (backup, restored):
            self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        self.assertEqual(backups.copy_data(base, backup), 3)
        self.assertEqual(backups.copy_data(backup, restored, restore=True), 3)
        self.assertEqual(restored.stat().st_mode & 0o777, 0o700)
        with patch.object(store, 'DATA', restored):
            with store.auth_db() as auth:
                self.assertEqual(auth.execute('SELECT count(*) FROM sessions').fetchone()[0], 0)
                self.assertEqual(auth.execute('SELECT count(*) FROM users').fetchone()[0], 3)
            with store.business_db(self.tenant) as db:
                self.assertEqual(store.document(db, invoice['id']), payment)
            self.assertEqual(self.client.request('/customers')[0], 401)
            self.assertEqual(self.client.login('office@example.com')[0], 200)
        with self.assertRaises(ValueError):
            backups.copy_data(backup, restored, restore=True)

    def test_concurrent_last_balance_payment_and_link_revocation(self):
        invoice = self.save(self.fill(self.draft()))
        endpoint = '/documents/' + invoice['id']
        link = self.document(invoice, '/delivery-link', dict(delivery_version=invoice['delivery_version']))
        guest = Client(self.address).opener
        with guest.open(self.address + link['url']) as response:
            self.assertEqual(response.status, 200)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.client.request(
                endpoint + '/payments', dict(id=uid(), amount='125', method='Cash')), range(2)))
        self.assertEqual(sorted(status for status, _ in results), [200, 400])
        self.assertEqual(len(self.document(invoice)['payments']), 1)
        subprocess.run([sys.executable, 'server.py', 'revoke-document-links', self.tenant, invoice['id']],
                       env=dict(os.environ, WORKSTEAD_DATA=str(store.DATA)), check=True, capture_output=True)
        with self.assertRaises(urllib.error.HTTPError) as error:
            guest.open(self.address + link['url'])
        with error.exception as response:
            self.assertEqual(response.code, 404)

    def test_estimate_revisions_and_conversion(self):
        original_draft = self.fill(self.draft('estimate'))
        estimate = self.save(original_draft)
        self.assertEqual(self.save(original_draft)['id'], estimate['id'])
        self.assertEqual(estimate['data']['total'], 12500)
        pdf = self.document(estimate, '/pdf')
        self.assertTrue(pdf.startswith(b'%PDF-'))
        self.assertNotIn(b'INTERNAL CUSTOMER NOTE', pdf)
        self.assertIsNone(estimate['number'])
        sent = self.document(estimate, '/send', dict(delivery_version=estimate['delivery_version']))
        draft = self.draft(mode='edit', document_id=estimate['id'])
        self.assertEqual(self.draft(mode='edit', document_id=estimate['id'])['id'], draft['id'])
        self.assertEqual(self.save(draft)['sent_at'], sent['sent_at'])
        revised = self.save(self.fill(self.draft(mode='edit', document_id=estimate['id']), '60.00'))
        self.assertIsNone(revised['sent_at'])
        stale_pdf = self.client.request('/documents/' + estimate['id'] +
                                        '/pdf?delivery_version=' + str(sent['delivery_version']))
        self.assertEqual(stale_pdf[0], 409)
        self.assertTrue(self.document(revised, '/pdf?delivery_version=' +
                                      str(revised['delivery_version'])).startswith(b'%PDF-'))
        self.assertEqual(revised['created_at'], estimate['created_at'])
        stale = self.client.request('/documents/' + estimate['id'] + '/send', dict(delivery_version=sent['delivery_version']))
        self.assertEqual(stale[0], 409)
        revised = self.document(revised, '/send', dict(delivery_version=revised['delivery_version']))
        stale_draft = self.draft(mode='edit', document_id=revised['id'])
        approved = self.document(revised, '/approve', dict(revision=revised['revision']))
        self.assertFalse(approved['editable'])
        self.assertEqual(self.client.request('/drafts/' + stale_draft['id'] + '/save',
                                             dict(version=stale_draft['version']))[0], 409)
        conversion = self.draft(mode='convert', document_id=approved['id'])
        self.assertEqual(conversion['id'], self.draft(mode='convert', document_id=approved['id'])['id'])
        self.assertEqual(self.client.request('/drafts/' + conversion['id'], dict(version=1, data={}))[0], 409)
        invoice = self.save(conversion)
        self.assertFalse(invoice['editable'])
        self.assertEqual(invoice['data'], approved['data'])
        self.assertEqual(invoice['snapshot'], approved['snapshot'])
        self.assertEqual(self.document(approved)['invoice_id'], invoice['id'])
        self.assertEqual(self.draft(mode='convert', document_id=approved['id'])['saved_id'], invoice['id'])
        with store.business_db(self.tenant) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM revisions').fetchone()[0], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('UPDATE documents SET data=data WHERE id=?', (invoice['id'],))

    def test_customer_link_is_scoped_immutable_and_expires(self):
        estimate = self.save(self.fill(self.draft('estimate')))
        endpoint = '/documents/' + estimate['id'] + '/delivery-link'
        request = dict(delivery_version=estimate['delivery_version'])
        self.assertEqual(Client(self.address).request(endpoint, request)[0], 401)
        url = self.address + self.ok(endpoint, request)['url']
        self.assertIsNone(self.document(estimate)['sent_at'])
        guest = Client(self.address).opener
        with guest.open(url) as response:
            self.assertIn('inline; filename="Estimate.pdf"', response.headers['Content-Disposition'])
            initial_pdf = response.read()
            self.assertTrue(initial_pdf.startswith(b'%PDF-'))
        sent = self.document(estimate, '/send', request)
        self.assertIsNotNone(sent['sent_at'])
        self.assertEqual(self.client.request(endpoint, request)[0], 409)
        self.save(self.fill(self.draft(mode='edit', document_id=estimate['id']), '80.00'))
        with guest.open(url) as response:
            self.assertEqual(response.read(), initial_pdf)
        for invalid in (url.replace(self.tenant, uid()), url[:-1] + ('a' if url[-1] != 'a' else 'b')):
            with self.assertRaises(urllib.error.HTTPError) as error:
                guest.open(invalid)
            with error.exception as response:
                self.assertEqual(response.code, 404)
        with store.business_db(self.tenant, write=True) as db:
            db.execute('UPDATE delivery_links SET expires=0')
        with self.assertRaises(urllib.error.HTTPError) as error:
            guest.open(url)
        with error.exception as response:
            self.assertEqual(response.code, 404)

    def test_invoice_payments_corrections_and_duplicate(self):
        invoice = self.save(self.fill(self.draft()))
        self.assertTrue(invoice['editable'])
        self.assertTrue(self.document(invoice, '/pdf').startswith(b'%PDF-'))
        self.assertIsNone(self.document(invoice)['sent_at'])
        sent = self.document(invoice, '/send', dict(delivery_version=invoice['delivery_version']))
        self.assertEqual(sent['status'], 'Sent')
        self.assertFalse(sent['editable'])
        invoice = self.save(self.fill(self.draft()))
        link = self.document(invoice, '/delivery-link', dict(delivery_version=invoice['delivery_version']))
        guest = Client(self.address).opener
        with guest.open(self.address + link['url']) as response:
            delivered_pdf = response.read()
        draft = self.draft(mode='edit', document_id=invoice['id'])
        payment = dict(id=uid(), amount='25.00', method='Cash')
        invoice = self.document(invoice, '/payments', payment)
        self.assertEqual(invoice['received'], 2500)
        self.assertEqual(invoice['status'], 'Partially paid')
        self.assertEqual(self.document(invoice, '/payments', payment)['received'], 2500)
        self.assertEqual(self.client.request('/drafts/' + draft['id'] + '/save', dict(version=1))[0], 409)
        for amount in ('100.01', '-1', '0.001', '0'):
            status, _ = self.client.request('/documents/' + invoice['id'] + '/payments',
                                            dict(id=uid(), amount=amount, method='Check'))
            self.assertEqual(status, 400)
        invoice = self.document(invoice, '/payments', dict(id=uid(), amount='100.00', method='Check'))
        self.assertEqual(invoice['status'], 'Paid')
        for p in invoice['payments']:
            invoice = self.document(invoice, '/payments/' + p['id'], dict(version=p['version'], amount='0', method='Other'))
        self.assertEqual(invoice['balance'], 12500)
        with guest.open(self.address + link['url']) as response:
            self.assertEqual(response.read(), delivered_pdf)
        self.assertFalse(invoice['editable'])
        self.assertEqual(self.client.request('/documents/' + invoice['id'] + '/send',
                                             dict(delivery_version=invoice['delivery_version']))[0], 409)
        new_invoice = self.save(self.draft(mode='duplicate', document_id=invoice['id']))
        self.assertEqual(new_invoice['data'], invoice['data'])
        self.assertTrue(new_invoice['editable'])
        self.assertEqual(new_invoice['payments'], [])
        self.assertNotEqual(new_invoice['number'], invoice['number'])
        with store.business_db(self.tenant) as db:
            self.assertEqual(db.execute('SELECT sum(previous_amount) FROM corrections').fetchone()[0], 12500)

    def test_draft_recovery_and_concurrent_invoice_numbering(self):
        draft = self.fill(self.draft())
        recovered = self.ok('/drafts/' + draft['id'])
        self.assertEqual(draft, recovered)
        history = self.ok('/customers/' + self.customer)['history']
        self.assertEqual(history[0]['status'], 'Draft')
        self.assertEqual(self.client.request('/drafts/' + draft['id'],
                                            dict(version=1, data=draft['data']))[0], 409)
        second = self.fill(self.draft())
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(self.save, [draft, second, draft]))
        self.assertEqual(results[0]['number'], results[2]['number'])
        self.assertNotEqual(results[0]['number'], results[1]['number'])
        third = self.draft()
        self.ok('/drafts/' + third['id'] + '/discard', dict(version=third['version']))
        self.assertEqual(self.client.request('/drafts/' + third['id'])[0], 404)

    def test_stripe_checkout_posts_only_verified_sandbox_payments(self):
        account_id = 'acct_test_merchant'
        with store.business_db(self.tenant, write=True) as db:
            db.execute('INSERT INTO stripe_connection VALUES (1,?)', (account_id,))
        invoice = self.save(self.fill(self.draft()))
        invoice = self.document(invoice, '/payments', dict(id=uid(), amount='25.00', method='Cash'))
        secret = 'test-webhook-fixture'
        sdk = Mock()
        sdk.v2.core.accounts.retrieve.return_value = stripe.StripeObject.construct_from({
            'livemode': False, 'configuration': {'merchant': {'capabilities': {
                'card_payments': {'status': 'active'}}}},
        }, None)
        sdk.v1.checkout.sessions.create.return_value = stripe.StripeObject.construct_from({
            'id': 'cs_test_fixture', 'livemode': False, 'url': 'https://checkout.stripe.com/test',
        }, None)
        sdk.v1.payment_intents.retrieve.return_value = stripe.StripeObject.construct_from({
            'id': 'pi_fixture', 'livemode': False, 'status': 'succeeded', 'currency': 'usd',
            'amount_received': 10000, 'latest_charge': {'created': 1700000000, 'payment_method_details': {
                'type': 'card', 'card': {'wallet': {'type': 'apple_pay'}},
            }},
        }, None)
        env = {'WORKSTEAD_STRIPE_KEY': 'rk_test_' + 'fixture', 'WORKSTEAD_STRIPE_WEBHOOK_SECRET': secret}
        with patch.dict(os.environ, env), patch.object(server, 'PUBLIC_ORIGIN', 'https://pay.example.test'), \
             patch.object(stripe_payments, 'client', return_value=sdk):
            link = self.document(invoice, '/payment-link', dict(delivery_version=invoice['delivery_version']))
            customer_path = urlsplit(link['pay_url']).path
            guest = Client(self.address).opener
            with guest.open(self.address + customer_path) as response:
                self.assertIn(b'$100.00', response.read())

            http = HTTPConnection('127.0.0.1', self.http.server_port, timeout=5)
            try:
                for _ in range(2):
                    http.request('POST', customer_path, b'')
                    with http.getresponse() as response:
                        self.assertEqual(response.status, 303)
                        self.assertEqual(response.headers['Location'], 'https://checkout.stripe.com/test')
            finally:
                http.close()
            params, = sdk.v1.checkout.sessions.create.call_args.args
            self.assertEqual(sdk.v1.checkout.sessions.create.call_count, 1)
            self.assertEqual(params['line_items'][0]['price_data']['unit_amount'], 10000)
            self.assertEqual(sdk.v1.checkout.sessions.create.call_args.kwargs['options']['stripe_account'], account_id)
            self.assertEqual(self.client.request('/documents/' + invoice['id'] + '/payments',
                                                 dict(id=uid(), amount='10', method='Cash'))[0], 409)
            self.assertEqual(self.document(invoice)['balance'], 10000)
            session = {'id': 'cs_test_fixture', 'object': 'checkout.session', 'livemode': False,
                       'payment_status': 'paid', 'mode': 'payment', 'currency': 'usd',
                       'amount_total': 10000, 'payment_intent': 'pi_fixture', 'metadata': params['metadata']}

            def send_event(account=account_id, signed=True, livemode=False, status='paid',
                           event_type='checkout.session.completed', payload_object=None, time_offset=0):
                event = {'id': 'evt_fixture', 'object': 'event', 'livemode': livemode,
                         'account': account, 'type': event_type,
                         'data': {'object': payload_object or dict(session, payment_status=status)}}
                payload = json.dumps(event)
                timestamp = int(time.time()) + time_offset
                signature = hmac.new(secret.encode(), f'{timestamp}.{payload}'.encode(), hashlib.sha256).hexdigest()
                headers = {'Stripe-Signature': f't={timestamp},v1={signature if signed else "bad"}'}
                return self.client.request('/stripe/webhook', event, headers)[0]

            self.assertEqual(send_event(signed=False), 400)
            self.assertEqual(send_event(time_offset=-600), 400)
            self.assertEqual(send_event(time_offset=600), 400)
            self.assertEqual(send_event(livemode=True), 400)
            self.assertEqual(send_event(account='acct_wrong'), 409)
            self.assertEqual(send_event(status='unpaid'), 200)
            self.assertEqual(self.document(invoice)['balance'], 10000)
            self.assertEqual(send_event(), 200)
            self.assertEqual(send_event(), 200)
            result = self.document(invoice)
            self.assertEqual(result['balance'], 0)
            self.assertEqual(result['status'], 'Paid')
            self.assertFalse(result['editable'])
            payment, = [p for p in result['payments'] if p['stripe']]
            self.assertEqual((payment['method'], payment['amount']), ('Apple Pay', 10000))
            self.assertEqual(self.client.request('/documents/' + invoice['id'] + '/payments/' + payment['id'],
                                                 dict(version=1, amount='0', method='Cash'))[0], 409)
            self.assertTrue(self.document(invoice, '/pdf').startswith(b'%PDF-'))
            with store.business_db(self.tenant, write=True) as db:
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute('UPDATE documents SET data=data WHERE id=?', (invoice['id'],))
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute('UPDATE payments SET amount=0 WHERE id=?', (payment['id'],))
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute('DELETE FROM payments WHERE id=?', (payment['id'],))
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("UPDATE stripe_attempts SET state='closed' WHERE id=?", (payment['id'],))
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute('DELETE FROM stripe_attempts WHERE id=?', (payment['id'],))

            adjustment = {'payment_intent': 'pi_fixture'}
            refund = stripe.StripeObject.construct_from(
                {'status': 'pending', 'amount': 2500, 'currency': 'usd'}, None)
            sdk.v1.refunds.list.side_effect = stripe.APIConnectionError('Test first-delivery failure')
            self.assertEqual(send_event(event_type='refund.created', payload_object=adjustment), 503)
            self.assertEqual(self.document(invoice)['balance'], 0)
            sdk.v1.refunds.list.side_effect = None
            sdk.v1.refunds.list.return_value.auto_paging_iter.return_value = [refund]
            self.assertEqual(send_event(event_type='refund.created', payload_object=adjustment), 200)
            self.assertEqual(self.document(invoice)['status'], 'Refund pending')
            refund.status = 'succeeded'
            self.assertEqual(send_event(event_type='refund.updated', payload_object=adjustment), 200)
            refunded = self.document(invoice)
            self.assertEqual(refunded['balance'], 2500)
            self.assertEqual(refunded['received'], 10000)
            self.assertEqual(send_event(event_type='refund.created', payload_object=adjustment), 200)
            self.assertEqual(self.document(invoice)['delivery_version'], refunded['delivery_version'])

            dispute = stripe.StripeObject.construct_from(
                {'status': 'needs_response', 'amount': 7500, 'currency': 'usd', 'livemode': False}, None)
            sdk.v1.disputes.list.return_value.auto_paging_iter.return_value = [dispute]
            self.assertEqual(send_event(event_type='charge.dispute.created', payload_object=adjustment), 200)
            self.assertEqual(self.document(invoice)['status'], 'Payment disputed')
            dispute.status = 'lost'
            self.assertEqual(send_event(event_type='charge.dispute.closed', payload_object=adjustment), 200)
            lost = self.document(invoice)
            self.assertEqual(lost['balance'], 10000)
            self.assertFalse(lost['editable'])
            dispute.status = 'won'
            self.assertEqual(send_event(event_type='charge.dispute.updated', payload_object=adjustment), 200)
            self.assertEqual(self.document(invoice)['balance'], 2500)
            self.assertEqual(next(p['amount'] for p in self.document(invoice)['payments'] if p['stripe']), 10000)
            self.assertEqual(len(self.document(invoice)['payments']), 2)
            self.assertEqual(self.document(invoice, '/payments', dict(id=uid(), amount='25', method='Cash'))['balance'], 0)

            for index, event_type in enumerate(('checkout.session.expired', 'checkout.session.async_payment_failed')):
                unpaid = self.save(self.fill(self.draft()))
                link = self.document(unpaid, '/payment-link', dict(delivery_version=unpaid['delivery_version']))
                session_id = f'cs_test_cancel_{index}'
                sdk.v1.checkout.sessions.create.return_value.id = session_id
                stripe_payments.checkout(self.tenant, unpaid['id'], unpaid['revision'], link['pay_url'])
                metadata = sdk.v1.checkout.sessions.create.call_args.args[0]['metadata']
                cancelled = dict(session, id=session_id, payment_status='unpaid', metadata=metadata)
                self.assertEqual(send_event(event_type=event_type, payload_object=cancelled), 200)
                self.assertEqual(send_event(event_type=event_type, payload_object=cancelled), 200)
                current = self.document(unpaid)
                self.assertFalse(current['checkout_pending'])
                self.assertEqual(current['payments'], [])
                self.assertTrue(current['editable'])

    def test_invalid_financial_values(self):
        for price, quantity in [('-1','1'), ('1.001','1'), ('1','0'), ('1','Infinity'), ('0','1'), ('1','-1')]:
            with self.subTest(price=price, quantity=quantity):
                with self.assertRaises(Problem):
                    normalize_document(dict(items=[dict(price=price, quantity=quantity, description='Service', rated=True)]))
        good = normalize_document(dict(items=[dict(price='0.01',quantity='1.5',description='Service',rated=True)]))
        self.assertEqual(good['total'], 2)


if __name__ == '__main__':
    unittest.main()
