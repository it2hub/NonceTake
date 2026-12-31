const API = '/api';
const numeric = value => Number.isFinite(Number(value)) ? Number(value) : 0;

export function hashRate(value) {
  let rate = Math.max(0, numeric(value));
  const units = ['H/s', 'kH/s', 'MH/s', 'GH/s', 'TH/s', 'PH/s', 'EH/s'];
  let unit = 0;
  while (rate >= 1000 && unit < units.length - 1) { rate /= 1000; unit++; }
  return `${rate.toLocaleString('en-US', { maximumFractionDigits: 2 })} ${units[unit]}`;
}

export function numberSuffix(value) {
  let number = Math.max(0, numeric(value));
  const units = ['', 'K', 'M', 'G', 'T', 'P', 'E'];
  let unit = 0;
  while (number >= 1000 && unit < units.length - 1) { number /= 1000; unit++; }
  return `${number.toLocaleString('en-US', { maximumFractionDigits: 2 })}${units[unit]}`;
}

export function utcMilliseconds(value) {
  if (typeof value !== 'string') return NaN;
  const normalized = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?$/.test(value) ? `${value.replace(' ', 'T')}Z` : value;
  return /^\d{4}-\d{2}-\d{2}T.*(?:Z|[+-]\d{2}:\d{2})$/i.test(normalized) ? Date.parse(normalized) : NaN;
}

export function ago(value, now = Date.now()) {
  const timestamp = utcMilliseconds(value);
  if (!Number.isFinite(timestamp)) return '—';
  const seconds = Math.max(0, Math.floor((now - timestamp) / 1000));
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

export function appPath(...parts) { return `/app/${parts.map(part => encodeURIComponent(part)).join('/')}`; }
export function clientPath(...parts) { return `${API}/client/${parts.map(part => encodeURIComponent(part)).join('/')}`; }

export function readRoute(pathname) {
  if (pathname === '/') return { kind: 'home', parts: [] };
  const parts = pathname.split('/');
  if (parts[1] !== 'app' || parts.length < 3 || parts.length > 5 || parts.slice(2).some(part => !part)) return { kind: 'invalid', parts: [] };
  try {
    const decoded = parts.slice(2).map(decodeURIComponent);
    return { kind: ['address', 'worker', 'session'][decoded.length - 1], parts: decoded };
  } catch { return { kind: 'invalid', parts: [] }; }
}

export function twoHourAverage(points) {
  const series = points.map(point => ({ label: point.label, time: utcMilliseconds(point.label), data: numeric(point.data) }))
    .filter(point => Number.isFinite(point.time)).sort((a, b) => a.time - b.time);
  let start = 0, sum = 0;
  return series.map((point, index) => {
    sum += point.data;
    while (start < index && series[start].time < point.time - 7200000) sum -= series[start++].data;
    return { label: point.label, data: sum / (index - start + 1) };
  });
}

export function groupWorkers(workers) {
  const groups = new Map();
  for (const worker of workers) {
    const name = String(worker.name ?? '');
    const group = groups.get(name) ?? { name, hashRate: 0, bestDifficulty: 0, workers: [] };
    group.hashRate += numeric(worker.hashRate);
    group.bestDifficulty = Math.max(group.bestDifficulty, numeric(worker.bestDifficulty));
    group.workers.push(worker);
    groups.set(name, group);
  }
  return [...groups.values()].sort((a, b) => a.name.localeCompare(b.name));
}

export function blockPage(blocks, requestedPage, pageSize) {
  const size = [10, 25, 50].includes(pageSize) ? pageSize : 10;
  const pages = Math.max(1, Math.ceil(blocks.length / size));
  const page = Math.max(0, Math.min(Math.trunc(numeric(requestedPage)), pages - 1));
  return { page, pages, size, rows: blocks.slice(page * size, (page + 1) * size) };
}

/// A new request invalidates older completions, even when a transport ignores abort.
export class ResourceBatch {
  constructor(fetcher = globalThis.fetch.bind(globalThis)) { this.fetcher = fetcher; this.revision = 0; this.controller = null; this.cache = new Map(); }
  stop() { this.revision++; this.controller?.abort(); this.controller = null; }
  get(url) { return this.cache.get(url)?.data; }
  async refresh(urls) {
    this.controller?.abort();
    const controller = new AbortController();
    this.controller = controller;
    const revision = ++this.revision;
    const results = await Promise.all(urls.map(async url => {
      try {
        const response = await this.fetcher(url, { signal: controller.signal, credentials: 'same-origin', headers: { Accept: 'application/json' } });
        if (!response.ok) return { url, error: response.status === 404 ? 'Worker session not found' : `API unavailable (${response.status})`, status: response.status };
        return { url, data: await response.json() };
      } catch (error) { return { url, error: error?.name === 'AbortError' ? 'Cancelled' : 'Connection interrupted' }; }
    }));
    if (revision !== this.revision || controller.signal.aborted) return null;
    for (const result of results) if ('data' in result) {
      this.cache.delete(result.url);
      this.cache.set(result.url, { data: result.data, updatedAt: Date.now() });
      while (this.cache.size > 32) this.cache.delete(this.cache.keys().next().value);
    }
    return results;
  }
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}
const byId = id => document.getElementById(id);
const setText = (id, value) => { const node = byId(id); if (node) node.textContent = String(value); };
function link(label, href) { const node = element('a', label); node.href = href; return node; }
function row(values) { const node = element('tr'); for (const value of values) { const cell = element('td'); cell.append(value instanceof Node ? value : document.createTextNode(String(value))); node.append(cell); } return node; }
function emptyRow(columns, message) { const node = row([message]); node.firstChild.colSpan = columns; node.firstChild.className = 'empty'; return node; }

function svgElement(tag, attributes = {}) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, String(value));
  return node;
}

