const { readAppSource } = require('./helpers/app-source');
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');

function element() {
    const classes = new Set();
    const attrs = new Map();
    let text = '';
    return {
        value: '', checked: false, disabled: false, hidden: false,
        href: '', children: [], listeners: {}, dataset: {},
        get textContent() { return text + this.children.map(child => child.textContent).join(''); },
        set textContent(value) { this.children = []; text = String(value ?? ''); },
        classList: {
            toggle(name, force) {
                const enabled = force === undefined ? !classes.has(name) : Boolean(force);
                if (enabled) classes.add(name); else classes.delete(name);
                return enabled;
            },
            contains(name) { return classes.has(name); },
        },
        setAttribute(name, value) { attrs.set(name, String(value)); },
        getAttribute(name) { return attrs.get(name) ?? null; },
        removeAttribute(name) { attrs.delete(name); },
        replaceChildren(...nodes) { this.textContent = ''; this.append(...nodes); },
        append(...nodes) {
            for (const node of nodes) this.children.push(typeof node === 'string' ? { textContent: node } : node);
        },
        addEventListener(type, listener) { this.listeners[type] = listener; },
        removeEventListener(type, listener) { if (this.listeners[type] === listener) delete this.listeners[type]; },
        click() {
            if (this.disabled) return;
            const event = { target: this, currentTarget: this, preventDefault() {} };
            return this.onclick ? this.onclick(event) : this.listeners.click?.(event);
        },
    };
}

// 页签或报告状态变化会移动行，按动作和报告类型定位。
function findNode(root, predicate) {
    if (predicate(root)) return root;
    for (const child of root.children || []) {
        const result = findNode(child, predicate);
        if (result) return result;
    }
}

function control(get, action, value) {
    const root = get(action === 'labTab' ? 'lab-tabs' : 'lab-list');
    const node = findNode(root, el => el.dataset?.[action] === value);
    assert.ok(node, `找不到 ${action}=${value}（${root.textContent}）`);
    return node;
}

const upload = (get, kind = 'report') => control(get, 'labUpload', kind);
const tab = (get, name) => control(get, 'labTab', name).click();
function switchKind(get, kind) {
    const input = get('lab-kind-' + kind);
    assert.equal(input.disabled, false);
    input.checked = true;
    input.listeners.change();
}

function assertNeedsVerification(get) {
    assert.equal(findNode(get('lab-list'), el => el.dataset?.labUpload === 'report'), undefined);
    assert.equal(control(get, 'labVerify', 'report').disabled, false);
    switchKind(get, 'pre');
    assert.equal(upload(get, 'pre').disabled, false, '只锁定未核实的那份报告');
    switchKind(get, 'report');
    assert.equal(control(get, 'labVerify', 'report').disabled, false);
}

function assertCanResubmit(get) {
    tab(get, 'submitted');
    const button = upload(get);
    assert.equal(button.textContent, '重新提交');
    assert.match(button.getAttribute('aria-label'), /重新提交实验报告/);
    assert.equal(button.disabled, false);
}

function assertSubmitting(get) {
    assert.match(control(get, 'labDetail', 'report').textContent, /实验报告后台提交中/);
    assert.equal(upload(get).textContent, '提交中');
    assert.equal(upload(get).disabled, true);
}

function labPage(items = [{ id: '0', cells: ['1', '课程甲'], pre: true, report: true }], replies = {}, convertImageReport) {
    const nodes = new Map();
    const createElement = () => {
        const node = element();
        node.focus = () => { if (!node.disabled) document.activeElement = node; };
        return node;
    };
    const get = id => {
        if (!nodes.has(id)) nodes.set(id, Object.assign(createElement(), { id }));
        return nodes.get(id);
    };
    const document = {
        visibilityState: 'visible',
        listeners: {},
        getElementById: get,
        createElement,
        createElementNS: createElement,
        addEventListener(type, listener) {
            if (type === 'DOMContentLoaded') listener();
            else this.listeners[type] = listener;
        },
        removeEventListener(type, listener) {
            if (this.listeners[type] === listener) delete this.listeners[type];
        },
    };
    const data = {
        semester: '2026-2027-1-1', mode: '按课程', modes: [{ value: '按课程', label: '按课程' }, { value: '按实验项目', label: '按实验项目' }],
        semesters: [{ value: '2026-2027-1-1', label: '2026-2027学年秋' }],
        headers: ['编号', '课程', '状态'], items,
    };
    const requests = [];
    const uploadStages = [];
    let nextTimerId = 1;
    const timers = new Map();
    const previews = [];
    const win = {
        open(url, target) {
            assert.equal(url, 'about:blank');
            assert.equal(target, '_blank');
            const tab = {
                opener: this, closed: false,
                location: { replace(url) { assert.equal(tab.opener, null); previews.push(url); } },
                close() { this.closed = true; },
            };
            return tab;
        },
        setTimeout(fn, delay) {
            const id = nextTimerId++;
            timers.set(id, { fn, delay });
            return id;
        },
        clearTimeout(id) { timers.delete(id); },
    };
    const source = readAppSource(['ui', 'lab-reports', 'lab-word-pdf', 'lab']) + '\ninitializeLab();\nglobalThis.remountLabForTest = () => { unmountLab(); labResources.activate(); return mountLab(); };';
    const context = {
        document, window: win, getDeviceId: () => 'device', Blob, File, URL, AbortController, convertImageReport,
        XMLHttpRequest: class {
            upload = {};
            headers = {};
            open(method, url) { this.method = method; this.url = url; }
            setRequestHeader(name, value) { this.headers[name] = value; }
            send(body) {
                requests.push({ url: this.url, options: { method: this.method, headers: this.headers, body } });
                this.upload.onprogress?.({ lengthComputable: true, loaded: 1, total: 2 });
                uploadStages.push(get('lab-upload-status').textContent);
                this.upload.onload?.();
                uploadStages.push(get('lab-upload-status').textContent);
                const reply = typeof replies[this.url] === 'function' ? replies[this.url]() : replies[this.url];
                this.status = reply?.httpStatus || (reply?.success === false ? 400 : (reply?.accepted ? 202 : 200));
                this.response = reply || { success: true, data: { confirmed: true }, message: '已发送' };
                if (this.response === 'network-error') return this.onerror?.();
                if (this.response === 'proxy-413') {
                    this.status = 413;
                    this.response = null;
                }
                this.onload?.();
            }
        },
        FormData: class {
            constructor() { this.fields = {}; }
            append(key, value) { this.fields[key] = value; }
        },
        fetch: async (url, options) => {
            requests.push({ url, options });
            const reply = typeof replies[url] === 'function' ? await replies[url](options) : replies[url];
            if (reply instanceof Response) return reply;
            const httpStatus = reply?.__httpStatus ?? 200;
            const ok = httpStatus >= 200 && httpStatus < 300;
            return {
                ok,
                status: httpStatus,
                headers: { get: () => 'application/json' },
                json: async () => reply || ({ success: true, data, message: '已发送' }),
            };
        },
    };
    vm.runInNewContext(source, context);
    async function flushTimers(maxDelay = Infinity) {
        for (const [id, { fn, delay }] of [...timers.entries()]) {
            if (delay > maxDelay || !timers.delete(id)) continue;
            await fn();
            await new Promise(resolve => setImmediate(resolve));
        }
    }
    return {
        get, requests, uploadStages, timers, flushTimers, document, previews, win,
        load: () => context.loadLabPage(),
        remount: () => context.remountLabForTest(),
        unmount: () => context.unmountLab(),
        resetLabState: () => context.resetLabState?.(),
        setUsername: name => { context.currentUsername = name; },
        triggerVisibility: state => { document.visibilityState = state; return document.listeners.visibilitychange?.(); },
    };
}

test('submitted status remains visible alongside available upload buttons', async () => {
    const { get } = labPage([{ id: '0', cells: ['1', '课程甲', '已提交'], pre: true, report: true }]);
    await get('lab-query').listeners.click();
    assert.equal(upload(get).disabled, false);
    control(get, 'labDetail', 'report').click();
    const details = get('lab-info-content').textContent;
    assert.match(details, /课程甲/);
    assert.match(details, /状态[：:]?已提交/);
});

