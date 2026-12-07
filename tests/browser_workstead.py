"""Run with Python Playwright and a system Chromium browser."""
import base64
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from PIL import Image
from playwright.sync_api import expect, sync_playwright

import server
import store
from test_workstead import PASSWORD


def exercise(page):
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('dialog', lambda dialog: dialog.accept())
    page.get_by_label('Email', exact=True).fill('browser@example.com')
    page.get_by_label('Password').fill(PASSWORD)
    page.get_by_role('button', name='Sign in').click()
    expect(page.get_by_role('heading', name='Customers')).to_be_visible()
    page.get_by_role('link', name='Add customer').click()
    page.get_by_label('Name', exact=True).fill('Avery Baker')
    page.get_by_label('Phone', exact=True).fill('231-555-0101')
    page.get_by_label('Primary address').fill('10 Main St')
    page.get_by_label('Email', exact=True).fill('avery@example.com')
    page.get_by_label('Notes', exact=True).fill('Private note')
    page.get_by_role('button', name='Save customer').click()
    expect(page.get_by_role('heading', name='Avery Baker')).to_be_visible()
    page.get_by_role('link', name='Edit', exact=True).click()
    page.get_by_role('button', name='Add property').click()
    page.get_by_label('Property address').fill('22 Lake St')
    page.get_by_role('button', name='Save customer').click()
    expect(page.get_by_role('link', name='22 Lake St')).to_be_visible()
    page.get_by_role('button', name='Back').click()
    page.get_by_role('searchbox').fill('Lake St')
    page.get_by_role('link', name='Avery Baker').click()
    page.get_by_role('button', name='Create +').click()
    page.get_by_role('button', name='Estimate', exact=True).click()
    page.get_by_label('Service property').select_option('22 Lake St')
    page.get_by_label('Service description').fill('Gutter cleaning')
    page.get_by_label('Price', exact=True).fill('75.00')
    expect(page.get_by_text('Draft saved', exact=True)).to_be_visible()
    page.reload()
    expect(page.get_by_label('Service description')).to_have_value('Gutter cleaning')
    expect(page.get_by_label('Service property')).to_have_value('22 Lake St')
    page.get_by_role('button', name='Preview estimate').click()
    expect(page.locator('.paper')).to_contain_text('22 Lake St')
    expect(page.locator('.paper')).not_to_contain_text('Private note')
    page.get_by_role('button', name='Back').click()
    expect(page.get_by_label('Price', exact=True)).to_have_value('75.00')
    page.get_by_role('button', name='Preview estimate').click()
    page.get_by_role('button', name='Save & Send').click()
    expect(page.get_by_role('heading', name='Send estimate')).to_be_visible()
    with page.expect_download() as download:
        page.get_by_role('link', name='Download PDF').click()
    assert download.value.suggested_filename == 'Estimate.pdf'
    verify_pdf(download.value.path().read_bytes(), 'Estimate', 'Gutter cleaning', '$75.00')
    expect(page.get_by_role('button', name='Confirm sent')).to_be_hidden()
    delivery(page, verify_native=True)
    page.get_by_role('button', name='Back').click()
    expect(page.get_by_role('link', name='Send estimate')).to_be_visible()
    page.get_by_role('button', name='Edit estimate').click()
    page.get_by_label('Price', exact=True).fill('80.00')
    page.get_by_role('button', name='Preview estimate').click()
    page.get_by_role('button', name='Save only').click()
    expect(page.get_by_role('button', name='Mark approved')).to_be_visible()
    page.get_by_role('button', name='Mark approved').click()
    page.get_by_role('button', name='Convert to invoice').click()
    expect(page.get_by_label('Price', exact=True)).to_have_count(0)
    page.get_by_role('button', name='Preview invoice').click()
    page.get_by_role('button', name='Save only').click()
    expect(page.get_by_role('heading', name='Invoice #1', level=1)).to_be_visible()
    paper = page.locator('.paper')
    expect(paper).not_to_contain_text('Cash')
    expect(paper).not_to_contain_text('PAID IN FULL')
    page.get_by_role('link', name='Record payment').click()
    page.get_by_label('Amount').fill('30.00')
    page.get_by_role('button', name='Save payment').click()
    expect(page.get_by_text('Partially paid')).to_be_visible()
    api_url = page.url.replace('/documents/', '/api/documents/')
    invoice = page.request.get(api_url).json()
    payment_date = page.evaluate(
        "date => new Intl.DateTimeFormat('en-US', {dateStyle:'medium', timeZone:'UTC'}).format(new Date(date))",
        invoice['payments'][0]['created_at'])
    expect(paper).to_contain_text(f'Cash · {payment_date}')
    verify_pdf(page.request.get(api_url + '/pdf').body(), 'Invoice #1', 'Payments received',
               f'Cash · {payment_date}', '$30.00', 'Balance due', '$50.00')
    page.get_by_role('link', name='Record payment').click()
    page.get_by_label('Payment method').select_option('Card')
    page.get_by_role('button', name='Save payment').click()
    expect(paper.get_by_text('PAID IN FULL')).to_be_visible()
    expect(paper).to_contain_text(f'Card · {payment_date}')
    expect(page.get_by_role('link', name='Record payment')).to_have_count(0)
    expect(page.get_by_role('link', name='Send invoice')).to_have_count(0)
    expect(page.get_by_role('button', name='Edit invoice')).to_have_count(0)
    with page.expect_download() as download:
        page.get_by_role('link', name='Download PDF').click()
    assert download.value.suggested_filename == 'Invoice-1.pdf'
    verify_pdf(download.value.path().read_bytes(), 'PAID IN FULL', 'Cash ·', '$30.00', 'Card ·', '$50.00')
    page.get_by_role('button', name='Share', exact=True).click()
    page.wait_for_function("window.pdfShares.at(-1)?.name === 'Invoice-1.pdf'")
    payload = page.evaluate('window.pdfShares.at(-1)')
    verify_pdf(bytes(payload['bytes']), 'PAID IN FULL', 'Cash ·', 'Card ·')
    expect(page.get_by_role('button', name='Confirm sent')).to_have_count(0)

    page.get_by_role('link', name='Correct payment').first.click()
    page.get_by_label('Amount').fill('0')
    page.get_by_label('Payment method').select_option('Check')
    page.get_by_role('button', name='Save payment').click()
    expect(page.get_by_role('link', name='Record payment')).to_be_visible()
    expect(paper).not_to_contain_text('PAID IN FULL')
    expect(paper).to_contain_text(f'Check · {payment_date}')
    pdf = verify_pdf(page.request.get(api_url + '/pdf').body(), 'Check ·', 'Card ·', 'Balance due', '$30.00')
    assert 'PAID IN FULL' not in pdf and 'Cash ·' not in pdf
    expect(page.get_by_role('link', name='Send invoice')).to_have_count(0)
    expect(page.get_by_role('button', name='Edit invoice')).to_have_count(0)
    page.get_by_role('button', name='Back').click()
    expect(page.get_by_role('link', name='View invoice')).to_be_visible()
    page.get_by_role('button', name='Back').click()
    expect(page.get_by_role('heading', name='Avery Baker')).to_be_visible()
    page.get_by_role('button', name='Duplicate invoice').click()
    expect(page.get_by_label('Price', exact=True)).to_have_value('80.00')
    page.get_by_role('button', name='Discard draft').click()
    expect(page.get_by_role('heading', name='Avery Baker')).to_be_visible()
    page.get_by_role('button', name='Back').click()
    page.get_by_role('button', name='Settings').click()
    page.get_by_label('Appearance').select_option('dark')
    page.reload()
    expect(page.locator('html')).to_have_attribute('data-theme', 'dark')
    page.get_by_role('button', name='Back').click()
    expect(page.get_by_role('heading', name='Customers')).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth === innerWidth')
    desktop = page.context.browser.new_context(
        viewport={'width':1280, 'height':800}, storage_state=page.context.storage_state())
    address = page.url
    page = desktop.new_page()
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.on('dialog', lambda dialog: dialog.accept())
    page.add_init_script("Object.defineProperty(navigator, 'share', {value: undefined});")
    page.add_init_script(CAPTURE_COMPOSERS)
    page.goto(address)
    expect(page.get_by_role('heading', name='Customers')).to_be_visible()
    assert page.evaluate('document.querySelector("main").getBoundingClientRect().width <= 720')
    page.get_by_role('link', name='Avery Baker').click()
    page.get_by_role('button', name='Duplicate invoice').click()
    page.get_by_role('button', name='Preview invoice').click()
    page.get_by_role('button', name='Save & Send').click()
    expect(page.get_by_role('heading', name='Send invoice')).to_be_visible()
    delivery(page, verify_native=False)
    with page.expect_download() as download:
        page.get_by_role('link', name='Download PDF').click()
    assert download.value.suggested_filename == 'Invoice-2.pdf'
    verify_pdf(download.value.path().read_bytes(), 'Invoice #2', '$80.00', 'Payments received', 'Balance due')
    page.get_by_role('button', name='Back').click()
    expect(page.get_by_role('link', name='Send invoice')).to_be_visible()
    expect(page.get_by_role('button', name='Edit invoice')).to_be_visible()
    page.get_by_role('link', name='Send invoice').click()
    page.get_by_role('button', name='Email', exact=True).click()
    page.get_by_role('button', name='Confirm sent').click()
    expect(page.get_by_role('link', name='Send invoice')).to_have_count(0)
    expect(page.get_by_role('button', name='Edit invoice')).to_have_count(0)
    assert not errors, errors
    desktop.close()