function drawChart(points, average, difficulty) {
  const host = byId('hashrate-chart');
  const clean = (Array.isArray(points) ? points : []).slice(-144).map(point => ({ x: utcMilliseconds(point.label), y: Math.max(0, numeric(point.data)) }))
    .filter(point => Number.isFinite(point.x)).sort((a, b) => a.x - b.x);
  if (!clean.length) { host.replaceChildren(element('p', 'No hashrate samples yet', 'empty')); return; }
  const averages = average ? twoHourAverage(points).slice(-144).map(point => ({ x: utcMilliseconds(point.label), y: Math.max(0, point.data) })) : [];
  const first = clean[0].x, span = Math.max(1, clean.at(-1).x - first), peak = Math.max(1, ...clean.map(point => point.y), ...averages.map(point => point.y));
  const x = point => 62 + (point.x - first) / span * 928;
  const y = point => 190 - point.y / peak * 155;
  const svg = svgElement('svg', { viewBox: '0 0 1020 240', role: 'img', 'aria-label': 'Hashrate over time' });
  const title = svgElement('title'); title.textContent = 'Ten minute hashrate samples. Hover over a sample for its value and estimated block time.'; svg.append(title);
  for (let tick = 0; tick <= 3; tick++) {
    const height = 190 - tick / 3 * 155;
    svg.append(svgElement('line', { x1: 62, x2: 990, y1: height, y2: height, class: 'grid' }));
    const label = svgElement('text', { x: 54, y: height + 4, 'text-anchor': 'end' }); label.textContent = hashRate(peak * tick / 3); svg.append(label);
  }
  for (const [series, className] of [[clean, 'curve'], [averages, 'curve average']]) if (series.length) {
    svg.append(svgElement('polyline', { points: series.map(point => `${x(point)},${y(point)}`).join(' '), class: className }));
  }
  for (const point of clean) {
    const circle = svgElement('circle', { cx: x(point), cy: y(point), r: clean.length === 1 ? 4 : 2.5 });
    const tooltip = svgElement('title');
    const seconds = point.y > 0 && difficulty > 0 ? difficulty * 4294967296 / point.y : Infinity;
    const estimate = Number.isFinite(seconds) ? `${Math.max(1, Math.round(seconds / 86400)).toLocaleString()} days` : 'unavailable';
    tooltip.textContent = `${hashRate(point.y)} · ${new Date(point.x).toLocaleString()} · Estimated block time: ${estimate}`;
    circle.append(tooltip); svg.append(circle);
  }
  for (const [point, anchor] of [[clean[0], 'start'], [clean.at(-1), 'end']]) {
    const label = svgElement('text', { x: x(point), y: 218, 'text-anchor': anchor }); label.textContent = new Date(point.x).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }); svg.append(label);
  }
  host.replaceChildren(svg);
  if (average) host.append(element('p', 'Hashrate · · · Two hour average', 'chart-legend'));
}