test('a course with two reports shows one kind at a time without querying again', async () => {
    const { get, requests } = labPage();
    await get('lab-query').listeners.click();
    assert.equal(get('lab-mode').value, '按课程');
    assert.deepEqual(get('lab-mode').children.map(option => option.textContent), ['按课程', '按实验项目']);
    assert.equal(get('lab-message').textContent, '已查询到 1 条课程实验任务（按课程）');
    assert.equal(get('lab-kind-report').checked, true);
    assert.equal(upload(get).disabled, false);
    assert.equal(get('lab-list').children.length, 1);
    assert.doesNotMatch(get('lab-list').textContent, /预习报告/);
    const before = requests.length;
    switchKind(get, 'pre');
    assert.equal(get('lab-kind-pre').checked, true);
    assert.equal(upload(get, 'pre').disabled, false);
    assert.doesNotMatch(get('lab-list').textContent, /实验报告/);
    assert.equal(control(get, 'labTab', 'all').textContent, '全部1');
    assert.equal(requests.length, before);
});

function pdfFile(name = 'report.pdf') {
    return new File(['%PDF-1.7\n offline'], name, { type: 'application/pdf' });
}

test('pre-only tasks select the available report, including after a refresh, and send kind=pre', async () => {
    const { get, requests } = labPage([{ id: '9', cells: ['10', '电路实验'], pre: true, report: false }]);
    await get('lab-query').click();
    await get('lab-refresh').click();
    assert.equal(get('lab-kind-pre').checked, true);
    assert.equal(get('lab-kind-report').disabled, true);
    assert.equal(control(get, 'labTab', 'todo').textContent, '待处理1');
    assert.equal(get('lab-list').children.length, 1);
    upload(get, 'pre').click();
    assert.equal(get('lab-upload-title').textContent, '提交预习报告');
    await get('lab-file').listeners.change({ target: { files: [pdfFile('预习.pdf')] } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    const body = requests.find(r => r.url === '/api/lab/upload').options.body.fields;
    assert.equal(body.item_id, '9');
    assert.equal(body.kind, 'pre');
});

test('switching types and refreshing keeps counts scoped to the chosen report kind', async () => {
    const { get } = labPage([
        { id: '1', cells: ['1', '电路实验'], pre: true, report: true,
            reports: { pre: { status: 'submitted', label: '待评阅' } } },
        { id: '2', cells: ['2', '电桥实验'], pre: true, report: false },
    ]);
    await get('lab-query').click();
    assert.equal(control(get, 'labTab', 'all').textContent, '全部1');
    switchKind(get, 'pre');
    tab(get, 'all');
    await get('lab-refresh').click();
    assert.equal(get('lab-kind-pre').checked, true);
    assert.equal(control(get, 'labTab', 'todo').textContent, '待处理1');
    assert.equal(control(get, 'labTab', 'submitted').textContent, '已提交1');
    assert.equal(control(get, 'labTab', 'all').textContent, '全部2');
    assert.equal(get('lab-list').children.length, 2);
    assert.doesNotMatch(get('lab-list').textContent, /实验报告/);
    switchKind(get, 'report');
    assert.doesNotMatch(get('lab-list').textContent, /预习报告|电桥实验/);
});

test('listings without any report entry still expose the original read-only task', async () => {
    const { get } = labPage([{ id: '1', cells: ['1', '只读任务'], pre: false, report: false }]);
    await get('lab-query').click();
    assert.equal(get('lab-kinds').hidden, true);
    assert.equal(control(get, 'labTab', 'all').getAttribute('aria-pressed'), 'true');
    assert.match(get('lab-list').textContent, /只读任务.*未提供提交入口/);
    assert.equal(findNode(get('lab-list'), el => el.dataset?.labUpload), undefined);
});

test('read-only tasks remain accessible without adding a report to either type', async () => {
    const { get } = labPage([
        { id: '1', cells: ['1', '只读任务'], pre: false, report: false },
        { id: '2', cells: ['2', '电路实验'], pre: true, report: true },
    ]);
    await get('lab-query').click();
    tab(get, 'all');
    assert.equal(control(get, 'labTab', 'all').textContent, '全部1');
    assert.match(get('lab-list').textContent, /仅可查看的实验任务.*只读任务/);
    switchKind(get, 'pre');
    assert.equal(control(get, 'labTab', 'all').textContent, '全部1');
    assert.doesNotMatch(get('lab-list').textContent, /实验报告/);
    assert.match(get('lab-list').textContent, /只读任务/);
});

function projectListing(items) {
    return {
        semester: '2026-1', semesters: [{ value: '2026-1', label: '2026 秋' }],
        mode: '2', modes: [{ value: '2', label: '按实验项目' }],
        course: 'A+B', courses: [{ value: 'A+B', label: '大学物理实验' }],
        headers: ['编号', '实验室', '项目名称', '指导教师', '考核'], items,
    };
}

const projectStatuses = '/api/lab/submission-status?semester=2026-1&mode=2&course=A%2BB';

test('filtering reports is local and keeps the source row, course and attachment paired with an upload', async () => {
    const project = { id: '17', task_key: 'project-17', pre: true, report: true,
        cells: ['18', '实验楼 101', '示波器的使用', '许老师', '预习报告 实验报告'] };
    const reports = {
        pre: { status: 'submitted', label: '待评阅', file_name: '预习.pdf', status_read: true },
        report: { status: 'returned', label: '退回重交', file_name: '报告.pdf', status_read: true,
            supports_attachment: true, attachment_name: '原始数据.xlsx' },
    };
    const { get, requests } = labPage([], {
        '/api/lab/query': { success: true, data: projectListing([project]) },
        [projectStatuses]: { success: true, data: projectListing([{ ...project, reports }]) },
    });
    await get('lab-query').click();
    assert.equal(control(get, 'labTab', 'todo').getAttribute('aria-pressed'), 'true');
    assert.match(get('lab-list').textContent, /退回重交/);
    assert.doesNotMatch(get('lab-list').textContent, /预习\.pdf/);
    assert.equal(control(get, 'labTab', 'submitted').textContent, '已提交0');
    const queryCount = requests.length;
    switchKind(get, 'pre');
    assert.equal(control(get, 'labTab', 'submitted').getAttribute('aria-pressed'), 'true');
    assert.equal(control(get, 'labTab', 'todo').textContent, '待处理0');
    assert.match(get('lab-list').textContent, /待评阅/);
    assert.match(get('lab-list').textContent, /预习\.pdf/);
    assert.doesNotMatch(get('lab-list').textContent, /退回重交/);
    tab(get, 'all');
    assert.equal(get('lab-list').children.length, 1);
    assert.doesNotMatch(get('lab-list').textContent, /原始数据\.xlsx/);
    switchKind(get, 'report');
    assert.equal(control(get, 'labTab', 'all').getAttribute('aria-pressed'), 'true');
    assert.match(get('lab-list').textContent, /原始数据\.xlsx/);
    assert.equal(requests.length, queryCount);

    upload(get).click();
    assert.match(get('lab-upload-title').textContent, /实验报告/);
    assert.match(get('lab-upload-context').textContent, /大学物理实验/);
    assert.match(get('lab-upload-context').textContent, /示波器的使用/);
    assert.match(get('lab-upload-old-report').textContent, /报告\.pdf/);
    assert.match(get('lab-upload-old-attachment').textContent, /原始数据\.xlsx/);
    assert.match(get('lab-upload-existing-hint').textContent, /备份/);
    const pdf = pdfFile('修订版.pdf');
    await get('lab-file').listeners.change({ target: { files: [pdf], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    const payload = requests.find(r => r.url === '/api/lab/upload').options.body.fields;
    assert.deepEqual(payload, {
        semester: '2026-1', mode: '2', course: 'A+B', item_id: '17', task_key: 'project-17',
        task_title: '示波器的使用', kind: 'report', file: pdf,
    });
});

test('unknown is not unsubmitted and missing report entry does not inflate the report total', async () => {
    const project = { id: '3', task_key: 'project-3', pre: false, report: true,
        cells: ['4', '实验楼 102', '应变测量', '陈老师', '实验报告'] };
    const reports = {
        pre: { status: 'unknown', label: '实验站未提供查看入口', status_read: false },
        report: { status: 'unknown', label: '状态读取失败，请刷新重试', status_read: false },
    };
    const { get } = labPage([], {
        '/api/lab/query': { success: true, data: projectListing([project]) },
        [projectStatuses]: { success: true, data: projectListing([{ ...project, reports }]) },
    });
    await get('lab-query').click();
    assert.doesNotMatch(get('lab-list').textContent, /未提交/);
    assert.equal(upload(get).disabled, false);
    assert.equal(control(get, 'labVerify', 'report').disabled, false);
    tab(get, 'all');
    assert.equal(get('lab-list').children.length, 1);
    assert.equal(findNode(get('lab-list'), el => el.dataset?.labUpload === 'pre'), undefined);
    assert.equal(get('lab-kind-pre').disabled, true);
    control(get, 'labDetail', 'report').click();
    const detail = get('lab-info-content').textContent;
    assert.match(detail, /实验楼 102/);
    assert.match(detail, /陈老师/);
    assert.match(detail, /未提供.*入口/);
});

test('row verification rechecks the matching task only without replacing other project reports', async () => {
    const projects = ['项目甲', '项目乙'].map((name, i) => ({
        id: String(i), task_key: 'k' + i, pre: false, report: true,
        cells: [String(i + 1), '实验楼', name, '林老师', '实验报告'],
        reports: { report: { status: 'unknown', label: '状态读取失败', status_read: false } },
    }));
    const checked = projects.map((project, i) => ({ ...project, reports: { report: {
        status: 'submitted', label: '待评阅', file_name: i ? '其他任务缓存.pdf' : '核实成功.pdf', status_read: true,
    } } }));
    const { get, requests } = labPage([], {
        '/api/lab/query': { success: true, data: projectListing(projects) },
        [projectStatuses]: { success: true, data: projectListing(projects) },
        [projectStatuses + '&task_key=k0']: { success: true, data: projectListing(checked) },
    });
    await get('lab-query').click();
    await control(get, 'labVerify', 'report').click();
    assert.equal(requests.filter(r => r.url === projectStatuses + '&task_key=k0').length, 1);
    assert.equal(requests.filter(r => r.url === '/api/lab/upload').length, 0);
    tab(get, 'all');
    assert.match(get('lab-list').textContent, /核实成功\.pdf/);
    assert.doesNotMatch(get('lab-list').textContent, /其他任务缓存\.pdf/);
    assert.equal(control(get, 'labVerify', 'report').disabled, false);
});

test('returning to the page cannot replace a newer site rejection with an old background success', async () => {
    const item = { id: '7', task_key: 'lab-7', report: true, cells: ['8', '实验楼', '电桥测量'] };
    const oldTask = {
        task_id: 'z'.repeat(32), semester: '2026-1', mode: '2', course: 'A+B', item_id: '7',
        task_key: 'lab-7', kind: 'report', status: 'succeeded',
        report_status: { status: 'submitted', label: '待评阅', file_name: '旧报告.pdf', status_read: true },
    };
    const latest = { status: 'returned', label: '已退回', file_name: '退回的报告.pdf', status_read: true };
    const { get, triggerVisibility, requests } = labPage([], {
        '/api/lab/query': { success: true, data: projectListing([item]) },
        '/api/lab/upload-tasks': { success: true, data: { tasks: [oldTask], has_active: false } },
        [projectStatuses]: { success: true, data: projectListing([{ ...item, reports: { report: latest } }]) },
    });
    await get('lab-query').click();
    assert.match(get('lab-list').textContent, /已退回/);
    triggerVisibility('hidden');
    triggerVisibility('visible');
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(requests.filter(r => r.url === '/api/lab/upload-tasks').length, 2);
    assert.match(get('lab-list').textContent, /已退回/);
    assert.match(get('lab-list').textContent, /退回的报告\.pdf/);
    assert.doesNotMatch(get('lab-list').textContent, /待评阅/);
    assert.equal(control(get, 'labTab', 'todo').getAttribute('aria-pressed'), 'true');
});

test('switching students closes report details and removes the previous listing and filenames', async () => {
    const item = { id: '4', report: true, cells: ['5', '实验楼', '学生甲的实验'],
        reports: { report: { status: 'submitted', label: '待评阅', file_name: '学生甲的报告.pdf' } } };
    const { load, get, setUsername } = labPage([], {
        '/api/lab/status': { success: true, student_id: 'student-a', password_bound: true,
            logged_in: true, data: projectListing([item]) },
    });
    await load();
    control(get, 'labDetail', 'report').click();
    assert.equal(get('lab-info-modal').classList.contains('active'), true);
    assert.match(get('lab-info-content').textContent, /学生甲的报告\.pdf/);
    setUsername('student-b');
    assert.equal(get('lab-info-modal').classList.contains('active'), false);
    assert.equal(get('lab-results').hidden, true);
    assert.equal(get('lab-list').children.length, 0);
    assert.doesNotMatch(get('lab-info-content').textContent, /学生甲/);
});

const wordPath = '/api/lab/word-conversions';
const wordJob = wordPath + '/first-job';
const queued = { __httpStatus: 202, success: true, task_id: 'first-job', status: 'queued' };
const wordReady = () => new Response('%PDF-1.7\n converted', { headers: { 'Content-Type': 'application/pdf' } });
const afterStart = () => new Promise(resolve => setImmediate(resolve));
const select = (get, ...files) => get('lab-file').listeners.change({ target: { files, value: '' } });
const confirmUpload = get => get('lab-upload-form').listeners.submit({ submitter: get('lab-upload-submit'), preventDefault() {} });

for (const filename of ['实验报告.docx', '实验报告.DOC']) {
    test(`${filename} waits for the server PDF, then submits the preview only on confirmation`, async () => {
        let reads = 0;
        const { get, requests, flushTimers, timers, previews } = labPage(undefined, {
            [wordPath]: queued,
            [wordJob]: () => ++reads === 1 ? { ...queued, status: 'converting' } : wordReady(),
        });
        await get('lab-query').listeners.click();
        switchKind(get, 'pre');
        upload(get, 'pre').click();
        const original = new File(['offline'], filename);
        const preparing = select(get, original);
        assert.match(get('lab-file-preparing').textContent, /上传/);
        assert.match(get('lab-file-preparing').textContent, /自动转换.*不会自动提交/);
        await afterStart();
        assert.match(get('lab-file-preparing').textContent, /排队/);
        const post = requests.find(request => request.url === wordPath).options;
        assert.equal(post.method, 'POST');
        assert.equal(post.body.fields.file, original);
        assert.deepEqual(Object.keys(post.body.fields), ['file']);
        await flushTimers(2000);
        assert.match(get('lab-file-preparing').textContent, /转换/);
        assert.ok(get('lab-upload-submit').disabled);
        await get('lab-upload-form').listeners.submit({ preventDefault() {} });
        await flushTimers(2000);
        await preparing;
        assert.equal(timers.size, 0);
        assert.equal(get('lab-file-error').textContent, '');
        assert.match(get('lab-file-preparing').textContent, /预览.*字体.*分页/);
        assert.equal(get('lab-file-name').textContent, '实验报告.pdf');
        assert.equal(get('lab-report-preview-open').hidden, false);
        assert.equal(get('lab-upload-submit').disabled, true);
        assert.equal(get('lab-upload-submit').hidden, true);
        assert.equal(get('lab-upload-preview').hidden, false);
        await confirmUpload(get);
        assert.equal(requests.some(request => request.url === '/api/lab/upload'), false);
        const conversion = requests.filter(request => request.url.startsWith(wordPath));
        assert.ok(conversion.every(({ options }) => options.headers['X-Device-ID'] === 'device'));
        assert.equal(conversion.at(-1).options.method, 'DELETE');
        const preview = await (await fetch(get('lab-report-preview-open').href)).text();
        get('lab-upload-preview').click();
        assert.deepEqual(previews, [get('lab-report-preview-open').href]);
        assert.equal(get('lab-upload-submit').disabled, false);
        assert.equal(get('lab-upload-submit').hidden, false);
        assert.match(get('lab-upload-submit').textContent, /已预览.*确认提交/);
        await get('lab-upload-form').listeners.submit({ preventDefault() {} });
        assert.equal(requests.some(request => request.url === '/api/lab/upload'), false);
        await confirmUpload(get);
        const report = requests.find(request => request.url === '/api/lab/upload').options.body.fields;
        assert.equal(report.kind, 'pre');
        assert.equal(report.file.name, '实验报告.pdf');
        assert.equal(report.file.type, 'application/pdf');
        assert.equal(await report.file.text(), preview);
        assert.equal(preview, await wordReady().text());
    });
}

test('Word validation and conversion errors keep the attachment and allow reselection', async () => {
    const item = { id: '0', cells: ['1', '课程甲'], report: true, reports: { report: { supports_attachment: true } } };
    const replies = { [wordPath]: queued, [wordJob]: { __httpStatus: 400, success: false, message: '文档已加密' } };
    const { get, requests, flushTimers } = labPage([item], replies);
    await get('lab-query').listeners.click();
    upload(get).click();
    get('lab-attachment').listeners.change({ target: { files: [new File(['raw'], '原始数据.txt')] } });
    await select(get, { name: 'large.docx', size: 20 * 1024 * 1024 + 1 });
    assert.match(get('lab-file-error').textContent, /20 MB/);
    const word = new File(['word'], 'data.doc');
    await select(get, word, pdfFile());
    assert.match(get('lab-file-error').textContent, /一份 Word/);
    assert.equal(requests.some(request => request.url === wordPath), false);
    const conversion = select(get, word);
    await afterStart();
    await flushTimers(2000);
    await conversion;
    assert.equal(get('lab-file-error').textContent, '文档已加密');
    assert.ok(get('lab-upload-submit').disabled);
    assert.equal(get('lab-attachment-name').textContent, '原始数据.txt');
    await select(get, pdfFile());
    assert.equal(get('lab-upload-submit').disabled, false);
    assert.equal(get('lab-file-preparing').textContent, '');
});

test('replacing a Word document, closing the dialog or resetting the account aborts and removes the task', async () => {
    for (const action of ['replace', 'cancel', 'reset']) {
        const { get, requests, resetLabState, timers } = labPage(undefined, { [wordPath]: queued });
        await get('lab-query').listeners.click();
        upload(get).click();
        const preparing = select(get, new File(['word'], 'trial.docx'));
        await afterStart();
        if (action === 'replace') await select(get, pdfFile('replacement.pdf'));
        if (action === 'cancel') get('lab-upload-cancel').click();
        if (action === 'reset') resetLabState();
        await preparing;
        assert.equal(timers.size, 0);
        assert.equal(requests.find(request => request.url === wordJob).options.method, 'DELETE');
        assert.equal(requests.some(request => request.url === '/api/lab/upload'), false);
        assert.equal(get('lab-file-name').textContent, action === 'replace' ? 'replacement.pdf' : '');
    }
});

test('Word replacement waits for an in-flight POST and its DELETE before requesting the new conversion', async () => {
    let acknowledge, release;
    const accepted = new Promise(resolve => { acknowledge = resolve; });
    const deleted = new Promise(resolve => { release = resolve; });
    const { get, requests, timers, flushTimers } = labPage(undefined, {
        [wordPath]: options => options.body.fields.file.name === '旧.doc'
            ? accepted : { ...queued, task_id: 'second-job' },
        [wordJob]: () => deleted,
        [wordPath + '/second-job']: wordReady,
    });
    await get('lab-query').listeners.click();
    upload(get).click();
    const first = select(get, new File(['original'], '旧.doc'));
    const second = select(get, new File(['replacement'], '新.docx'));
    const conversions = () => requests.filter(({ url }) => url === wordPath);
    assert.match(get('lab-file-preparing').textContent, /取消上/);
    assert.equal(conversions().length, 1);
    assert.equal(conversions()[0].options.signal.aborted, false);
    acknowledge(queued);
    await first;
    assert.equal(requests.at(-1).url, wordJob);
    assert.equal(requests.at(-1).options.method, 'DELETE');
    assert.equal(conversions().length, 1);
    release({ success: true });
    await afterStart();
    assert.equal(conversions().length, 2);
    await flushTimers(2000);
    await second;
    assert.equal(timers.size, 0);
    assert.equal(get('lab-file-name').textContent, '新.pdf');
    assert.equal(get('lab-file-error').textContent, '');
    assert.equal(requests.some(request => request.url === '/api/lab/upload'), false);
});

test('a queue rejection, malformed PDF or timed-out conversion never unlocks submission', async () => {
    let attempt = 0;
    const { get, requests, timers, flushTimers } = labPage(undefined, {
        [wordPath]: () => ++attempt === 1
            ? { __httpStatus: 429, success: false, message: '队列已满，请稍后重试' } : queued,
        [wordJob]: () => new Response('not PDF', { headers: { 'Content-Type': 'application/pdf' } }),
    });
    await get('lab-query').listeners.click();
    upload(get).click();
    const word = new File(['word'], 'report.docx');
    await select(get, word);
    assert.match(get('lab-file-error').textContent, /队列已满/);
    let preparing = select(get, word);
    await afterStart();
    await flushTimers(2000);
    await preparing;
    assert.match(get('lab-file-error').textContent, /无法读取转换后/);
    preparing = select(get, word);
    await afterStart();
    await flushTimers();
    await preparing;
    assert.match(get('lab-file-error').textContent, /超时/);
    assert.equal(timers.size, 0);
    assert.ok(get('lab-upload-submit').disabled);
    assert.ok(get('lab-report-preview-open').hidden);
    assert.equal(requests.some(request => request.url === '/api/lab/upload'), false);
});

test('PDF gets an optional preview link and still uploads to the selected report', async () => {
    const { get, requests } = labPage();
    await get('lab-query').listeners.click();
    upload(get).click();
    await get('lab-file').listeners.change({ target: {
        files: [{ name: 'report.docx', size: 1024 }], value: 'report.docx',
    } });
    const pdf = pdfFile();
    await get('lab-file').listeners.change({ target: { files: [pdf], value: 'report.pdf' } });

    assert.equal(get('lab-report-preview-open').hidden, false);
    assert.match(get('lab-report-preview-open').href, /^blob:/);
    assert.equal(get('lab-preview-pdf').src, undefined);
    assert.equal(requests.filter(request => request.url === '/api/lab/upload').length, 0);
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    const uploads = requests.filter(request => request.url === '/api/lab/upload');
    assert.equal(uploads.length, 1);
    assert.equal(uploads[0].options.body.fields.item_id, '0');
    assert.equal(uploads[0].options.body.fields.kind, 'report');
    assert.equal(uploads[0].options.body.fields.file, pdf);
});

test('multiple images wait for conversion, link the prepared file and upload only the confirmed PDF', async () => {
    const files = [new File(['a'], 'b.png'), new File(['b'], 'a.jpg')];
    const pdf = pdfFile('b-合并.pdf');
    let finish;
    const { get, requests, previews } = labPage(undefined, {}, selected => {
        assert.deepEqual([...selected], files);
        return new Promise(resolve => { finish = resolve; });
    });
    await get('lab-query').listeners.click();
    upload(get).click();
    const change = get('lab-file').listeners.change({ target: { files, value: '' } });
    const submit = () => get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(get('lab-upload-submit').disabled, true);
    assert.match(get('lab-file-preparing').textContent, /生成 PDF/);
    assert.match(get('lab-file-preparing').textContent, /不会自动提交/);
    await submit();
    assert.equal(requests.some(request => request.url === '/api/lab/upload'), false);
    finish({ file: pdf, compressed: true });
    await change;
    assert.equal(get('lab-report-preview-open').hidden, false);
    assert.match(get('lab-report-preview-open').href, /^blob:/);
    assert.equal(get('lab-preview-image').src, undefined);
    assert.match(get('lab-file-size').textContent, /已自动压缩/);
    assert.equal(requests.some(request => request.url === '/api/lab/upload'), false);
    await submit();
    await confirmUpload(get);
    assert.equal(get('lab-upload-submit').disabled, true);
    assert.equal(requests.some(request => request.url === '/api/lab/upload'), false);
    get('lab-report-preview-open').click();
    assert.deepEqual(previews, [get('lab-report-preview-open').href]);
    assert.equal(requests.some(request => request.url === '/api/lab/upload'), false);
    await confirmUpload(get);
    assert.equal(requests.find(request => request.url === '/api/lab/upload').options.body.fields.file, pdf);
});

test('a blocked tab cannot unlock confirmation, and replacing the report resets only its preview', async () => {
    const item = { id: '0', cells: ['1', '课程甲'], report: true, reports: { report: { supports_attachment: true } } };
    const { get, requests, win, previews } = labPage([item], {}, async () => ({ file: pdfFile() }));
    await get('lab-query').listeners.click();
    upload(get).click();
    const attachment = new File(['data'], '测量记录.xlsx');
    get('lab-attachment').listeners.change({ target: { files: [attachment] } });
    const image = new File(['image'], '测量.png');
    await select(get, image);
    const open = win.open;
    win.open = () => null;
    get('lab-upload-preview').click();
    assert.match(get('lab-upload-status').textContent, /预览未打开/);
    assert.ok(get('lab-upload-submit').disabled);
    await confirmUpload(get);
    win.open = open;
    get('lab-upload-preview').click();
    assert.equal(get('lab-upload-submit').disabled, false);
    assert.equal(get('lab-upload-status').textContent, '');
    await select(get, image);
    assert.notEqual(get('lab-report-preview-open').href, previews[0]);
    assert.ok(get('lab-upload-submit').disabled);
    assert.equal(get('lab-attachment-name').textContent, attachment.name);
    await confirmUpload(get);
    get('lab-upload-preview').click();
    assert.equal(previews.length, 2);
    get('lab-upload-cancel').click();
    await confirmUpload(get);
    assert.equal(requests.some(request => request.url === '/api/lab/upload'), false);
    assert.equal(get('lab-report-preview-open').hidden, true);
});

test('replacing images while they convert prevents their late result from changing the report', async () => {
    let finish, signal;
    const { get, requests } = labPage(undefined, {}, (_files, _maxBytes, preparation) => {
        signal = preparation.signal;
        return new Promise(resolve => { finish = resolve; });
    });
    await get('lab-query').listeners.click();
    upload(get).click();
    const select = (...files) => get('lab-file').listeners.change({ target: { files, value: '' } });
    const first = select(new File(['a'], 'first.jpg'));
    const replacement = pdfFile('replacement.pdf');
    await select(replacement);
    assert.equal(signal.aborted, true);
    finish({ file: pdfFile('outdated.pdf') });
    await first;
    assert.equal(get('lab-file-name').textContent, replacement.name);
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(requests.find(request => request.url === '/api/lab/upload').options.body.fields.file, replacement);
});

test('attachment rejection preserves the selected report for a corrected submission', async () => {
    const item = { id: '0', cells: ['1', '课程甲'], report: true,
        reports: { report: { supports_attachment: true, attachment_name: '旧附件 <原件>.zip' } } };
    const { get, requests } = labPage([item], {
        '/api/lab/upload': { success: false, field: 'attachment', message: '附件无效' },
    });
    await get('lab-query').listeners.click();
    upload(get).click();
    assert.equal(get('lab-attachment-slot').hidden, false);
    const report = pdfFile();
    const attachment = { name: 'data.zip', size: 50 };
    await get('lab-file').listeners.change({ target: { files: [report], value: '' } });
    get('lab-attachment').listeners.change({ target: { files: [attachment], value: '' } });
    assert.equal(get('lab-upload-submit').textContent, '确认提交报告与附件');
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(requests.find(r => r.url === '/api/lab/upload').options.body.fields.attachment, attachment);
    assert.equal(get('lab-attachment-error').textContent, '附件无效');
    assert.equal(get('lab-file-name').textContent, report.name);
    assert.equal(get('lab-attachment-selection').hidden, true);
    assert.equal(get('lab-upload-submit').disabled, false);
});

test('network failure keeps the task locked and reports both upload stages without retrying', async () => {
    const { get, requests, uploadStages } = labPage(undefined, { '/api/lab/upload': 'network-error' });
    await get('lab-query').listeners.click();
    upload(get).click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    const submit = () => get('lab-upload-form').listeners.submit({ preventDefault() {} });
    await submit();
    assert.deepEqual(uploadStages, ['正在上传文件 50%…', '文件已送达服务器，正在提交至实验站…']);
    assert.match(get('lab-message').textContent, /勿重复提交/);
    assertNeedsVerification(get);
    await submit();
    assert.equal(requests.filter(r => r.url === '/api/lab/upload').length, 1);
});

test('proxy request size rejection keeps both files and allows correction', async () => {
    const item = { id: '0', cells: ['1', '课程甲'], report: true,
        reports: { report: { supports_attachment: true, status_read: true } } };
    const { get } = labPage([item], { '/api/lab/upload': 'proxy-413' });
    await get('lab-query').listeners.click();
    upload(get).click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    get('lab-attachment').listeners.change({ target: { files: [{ name: 'data.zip', size: 50 }], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.match(get('lab-upload-status').textContent, /服务器大小限制/);
    assert.equal(get('lab-file-name').textContent, 'report.pdf');
    assert.equal(get('lab-attachment-name').textContent, 'data.zip');
    assert.equal(get('lab-upload-submit').disabled, false);
});

 test('successful query hides login while keeping results available', async () => {
    const { get } = labPage();
    await get('lab-query').listeners.click();
    assert.equal(get('lab-connection').hidden, true);
    assert.equal(get('lab-results').hidden, false);
 });
 test('reentry restores server session and expired operations restore login', async () => {
    const replies = {};
    const { get, load } = labPage([], replies);
    replies['/api/lab/status'] = {success:true, password_bound:true, logged_in:true, data:{items:[],semesters:[],mode:'按课程'}};
    await load();
    assert.equal(get('lab-connection').hidden, true);
    replies['/api/lab/experiments?semester=old&mode=' + encodeURIComponent('按课程')] = {success:false,code:'LAB_SESSION_EXPIRED',message:'请重新登录'};
    await get('lab-semester').listeners.change({target:{value:'old'}});
    assert.equal(get('lab-connection').hidden, false);
    assert.equal(get('lab-results').hidden, true);
 });
 test('saved password triggers a real login before expired session tasks are rendered', async () => {
    const { get, load, requests } = labPage([], {'/api/lab/status':{success:true,password_bound:true,logged_in:false}});
    await load();
    assert.equal(get('lab-connection').hidden, true);
    assert.equal(get('lab-results').hidden, false);
    const query = requests.find(r => r.url === '/api/lab/query');
    assert.equal(query.options.method, 'POST');
    assert.deepEqual(JSON.parse(query.options.body), {});
 });

test('report status reads show the existing filename and pending review without hiding original fields', async () => {
    const items = [{ id: '0', task_key: 'course-a', cells: ['1', '课程甲', '原始状态'], pre: true, report: true }];
    const { get, requests } = labPage(items, {
        ['/api/lab/submission-status?semester=2026-2027-1-1&mode=' + encodeURIComponent('按课程')]: { success: true, data: {
            semester: '2026-2027-1-1', mode: '按课程', modes: [{ value: '按课程', label: '按课程' }, { value: '按实验项目', label: '按实验项目' }], headers: ['编号', '课程', '状态'],
            semesters: [{ value: '2026-2027-1-1', label: '秋' }],
            items: [{ ...items[0], reports: {
                pre: { status: 'unknown', label: '未见已上传文件', file_name: '' },
                report: { status: 'submitted', label: '待评阅', file_name: '已交报告.pdf' },
            } }],
        } },
    });
    await get('lab-query').listeners.click();
    assertCanResubmit(get);
    assert.match(get('lab-list').textContent, /待评阅/);
    assert.match(get('lab-list').textContent, /已交报告\.pdf/);
    control(get, 'labDetail', 'report').click();
    assert.match(get('lab-info-content').textContent, /状态[：:]?原始状态/);
    assert.equal(requests.filter(r => r.url.includes('submission-status')).length, 1);
});

test('PDF request carries the original task identity and renders the refreshed submission state', async () => {
    const items = [{ id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true }];
    const { get, requests } = labPage(items, {
        '/api/lab/upload': { success: true, message: '文件已发送，请核对状态', data: { listing: {
            semester: '2026-2027-1-1', mode: '按课程', modes: [{ value: '按课程', label: '按课程' }, { value: '按实验项目', label: '按实验项目' }], semesters: [],
            items: [{ ...items[0], reports: { report: { status: 'submitted', label: '待评阅', file_name: '报告.pdf' } } }],
        } } },
    });
    await get('lab-query').listeners.click();
    upload(get).click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    const request = requests.find(r => r.url === '/api/lab/upload');
    assert.equal(request.options.body.fields.task_key, 'course-a');
    assert.equal(request.options.body.fields.semester, '2026-2027-1-1');
    assertCanResubmit(get);
});

test('an aborted previous mount cannot unlock controls while the new mount is still loading', async () => {
    let resolveStatus;
    const response = new Promise(resolve => { resolveStatus = resolve; });
    const { get, load, remount } = labPage([], { '/api/lab/status': () => response });
    const oldLoad = load();
    const newLoad = remount();
    await oldLoad;
    assert.equal(get('lab-query').disabled, true);
    assert.equal(get('lab-semester').disabled, true);
    resolveStatus({ success: true, password_bound: false, logged_in: false });
    await newLoad;
    assert.equal(get('lab-query').disabled, false);
});

test('refreshed web upload keeps retry button enabled without error styling', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true };
    const refreshedListing = {
        semester: '2026-2027-1-1', mode: '按课程',
        modes: [{ value: '按课程', label: '按课程' }],
        semesters: [{ value: '2026-2027-1-1', label: '秋' }],
        items: [{ ...item, reports: { report: { status: 'submitted', label: '待评阅', file_name: '报告.pdf', status_read: true } } }],
    };
    const { get } = labPage([item], {
        ['/api/lab/submission-status?semester=2026-2027-1-1&mode=' + encodeURIComponent('按课程')]: { success: true, data: refreshedListing },
        '/api/lab/upload': {
            success: true,
            message: '文件已发送并已刷新状态，请核对下方文件名与原站状态',
            data: { confirmed: true, status_refreshed: true, listing: refreshedListing },
        },
    });
    await get('lab-query').listeners.click();
    assertCanResubmit(get);
    upload(get).click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(get('lab-message').textContent, '文件已发送并已刷新状态，请核对下方文件名与原站状态');
    tab(get, 'submitted');
    assert.equal(get('lab-message').classList.contains('lab-error'), false);
    assert.equal(upload(get).disabled, false);
});

test('readable synchronous upload response is still locked without confirmation', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true, reports: {
        report: { status: 'submitted', label: '待评阅', file_name: '旧.pdf', status_read: true },
    } };
    const { get } = labPage([item], {
        '/api/lab/upload': {
            success: true, message: '请核对原站，勿重复提交',
            data: { confirmed: false, status_refreshed: true },
        },
    });
    await get('lab-query').click();
    tab(get, 'submitted');
    upload(get).click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()] } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(get('lab-message').classList.contains('lab-error'), true);
    tab(get, 'todo');
    assertNeedsVerification(get);
    await get('lab-query').click();
    assertNeedsVerification(get);
    await get('lab-refresh').click();
    assertCanResubmit(get);
});

test('unbinding or switching students clears previous unverified upload locks', async () => {
    let studentId = '2026001';
    const item = { id: '0', cells: ['1', '课程甲'], pre: true, report: true };
    const replies = {
        '/api/lab/status': () => ({ success: true, student_id: studentId, password_bound: false, logged_in: false }),
        '/api/lab/upload': 'network-error',
        '/api/lab/credential': { success: true, message: '已解除实验站密码绑定' },
    };
    const { get, load } = labPage([item], replies);
    await load();
    await get('lab-query').listeners.click();
    upload(get).click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assertNeedsVerification(get);

    studentId = '2026002';
    await load();
    await get('lab-query').listeners.click();
    assert.equal(upload(get).disabled, false);

    upload(get).click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assertNeedsVerification(get);

    await get('lab-unbind').listeners.click();
    await get('lab-query').listeners.click();
    assert.equal(upload(get).disabled, false);
});

test('unread status guides user to refresh when attachment support is unverified', async () => {
    const item = { id: '0', cells: ['1', '课程甲'], report: true,
        reports: { report: { supports_attachment: false, status_read: false } } };
    const { get } = labPage([item]);
    await get('lab-query').listeners.click();
    upload(get).click();
    assert.equal(get('lab-attachment-slot').hidden, true);
    assert.equal(get('lab-upload-existing-hint').hidden, false);
    assert.match(get('lab-upload-existing-hint').textContent, /刷新任务与状态/);
});

test('async accepted upload unlocks leaving, polls to completion and avoids middot', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true };
    const queuedTask = {
        task_id: 'a'.repeat(32), semester: '2026-2027-1-1', mode: '按课程', course: null,
        item_id: '0', task_key: 'course-a', task_title: '课程甲', kind: 'report',
        report_filename: 'report.pdf', attachment_filename: '', status: 'queued',
        active: true, can_leave: true,
        message: '文件已传至服务器，正在后台提交至教务，现在可以离开页面',
        error_code: '', error_detail: '', report_status: null,
    };
    const succeededTask = {
        ...queuedTask, status: 'succeeded', active: false, can_leave: false,
        message: '已提交至教务并刷新状态',
        report_status: { status: 'submitted', label: '待评阅', file_name: 'report.pdf', status_read: true },
    };
    let pollStage = 'none';
    const replies = {
        '/api/lab/upload': {
            success: true, accepted: true,
            message: queuedTask.message,
            data: { task: queuedTask },
        },
        '/api/lab/upload-tasks': () => ({
            success: true,
            data: {
                tasks: pollStage === 'done' ? [succeededTask] : (pollStage === 'queued' ? [queuedTask] : []),
                has_active: pollStage === 'queued',
            },
        }),
    };
    const { get, timers, flushTimers } = labPage([item], replies);
    await get('lab-query').listeners.click();
    upload(get).click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });

    assert.equal(get('lab-message').textContent, '文件已传至服务器，正在后台提交至教务，现在可以离开页面');
    assert.equal(get('lab-message').classList.contains('lab-error'), false);
    assertSubmitting(get);
    assert.equal(get('lab-info-modal').classList.contains('active'), false);
    assert.equal(get('lab-history-bar').hidden, false);
    assert.match(get('lab-history-summary').textContent, /1/);
    get('lab-history-open').click();
    assert.equal(get('lab-bg-tasks').hidden, false);
    assert.match(get('lab-bg-tasks-list').textContent, /report\.pdf/);
    get('lab-info-close').click();
    assert.equal(timers.size, 1);
    const cardTextsUploading = get('lab-list').textContent;
    assert.equal(cardTextsUploading.includes('·'), false);
    assert.match(cardTextsUploading, /现在可以离开页面/);

    pollStage = 'done';
    await flushTimers();
    assert.equal(timers.size, 0);
    assert.match(get('lab-message').textContent, /已后台提交至教务/);
    assertCanResubmit(get);
    assert.match(get('lab-list').textContent, /后台提交成功/);
});

