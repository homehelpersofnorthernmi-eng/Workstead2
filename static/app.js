const screen = document.querySelector('#screen');
const nav = document.querySelector('#navigation');
const toolbar = document.querySelector('#settings-link');
const root = document.documentElement;
const media = matchMedia('(prefers-color-scheme: dark)');
const methods = ['Cash', 'Check', 'Card', 'Bank transfer', 'Other'];
let business;
let activeDraft;
let filter = 'All';
let renderID = 0;
let pending = false;
const draftRequests = new Map();

function html(value = '') {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[ch]));
}
const money = value => new Intl.NumberFormat('en-US', {style:'currency', currency:'USD'}).format(value / 100);
const decimal = value => (value / 100).toFixed(2);
const date = value => new Intl.DateTimeFormat('en-US', {dateStyle:'medium', timeZone:'UTC'}).format(new Date(value));
const title = name => name[0].toUpperCase() + name.slice(1);
const customerURL = id => '/customers/' + id;
const docURL = id => '/documents/' + id;
const draftURL = id => '/drafts/' + id;
const errorBox = '<p class="error" role="alert" data-error></p>';

async function api(path, body, options = {}) {
  const response = await fetch('/api' + path, body === undefined ? options : {
    ...options, method:'POST', headers:{'Content-Type':'application/json','X-Workstead-Request':'1'},
    body: JSON.stringify(body)
  });
  if (!response.headers.get('Content-Type')?.includes('application/json')) {
    throw new Error('Workstead could not reach the server. Reopen the app and try again.');
  }
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(data.error), data, {status:response.status});
  return data;
}

function appearance() {
  const preference = localStorage.getItem('workstead-appearance') || 'device';
  root.dataset.theme = preference === 'device' ? (media.matches ? 'dark' : 'light') : preference;
  if (business) {
    root.style.setProperty('--primary', business.primary);
    root.style.setProperty('--secondary', business.secondary);
  } else {
    root.style.removeProperty('--primary');
    root.style.removeProperty('--secondary');
  }
}
media.addEventListener('change', appearance);
appearance();

function setPage(markup, settings = false) {
  screen.innerHTML = markup;
  screen.setAttribute('aria-busy', 'false');
  toolbar.innerHTML = settings ? '<button type="button" class="icon" data-go="/settings" aria-label="Settings">⚙</button>' : '';
  nav.hidden = !business || location.pathname === '/';
}

function message(error) {
  const target = screen.querySelector('[data-error]');
  if (target) target.textContent = error.message;
  else window.alert(error.message);
}

async function action(run) {
  if (pending) return;
  pending = true;
  try { await run(); }
  catch (error) { message(error); }
  finally { pending = false; }
}

function button(text, attrs = '', type = 'secondary') {
  return `<button type="button" class="${type}" ${attrs}>${text}</button>`;
}
function link(url, body, classes = '') {
  return `<a class="${classes}" href="${html(url)}" data-go="${html(url)}">${body}</a>`;
}
function field(label, name, value = '', extra = '') {
  return `<label>${label}<input name="${name}" value="${html(value)}" ${extra}></label>`;
}
function area(label, name, value, max = 4000) {
  return `<label>${label}<textarea name="${name}" maxlength="${max}">${html(value)}</textarea></label>`;
}
function formData(form) { return Object.fromEntries(new FormData(form)); }
function initialParent(path) {
  const parts = path.split('/');
  return parts[1] === 'customers' && parts.length > 3 ? customerURL(parts[2]) : '/';
}

async function go(path, replace = false, parent = null) {
  if (path === location.pathname) return render();
  if (activeDraft) await flushDraft(activeDraft);
  const previous = location.pathname;
  const state = {back: parent ?? (replace ? history.state?.back : previous), inApp: replace ? Boolean(history.state?.inApp) : true};
  history[replace ? 'replaceState' : 'pushState'](state, '', path);
  await render();
}

function primaryParent(path, fallback) {
  if (!history.state?.inApp) history.replaceState({back:fallback}, '', path);
}

async function back() {
  if (activeDraft) await flushDraft(activeDraft);
  if (history.state?.inApp) history.back();
  else await go(history.state?.back || initialParent(location.pathname), true);
}

window.addEventListener('popstate', async () => {
  if (activeDraft) {
    try { await flushDraft(activeDraft); }
    catch (error) {
      history.pushState({back: location.pathname, inApp: true}, '', draftURL(activeDraft.id));
      message(error);
      return;
    }
  }
  render();
});
document.querySelector('#back').addEventListener('click', () => action(back));

function login() {
  clearDraftCache();
  business = null;
  appearance();
  setPage(`<form id="login" class="card stack"><div><h1>Workstead</h1><p class="muted">Less app. More business.</p></div>
    ${field('Email', 'email', '', 'type="email" required autocomplete="username"')}
    ${field('Password', 'password', '', 'type="password" required autocomplete="current-password"')}
    ${errorBox}<button>Sign in</button></form>`);
  screen.querySelector('form').onsubmit = event => {
    event.preventDefault();
    action(async () => {
      await api('/login', formData(event.target));
      await render();
    });
  };
}