function renderWorkers(info, address) {
  const host = byId('detail-panels');
  const expanded = new Set([...host.querySelectorAll('details[open]')].map(node => node.dataset.name));
  const focusedHref = host.contains(document.activeElement) ? document.activeElement?.getAttribute('href') : null;
  const panel = element('section', undefined, 'panel');
  const heading = element('div', undefined, 'panel-heading'); heading.append(element('h2', 'Your workers'), element('span', numeric(info?.workersCount), 'count')); panel.append(heading);
  const groups = groupWorkers(Array.isArray(info?.workers) ? info.workers : []);
  if (!groups.length) panel.append(element('p', 'No active worker sessions for this address', 'empty'));
  for (const group of groups) {
    const details = element('details'); details.dataset.name = group.name; details.open = expanded.has(group.name);
    const summary = element('summary'); summary.append(link(group.name || 'unnamed worker', appPath(address, group.name)), element('span', `${group.workers.length} sessions · ${hashRate(group.hashRate)}`, 'muted')); details.append(summary);
    const scroll = element('div', undefined, 'table-scroll'); const table = element('table');
    const head = element('thead'); head.append(row(['Session', 'Hashrate', 'Best difficulty', 'Uptime', 'Last seen']));
    const body = element('tbody');
    for (const worker of group.workers) body.append(row([link(worker.sessionId, appPath(address, group.name, worker.sessionId)), hashRate(worker.hashRate), numberSuffix(worker.bestDifficulty), ago(worker.startTime), ago(worker.lastSeen)]));
    table.append(head, body); scroll.append(table); details.append(scroll); panel.append(details);
  }
  host.replaceChildren(panel);
  if (focusedHref) for (const anchor of host.querySelectorAll('a[href]')) if (anchor.getAttribute('href') === focusedHref) { anchor.focus({ preventScroll: true }); break; }
}