test('background failure surfaces reason on reentry and allows retrying upload', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true };
    const failedTask = {
        task_id: 'b'.repeat(32), semester: '2026-2027-1-1', mode: '按课程', course: null,
        item_id: '0', task_key: 'course-a', task_title: '课程甲', kind: 'report',
        report_filename: 'report.pdf', attachment_filename: '', status: 'failed',
        active: false, can_leave: false,
        message: '实验站登录已过期，后台提交失败',
        error_code: 'LAB_SESSION_EXPIRED',
        error_detail: '实验站登录已过期，请重新登录实验站后再提交',
        report_status: null,
    };
    const replies = {
        '/api/lab/status': { success: true, student_id: '2026001', password_bound: false, logged_in: true, data: {
            semester: '2026-2027-1-1', mode: '按课程',
            modes: [{ value: '按课程', label: '按课程' }],
            semesters: [{ value: '2026-2027-1-1', label: '2026-2027学年秋' }],
            headers: ['编号', '课程'], items: [item],
        } },
        '/api/lab/upload-tasks': { success: true, data: { tasks: [failedTask], has_active: false } },
    };
    const { get, load } = labPage([item], replies);
    await load();
    const cardTexts = get('lab-list').textContent;
    assert.match(cardTexts, /实验报告后台提交失败/);
    assert.match(cardTexts, /请重新登录实验站后再提交/);
    assert.equal(upload(get).disabled, false);
});