async function render() {
  const stamp = ++renderID;
  activeDraft = null;
  screen.setAttribute('aria-busy', 'true');
  const path = location.pathname;
  try {
    if (!business) {
      const next = await api('/settings');
      if (stamp !== renderID) return;
      business = next;
      appearance();
    }
    const parts = path.split('/').slice(1);
    const [type, id, sub] = parts;
    if (!type) {
      const customers = await api('/customers');
      if (stamp === renderID) directory(customers);
    } else if (type === 'settings') {
      const next = await api('/settings');
      if (stamp === renderID) { business = next; appearance(); settings(); }
    } else if (type === 'customers' && id === 'new') {
      customerForm(null);
    } else if (type === 'customers') {
      const data = await api('/customers/' + id);
      if (stamp !== renderID) return;
      if (sub === 'edit') customerForm(data.customer);
      else profile(data.customer, data.history);
    } else if (type === 'drafts') {
      const draft = await api(draftURL(id));
      if (stamp !== renderID) return;
      if (sub === 'preview') {
        const doc = await api(draftURL(id) + '/preview');
        if (stamp !== renderID) return;
        primaryParent(path, draftURL(id));
        preview(draft, doc);
      } else {
        const [{customer}, suggestions] = await Promise.all([api(customerURL(draft.customer_id)), api('/suggestions')]);
        if (stamp !== renderID) return;
        primaryParent(path, customerURL(draft.customer_id));
        await draftForm(draft, customer, suggestions);
      }
    } else if (type === 'documents') {
      const doc = await api(docURL(id));
      if (stamp !== renderID) return;
      primaryParent(path, sub ? docURL(id) : customerURL(doc.customer_id));
      if (sub === 'send') {
        const {customer} = await api(customerURL(doc.customer_id));
        if (stamp === renderID) send(doc, customer.data);
      } else if (sub === 'payment') {
        paymentForm(doc, parts[3]);
      } else documentView(doc);
    } else throw new Error('Page not found.');
  } catch (error) {
    if (stamp !== renderID) return;
    if (error.status === 401) login();
    else setPage(`<h1>Workstead</h1><p class="error" role="alert">${html(error.message)}</p>${button('Try again', 'id="retry"')}`);
  }
}

function directory(customers) {
  customers.sort((a,b) => a.data.name.localeCompare(b.data.name));
  setPage(`<div class="title-row"><h1>Customers</h1>${link('/customers/new', 'Add customer', 'button')}</div>
    <label><span class="sr-only">Search customers</span><input id="search" type="search" placeholder="Search by name, phone or address"></label>
    <div id="directory" class="directory card"></div>`, true);
  const search = screen.querySelector('#search');
  const listing = screen.querySelector('#directory');
  search.value = history.state?.search || '';
  const update = () => {
    history.replaceState({...history.state, search:search.value}, '', location.pathname);
    const query = search.value.trim().toLowerCase();
    const digits = query.replace(/\D/g,'');
    const matched = customers.filter(({data:c}) =>
      [c.name, c.phone, c.address, ...c.properties].some(v => v.toLowerCase().includes(query))
      || (digits && /^[\d ()+.-]+$/.test(query) && c.phone.replace(/\D/g,'').includes(digits)));
    listing.innerHTML = matched.map(({id,data:c}) => link(customerURL(id),
      `<span><strong>${html(c.name)}</strong><small>${html(c.phone)}</small></span><span class="chevron" aria-hidden="true">›</span>`)).join('')
      || `<p class="empty">${query ? 'No matching customers.' : 'No customers yet.'}</p>`;
  };
  search.oninput = update;
  update();
}

function customerForm(record) {
  const customer = record?.data || {properties:[]};
  const id = record?.id || crypto.randomUUID();
  setPage(`<h1>${record ? 'Edit customer' : 'Add customer'}</h1><form class="card stack">
    ${field('Name','name',customer.name,'required maxlength="200" autofocus')}
    ${field('Phone','phone',customer.phone,'type="tel" maxlength="80"')}
    ${field('Primary address','address',customer.address,'maxlength="500"')}
    ${field('Email','email',customer.email,'type="email" maxlength="254"')}
    ${area('Notes','notes',customer.notes,8000)}
    ${record ? '<div class="stack"><h2>Additional properties</h2><div id="properties" class="stack"></div>' + button('Add property','id="add-property"') + '</div>' : ''}
    ${errorBox}<button>Save customer</button></form>`);
  const form = screen.querySelector('form');
  const list = screen.querySelector('#properties');
  const add = value => {
    const item = document.createElement('div');
    item.className = 'stack';
    item.innerHTML = field('Property address','property',value,'maxlength="500"') + button('Remove property','', 'text danger');
    item.querySelector('button').onclick = () => item.remove();
    list.append(item);
  };
  if (list) {
    customer.properties.forEach(add);
    screen.querySelector('#add-property').onclick = () => { add(''); list.lastElementChild.querySelector('input').focus(); };
  }
  form.onsubmit = event => {
    event.preventDefault();
    action(async () => {
      const data = formData(form);
      delete data.property;
      data.properties = new FormData(form).getAll('property');
      data.version = record?.version;
      try { await api(customerURL(id), data); }
      catch (error) {
        if (!error.duplicate || !confirm(error.message)) throw error;
        await api(customerURL(id), {...data, allow_duplicate:true});
      }
      filter = 'All';
      if (record && history.state?.back === customerURL(id)) await back();
      else await go(customerURL(id), true, '/');
    });
  };
}

