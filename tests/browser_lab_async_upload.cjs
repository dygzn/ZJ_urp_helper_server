// End-to-end offline Playwright test for async background lab report upload.
// Starts a real Flask WSGI server with real SQLite + lab_upload_queue + mocked upstream lab_service.
// Never contacts any real school URP or lab server.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const root = path.resolve(__dirname, '..');
const previewDir = process.env.LAB_ASYNC_PREVIEW_DIR || path.join(root, 'artifacts', 'lab-async-upload-preview');
const pythonBin = process.env.URP_PYTHON || path.join(root, '.venv/bin/python');

const serverScript = `
import json, os, sys, tempfile, threading, time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from werkzeug.serving import make_server

sys.path.insert(0, os.getcwd())
tmpdir = tempfile.TemporaryDirectory()
db_path = os.path.join(tmpdir.name, 'async_e2e.db')
staging_root = Path(tmpdir.name) / 'staging'
cookie_root = Path(tmpdir.name) / 'cookies'
config = {'database': {'type': 'sqlite', 'sqlite_path': db_path}, 'member_page_enabled': True, 'grades_require_member': True}

import database
from flask import Flask, jsonify, render_template, request, url_for
from routes.lab_routes import lab_bp
from services import lab_service as lab
from services import lab_upload_queue as queue

patch('database.get_config', return_value=config).start()
patch.object(queue, 'STAGING_ROOT', staging_root).start()
patch.object(lab, 'COOKIE_ROOT', cookie_root).start()
database.init_db(config)

future = (datetime.now() + timedelta(days=30)).isoformat()
now_iso = datetime.now().isoformat()
with database.get_db(config) as conn:
    conn.execute(
        'INSERT OR REPLACE INTO memberships (username, member_type, expire_time, create_time) VALUES (?, ?, ?, ?)',
        ('2026001', 'basic', future, now_iso),
    )

state = {
    'gate': threading.Event(),
    'outcome': 'succeed',
    'error_message': '实验站拒绝上传：附件格式不被接受',
    'submitted_file': '',
    'upload_calls': 0,
}

base_listing = {
    'semester': '2026-2027-1-1',
    'mode': '按课程',
    'modes': [{'value': '按课程', 'label': '按课程'}, {'value': '按实验项目', 'label': '按实验项目'}],
    'semesters': [{'value': '2026-2027-1-1', 'label': '2026-2027学年秋'}],
    'course': '',
    'courses': [],
    'headers': ['编号', '课程', '教师', '考核'],
    'items': [{
        'id': '0',
        'task_key': 'tk-physics-01',
        'cells': ['1', '大学物理实验 [01435011]', '实验教师', '预习报告 实验报告'],
        'pre': True,
        'report': True,
        'reports': {
            'pre': {'status': 'unknown', 'label': '未见已上传文件', 'file_name': '', 'supports_attachment': False, 'status_read': True},
            'report': {'status': 'not_submitted', 'label': '未提交', 'file_name': '', 'supports_attachment': True, 'attachment_name': '', 'attachment_hint': '(文件大小不超过20M)', 'status_read': True},
        },
    }],
}

def current_listing():
    listing = json.loads(json.dumps(base_listing))
    if state['submitted_file']:
        listing['items'][0]['reports']['report'] = {
            'status': 'submitted',
            'label': '待评阅',
            'site_status': '待评阅',
            'file_name': state['submitted_file'],
            'supports_attachment': True,
            'attachment_name': '',
            'attachment_hint': '(文件大小不超过20M)',
            'status_read': True,
        }
    return listing

def seed_session(device_id):
    key = ('2026001', device_id)
    with database.get_db(config) as conn:
        conn.execute(
            'INSERT OR REPLACE INTO users (device_id, username, password, bind_time) VALUES (?, ?, ?, ?)',
            (device_id, '2026001', '', now_iso),
        )
    cookie_path = lab._cookie_path(key)
    if cookie_path is not None:
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        cookie_path.write_text('{"list_url": "http://192.168.16.235/student/xkkebiaoForKC.aspx", "cookies": []}', encoding='utf-8')
    lab._states[key] = {
        'session': object(),
        'at': time.monotonic(),
        'list_url': lab.BASE + '/student/xkkebiaoForKC.aspx',
        'items': {'0': {'pre': 'gvUser$ctl02$lbyx', 'report': 'gvUser$ctl02$lbbg'}},
        'listing': current_listing(),
    }

def fake_session_snapshot(key):
    seed_session(key[1] if not isinstance(key[1], tuple) else key[1][1])
    return current_listing()

def fake_submission_statuses(key, semester, task_key=None, mode=None, course=None, *, include_attachment=False):
    seed_session(key[1] if not isinstance(key[1], tuple) else key[1][1])
    return current_listing()

def fake_upstream_upload(key, item_id, kind, filename, data, semester=None, task_key=None, mode=None, course=None, *, attachment=None, web=False):
    state['upload_calls'] += 1
    state['gate'].wait(timeout=15)
    if state['outcome'] == 'fail':
        raise lab.LabError(state['error_message'])
    if state['outcome'] == 'unverified':
        raise lab.LabUploadUnverified('未能确认实验站是否收到报告，请先刷新核实')
    state['submitted_file'] = filename
    listing = current_listing()
    return {
        'confirmed': False,
        'status_refreshed': True,
        'message': '文件已发送并已刷新状态，请核对下方文件名与原站状态',
        'listing': listing,
    }

patch('auth.get_user_by_device', side_effect=lambda dev: {'username': '2026001', 'password': 'x'} if dev else None).start()
patch.object(lab, 'credential_status', return_value=True).start()
patch.object(lab, 'session_snapshot', side_effect=fake_session_snapshot).start()
patch.object(lab, 'restore_listing', side_effect=fake_session_snapshot).start()
patch.object(lab, 'submission_statuses', side_effect=fake_submission_statuses).start()
patch.object(lab, 'change_semester', side_effect=fake_submission_statuses).start()
patch.object(lab, '_request', side_effect=AssertionError('unexpected outbound lab request')).start()
patch.object(lab, 'upload', side_effect=fake_upstream_upload).start()

app = Flask(__name__, template_folder='templates', static_folder='static')
app.secret_key = 'offline-test-key'

@app.template_global()
def static_versioned(filename):
    return url_for('static', filename=filename)

app.register_blueprint(lab_bp)

@app.route('/')
def index():
    return render_template('index.html', ad={'enabled': False}, chat_enabled=False,
                           member_page_enabled=True, grades_require_member=True)

@app.route('/api/check_bind')
def check_bind():
    return jsonify(success=True, bound=True, username='2026001', logged_in=True)

@app.route('/api/member/status')
def member_status():
    return jsonify(success=True, data={'is_member': True, 'member_type': 'basic', 'expire_time': '2028-01-01T00:00:00'})

@app.route('/api/announcements')
def announcements():
    return jsonify(success=True, announcements=[], unread_count=0)

@app.route('/api/schedule')
def schedule():
    return jsonify(success=True, data={'schedule': {}, 'exams': [], 'schedule_cached': True})

@app.route('/api/urgent_event')
def home_events():
    return jsonify(success=True, event={'upcoming': []})

@app.route('/__test/control', methods=['POST'])
def test_control():
    body = request.get_json(silent=True) or {}
    if 'outcome' in body:
        state['outcome'] = body['outcome']
    if 'error_message' in body:
        state['error_message'] = body['error_message']
    if body.get('hold'):
        state['gate'].clear()
    if body.get('release'):
        state['gate'].set()
    if body.get('reset'):
        state['submitted_file'] = ''
        state['upload_calls'] = 0
        state['gate'].clear()
        state['outcome'] = 'succeed'
        with database.get_db(config) as conn:
            conn.execute('DELETE FROM lab_upload_tasks')
    staging_entries = sorted(p.name for p in staging_root.iterdir()) if staging_root.is_dir() else []
    return jsonify(ok=True, staging_entries=staging_entries, upload_calls=state['upload_calls'])

server = make_server('127.0.0.1', 0, app, threaded=True)
port = server.server_port
print(json.dumps({'port': port}), flush=True)
try:
    server.serve_forever()
finally:
    queue.stop_lab_upload_worker()
    tmpdir.cleanup()
`;