def verify_pdf(raw, *expected):
    assert raw.startswith(b'%PDF-')
    text = subprocess.check_output(['pdftotext', '-layout', '-', '-'], input=raw).decode()
    for value in ('Home Helpers of Northern Mi', '231-413-1089', 'homehelpersofnorthernmi@gmail.com',
                  'Avery Baker', 'avery@example.com', '231-555-0101', '22 Lake St', *expected):
        assert value in text, (value, text)
    assert 'Private note' not in text
    assert b'/Subtype /Image' in raw
    return text


CAPTURE_COMPOSERS = """
window.composers = [];
document.addEventListener('click', event => {
  const destination = event.target.closest('a')?.href;
  if (/^(sms|mailto):/.test(destination || '')) {
    event.preventDefault();
    window.composers.push(destination);
  }
}, true);
"""


def delivery(page, verify_native):
    name = 'Estimate' if verify_native else 'Invoice #2'
    if not verify_native:
        page.get_by_label('Email address').fill('edited@example.com')
    for control, scheme, recipient in (
            ('Email', 'mailto', 'avery@example.com' if verify_native else 'edited@example.com'),
            ('Text message', 'sms', '2315550101')):
        page.get_by_role('button', name=control, exact=True).click()
        expect(page.get_by_role('button', name='Confirm sent')).to_be_visible()
        composer = urlsplit(page.evaluate('window.composers.at(-1)'))
        assert composer.scheme == scheme and composer.path == recipient
        query = parse_qs(composer.query)
        if scheme == 'mailto':
            assert query['subject'] == [name]
        link = query['body'][0].rsplit(' ', 1)[-1]
        assert urlsplit(link).path.startswith('/shared/')
        guest = page.context.browser.new_context()
        try:
            pdf = guest.request.get(link)
            assert pdf.ok and pdf.headers['content-type'] == 'application/pdf'
            verify_pdf(pdf.body(), name, 'Gutter cleaning', '$75.00' if verify_native else '$80.00')
        finally:
            guest.close()

    if verify_native:
        assert page.evaluate("navigator.userAgent.includes('Android')")
        assert page.evaluate('window.pdfShares.length') == 0
        page.evaluate('window.abortShare = true')
        page.get_by_role('button', name='Share', exact=True).click()
        expect(page.get_by_text('Sharing canceled.', exact=False)).to_be_visible()
        expect(page.get_by_role('button', name='Confirm sent')).to_be_hidden()
        page.evaluate('window.abortShare = false')
        page.get_by_role('button', name='Share', exact=True).click()
        expect(page.get_by_role('button', name='Confirm sent')).to_be_visible()
        payload, = page.evaluate('window.pdfShares')
        assert payload['name'] == 'Estimate.pdf'
        assert payload['type'] == 'application/pdf'
        verify_pdf(bytes(payload['bytes']), 'Estimate', 'Gutter cleaning', '$75.00')
        assert page.evaluate('window.composers.length') == 2
        page.reload()
        expect(page.get_by_role('heading', name='Send estimate')).to_be_visible()
    else:
        page.get_by_role('button', name='Share', exact=True).click()
        expect(page.get_by_text('then attach it in the app', exact=False)).to_be_visible()