function addressLink(address) {
  return `<a href="https://www.google.com/maps/search/?api=1&amp;query=${encodeURIComponent(address)}" target="_blank" rel="noopener">${html(address)}</a>`;
}

async function startDraft(customerId, kind, mode = 'new', documentId) {
  const requestKey = JSON.stringify([customerId, kind, mode, documentId]);
  const id = draftRequests.get(requestKey) || crypto.randomUUID();
  draftRequests.set(requestKey, id);
  const draft = await api('/drafts', {id,customer_id:customerId,kind,mode,document_id:documentId});
  draftRequests.delete(requestKey);
  return go(draft.saved_id ? docURL(draft.saved_id) : draftURL(draft.id));
}

function profile(record, entries) {
  const c = record.data;
  const addresses = [c.address, ...c.properties].filter(Boolean);
  setPage(`<div class="title-row"><h1>${html(c.name)}</h1>${link(customerURL(record.id) + '/edit', 'Edit', 'button secondary')}</div>
    <section class="card profile">
      ${c.phone ? `<p><a href="tel:${html(c.phone.replace(/[^\d+]/g,''))}">${html(c.phone)}</a></p>` : ''}
      ${c.email ? `<p><a href="mailto:${encodeURIComponent(c.email)}">${html(c.email)}</a></p>` : ''}
      ${addresses.map(v => `<p>${addressLink(v)}</p>`).join('')}
      ${c.notes ? `<div class="notes"><h2>Notes</h2><p class="preline">${html(c.notes)}</p></div>` : ''}
      ${!addresses.length && !c.email && !c.phone && !c.notes ? '<p class="muted">No contact details yet.</p>' : ''}
    </section>
    ${button('Create +','id="create" aria-expanded="false" aria-controls="create-options"', 'wide')}
    <div class="actions" id="create-options" hidden>${button('Estimate','data-create="estimate"')}${button('Invoice','data-create="invoice"')}</div>
    ${errorBox}<section class="history"><h2>History</h2><div class="filters"></div><div class="stack" id="history"></div></section>`);
  const choices = screen.querySelector('#create-options');
  screen.querySelector('#create').onclick = event => {
    choices.hidden = !choices.hidden;
    event.currentTarget.setAttribute('aria-expanded', !choices.hidden);
  };
  choices.onclick = event => {
    const kind = event.target.dataset.create;
    if (kind) action(() => startDraft(record.id, kind));
  };
  const filters = screen.querySelector('.filters');
  function list() {
    filters.innerHTML = ['All','Estimates','Invoices','Payments'].map(label => button(label,
      `data-filter="${label}" aria-pressed="${label === filter}"`, label === filter ? '' : 'secondary')).join('');
    const visible = entries.filter(e => filter === 'All' || filter.toLowerCase() === e.kind + 's');
    screen.querySelector('#history').innerHTML = visible.map(e => `<article class="card history-row">${link(
      e.draft ? draftURL(e.id) : docURL(e.id), `<div class="history-main"><strong>${title(e.kind)}</strong>
      <small>${date(e.date)}</small><div>${html(e.description || 'Untitled service')}</div></div>
      <div class="history-side">${e.amount == null ? '—' : money(e.amount)}<small>${html(e.status)}</small></div>`)}
      ${e.kind === 'invoice' && !e.draft ? button('Duplicate invoice', `data-duplicate="${e.id}"`, 'text') : ''}</article>`).join('')
      || '<p class="empty card">No entries to show.</p>';
  }
  filters.onclick = event => {
    if (!event.target.dataset.filter) return;
    filter = event.target.dataset.filter;
    list();
    filters.querySelector('[aria-pressed="true"]').focus();
  };
  screen.querySelector('#history').onclick = event => {
    if (event.target.dataset.duplicate) action(() => startDraft(record.id, 'invoice', 'duplicate', event.target.dataset.duplicate));
  };
  list();
}

function clearDraftCache() {
  for (const key of Object.keys(sessionStorage)) {
    if (key.startsWith('workstead-draft:')) sessionStorage.removeItem(key);
  }
}

function draftKey(id) { return 'workstead-draft:' + id; }

