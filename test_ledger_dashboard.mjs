import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('dashboard_html.py', import.meta.url), 'utf8');
function extract(start, end) {
  const from = source.indexOf(start);
  const to = source.indexOf(end, from);
  assert.ok(from >= 0 && to > from);
  return source.slice(from, to);
}
function element() {
  return {
    style: {}, children: [],
    appendChild(child) { this.children.push(child); },
    replaceChildren() { this.children = []; },
  };
}
const els = { taskRatioBar: element(), taskBreakdownList: element(), ledgerUnknownNote: element() };
const ctx = vm.createContext({
  document: { createElement: element, getElementById: id => els[id] },
  fmtMoney: usd => '$' + usd,
  breakdownMode: 'client',
});
vm.runInContext([
  extract('const CLIENT_META =', 'function syncCurrencyButtons'),
  extract('function resolveTokenParts', 'function fmtMoney'),
  extract('function renderBreakdown', 'function renderLedger'),
].join('\n'), ctx);

const ts = Math.floor(Date.now() / 1000);
const recent_requests = ['codex', 'trae', 'raccoon', 'trae', 'dashboard', undefined].map(client => ({
  client, task_type: 'chat', status: 'ok', ts, cached_equivalent_cost_usd: 1,
  tenant_id: client === 'trae' ? 'external' : 'host',
}));
recent_requests.push({ client: 'trae', status: 'error', tenant_id: 'external', ts });
const usage = ctx.adaptUsageForTimezone({
  timezone: 'Asia/Shanghai', recent_requests,
  periods: { all: { summary: { requests: 600 }, by_client: { unknown: { requests: 600 } } } },
}, 'UTC');
assert.equal(usage.periods.all.summary.requests, 600);
const today = usage.periods.today;
assert.equal(today.summary.requests, 6);
assert.equal(today.by_tenant.external.by_client.trae.requests, 2);
assert.equal(today.by_tenant.external.errors, 1);
assert.equal(today.by_tenant.host.by_client.unknown.requests, 1);
assert.equal(usage.daily[usage.today_date].by_client.raccoon.requests, 1);
function labels(group) {
  ctx.renderBreakdown(group, group.summary.requests);
  return els.taskBreakdownList.children.map(row => row.children[0].children[1].textContent);
}
assert.deepEqual(labels(today), ['Trae', 'Codex', '商汤小浣熊', '网关控制台', '未识别']);
assert.match(els.taskBreakdownList.children[0].children[1].textContent, /2 次 .*33.3%.*\$2/);
assert.deepEqual(labels({summary: {requests: 42}}), ['未识别']);
assert.equal(els.ledgerUnknownNote.hidden, false);
ctx.breakdownMode = 'task';
assert.deepEqual(labels(today), ['Chat 接口']);
assert.equal(els.ledgerUnknownNote.hidden, true);
assert.deepEqual(labels({summary: {requests: 1}, by_task: {responses: {requests: 1}}}), ['Responses 接口']);
console.log('PASS: client and type breakdowns, timezone, tenant filters and historical totals');
