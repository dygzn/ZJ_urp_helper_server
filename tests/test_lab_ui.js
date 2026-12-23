const { readDomainSource } = require('./helpers/app-source');
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function element() {
    const classes = new Set();
    return {
        textContent: '', value: '', checked: false, disabled: false, hidden: false,
        href: '', children: [], listeners: {}, dataset: {},
        classList: {
            toggle(name, force) {
                const enabled = force === undefined ? !classes.has(name) : Boolean(force);
                if (enabled) classes.add(name); else classes.delete(name);
                return enabled;
            },
            contains(name) { return classes.has(name); },
        },
        removeAttribute() {},
        replaceChildren() { this.children = []; },
        append(child) { this.children.push(child); },
        addEventListener(type, listener) { this.listeners[type] = listener; },
        click() { if (!this.disabled) return this.listeners.click?.(); },
    };
}

function labPage(items = [{ id: '0', cells: ['1', '课程甲'], pre: true, report: true }], replies = {}, convertImageReport) {
    const nodes = new Map();
    const get = id => {
        if (!nodes.has(id)) nodes.set(id, element());
        return nodes.get(id);
    };
    const document = {
        visibilityState: 'visible',
        listeners: {},
        getElementById: get,
        createElement: element,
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
    const win = {
        setTimeout(fn) {
            const id = nextTimerId++;
            timers.set(id, fn);
            return id;
        },
        clearTimeout(id) { timers.delete(id); },
    };
    const source = readDomainSource('lab') + '\ninitializeLab();\nglobalThis.remountLabForTest = () => { unmountLab(); labResources.activate(); return mountLab(); };';
    const context = {
        document, window: win, getDeviceId: () => 'device', Blob, URL, AbortController, convertImageReport,
        openUiModal: () => {}, closeUiModal: () => {}, registerModalCleanup: () => {},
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
            const reply = typeof replies[url] === 'function' ? replies[url](options) : replies[url];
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
    async function flushTimers() {
        const pendingTimers = [...timers.entries()];
        timers.clear();
        for (const [, fn] of pendingTimers) {
            await fn();
            await new Promise(resolve => setImmediate(resolve));
        }
    }
    return {
        get, requests, uploadStages, timers, flushTimers, document,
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
    const item = get('lab-list').children[0];
    assert.equal(item.children[0].textContent, '课程甲');
    assert.equal(item.children[1].children[1].disabled, false);
    assert.equal(item.children[2].children[1].textContent, '状态：已提交');
});

test('course query labels returned rows as course experiment tasks', async () => {
    const nodes = new Map();
    const get = id => {
        if (!nodes.has(id)) nodes.set(id, element());
        return nodes.get(id);
    };
    const document = {
        visibilityState: 'visible',
        listeners: {},
        getElementById: get,
        createElement: element,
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
        items: [{ id: '0', cells: ['1', '课程甲'], pre: true, report: true }],
    };
    const source = readDomainSource('lab') + '\ninitializeLab();';
    vm.runInNewContext(source, {
        document, window: {}, getDeviceId: () => 'device', registerModalCleanup: () => {},
        fetch: async () => ({ ok: true, headers: { get: () => 'application/json' },
            json: async () => ({ success: true, data }) }),
    });

    await get('lab-query').listeners.click();

    assert.equal(get('lab-mode').value, '按课程');
    assert.deepEqual(get('lab-mode').children.map(option => option.textContent), ['按课程', '按实验项目']);
    assert.equal(get('lab-message').textContent, '已查询到 1 条课程实验任务（按课程）');
    assert.equal(get('lab-list').children.length, 1);
});

function pdfFile(name = 'report.pdf') {
    return new File(['%PDF-1.7\n offline'], name, { type: 'application/pdf' });
}

for (const filename of ['report.docx', 'report.doc']) {
    test(`${filename} prompts the student to export a PDF`, async () => {
        const { get, requests } = labPage();
        await get('lab-query').listeners.click();
        get('lab-list').children[0].children[1].children[0].click();
        await get('lab-file').listeners.change({ target: {
            files: [{ name: filename, size: 1024 }], value: filename,
        } });

        assert.match(get('lab-file-error').textContent, /Word.*导出为 PDF/);
        assert.equal(requests.filter(request => request.url === '/api/lab/upload').length, 0);
    });
}

test('PDF gets an optional preview link and still uploads to the selected report', async () => {
    const { get, requests } = labPage();
    await get('lab-query').listeners.click();
    get('lab-list').children[0].children[1].children[1].click();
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
    const { get, requests } = labPage(undefined, {}, selected => {
        assert.deepEqual([...selected], files);
        return new Promise(resolve => { finish = resolve; });
    });
    await get('lab-query').listeners.click();
    get('lab-list').children[0].children[1].children[1].click();
    const change = get('lab-file').listeners.change({ target: { files, value: '' } });
    const submit = () => get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(get('lab-upload-submit').disabled, true);
    assert.match(get('lab-file-preparing').textContent, /生成 PDF/);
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
    assert.equal(requests.find(request => request.url === '/api/lab/upload').options.body.fields.file, pdf);
});

test('replacing images while they convert prevents their late result from changing the report', async () => {
    let finish, signal;
    const { get, requests } = labPage(undefined, {}, (_files, _maxBytes, preparation) => {
        signal = preparation.signal;
        return new Promise(resolve => { finish = resolve; });
    });
    await get('lab-query').listeners.click();
    get('lab-list').children[0].children[1].children[1].click();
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
    get('lab-list').children[0].children[1].children[1].click();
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
    const trigger = get('lab-list').children[0].children[1].children[1];
    trigger.click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    const submit = () => get('lab-upload-form').listeners.submit({ preventDefault() {} });
    await submit();
    assert.deepEqual(uploadStages, ['正在上传文件 50%…', '文件已送达服务器，正在提交至实验站…']);
    assert.match(get('lab-message').textContent, /勿重复提交/);
    assert.equal(trigger.disabled, true);
    assert.equal(requests.filter(r => r.url === '/api/lab/upload').length, 1);
});

test('proxy request size rejection keeps both files and allows correction', async () => {
    const item = { id: '0', cells: ['1', '课程甲'], report: true,
        reports: { report: { supports_attachment: true, status_read: true } } };
    const { get } = labPage([item], { '/api/lab/upload': 'proxy-413' });
    await get('lab-query').listeners.click();
    get('lab-list').children[0].children[1].children[1].click();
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
    const card = get('lab-list').children[0];
    const texts = node => [node.textContent, ...(node.children || []).flatMap(texts)];
    assert.ok(texts(card).some(text => text.includes('待评阅') && text.includes('已交报告.pdf')));
    assert.ok(texts(card).includes('状态：原始状态'));
    assert.ok(texts(card).includes('重新提交实验报告'));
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
    get('lab-list').children[0].children[1].children[1].click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    const request = requests.find(r => r.url === '/api/lab/upload');
    assert.equal(request.options.body.fields.task_key, 'course-a');
    assert.equal(request.options.body.fields.semester, '2026-2027-1-1');
    assert.equal(get('lab-list').children[0].children[1].children[1].textContent, '重新提交实验报告');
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
            data: { confirmed: false, status_refreshed: true, listing: refreshedListing },
        },
    });
    await get('lab-query').listeners.click();
    get('lab-list').children[0].children[1].children[1].click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(get('lab-message').textContent, '文件已发送并已刷新状态，请核对下方文件名与原站状态');
    assert.equal(get('lab-message').classList.contains('lab-error'), false);
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, false);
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
    get('lab-list').children[0].children[1].children[1].click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, true);

    studentId = '2026002';
    await load();
    await get('lab-query').listeners.click();
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, false);

    get('lab-list').children[0].children[1].children[1].click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, true);

    await get('lab-unbind').listeners.click();
    await get('lab-query').listeners.click();
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, false);
});