async function flushDraft(draft) {
  clearTimeout(draft.timer);
  if (draft.saving) {
    await draft.saving;
    return flushDraft(draft);
  }
  if (!draft.dirty) return;
  const data = structuredClone(draft.data);
  const version = draft.version;
  draft.saving = api(draftURL(draft.id), {version, data}, {keepalive: JSON.stringify(data).length < 14000})
    .then(saved => {
      draft.version = saved.version;
      draft.dirty = JSON.stringify(draft.data) !== JSON.stringify(data);
      if (draft.dirty) cacheDraft(draft);
      else {
        sessionStorage.removeItem(draftKey(draft.id));
        if (draft === activeDraft) screen.querySelector('#autosave').textContent = 'Draft saved';
      }
    });
  try { await draft.saving; }
  finally { draft.saving = null; }
  if (draft.dirty) await flushDraft(draft);
}

function cacheDraft(draft) {
  try { sessionStorage.setItem(draftKey(draft.id), JSON.stringify({version:draft.version,data:draft.data})); }
  catch { /* Server persistence remains available if browser storage is full. */ }
}

window.addEventListener('pagehide', () => {
  if (activeDraft?.dirty) flushDraft(activeDraft).catch(() => {});
});

function draftTotal(items) {
  try {
    let total = 0n;
    for (const line of items) {
      const price = line.price.trim();
      if (!/^\d{1,9}(?:\.\d{1,2})?$/.test(price)) return null;
      const [a, b = ''] = price.split('.');
      let amount = BigInt(a) * 100n + BigInt(b.padEnd(2,'0'));
      if (line.rated) {
        const quantity = line.quantity.trim();
        if (!/^(?:\d{1,9}(?:\.\d{1,12})?|\.\d{1,12})$/.test(quantity)) return null;
        const [whole, fraction = ''] = quantity.split('.');
        const denominator = 10n ** BigInt(fraction.length);
        const numerator = BigInt((whole || '0') + fraction);
        if (!numerator) return null;
        amount = (amount * numerator * 2n + denominator) / (2n * denominator);
      }
      total += amount;
    }
    return total <= 99999999999n ? Number(total) : null;
  } catch { return null; }
}