function startServer() {
    return new Promise((resolve, reject) => {
        const proc = spawn(pythonBin, ['-c', serverScript], {
            cwd: root,
            env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
            stdio: ['ignore', 'pipe', 'pipe'],
        });
        let stderr = '';
        proc.stderr.on('data', chunk => { stderr += chunk.toString(); });
        let buf = '';
        proc.stdout.on('data', chunk => {
            buf += chunk.toString();
            const nl = buf.indexOf('\n');
            if (nl >= 0) {
                try {
                    const info = JSON.parse(buf.slice(0, nl));
                    resolve({ proc, port: info.port });
                } catch (err) {
                    reject(new Error(`Server startup parse error: ${err.message}\n${stderr}`));
                }
            }
        });
        proc.on('exit', code => {
            if (!buf.includes('"port"')) {
                reject(new Error(`Server exited early (${code}): ${stderr}`));
            }
        });
    });
}

async function control(origin, payload) {
    const res = await fetch(`${origin}/__test/control`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    return res.json();
}

(async () => {
    fs.mkdirSync(previewDir, { recursive: true });
    const { proc, port } = await startServer();
    const origin = `http://127.0.0.1:${port}`;
    let browser;
    try {
        browser = await chromium.launch({ headless: true });
        const viewports = [
            { name: 'desktop-1440', width: 1440, height: 900, theme: 'workspace', colorScheme: 'light' },
            { name: 'mobile-390', width: 390, height: 844, theme: 'workspace', colorScheme: 'light' },
        ];

        for (const vp of viewports) {
            await control(origin, { reset: true, hold: true });
            const context = await browser.newContext({
                colorScheme: vp.colorScheme,
                reducedMotion: 'reduce',
                hasTouch: vp.width <= 768,
                viewport: { width: vp.width, height: vp.height },
            });
            await context.addInitScript(theme => {
                localStorage.setItem('urp_ui_template', theme);
                localStorage.setItem('urp_miniapp_notice_dismissed_v1', '1');
                localStorage.setItem('urp_miniapp_notice_dismissed', '1');
            }, vp.theme);
            await context.route('**/*', route =>
                new URL(route.request().url()).origin === origin ? route.continue() : route.abort());

            const page = await context.newPage();
            page.setDefaultTimeout(8000);
            const errors = [];
            const list = page.locator('#lab-list');
            const report = list.locator('.lx-row[data-kind="report"]');
            const pre = list.locator('.lx-row[data-kind="pre"]');
            const reportKind = page.getByRole('radio', {name: '实验报告', exact: true});
            const preKind = page.getByRole('radio', {name: '预习报告', exact: true});
            const tab = name => page.locator(`#lab-tabs [data-lab-tab="${name}"]`);
            const history = page.locator('#lab-history-open');
            const info = page.locator('#lab-info-modal');
            const submitFile = async filename => {
                await page.locator('#lab-file').setInputFiles({
                    name: filename,
                    mimeType: 'application/pdf',
                    buffer: Buffer.from('%PDF-1.7\nasync-e2e-report'),
                });
                await page.locator('#lab-upload-submit').click();
                await page.locator('#lab-upload-modal').waitFor({state:'hidden', timeout:5000});
            };
            page.on('pageerror', err => errors.push(err.message));

            await page.goto(origin);
            await page.waitForFunction(() => window.URP?.store.getState().currentUsername === '2026001');
            await page.evaluate(() => switchPage('lab'));
            await report.getByText('大学物理实验 [01435011]').waitFor();
            assert.equal(await tab('todo').getAttribute('aria-pressed'), 'true');

            // 1. Submit PDF -> server accepts quickly (202) while upstream is still blocked
            const submitTrigger = report.getByRole('button', { name: '提交实验报告', exact: true });
            await submitTrigger.click();
            const dialog = page.getByRole('dialog', { name: '提交实验报告' });
            await dialog.waitFor();
            await submitFile('大学物理实验报告_第1次.pdf');

            // Modal closes immediately without waiting for upstream school server!
            await page.getByText('文件已传至服务器，正在后台提交至教务，现在可以离开页面').first().waitFor();
            assert.match(await report.innerText(), /后台提交中/);
            assert.ok(await report.locator('[data-lab-upload]').isDisabled());
            await preKind.check();
            assert.ok(await report.isHidden());
            assert.ok(await pre.locator('[data-lab-upload]').isEnabled(), '另一份报告可独立操作');
            await reportKind.check();
            assert.ok(await report.locator('[data-lab-upload]').isDisabled());

            // History is on demand. Opening it cannot create a second upload.
            assert.equal(await page.locator('#lab-bg-tasks').isVisible(), false);
            const pageTextUploading = await page.locator('#page-lab').innerText();
            assert.equal(pageTextUploading.includes('·'), false, 'lab page must not contain middot');
            assert.equal(pageTextUploading.includes('温馨提示'), false, 'must not contain filler prefix');
            assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${vp.name} uploading overflow`);
            await history.click();
            await info.waitFor();
            assert.match(await info.innerText(), /后台提交中/);
            assert.match(await info.innerText(), /大学物理实验报告_第1次\.pdf/);
            assert.equal(await info.locator('.lab-bg-dismiss').count(), 0);
            await page.keyboard.press('Escape');
            assert.ok(await history.evaluate(el => el === document.activeElement));

            await page.screenshot({ path: path.join(previewDir, `${vp.name}-uploading.png`), fullPage: true });

            // 2. User leaves page (switches to home + full page reload) while server completes background upload
            await page.evaluate(() => switchPage('home'));
            await page.locator('#page-home.active').waitFor();
            await control(origin, { release: true });

            // Wait until staging is cleaned up (proves background worker completed and deleted temp files)
            const deadline = Date.now() + 8000;
            let ctrlState;
            while (Date.now() < deadline) {
                ctrlState = await control(origin, {});
                if (ctrlState.staging_entries.length === 0 && ctrlState.upload_calls > 0) break;
                await new Promise(r => setTimeout(r, 100));
            }
            assert.deepEqual(ctrlState.staging_entries, [], 'staging directory must be empty after terminal state');

            // User reloads browser and returns to lab page -> directly sees succeeded state!
            await page.reload();
            await page.waitForFunction(() => window.URP?.store.getState().currentUsername === '2026001');
            await page.evaluate(() => switchPage('lab'));
            await page.locator('#lab-refresh:enabled').waitFor();
            await tab('submitted').click();
            const retry = report.getByRole('button', { name: '重新提交实验报告', exact: true });
            await retry.waitFor();
            assert.ok(await retry.isEnabled());
            assert.match(await report.innerText(), /待评阅/);
            assert.match(await report.innerText(), /大学物理实验报告_第1次\.pdf/);
            await history.click();
            await info.waitFor();
            assert.match(await info.innerText(), /后台提交成功/);
            await info.getByRole('button', {name:'关闭', exact:true}).click();
            assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${vp.name} succeeded overflow`);

            await page.screenshot({ path: path.join(previewDir, `${vp.name}-succeeded.png`), fullPage: true });

            // 3. Re-submit with upstream rejection -> user stays on page and polling updates to failed state
            await control(origin, { outcome: 'fail', error_message: '实验站拒绝上传：附件格式不被接受', hold: false, release: true });
            await retry.click();
            await page.getByRole('dialog', { name: '重新提交实验报告' }).waitFor();
            await submitFile('大学物理实验报告_重试版.pdf');
            await tab('todo').click();
            await report.getByText('实验站拒绝上传：附件格式不被接受').first().waitFor({ timeout: 10000 });
            assert.ok(await retry.isEnabled());
            const cardBgFailed = await report.locator('.lab-bg-status').innerText();
            assert.match(await report.innerText(), /提交失败/);
            assert.equal(cardBgFailed.includes('·'), false, 'failed status must not contain middot');
            assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${vp.name} failed overflow`);

            const afterFail = await control(origin, {});
            assert.deepEqual(afterFail.staging_entries, [], 'staging directory must be empty after failure');
            assert.equal(afterFail.upload_calls, 2);

            await page.screenshot({ path: path.join(previewDir, `${vp.name}-failed.png`), fullPage: true });

            // 4. A previous status_read on this slot predates the upload and cannot unlock it.
            await control(origin, { outcome: 'unverified', release: true });
            await retry.click();
            await submitFile('大学物理实验报告_待核实.pdf');
            const verify = report.locator('[data-lab-verify="report"]');
            await verify.waitFor({ timeout: 10000 });
            assert.match(await report.innerText(), /待核实/);
            assert.equal(await report.locator('[data-lab-upload]:enabled').count(), 0);
            await preKind.check();
            assert.ok(await pre.locator('[data-lab-upload]').isEnabled());
            await reportKind.check();
            await verify.click();
            await page.locator('#lab-refresh:enabled').waitFor();
            await tab('submitted').click();
            await retry.waitFor();
            assert.match(await report.innerText(), /大学物理实验报告_第1次\.pdf/, '核实后保留实验站实际接收的文件名');
            assert.equal((await control(origin, {})).upload_calls, 3, '核实不能再次发送报告');

            // 5. The submitted row moves out of 待处理. Cancelling a retry opened from
            // the result notice must focus the visible notice, not a detached row.
            await control(origin, { outcome: 'succeed', hold: true });
            await retry.click();
            await submitFile('大学物理实验报告_修订版.pdf');
            await tab('todo').click();
            await report.getByText('后台提交中', { exact: true }).waitFor();
            await preKind.check();
            await control(origin, { release: true });
            const result = page.locator('#lab-message').getByRole('button', { name: '查看结果' });
            await result.waitFor();
            assert.ok(await preKind.isChecked(), '后台完成不能切走用户正在查看的报告类型');
            assert.ok(await pre.isVisible() && await report.isHidden());
            await result.click();
            await info.waitFor();
            assert.match(await info.innerText(), /大学物理实验报告_修订版\.pdf/);
            await info.getByRole('button', { name: '重新提交实验报告', exact: true }).click();
            await page.locator('#lab-upload-cancel').click();
            assert.ok(await result.evaluate(el => el === document.activeElement));
            assert.equal((await control(origin, {})).upload_calls, 4, '取消重交不得发送新文件');
            assert.deepEqual(errors, [], `unexpected page errors on ${vp.name}: ${errors.join('; ')}`);
            await context.close();
        }
        console.log(`Async lab upload E2E passed on desktop (1440px) and mobile (390px); screenshots: ${previewDir}`);
    } finally {
        proc.kill('SIGTERM');
        await browser?.close();
    }
})().catch(err => {
    console.error(err);
    process.exit(1);
});