function startDashboard() {
  if (!byId('main') || !byId('refresh')) return;
  const resources = new ResourceBatch();
  let route = readRoute(location.pathname), timer, page = 0, blocks = [], currentConfig, refreshAgain = false, busy = false;
  function renderBlocks() {
    const result = blockPage(blocks, page, Number(byId('page-size').value)); page = result.page;
    const rows = result.rows.map(block => {
      const miner = element('div'); miner.append(link(String(block.minerAddress || '').slice(0, 12) + '…', appPath(block.minerAddress)), element('span', ` / ${(block.workerName ?? block.worker) || 'unnamed'}`, 'muted'));
      const badge = element('span', block.status || 'accepted', `badge ${['accepted', 'active', 'mature', 'orphaned'].includes(block.status) ? block.status : ''}`);
      const reward = Number.isSafeInteger(block.rewardSatoshis) ? `${(block.rewardSatoshis / 1e8).toFixed(8)} BTC` : '—';
      return row([Number(block.height).toLocaleString(), miner, reward, badge, block.confirmations === null || block.confirmations === undefined ? '—' : numeric(block.confirmations)]);
    });
    byId('blocks').replaceChildren(...(rows.length ? rows : [emptyRow(5, 'No blocks found yet. Keep hashing.')]));
    setText('blocks-count', blocks.length); setText('page-summary', `${page + 1} / ${result.pages}`);
    byId('page-prev').disabled = page === 0; byId('page-next').disabled = page + 1 === result.pages;
  }
  function render() {
    const config = resources.get(`${API}/config`); currentConfig = config || currentConfig;
    const network = resources.get(`${API}/network`), pool = resources.get(`${API}/pool`), info = resources.get(`${API}/info`);
    const home = route.kind === 'home', address = route.parts[0];
    const client = !home && route.kind !== 'invalid' ? resources.get(clientPath(address)) : null;
    const detail = route.parts.length > 1 ? resources.get(clientPath(...route.parts)) : null;
    for (const id of ['lookup', 'devices-panel', 'scores-panel', 'blocks-panel']) byId(id).hidden = !home;
    setText('page-title', home ? 'Mining overview.' : route.kind === 'address' ? 'Your miners.' : route.parts[1] || 'Page not found');
    setText('page-description', home ? 'A clear view of your solo mining.' : address || 'Check the address and try again.');
    setText('primary-label', home || route.kind === 'address' ? 'GATEWAY HASHRATE' : 'BEST DIFFICULTY');
    const totalHashRate = home ? pool?.totalHashRate : (client?.workers || []).reduce((sum, worker) => sum + numeric(worker.hashRate), 0);
    setText('primary-value', home || route.kind === 'address' ? hashRate(totalHashRate) : numberSuffix(detail?.bestDifficulty));
    setText('primary-note', home ? `Uptime ${ago(info?.uptime)}` : `Best difficulty ${numberSuffix(client?.bestDifficulty ?? detail?.bestDifficulty)}`);
    setText('miners-value', home ? numeric(pool?.totalMiners) : numeric(client?.workersCount));
    setText('height-value', network?.blocks === undefined ? '—' : Number(network.blocks).toLocaleString());
    setText('difficulty-value', numberSuffix(network?.difficulty)); setText('chain-value', currentConfig?.network || network?.chain || 'Connecting'); setText('network-rate', network?.networkhashps == null ? 'Network hashrate unavailable' : `${hashRate(network.networkhashps)} network`);
    const crumbs = byId('breadcrumbs'); crumbs.replaceChildren();
    if (!home) {
      crumbs.append(link('Overview', '/'));
      route.parts.forEach((part, index) => { crumbs.append(element('span', '/'), link(part, appPath(...route.parts.slice(0, index + 1)))); });
    }
    if (home) {
      byId('detail-panels').replaceChildren();
      const devices = (info?.userAgents || []).map(device => row([device.userAgent || 'unknown', numeric(device.count), hashRate(device.totalHashRate), numberSuffix(device.bestDifficulty)]));
      byId('devices').replaceChildren(...(devices.length ? devices : [emptyRow(4, 'No miners connected')])); setText('devices-count', devices.length);
      const scores = [...(info?.highScores || [])].sort((a, b) => numeric(b.bestDifficulty) - numeric(a.bestDifficulty)).map((score, index) => row([`#${index + 1}`, numberSuffix(score.bestDifficulty), score.bestDifficultyUserAgent || 'unknown', `${ago(score.updatedAt)} ago`]));
      byId('scores').replaceChildren(...(scores.length ? scores : [emptyRow(4, 'Your best shares will appear here')]));
      blocks = (info?.blockData || []).slice(0, 100); renderBlocks();
    } else if (route.kind === 'address') renderWorkers(client, address);
    else {
      const panel = element('section', undefined, 'panel'); const content = element('div', undefined, 'panel-heading'); content.append(element('h2', detail?.name || route.parts[1] || 'Unavailable'));
      if (detail?.sessionId) content.append(element('span', `Session ${detail.sessionId} · Uptime ${ago(detail.startTime)}`, 'muted')); panel.append(content); byId('detail-panels').replaceChildren(panel);
    }
    const chart = home ? resources.get(`${API}/info/chart`) : route.kind === 'address' ? resources.get(`${clientPath(address)}/chart`) : detail?.chartData;
    drawChart(chart, route.kind === 'address', numeric(network?.difficulty));
    const endpoint = byId('stratum-url'); if (endpoint && currentConfig?.stratumPublicUrl) endpoint.textContent = currentConfig.stratumPublicUrl;
    const connection = byId('connection'); if (connection && currentConfig) connection.hidden = !currentConfig.stratumPublicUrl;
  }
  async function refresh() {
    if (document.hidden) return;
    if (busy) { refreshAgain = true; return; }
    busy = true; clearTimeout(timer); byId('refresh').disabled = true;
    const urls = [`${API}/config`, `${API}/network`, `${API}/pool`];
    if (route.kind === 'home') urls.push(`${API}/info`, `${API}/info/chart`);
    else if (route.kind !== 'invalid') { urls.push(clientPath(route.parts[0])); urls.push(route.kind === 'address' ? `${clientPath(route.parts[0])}/chart` : clientPath(...route.parts)); }
    const results = await resources.refresh(urls);
    if (results) {
      render();
      const failures = results.filter(result => result.error);
      const notice = byId('notice'); notice.hidden = failures.length === 0;
      if (failures.length) notice.replaceChildren(document.createTextNode(`${failures[0].error}. Showing the last available data. `), Object.assign(element('button', 'Retry', 'button subtle'), { type: 'button', onclick: refresh }));
      const networkError = results.find(result => result.url === `${API}/network`)?.error;
      byId('connection-state').dataset.ready = String(!networkError); byId('connection-state').lastElementChild.textContent = networkError ? 'Core unavailable' : 'Connected';
      if (!failures.length) setText('last-updated', `Updated ${new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}`);
    }
    busy = false; byId('refresh').disabled = false;
    if (refreshAgain) { refreshAgain = false; void refresh(); } else timer = setTimeout(refresh, 30000);
  }
  byId('refresh').addEventListener('click', refresh);
  byId('page-prev').addEventListener('click', () => { page--; renderBlocks(); });
  byId('page-next').addEventListener('click', () => { page++; renderBlocks(); });
  byId('page-size').addEventListener('change', () => { page = 0; renderBlocks(); });
  byId('address-form').addEventListener('submit', event => {
    const input = byId('address'), value = input.value;
    if (!value || value.length > 90 || value.trim() !== value || /\s/.test(value)) { event.preventDefault(); input.setCustomValidity('Enter a Bitcoin address without whitespace.'); input.reportValidity(); return; }
    event.preventDefault(); location.assign(appPath(value));
  });
  byId('address').addEventListener('input', event => event.target.setCustomValidity(''));
  byId('copy-url')?.addEventListener('click', async event => {
    const text = byId('stratum-url')?.textContent; if (!text) return;
    try {
      if (!navigator.clipboard?.writeText) throw new Error('Unavailable');
      await navigator.clipboard.writeText(text); event.target.textContent = 'Copied';
    } catch {
      const range = document.createRange(); range.selectNodeContents(byId('stratum-url')); const selection = getSelection(); selection.removeAllRanges(); selection.addRange(range); event.target.textContent = 'Select & copy';
    }
  });
  document.addEventListener('visibilitychange', () => {
    clearTimeout(timer);
    if (document.hidden) resources.stop(); else void refresh();
  });
  window.addEventListener('pagehide', () => { clearTimeout(timer); resources.stop(); });
  window.addEventListener('popstate', () => { resources.stop(); route = readRoute(location.pathname); refreshAgain = true; if (!busy) { refreshAgain = false; void refresh(); } });
  void refresh();
}

if (typeof document !== 'undefined') startDashboard();