async function draftForm(draft, record, suggestions) {
  const c = record.data;
  const locked = Boolean(draft.source_id);
  const cache = sessionStorage.getItem(draftKey(draft.id));
  if (!locked && cache) {
    const local = JSON.parse(cache);
    if (local.version === draft.version) {
      draft.data = local.data;
      draft.dirty = true;
    }
  }
  activeDraft = draft;
  const choices = [...new Set([c.address, ...c.properties].filter(Boolean))];
  setPage(`<h1>${locked ? 'Review invoice' : (draft.original_id ? 'Edit ' : 'New ') + draft.kind}</h1>
    <p class="muted">${html(c.name)}</p>
    <form class="stack"><section class="card" id="property"></section>
      <section class="stack"><h2>Services</h2><div id="services" class="stack"></div>
      ${locked ? '' : button('Add service','id="add-line"')}</section>
      <div class="card row"><strong>Total</strong><strong id="draft-total"></strong></div>
      <div class="card">${locked ? `<strong>Customer-facing notes</strong><p class="preline">${html(draft.data.notes)}</p>`
                                  : area('Customer-facing notes (optional)','notes',draft.data.notes)}</div>
      <p id="autosave" class="muted" role="status">${draft.dirty ? 'Recovering draft…' : 'Draft saved'}</p>
      ${errorBox}<button>Preview ${draft.kind}</button>
      ${button('Discard draft','id="discard"','text danger')}
    </form><datalist id="suggestions">${suggestions.map(item => `<option value="${html(item.description)}"></option>`).join('')}</datalist>`);
  const form = screen.querySelector('form');
  const property = screen.querySelector('#property');
  const rows = screen.querySelector('#services');
  const existing = draft.data.property;
  if (locked || (choices.length === 1 && (!existing || existing === choices[0]))) {
    if (!locked && !existing) {
      draft.data.property = choices[0];
      draft.dirty = true;
    }
    property.innerHTML = `<strong>Service property</strong><p>${html(draft.data.property || 'No address')}</p>`;
  } else if (choices.length > 1) {
    const addresses = [...new Set([...choices, existing].filter(Boolean))];
    property.innerHTML = '<label>Service property<select name="property"><option value="">Select a property</option>' +
      addresses.map(address => `<option value="${html(address)}" ${existing === address ? 'selected' : ''}>${html(address)}</option>`).join('') +
      '</select></label>';
  } else if (choices.length === 1 && existing) {
    property.innerHTML = `<strong>Service property</strong><p>${html(existing)}</p>`;
  } else property.innerHTML = field('Service address','property',existing,'maxlength="500"');

  function updateTotal() {
    const total = draftTotal(draft.data.items);
    screen.querySelector('#draft-total').textContent = total == null ? '—' : money(total);
  }

  function changed() {
    draft.dirty = true;
    cacheDraft(draft);
    screen.querySelector('#autosave').textContent = 'Saving draft…';
    screen.querySelector('[data-error]').textContent = '';
    clearTimeout(draft.timer);
    draft.timer = setTimeout(() => flushDraft(draft).catch(error => {
      if (draft === activeDraft) {
        screen.querySelector('#autosave').textContent = 'Draft changes haven’t synced.';
        message(error);
      }
    }), 250);
    updateTotal();
  }

  function services() {
    rows.innerHTML = draft.data.items.map((item, i) => locked
      ? `<div class="card"><strong>${html(item.description)}</strong><p>${item.rated ? html(item.quantity) + ' × ' : ''}${html(item.price)}</p></div>`
      : `<fieldset class="card service" data-line="${i}"><legend>Service ${i+1}</legend>
        ${field('Service description','description',item.description,'maxlength="500" list="suggestions" autocomplete="off"')}
        <div class="fields split">${item.rated ? field('Quantity','quantity',item.quantity,'inputmode="decimal" maxlength="32"') : ''}
        ${field(item.rated ? 'Rate' : 'Price','price',item.price,'inputmode="decimal" maxlength="32"')}</div>
        <div class="row"><label class="check"><input type="checkbox" name="rated" ${item.rated ? 'checked' : ''}> Use quantity and rate</label>
        ${draft.data.items.length > 1 ? button('Remove','data-remove="' + i + '"','text danger') : ''}</div></fieldset>`).join('');
    updateTotal();
  }
  services();
  if (!locked) {
    form.oninput = event => {
      const input = event.target;
      if (input.name === 'property' || input.name === 'notes') draft.data[input.name] = input.value;
      const row = input.closest('[data-line]');
      if (row) {
        const item = draft.data.items[Number(row.dataset.line)];
        if (input.name === 'rated') {
          item.rated = input.checked;
          services();
          rows.querySelector(`[data-line="${row.dataset.line}"] [name="rated"]`).focus();
        } else {
          item[input.name] = input.value;
          if (input.name === 'description') {
            const match = suggestions.find(s => s.description === input.value);
            if (match && !item.price) {
              item.price = decimal(match.price);
              row.querySelector('[name="price"]').value = item.price;
            }
          }
        }
      }
      changed();
    };
    rows.onclick = event => {
      if (event.target.dataset.remove === undefined) return;
      draft.data.items.splice(Number(event.target.dataset.remove), 1);
      services();
      changed();
    };
    screen.querySelector('#add-line').onclick = () => {
      if (draft.data.items.length >= 100) return;
      draft.data.items.push({description:'',price:'',rated:false,quantity:'1'});
      services();
      rows.lastElementChild.querySelector('input').focus();
      changed();
    };
  }
  form.onsubmit = event => {
    event.preventDefault();
    action(async () => {
      if (choices.length > 1 && !draft.data.property) throw new Error('Select the service property.');
      await flushDraft(draft);
      await api(draftURL(draft.id) + '/preview');
      const draftParent = history.state?.back;
      await go(draftURL(draft.id) + '/preview');
      history.replaceState({...history.state, draftParent}, '', location.pathname);
    });
  };
  screen.querySelector('#discard').onclick = () => action(async () => {
    if (!confirm('Discard this draft?')) return;
    clearTimeout(draft.timer);
    if (draft.saving) await draft.saving;
    await api(draftURL(draft.id) + '/discard', {version:draft.version});
    sessionStorage.removeItem(draftKey(draft.id));
    activeDraft = null;
    await back();
  });
  if (draft.dirty) changed();
}

function paymentAdjustments(payment) {
  return [
    payment.refunded && `Refunded ${money(payment.refunded)}`,
    payment.refund_pending && `Refund pending ${money(payment.refund_pending)}`,
    payment.dispute_status && (payment.dispute_lost
      ? `${payment.dispute_status} ${money(payment.dispute_lost)}` : payment.dispute_status)
  ].filter(Boolean);
}

function paper(doc) {
  const b = doc.snapshot.business;
  const d = doc.data;
  const c = doc.snapshot.customer;
  return `<article class="paper"><div class="row"><div><strong>${html(b.name)}</strong>
    ${[b.address,b.phone,b.email].filter(Boolean).map(v => `<div class="muted">${html(v)}</div>`).join('')}</div>
    ${b.logo ? `<img class="logo" src="${html(b.logo)}" alt="${html(b.name)} logo">` : ''}</div>
    <h2>${title(doc.kind)}${doc.number == null ? '' : ' #' + doc.number}</h2>
    <p class="muted">${date(doc.created_at)}</p>
    <div><strong>${html(c.name)}</strong>
    ${[c.phone,c.email,d.property].filter(Boolean).map(v => `<div>${html(v)}</div>`).join('')}</div>
    <table><thead><tr><th scope="col">Service</th><th scope="col">Amount</th></tr></thead><tbody>
    ${d.items.map(item => `<tr><td>${html(item.description)}${item.quantity ? `<br><small>${html(item.quantity)} × ${money(item.price)}</small>` : ''}</td>
    <td>${money(item.amount)}</td></tr>`).join('')}</tbody></table>
    <dl><div class="row"><dt>Total</dt><dd><strong>${money(d.total)}</strong></dd></div>
    ${doc.kind === 'invoice' ? `<div class="row"><dt>Payments received</dt><dd>${money(doc.received)}</dd></div>
      ${(doc.payments || []).map(payment => `<div class="row">
        <dt>${html(payment.method)} · ${date(payment.created_at)}
          ${paymentAdjustments(payment).map(detail => `<br><small>${html(detail)}</small>`).join('')}</dt>
        <dd>${money(payment.amount)}</dd>
      </div>`).join('')}
      <div class="row"><dt>Balance due</dt><dd><strong>${money(doc.balance)}</strong></dd></div>
      ${doc.overpaid ? `<div class="row"><dt>Overpayment</dt><dd>${money(doc.overpaid)}</dd></div>` : ''}` : ''}</dl>
    ${doc.kind === 'invoice' && doc.balance === 0 && !doc.payment_under_review ? '<p class="paid-in-full"><strong>PAID IN FULL</strong></p>' : ''}
    ${d.notes ? `<div><strong>Notes</strong><p class="preline">${html(d.notes)}</p></div>` : ''}
    <p class="thanks">Thank you for your business.</p></article>`;
}