test('409 in-progress response syncs active background task without scary error', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true };
    const activeTask = {
        task_id: 'c'.repeat(32), semester: '2026-2027-1-1', mode: '按课程', course: null,
        item_id: '0', task_key: 'course-a', task_title: '课程甲', kind: 'report',
        report_filename: 'report.pdf', attachment_filename: '', status: 'uploading',
        active: true, can_leave: true,
        message: '正在后台提交至教务，现在可以离开页面',
        error_code: '', error_detail: '', report_status: null,
    };
    const { get, timers } = labPage([item], {
        '/api/lab/upload': {
            httpStatus: 409, success: false, code: 'LAB_UPLOAD_IN_PROGRESS',
            message: '该报告正在后台提交中，无需重复上传',
            data: { task: activeTask },
        },
    });
    await get('lab-query').listeners.click();
    upload(get).click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(get('lab-message').textContent, '该报告正在后台提交中，无需重复上传');
    assertSubmitting(get);
    assert.equal(timers.size, 1);
});

test('P1-3: switching to non-member student whose status fails never leaks previous account background tasks', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true };
    const secretTask = {
        task_id: 'd'.repeat(32), semester: '2026-2027-1-1', mode: '按课程', course: null,
        item_id: '0', task_key: 'course-a', task_title: '学生A的机密量子实验', kind: 'report',
        report_filename: '学生A私人报告.pdf', attachment_filename: '学生A数据.zip', status: 'failed',
        active: false, can_leave: false,
        message: '实验站拒绝', error_code: 'LAB_UPLOAD_FAILED', error_detail: '实验站拒绝',
        report_status: null,
    };
    let statusReply = { success: true, student_id: '2026001', password_bound: false, logged_in: false };
    const replies = {
        '/api/lab/status': () => statusReply,
        '/api/lab/upload-tasks': () => ({ success: true, data: { tasks: [secretTask], has_active: false } }),
    };
    const { get, load, remount, setUsername } = labPage([item], replies);
    const openHistory = () => {
        assert.equal(get('lab-history-bar').hidden, false);
        get('lab-history-open').click();
        assert.equal(get('lab-bg-tasks').hidden, false);
        assert.match(get('lab-bg-tasks-list').textContent, /学生A的机密量子实验/);
    };
    const assertNoHistory = () => {
        assert.equal(get('lab-history-bar').hidden, true);
        assert.equal(get('lab-bg-tasks').hidden, true);
        assert.doesNotMatch(get('lab-bg-tasks-list').textContent, /学生A/);
    };
    await load();
    openHistory();

    // 模拟 SPA 退出或切账号后重挂实验页（新账号非会员导致 /api/lab/status 返回 success:false）
    statusReply = { success: false, message: '此功能需要基础会员，请前往会员购买页面开通' };
    await remount();
    assertNoHistory();

    // 即使不卸载实验页，直接切换登录态 currentUsername 也应立即清空旧账号任务缓存
    statusReply = { success: true, student_id: '2026001', password_bound: false, logged_in: false };
    await remount();
    openHistory();
    setUsername('2026002');
    assertNoHistory();
});