test('unread status guides user to refresh when attachment support is unverified', async () => {
    const item = { id: '0', cells: ['1', '课程甲'], report: true,
        reports: { report: { supports_attachment: false, status_read: false } } };
    const { get } = labPage([item]);
    await get('lab-query').listeners.click();
    get('lab-list').children[0].children[1].children[1].click();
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
    get('lab-list').children[0].children[1].children[1].click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });

    const texts = node => [node.textContent, ...(node.children || []).flatMap(texts)];
    assert.equal(get('lab-message').textContent, '文件已传至服务器，正在后台提交至教务，现在可以离开页面');
    assert.equal(get('lab-message').classList.contains('lab-error'), false);
    assert.equal(get('lab-list').children[0].children[1].children[1].textContent, '后台提交中');
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, true);
    assert.equal(get('lab-bg-tasks').hidden, true);
    assert.equal(timers.size, 1);
    const cardTextsUploading = texts(get('lab-list').children[0]).join(' ');
    assert.equal(cardTextsUploading.includes('·'), false);
    assert.match(cardTextsUploading, /现在可以离开页面/);

    pollStage = 'done';
    await flushTimers();
    assert.equal(timers.size, 0);
    assert.match(get('lab-message').textContent, /已后台提交至教务/);
    assert.equal(get('lab-list').children[0].children[1].children[1].textContent, '重新提交实验报告');
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, false);
    assert.ok(texts(get('lab-list').children[0]).some(t => t.includes('后台提交成功')));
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
    const texts = node => [node.textContent, ...(node.children || []).flatMap(texts)];
    const cardTexts = texts(get('lab-list').children[0]).join(' ');
    assert.match(cardTexts, /实验报告后台提交失败/);
    assert.match(cardTexts, /请重新登录实验站后再提交/);
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, false);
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
    get('lab-list').children[0].children[1].children[1].click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(get('lab-message').textContent, '该报告正在后台提交中，无需重复上传');
    assert.equal(get('lab-list').children[0].children[1].children[1].textContent, '后台提交中');
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, true);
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
    await load();
    assert.equal(get('lab-bg-tasks').hidden, false);

    // 模拟 SPA 退出或切账号后重挂实验页（新账号非会员导致 /api/lab/status 返回 success:false）
    statusReply = { success: false, message: '此功能需要基础会员，请前往会员购买页面开通' };
    await remount();
    const texts = node => [node.textContent, ...(node.children || []).flatMap(texts)];
    assert.equal(get('lab-bg-tasks').hidden, true);
    assert.equal(texts(get('lab-bg-tasks')).join(' ').includes('学生A'), false);

    // 即使不卸载实验页，直接切换登录态 currentUsername 也应立即清空旧账号任务缓存
    statusReply = { success: true, student_id: '2026001', password_bound: false, logged_in: false };
    await remount();
    assert.equal(get('lab-bg-tasks').hidden, false);
    setUsername('2026002');
    assert.equal(get('lab-bg-tasks').hidden, true);
    assert.equal(texts(get('lab-bg-tasks')).join(' ').includes('学生A'), false);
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
    get('lab-list').children[0].children[1].children[1].click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    assert.equal(timers.size, 1);

    // 第一次轮询遇到 503，仍应保留下次轮询定时器
    await flushTimers();
    assert.equal(timers.size, 1);

    // 下一次轮询恢复 200 并返回成功态
    await flushTimers();
    assert.equal(timers.size, 0);
    assert.equal(get('lab-list').children[0].children[1].children[1].textContent, '重新提交实验报告');
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, false);
});

