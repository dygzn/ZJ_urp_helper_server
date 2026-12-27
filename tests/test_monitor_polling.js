const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function setup() {
  const source = fs.readFileSync('static/js/admin.js', 'utf8');
  const timers = new Map(), elements = new Map();
  let next = 0, calls = 0, release;
  const ctx = vm.createContext({
    document: { addEventListener() {}, querySelector() {return {};}, getElementById(id) {
      if (!elements.has(id)) elements.set(id, { textContent: '', setAttribute(){}, removeAttribute(){} });
      return elements.get(id);
    } },
    AbortController, adminView: 'users', escapeHtml: String, adminSession: { headers: { 'X-Admin-Key': 'test' } },
    setTimeout(f, ms) { timers.set(++next, {f, ms}); return next; },
    clearTimeout: id => timers.delete(id),
    fetch(url, options) {
      if (!url.startsWith('/api/admin/activity/')) return Promise.reject(new Error('其他统计离线'));
      assert.equal(url, '/api/admin/activity/today?history=1');
      assert.equal(options.headers['X-Admin-Key'], 'test');
      assert.equal(options.cache, 'no-store');
      calls++;
      return new Promise(resolve => { release = payload => resolve({ok: true, json: async () => payload}); });
    },
  });
  vm.runInContext(source.slice(source.indexOf('async function adminFetch('), source.indexOf('function saveAdminKey(')), ctx);
  vm.runInContext(fs.readFileSync('static/js/admin-overview.js', 'utf8'), ctx);
  return { ctx, timers, elements, get calls() { return calls; }, release: payload => release(payload) };
}

test('activity refresh merges duplicate clicks and leaves no polling timer', async () => {
  const s = setup();
  const first = s.ctx.loadUsers(), second = s.ctx.loadUsers();
  assert.equal(s.calls, 1);
  assert.equal(s.elements.get('users-stats-status').textContent, '正在刷新…');
  s.release({success: true, data: {date: '2026-10-25', active_users: 23, sources: {web: 10, miniprogram: 7, app: 6, unknown: 0}}});
  await Promise.all([first, second]);
  assert.equal(s.elements.get('today-active-count').textContent, '23');
  assert.equal(s.elements.get('today-active-miniprogram').textContent, '7');
  assert.match(s.elements.get('today-activity-status').textContent, /2026-10-25/);
  assert.equal(s.timers.size, 0);
  const refreshed = s.ctx.loadUsers();
  s.release({success: true, data: {date: '2026-10-26', active_users: 0, sources: {web: 0, miniprogram: 0, app: 0, unknown: 0}}});
  await refreshed;
  assert.equal(s.calls, 2);
  assert.equal(s.elements.get('today-active-count').textContent, '0');
  assert.equal(s.timers.size, 0);
});

test('activity failure shows retry guidance and does not schedule retries', async () => {
  const s = setup();
  s.ctx.fetch = async () => { throw new Error('offline'); };
  await s.ctx.loadUsers();
  assert.equal(s.elements.get('today-active-count').textContent, '暂不可用');
  assert.match(s.elements.get('today-activity-status').textContent, /暂不可用.*刷新/);
  assert.equal(s.timers.size, 0);
});