test('P2-1: transient 5xx during background poll keeps polling until task succeeds', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true };
    const queuedTask = {
        task_id: 'e'.repeat(32), semester: '2026-2027-1-1', mode: '按课程', course: null,
        item_id: '0', task_key: 'course-a', task_title: '课程甲', kind: 'report',
        report_filename: 'report.pdf', attachment_filename: '', status: 'queued',
        active: true, can_leave: true,
        message: '文件已传至服务器，正在后台提交至教务，现在可以离开页面',
        error_code: '', error_detail: '', report_status: null,
    };
    const succeededTask = {
        ...queuedTask, status: 'succeeded', active: false, can_leave: false,
        message: '已提交至教务并刷新状态',
        report_status: { status: 'submitted', label: '待评阅', file_name: 'report.pdf', status_read: true },
    };
    let pollStep = 0;
    const { get, timers, flushTimers } = labPage([item], {
        '/api/lab/upload': { success: true, accepted: true, message: queuedTask.message, data: { task: queuedTask } },
        '/api/lab/upload-tasks': () => {
            pollStep += 1;
            if (pollStep === 1) return { success: true, data: { tasks: [], has_active: false } };
            if (pollStep === 2) return { __httpStatus: 503, success: false, message: 'temporary unavailable' };
            return { success: true, data: { tasks: [succeededTask], has_active: false } };
        },
    });
    await get('lab-query').listeners.click();
    upload(get).click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(timers.size, 1);

    // 第一次轮询遇到 503，仍应保留下次轮询定时器
    await flushTimers();
    assert.equal(timers.size, 1);

    // 下一次轮询恢复 200 并返回成功态
    await flushTimers();
    assert.equal(timers.size, 0);
    assertCanResubmit(get);
});