function replacePreviewWith(doc, sendAfter, editing) {
  const destination = docURL(doc.id);
  if (history.state?.inApp && history.state.back?.startsWith('/drafts/')) {
    window.addEventListener('popstate', async function complete(event) {
      event.stopImmediatePropagation();
      history.replaceState(history.state, '', destination);
      if (sendAfter) await go(destination + '/send');
      else await render();
    }, {once:true,capture:true});
    history.go(editing && history.state?.draftParent === destination ? -2 : -1);
  } else {
    history.replaceState({back:customerURL(doc.customer_id)}, '', destination);
    return sendAfter ? go(destination + '/send') : render();
  }
}

function preview(draft, doc) {
  setPage(`<h1>Preview ${doc.kind}</h1>${paper(doc)}${errorBox}
    <div class="actions">${button('Save &amp; Send','data-save="send"','')}
      ${button('Save only','data-save="only"')}${button(doc.locked ? 'Review' : 'Edit','id="review"')}</div>`);
  screen.querySelector('#review').onclick = () => action(back);
  screen.querySelectorAll('[data-save]').forEach(control => {
    control.onclick = () => action(async () => {
      const saved = await api(draftURL(draft.id) + '/save', {version:draft.version});
      await replacePreviewWith(saved, control.dataset.save === 'send' && !saved.sent_at && !saved.payment_ever, Boolean(draft.original_id));
    });
  });
}

function documentView(doc) {
  const url = docURL(doc.id);
  const invoice = doc.kind === 'invoice';
  const sendable = !doc.sent_at && !doc.payment_ever;
  const sharePaymentInvoice = invoice && doc.payment_ever;
  setPage(`<div class="title-row"><h1>${title(doc.kind)}${invoice ? ' #' + doc.number : ''}</h1><strong>${html(doc.status)}</strong></div>
    ${paper(doc)}${errorBox}<div class="actions">
      ${sendable ? link(url + '/send','Send ' + doc.kind,'button') : ''}
      ${doc.editable ? button('Edit ' + doc.kind,'id="edit-document"') : ''}
      ${!invoice && !doc.approved_at ? button('Mark approved','id="approve"') : ''}
      ${!invoice && doc.approved_at && !doc.invoice_id ? button('Convert to invoice','id="convert"') : ''}
      ${doc.invoice_id ? link(docURL(doc.invoice_id),'View invoice','button secondary') : ''}
      ${invoice && doc.balance > 0 && !doc.checkout_pending && !doc.payment_under_review ? link(url + '/payment','Record payment','button') : ''}
      ${doc.online_payment_available ? button('Payment link','id="online-payment-link"') : ''}
      ${sharePaymentInvoice ? pdfControls(doc) : ''}
    </div>
    ${doc.checkout_pending ? '<p class="muted">Stripe checkout pending.</p>' : ''}
    ${doc.online_payment_available ? '<div id="online-payment-address" class="card" hidden></div>' : ''}
    ${sharePaymentInvoice ? '<p id="delivery-help" class="muted" role="status"></p>' : ''}
    ${invoice && doc.payments.length ? `<section class="history stack"><h2>Payments</h2>${doc.payments.map(p =>
      `<div class="card"><div class="row"><strong>${html(p.method)}</strong><strong>${money(p.amount)}</strong></div>
      <small>${date(p.created_at)}${p.version > 1 ? ' · Corrected' : ''}</small><br>
      ${paymentAdjustments(p).map(detail => `<small>${html(detail)}</small><br>`).join('')}
      ${!p.stripe && !doc.checkout_pending && !doc.payment_under_review ? link(url + '/payment/' + p.id,'Correct payment') : ''}</div>`).join('')}</section>` : ''}`);
  if (sharePaymentInvoice) bindPDFShare(doc);
  const paymentLink = screen.querySelector('#online-payment-link');
  if (paymentLink) paymentLink.onclick = () => action(async () => {
    const result = await api(url + '/payment-link', {delivery_version:doc.delivery_version});
    const target = screen.querySelector('#online-payment-address');
    target.innerHTML = field('Customer sandbox payment link','payment-link',result.pay_url,'readonly');
    target.hidden = false;
    const input = target.querySelector('input');
    input.focus();
    input.select();
  });
  const edit = screen.querySelector('#edit-document');
  if (edit) edit.onclick = () => action(() => startDraft(doc.customer_id, doc.kind, 'edit', doc.id));
  const approve = screen.querySelector('#approve');
  if (approve) approve.onclick = () => action(async () => {
    if (!confirm('Mark this estimate approved? Its details will be permanently locked.')) return;
    await api(url + '/approve',{revision:doc.revision});
    await render();
  });
  const convert = screen.querySelector('#convert');
  if (convert) convert.onclick = () => action(() => startDraft(doc.customer_id, 'invoice', 'convert', doc.id));
}

