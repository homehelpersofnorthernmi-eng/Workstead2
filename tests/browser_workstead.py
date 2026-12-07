"""Run with Python Playwright and a system Chromium browser."""
from pathlib import Path
import shutil
import tempfile
import threading
from uuid import uuid4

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
    assert download.value.path().read_bytes().startswith(b'%PDF-')
    expect(page.get_by_role('button', name='Confirm sent')).to_be_hidden()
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
    page.get_by_role('link', name='Record payment').click()
    page.get_by_label('Amount').fill('30.00')
    page.get_by_role('button', name='Save payment').click()
    expect(page.get_by_text('Partially paid')).to_be_visible()
    expect(page.get_by_role('link', name='Send invoice')).to_have_count(0)
    page.get_by_role('link', name='Correct payment').click()
    page.get_by_label('Amount').fill('0')
    page.get_by_role('button', name='Save payment').click()
    expect(page.get_by_role('link', name='Record payment')).to_be_visible()
    expect(page.get_by_role('link', name='Send invoice')).to_have_count(0)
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
    page.set_viewport_size({'width':1280, 'height':800})
    expect(page.get_by_role('heading', name='Customers')).to_be_visible()
    assert page.evaluate('document.querySelector("main").getBoundingClientRect().width <= 720')
    assert not errors, errors


def main():
    server.SECURE = False
    with tempfile.TemporaryDirectory() as tmp:
        store.DATA = Path(tmp)
        store.provision(str(uuid4()), 'browser@example.com', PASSWORD, True)
        http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=shutil.which('chromium'))
                page = browser.new_page(viewport={'width':390, 'height':844}, is_mobile=True, has_touch=True)
                page.goto(f'http://127.0.0.1:{http.server_port}')
                exercise(page)
                browser.close()
        finally:
            http.shutdown()
            http.server_close()
    print('Chromium mobile and desktop workflow passed.')


if __name__ == '__main__':
    main()