test('P2-2: reentry clears unverified background lock on first load when submission status is already read', async () => {
    const item = { id: '0', task_key: 'course-a', cells: ['1', '课程甲'], pre: true, report: true };
    const unverifiedTask = {
        task_id: 'f'.repeat(32), semester: '2026-2027-1-1', mode: '按课程', course: null,
        item_id: '0', task_key: 'course-a', task_title: '课程甲', kind: 'report',
        report_filename: 'report.pdf', attachment_filename: '', status: 'unverified',
        active: false, can_leave: false,
        message: '未能确认文件上传结果', error_code: 'LAB_UPLOAD_UNVERIFIED',
        error_detail: '未能确认文件上传结果', report_status: null,
    };
    const listingWithReadStatus = {
        semester: '2026-2027-1-1', mode: '按课程',
        modes: [{ value: '按课程', label: '按课程' }],
        semesters: [{ value: '2026-2027-1-1', label: '2026-2027学年秋' }],
        headers: ['编号', '课程'],
        items: [{ ...item, reports: { report: { status: 'submitted', label: '待评阅', file_name: 'report.pdf', status_read: true } } }],
    };
    const { get, load, requests } = labPage([item], {
        '/api/lab/status': { success: true, student_id: '2026001', password_bound: false, logged_in: true, data: { ...listingWithReadStatus, items: [item] } },
        ['/api/lab/submission-status?semester=2026-2027-1-1&mode=' + encodeURIComponent('按课程')]: { success: true, data: listingWithReadStatus },
        '/api/lab/upload-tasks': { success: true, data: { tasks: [unverifiedTask], has_active: false } },
        [`/api/lab/upload-tasks/${unverifiedTask.task_id}`]: { success: true, message: '已移除任务记录' },
    });
    await load();
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, false);
    assert.ok(requests.some(r => r.url === `/api/lab/upload-tasks/${unverifiedTask.task_id}` && r.options?.method === 'DELETE'));
});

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
    get('lab-list').children[0].children[1].children[1].click();
    await get('lab-file').listeners.change({ target: { files: [pdfFile()], value: '' } });
    await get('lab-upload-form').listeners.submit({ preventDefault() {} });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(get('lab-list').children[0].children[1].children[1].textContent, '后台提交中');
    assert.equal(get('lab-list').children[0].children[1].children[1].disabled, true);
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