function documentPDFURL(doc) {
  return '/api' + docURL(doc.id) + '/pdf?delivery_version=' + doc.delivery_version;
}

function pdfControls(doc) {
  return `${button('Share','id="share"','')}
    <a class="button secondary" href="${documentPDFURL(doc)}" download>Download PDF</a>`;
}

function bindPDFShare(doc, confirmation = null) {
  const label = title(doc.kind) + (doc.number == null ? '' : ' #' + doc.number);
  const pdfName = doc.number == null ? 'Estimate.pdf' : 'Invoice-' + doc.number + '.pdf';
  const shareButton = screen.querySelector('#share');
  const help = screen.querySelector('#delivery-help');
  let shareFile;
  if (typeof navigator.share === 'function' && typeof navigator.canShare === 'function') {
    shareButton.disabled = true;
    fetch(documentPDFURL(doc)).then(response => {
      if (!response.ok || !response.headers.get('Content-Type')?.startsWith('application/pdf')) {
        throw new Error('PDF unavailable');
      }
      return response.blob();
    }).then(blob => {
      shareFile = new File([blob], pdfName, {type:'application/pdf'});
    }).catch(() => {
      shareFile = null;
    }).finally(() => {
      shareButton.disabled = false;
    });
  }

  function manualShare() {
    if (confirmation) confirmation.hidden = false;
    help.textContent = `Download ${pdfName}, then attach it in the app you want to share with.`;
  }

  shareButton.onclick = () => action(async () => {
    if (confirmation) confirmation.hidden = true;
    if (!shareFile || !navigator.canShare({files:[shareFile]})) {
      manualShare();
      return;
    }
    try {
      await navigator.share({title:label, files:[shareFile]});
      if (confirmation) confirmation.hidden = false;
    } catch (error) {
      if (error.name === 'AbortError') {
        help.textContent = 'Sharing canceled. You can try again or download the PDF.';
        return;
      }
      manualShare();
    }
  });
}

function send(doc, customer) {
  const url = docURL(doc.id);
  if (doc.sent_at || doc.payment_ever) {
    setPage(`<h1>Send ${doc.kind}</h1><p>This document can no longer be marked sent.</p>`);
    return;
  }
  const label = title(doc.kind) + (doc.number == null ? '' : ' #' + doc.number);
  setPage(`<h1>Send ${doc.kind}</h1><div class="card stack">
    <form id="email-send" class="stack">${field('Email address','email',customer.email,'type="email" required')}<button>Email</button></form>
    <form id="text-send" class="stack">${field('Phone number','phone',customer.phone,'type="tel" required')}<button>Text message</button></form>
    ${pdfControls(doc)}
    <p id="delivery-help" class="muted" role="status"></p>
    ${errorBox}<div id="confirmation" hidden><p>Confirm once you’ve sent the document.</p>
      ${button('Confirm sent','id="confirm-sent"')}</div></div>`);
  const confirmation = screen.querySelector('#confirmation');
  const help = screen.querySelector('#delivery-help');
  const emailForm = screen.querySelector('#email-send');
  const textForm = screen.querySelector('#text-send');
  const recipientButtons = [emailForm.querySelector('button'), textForm.querySelector('button')];
  let customerLink;
  let paymentLink;
  let linkError;

  recipientButtons.forEach(control => { control.disabled = true; });
  help.textContent = 'Preparing the document link…';
  api(url + '/delivery-link', {delivery_version:doc.delivery_version}).then(result => {
    customerLink = new URL(result.url, location.origin);
    paymentLink = result.pay_url;
    help.textContent = customerLink.hostname.endsWith('.preview.chatgpt.site')
      ? 'This private preview link works only for people with preview access.'
      : '';
  }).catch(error => {
    linkError = error;
    help.textContent = 'Could not prepare the document link. Reopen this screen to try again.';
  }).finally(() => {
    recipientButtons.forEach(control => { control.disabled = false; });
  });

  function openComposer(email, recipient) {
    screen.querySelector('[data-error]').textContent = '';
    if (!customerLink) {
      message(linkError || new Error('The document link is still being prepared.'));
      return;
    }
    const body = `View your ${doc.kind} from ${doc.snapshot.business.name}: ${customerLink.href}` +
      (paymentLink ? `\nSandbox payment link: ${paymentLink}` : '');
    const separator = /iPad|iPhone|iPod/.test(navigator.userAgent) ? '&' : '?';
    const composer = document.createElement('a');
    composer.href = email
      ? 'mailto:' + encodeURIComponent(recipient).replace(/%40/g, '@') + '?subject=' + encodeURIComponent(label) + '&body=' + encodeURIComponent(body)
      : 'sms:' + recipient + separator + 'body=' + encodeURIComponent(body);
    confirmation.hidden = false;
    screen.append(composer);
    composer.click();
    composer.remove();
  }

  emailForm.onsubmit = event => {
    event.preventDefault();
    openComposer(true, formData(event.target).email.trim());
  };
  textForm.onsubmit = event => {
    event.preventDefault();
    const phone = formData(event.target).phone.replace(/[^\d+]/g,'');
    if (!/^[+]?\d{3,20}$/.test(phone)) return message(new Error('Enter a valid recipient phone number.'));
    openComposer(false, phone);
  };

  bindPDFShare(doc, confirmation);
  screen.querySelector('#confirm-sent').onclick = () => action(async () => {
    if (!confirm('Confirm that you sent the document?')) return;
    await api(url + '/send', {delivery_version:doc.delivery_version});
    await back();
  });
}