test('reentry cannot clear an uncertain upload with a readable stale report, manual verification never resends', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true };
    const unverifiedTask = {
        task_id: 'f'.repeat(32), semester: '2026-2027-1-1', mode: '按课程', course: null,
        item_id: '0', task_key: 'course-a', task_title: '课程甲', kind: 'report',
        report_filename: 'report.pdf', attachment_filename: '', status: 'unverified',
        active: false, can_leave: false,
        message: '未能确认文件上传结果', error_code: 'LAB_UPLOAD_UNVERIFIED',
        error_detail: '未能确认文件上传结果', report_status: { status_read: true, status: 'submitted', file_name: 'report.pdf' },
    };
    const listingWithReadStatus = {
        semester: '2026-2027-1-1', mode: '按课程',
        modes: [{ value: '按课程', label: '按课程' }],
        semesters: [{ value: '2026-2027-1-1', label: '2026-2027学年秋' }],
        headers: ['编号', '课程'],
        items: [{ ...item, reports: { report: { status: 'submitted', label: '待评阅', file_name: 'report.pdf', status_read: true } } }],
    };
    const statusUrl = '/api/lab/submission-status?semester=2026-2027-1-1&mode=' + encodeURIComponent('按课程');
    const { get, load, requests } = labPage([item], {
        '/api/lab/status': { success: true, student_id: '2026001', password_bound: false, logged_in: true, data: { ...listingWithReadStatus, items: [item] } },
        [statusUrl]: { success: true, data: listingWithReadStatus },
        [statusUrl + '&task_key=course-a']: { success: true, data: listingWithReadStatus },
        '/api/lab/upload-tasks': { success: true, data: { tasks: [unverifiedTask], has_active: false } },
        [`/api/lab/upload-tasks/${unverifiedTask.task_id}`]: { success: true, message: '已移除任务记录' },
    });
    await load();
    assertNeedsVerification(get);
    assert.ok(!requests.some(r => r.options?.method === 'DELETE'));
    const report = listingWithReadStatus.items[0].reports.report;
    report.status = 'unknown';
    await control(get, 'labVerify', 'report').click();
    assertNeedsVerification(get);
    assert.ok(!requests.some(r => r.options?.method === 'DELETE'));
    report.status = 'submitted';
    await control(get, 'labVerify', 'report').click();
    assert.ok(!requests.some(r => r.url === '/api/lab/upload'));
    tab(get, 'submitted');
    assert.equal(upload(get).disabled, false);
    assert.ok(requests.some(r => r.url === `/api/lab/upload-tasks/${unverifiedTask.task_id}` && r.options?.method === 'DELETE'));
});