def main():
    server.SECURE = False
    with tempfile.TemporaryDirectory() as tmp:
        store.DATA = Path(tmp)
        business_id = str(uuid4())
        store.provision(business_id, 'browser@example.com', PASSWORD, True)
        fixture = BytesIO()
        Image.new('RGB', (20, 10), '#002e63').save(fixture, format='PNG')
        with store.business_db(business_id, write=True) as db:
            business = store.settings(db)
            business['logo'] = 'data:image/png;base64,' + base64.b64encode(fixture.getvalue()).decode()
            server.update_settings(db, business)
        http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=shutil.which('chromium'))
                page = browser.new_page(**playwright.devices['Pixel 7'])
                page.add_init_script(CAPTURE_COMPOSERS)
                page.add_init_script('''(() => {
                  window.pdfShares = [];
                  Object.defineProperty(navigator, 'canShare', {value: data =>
                    data.files?.length === 1});
                  Object.defineProperty(navigator, 'share', {value: async data => {
                    if (window.abortShare) throw new DOMException('Canceled', 'AbortError');
                    const [file] = data.files;
                    window.pdfShares.push({name: file.name, type: file.type,
                      bytes: Array.from(new Uint8Array(await file.arrayBuffer()))});
                  }});
                })()''')
                page.goto(f'http://127.0.0.1:{http.server_port}')
                exercise(page)
                browser.close()
        finally:
            http.shutdown()
            http.server_close()
    print('Chromium Android emulation and desktop workflow passed.')


if __name__ == '__main__':
    main()