function paymentForm(doc, paymentID) {
  const payment = doc.payments.find(p => p.id === paymentID);
  if (doc.checkout_pending || doc.payment_under_review || payment?.stripe || doc.kind !== 'invoice' || (paymentID && !payment) || (!payment && !doc.balance))
    throw new Error('This payment action is unavailable.');
  const id = crypto.randomUUID();
  setPage(`<h1>${payment ? 'Correct payment' : 'Record payment'}</h1>
    <p class="muted">Balance due ${money(doc.balance)}</p><form class="card stack">
    ${field('Amount','amount',payment ? decimal(payment.amount) : decimal(doc.balance),'inputmode="decimal" required maxlength="16"')}
    <label>Payment method<select name="method">${methods.map(method => `<option ${payment?.method === method ? 'selected' : ''}>${method}</option>`).join('')}</select></label>
    ${errorBox}<button>Save payment</button></form>`);
  screen.querySelector('form').onsubmit = event => {
    event.preventDefault();
    action(async () => {
      const endpoint = docURL(doc.id) + '/payments' + (payment ? '/' + payment.id : '');
      await api(endpoint, {...formData(event.target), id, version:payment?.version});
      await back();
    });
  };
}

function settings() {
  setPage(`<h1>Settings</h1><div class="stack"><section class="card stack"><label>Appearance
    <select id="appearance"><option value="device">Follow Device</option><option value="light">Light</option><option value="dark">Dark</option></select>
    </label></section><form class="card stack"><h2>Business</h2>
    ${field('Business name','name',business.name,'required maxlength="200"')}
    ${field('Phone','phone',business.phone,'type="tel" maxlength="80"')}
    ${field('Email','email',business.email,'type="email" maxlength="254"')}
    ${field('Business address','address',business.address,'maxlength="500"')}
    <label>Business logo <input type="file" name="logo" accept="image/png,image/jpeg,image/webp"></label>
    ${business.logo ? `<img class="logo" src="${html(business.logo)}" alt="Business logo">` : ''}
    <div class="fields split">${field('Primary brand color','primary',business.primary,'type="color"')}
    ${field('Secondary brand color','secondary',business.secondary,'type="color"')}</div>
    ${errorBox}<button>Save business settings</button><p id="settings-status" role="status"></p></form>
    ${button('Sign out','id="logout"')}</div>`);
  const choice = screen.querySelector('#appearance');
  choice.value = localStorage.getItem('workstead-appearance') || 'device';
  choice.onchange = () => { localStorage.setItem('workstead-appearance',choice.value); appearance(); };
  screen.querySelector('#logout').onclick = () => action(async () => {
    await api('/logout',{});
    history.replaceState({}, '', '/');
    login();
  });
  screen.querySelector('form').onsubmit = event => {
    event.preventDefault();
    action(async () => {
      const data = formData(event.target);
      const file = data.logo;
      data.logo = business.logo;
      if (file.size) {
        if (file.size > 1000000) throw new Error('Choose a logo under 1 MB.');
        data.logo = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(reader.result);
          reader.onerror = () => reject(reader.error);
          reader.readAsDataURL(file);
        });
      }
      business = await api('/settings',data);
      appearance();
      settings();
      screen.querySelector('#settings-status').textContent = 'Business settings saved.';
    });
  };
}

document.addEventListener('click', event => {
  if (event.defaultPrevented || event.button > 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  const control = event.target.closest('[data-go]');
  if (control) {
    event.preventDefault();
    if (location.pathname === '/') filter = 'All';
    action(() => go(control.dataset.go));
  } else if (event.target.id === 'retry') action(render);
});
render();