test('a later read can resolve an unverified upload when the school shows a new PDF', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], report: true, reports: {
        report: { status: 'submitted', label: '待评阅', file_name: '学校重命名.pdf', status_read: true },
    } };
    const task = {
        task_id: 'e'.repeat(32), semester: '2026-2027-1-1', mode: '按课程', kind: 'report',
        task_key: item.task_key, status: 'unverified', report_filename: 'report.pdf',
        report_status: { status_read: true, status: 'submitted', file_name: '旧文件.pdf' },
    };
    const { get, requests } = labPage([item], {
        '/api/lab/upload-tasks': { success: true, data: { tasks: [task], has_active: false } },
    });
    await get('lab-query').click();
    assertCanResubmit(get);
    assert.ok(requests.some(r => r.url === '/api/lab/upload-tasks/' + task.task_id && r.options?.method === 'DELETE'));
    assert.ok(!requests.some(r => r.url === '/api/lab/upload'));
});

for (const duplicate of [false, true]) {
    test('automatic verification keeps the lock on ' + (duplicate ? 'duplicate task keys' : 'an empty previous form'), async () => {
        const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], report: true, reports: {
            report: { status: 'submitted', label: '待评阅', file_name: '旧文件.pdf', status_read: true },
        } };
        const items = [item];
        if (duplicate) items.push({ ...item, id: '1', cells: ['2', '课程乙'], reports: {
            report: { ...item.reports.report, file_name: '其他项目.pdf' },
        } });
        const task = {
            task_id: 'e'.repeat(32), semester: '2026-2027-1-1', mode: '按课程', kind: 'report',
            task_key: item.task_key, status: 'unverified', report_filename: '新文件.pdf',
            report_status: duplicate ? item.reports.report : { status_read: true, status: 'unknown', file_name: '' },
        };
        const { get, requests } = labPage(items, {
            '/api/lab/upload-tasks': { success: true, data: { tasks: [task], has_active: false } },
        });
        await get('lab-query').click();
        assert.ok(!requests.some(r => r.options?.method === 'DELETE'));
        assert.equal(control(get, 'labVerify', 'report').disabled, false);
        assert.equal(findNode(get('lab-list'), el => el.dataset?.labUpload === 'report'), undefined);
    });
}

