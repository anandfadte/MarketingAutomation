// Shared header, fetch helper and client picker for the feature pages.
const APP_NAME = document.body.dataset.app;
const PAGES = [['/', 'Dashboard'], ['/brief', 'Morning Brief'], ['/overview', 'Overview'], ['/actions', 'Action Center'], ['/audit', 'Audit'],
  ['/ads', 'Ads'], ['/visibility', 'AI Visibility'], ['/content', 'Content'], ['/brand', 'Brand Rules'], ['/impact', 'Value'], ['/admin', 'Admin']];

const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

(() => {
  const header = document.querySelector('header');
  header.innerHTML = `<a class="brand" href="/">${esc(APP_NAME)}</a><nav>${PAGES.map(([u, t]) =>
    `<a href="${u}" class="${location.pathname === u ? 'active' : ''}">${t}</a>`).join('')}</nav>`;
  document.body.insertAdjacentHTML('beforeend', '<div id="toast" role="status"></div>');
})();

let toastTimer;
function toast(message, isError) {
  const el = document.getElementById('toast');
  el.textContent = message;
  el.className = isError ? 'err' : '';
  el.style.display = 'block';
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.style.display = 'none'; }, 5000);
}

async function api(url, method = 'GET', body) {
  const res = await fetch(url, { method, headers: body ? { 'Content-Type': 'application/json' } : {},
    body: body ? JSON.stringify(body) : undefined });
  if (res.status === 401) { location.href = '/login?next=' + encodeURIComponent(location.pathname); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'The request failed.');
  return data;
}

// Fills a <select> with clients and returns the chosen id; reloads through onChange.
async function clientPicker(selectId, onChange, { allowAll = false } = {}) {
  const select = document.getElementById(selectId);
  const customers = await api('/customers');
  const wanted = parseInt(new URLSearchParams(location.search).get('customer_id')
    || localStorage.getItem('selectedCustomerId') || '', 10);
  select.innerHTML = (allowAll ? '<option value="">All clients</option>' : '')
    + customers.map(c => `<option value="${c.id}">${esc(c.name)}</option>`).join('');
  if (customers.some(c => c.id === wanted)) select.value = wanted;
  select.onchange = () => {
    if (select.value) localStorage.setItem('selectedCustomerId', select.value);
    onChange(select.value);
  };
  await onChange(select.value);
}