test('P2-3 frontend: 409 without task payload triggers immediate background task sync and polling', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true };
    const activeTask = {
        task_id: '1'.repeat(32), semester: '2026-2027-1-1', mode: '按课程', course: null,
        item_id: '0', task_key: 'course-a', task_title: '课程甲', kind: 'report',
        report_filename: 'report.pdf', attachment_filename: '', status: 'uploading',
        active: true, can_leave: true,
        message: '正在后台提交至教务，现在可以离开页面',
        error_code: '', error_detail: '', report_status: null,
    };
    let tasksCall = 0;
    const { get, timers } = labPage([item], {
        '/api/lab/upload': {
            httpStatus: 409, success: false, code: 'LAB_UPLOAD_IN_PROGRESS',
            message: '该报告正在后台提交中，无需重复上传',
            data: { task: null },
        },
        '/api/lab/upload-tasks': () => {
            tasksCall += 1;
            if (tasksCall === 1) return { success: true, data: { tasks: [], has_active: false } };
            return { success: true, data: { tasks: [activeTask], has_active: true } };
        },
    });
    await get('lab-query').listeners.click();
    upload(get).click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    await new Promise(resolve => setImmediate(resolve));
    assertSubmitting(get);
    assert.equal(timers.size, 1);
});

test('P2-5: aborted poll from previous mount cannot clear pollingInFlight of new mount', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true };
    const activeTask = {
        task_id: '2'.repeat(32), semester: '2026-2027-1-1', mode: '按课程', course: null,
        item_id: '0', task_key: 'course-a', task_title: '课程甲', kind: 'report',
        report_filename: 'report.pdf', attachment_filename: '', status: 'uploading',
        active: true, can_leave: true,
        message: '正在后台提交至教务', error_code: '', error_detail: '', report_status: null,
    };
    let resolveFirst, resolveSecond;
    let callCount = 0;
    const { load, remount, requests, triggerVisibility } = labPage([item], {
        '/api/lab/status': { success: true, student_id: '2026001', password_bound: false, logged_in: true, data: {
            semester: '2026-2027-1-1', mode: '按课程',
            modes: [{ value: '按课程', label: '按课程' }],
            semesters: [{ value: '2026-2027-1-1', label: '2026-2027学年秋' }],
            headers: ['编号', '课程'], items: [item],
        } },
        '/api/lab/upload-tasks': () => {
            callCount += 1;
            if (callCount === 1) return new Promise(r => { resolveFirst = r; });
            if (callCount === 2) return new Promise(r => { resolveSecond = r; });
            return { success: true, data: { tasks: [activeTask], has_active: true } };
        },
    });
    const first = load();
    await new Promise(resolve => setImmediate(resolve));
    const second = remount();
    await new Promise(resolve => setImmediate(resolve));
    // 旧请求在重挂后才完成，不能把新挂载正在执行的 pollingInFlight 复位为 false
    resolveFirst({ success: true, data: { tasks: [activeTask], has_active: true } });
    await first;
    await new Promise(resolve => setImmediate(resolve));
    // 此时第二次请求仍在途，触发 visibilitychange 不得并发发出第 3 次轮询
    triggerVisibility('visible');
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(requests.filter(r => r.url === '/api/lab/upload-tasks').length, 2);
    resolveSecond({ success: true, data: { tasks: [activeTask], has_active: true } });
    await second;
});

test('a queue snapshot requested before acceptance cannot unlock the new report', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], report: true };
    const task = { task_id:'upload-a', task_key:item.task_key, kind:'report', status:'queued',
        semester:'2026-2027-1-1', mode:'按课程', report_filename:'report.pdf' };
    let release;
    let polls = 0;
    const empty = { success:true, data:{tasks:[],has_active:false} };
    const { get, timers, triggerVisibility } = labPage([item], {
        '/api/lab/upload': { success:true, accepted:true, data:{task} },
        '/api/lab/upload-tasks': () => ++polls === 1 ? empty : new Promise(resolve => { release = resolve; }),
    });
    await get('lab-query').click();
    triggerVisibility('visible');
    await new Promise(resolve => setImmediate(resolve));
    upload(get).click();
    await get('lab-file').listeners.change({ target:{files:[pdfFile()]} });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    release(empty);
    await new Promise(resolve => setImmediate(resolve));
    assertSubmitting(get);
    assert.equal(timers.size, 1);
});

test('a newly discovered unverified task blocks confirmation even after file selection', async () => {
    const item = { id:'0', task_key:'course-a', cells:['1','课程甲'], report:true, pre:true };
    const tasks = [];
    const { get, triggerVisibility, requests } = labPage([item], {
        '/api/lab/upload-tasks': () => ({ success:true, data:{tasks,has_active:false} }),
    });
    await get('lab-query').click();
    upload(get).click();
    await get('lab-file').listeners.change({ target:{files:[pdfFile()]} });
    assert.equal(get('lab-upload-submit').disabled, false);
    tasks.push({ task_id:'upload-a', task_key:item.task_key, kind:'report', status:'unverified',
        semester:'2026-2027-1-1', mode:'按课程', report_filename:'other.pdf' });
    triggerVisibility('visible');
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(get('lab-upload-submit').disabled, true);
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.match(get('lab-upload-status').textContent, /待核实/);
    assert.ok(!requests.some(r => r.url === '/api/lab/upload'));
    get('lab-upload-cancel').click();
    assertNeedsVerification(get);
});

test('unbinding cannot race with opening a report and clears the listing', async () => {
    let release;
    const { get } = labPage(undefined, {
        '/api/lab/credential': () => new Promise(resolve => { release = resolve; }),
    });
    get('lab-save').checked = true;
    await get('lab-query').click();
    const unbinding = get('lab-unbind').click();
    assert.equal(upload(get).disabled, true);
    upload(get).click();
    assert.equal(get('lab-upload-modal').classList.contains('active'), false);
    release({success:true});
    await unbinding;
    assert.equal(get('lab-connection').hidden, false);
    assert.equal(get('lab-list').children.length, 0);
    assert.equal(get('lab-history-bar').hidden, true);
});
