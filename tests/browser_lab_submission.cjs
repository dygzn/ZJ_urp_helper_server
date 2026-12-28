// Offline lab workflow: all school requests and uploads are intercepted.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { execFileSync } = require('node:child_process');
const { once } = require('node:events');
const { createServer } = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..');
const pdfViewer = 'chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/';
const html = execFileSync(process.env.URP_PYTHON || path.join(root, '.venv/bin/python'), ['-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('templates'), autoescape=True)
env.globals['static_versioned'] = lambda filename: '/static/' + filename
print(env.get_template('index.html').render(ad={'enabled': False}))
`], { cwd: root, encoding: 'utf8', env: { ...process.env, PYTHONIOENCODING: 'utf-8' } });
const tasks = {
    semester: 'autumn', mode: '1', headers: ['编号', '课程', '课序号', '教师', '班级', '考核'],
    modes: [{value: '1', label: '按课程'}, {value: '2', label: '按实验项目'}],
    semesters: [{ value: 'autumn', label: '2026-2027学年秋（两学期）' }, { value: 'spring', label: '2025-2026学年春（两学期）' }],
    items: [{ id: '0', task_key: 'measurement', cells: ['7', '公差配合与测量技术 [01435011]', '01', '实验教师', '工业工程班', '预习报告 实验报告'],
        pre: true, report: true }],
};
const reports = {
    pre: { status: 'unknown', label: '未见已上传文件', file_name: '', supports_attachment: false, status_read: true },
    report: { status: 'submitted', label: '待评阅', file_name: '课程实验报告_长文件名与状态换行验证_2026年秋季学期.pdf',
        supports_attachment: true, status_read: true, attachment_name: '原始附件<测量数据>_2026年秋.zip', attachment_hint: '(文件大小不超过20M)' },
};
const withStatus = () => ({ ...tasks, items: tasks.items.map(item => ({ ...item, reports })) });
const wordSample = process.env.LAB_WORD_SAMPLE;
const wordPdf = wordSample ? fs.readFileSync(wordSample + '.pdf')
    : execFileSync(process.env.URP_PYTHON || path.join(root, '.venv/bin/python'), ['-c',
        'import pikepdf,sys; pdf=pikepdf.new(); pdf.add_blank_page(); pdf.save(sys.stdout.buffer)']);
const report = { name: `report-${'measurement-data-'.repeat(9)}.pdf`, mimeType: 'application/pdf', buffer: wordPdf };
const attachment = { name: `attachment-${'long-'.repeat(25)}.zip`, mimeType: 'application/zip', buffer: Buffer.from('offline ZIP') };

async function selectImages(page, large, firstName) {
    const files = await page.evaluateHandle(async ({ large, firstName }) => {
        const canvas = document.createElement('canvas');
        canvas.width = large ? 3500 : 200;
        canvas.height = large ? 3500 : 300;
        const context = canvas.getContext('2d');
        if (large) {
            const pixels = context.createImageData(canvas.width, canvas.height);
            let seed = 17;
            for (let i = 0; i < pixels.data.length; i += 4) {
                seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
                pixels.data.set([seed >>> 24, (seed >>> 16) & 255, (seed >>> 8) & 255, 255], i);
            }
            context.putImageData(pixels, 0, 0);
        } else {
            context.fillStyle = 'royalblue';
            context.fillRect(0, 0, canvas.width, canvas.height);
        }
        const exportImage = type => new Promise(resolve => canvas.toBlob(resolve, type, 0.99));
        const transfer = new DataTransfer();
        const first = await exportImage('image/jpeg');
        transfer.items.add(new File([first], firstName, { type: first.type }));
        if (!large) {
            canvas.width = 300;
            canvas.height = 200;
            context.fillStyle = 'tomato';
            context.fillRect(0, 0, canvas.width, canvas.height);
        }
        const second = await exportImage(large ? 'image/jpeg' : 'image/png');
        transfer.items.add(new File([second], large ? '01-second.jpg' : '01-second.png', { type: second.type }));
        if (large) transfer.items.add(new File([first], '03-third.jpg', { type: first.type }));
        return transfer;
    }, { large, firstName });
    try {
        await page.locator('#lab-file-drop').dispatchEvent('drop', { dataTransfer: files });
    } finally {
        await files.dispose();
    }
}

(async () => {
    // Full Chromium includes the built-in PDF viewer, unlike the headless shell.
    const browser = await chromium.launch({ headless: true, channel: 'chromium' });
    let uploadHandler;
    const server = createServer((request, response) => uploadHandler(request, response));
    const output = process.env.LAB_PREVIEW_DIR || '/tmp/urp-lab-submission-preview';
    fs.mkdirSync(output, { recursive: true });
    try {
        await once(server.listen(0, '127.0.0.1'), 'listening');
        const origin = `http://127.0.0.1:${server.address().port}`;
        const scenarios = [
            [375, 'workspace', 'light', 'legacy'],
            [390, 'workspace', 'light'], [1440, 'workspace', 'light'], [1100, 'workspace', 'dark'],
            [1099, 'glass', 'light'], [769, 'garden', 'dark'], [768, 'clay', 'light'],
            [320, 'workspace', 'dark'], [1440, 'glass', 'dark'], [390, 'glass', 'light'],
            [320, 'glass', 'dark'], [320, 'paper', 'light'], [390, 'paper', 'dark'],
            [390, 'garden', 'light'], [390, 'clay', 'dark'],
        ];
        for (const [width, theme, colorScheme, template] of scenarios) {
            const context = await browser.newContext({ colorScheme, reducedMotion: 'reduce',
                hasTouch: width <= 768, viewport: { width, height: width <= 768 ? 600 : 850 } });
            await context.addInitScript(theme => {
                localStorage.setItem('urp_ui_template', theme);
                localStorage.setItem('urp_miniapp_notice_dismissed_v1', '1');
            }, theme);
            let logins = 0, uploads = 0, statusReads = 0, expire = false, failedStatus = false;
            let preparedReport;
            const word = { name: '大学物理实验报告_测量数据与计算公式.docx',
                mimeType: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                buffer: wordSample ? fs.readFileSync(wordSample) : Buffer.from('offline Word') };
            let conversions = 0, cleanups = 0;
            let releaseUpload;
            const uploadGate = new Promise(resolve => { releaseUpload = resolve; });
            const errors = [];
            uploadHandler = async (request, response) => {
                try {
                    const chunks = [];
                    for await (const chunk of request) chunks.push(chunk);
                    const buffer = Buffer.concat(chunks);
                    const body = buffer.toString('latin1');
                    if (request.url === '/api/lab/word-conversions') {
                        assert.ok(request.headers['x-device-id']);
                        assert.equal(request.method, 'POST');
                        assert.ok(buffer.includes(Buffer.from(word.name)) && buffer.includes(word.buffer));
                        assert.ok(!body.includes('name="attachment"'));
                        conversions++;
                        response.writeHead(202, { 'Content-Type': 'application/json' });
                        response.end(JSON.stringify({ success: true, task_id: 'offline-task', status: 'queued' }));
                        return;
                    }
                    assert.equal(request.url, '/api/lab/upload');
                    assert.ok(body.includes('measurement') && body.includes('autumn'));
                    assert.ok(body.includes('name="mode"\r\n\r\n1') && body.includes('name="kind"\r\n\r\nreport'));
                    assert.ok(request.headers['x-device-id']);
                    assert.ok(body.includes('name="file"') && body.includes('name="attachment"'));
                    assert.ok(body.includes(attachment.name) && body.includes(attachment.buffer.toString()));
                    if (preparedReport) {
                        assert.ok(buffer.includes(preparedReport.bytes), 'uploaded PDF must match the preview byte for byte');
                        assert.ok(buffer.includes(Buffer.from(`filename="${preparedReport.name}"`)));
                        assert.ok(!buffer.includes(word.buffer));
                    }
                    uploads++;
                    if (uploads === 1) {
                        response.writeHead(400, { 'Content-Type': 'application/json' });
                        response.end(JSON.stringify({ success: false, field: 'attachment', message: '附件校验失败，请重新选择' }));
                        return;
                    }
                    await uploadGate;
                    response.writeHead(200, { 'Content-Type': 'application/json' });
                    if (uploads === 2) {
                        response.end(JSON.stringify({
                            success: true,
                            message: '文件已发送，但提交状态刷新失败，请刷新任务或到实验站核对，勿重复提交',
                            data: { listing: withStatus(), confirmed: false, status_refreshed: false },
                        }));
                    } else {
                        response.end(JSON.stringify({
                            success: true,
                            message: '文件已发送并已刷新状态，请核对下方文件名与原站状态',
                            data: { listing: withStatus(), confirmed: false, status_refreshed: true },
                        }));
                    }
                } catch (error) {
                    errors.push(error.message);
                    response.writeHead(500).end();
                }
            };
            // 拦截并限制全部网络请求，保留浏览器内置 PDF 查看器自己的 chrome:// 等内部资源。
            await context.route(/^https?:\/\//, async route => {
                const url = new URL(route.request().url());
                if (url.origin !== origin) return route.abort();
                const p = url.pathname;
                const project = url.searchParams.get('mode') === '2';
                const course = url.searchParams.get('course') || '';
                const projectTasks = { ...tasks, mode: '2', course, courses: [
                    {value: '', label: '请选择'}, {value: 'c1', label: '测量技术'},
                ], headers: ['课程', '实验项目'], items: course ? [{
                    id: '0', task_key: 'project-1', cells: ['测量技术', '长度测量'], pre: false, report: true,
                    reports: {
                        pre: {status: 'unknown', label: '实验站未提供查看入口', status_read: false},
                        report: {status: 'returned', label: '已退回', status_read: true, file_name: '退回报告.pdf'},
                    },
                }] : [] };
                if (p === '/') return route.fulfill({ contentType: 'text/html', body: html });
                if (p.startsWith('/static/')) return route.fulfill({ path: root + p });
                if (p === '/api/lab/status') return route.fulfill({ json: {
                    success: true, student_id: 'offline', password_bound: true, logged_in: false,
                } });
                if (p === '/api/lab/query') {
                    logins++;
                    return route.fulfill({ json: { success: true, data: tasks } });
                }
                if (p === '/api/lab/submission-status') {
                    statusReads++;
                    const data = project ? projectTasks : withStatus();
                    if (failedStatus) data.items[0].reports = {
                        pre: { status: 'unknown', label: '状态读取失败，请刷新重试', status_read: false },
                        report: { status: 'unknown', label: '状态读取失败，请刷新重试', status_read: false },
                    };
                    return route.fulfill({ json: { success: true, data } });
                }
                if (p === '/api/lab/experiments') return route.fulfill({ json: expire
                    ? { success: false, code: 'LAB_SESSION_EXPIRED', message: '请重新输入实验站密码查询，无需解绑' }
                    : { success: true, data: project ? projectTasks : tasks } });
                if (p === '/api/lab/upload' || p === '/api/lab/word-conversions') return route.continue();
                if (p === '/api/lab/word-conversions/offline-task') {
                    if (route.request().method() === 'DELETE') {
                        cleanups++;
                        return route.fulfill({ json: { success: true } });
                    }
                    return route.fulfill({ contentType: 'application/pdf', body: wordPdf });
                }
                return route.fulfill({ json: p === '/api/member/status'
                    ? { success: true, data: { is_member: true, member_type: 'basic', expire_time: '2028-01-01T00:00:00' } }
                    : { success: true, bound: true, username: 'offline', logged_in: true, data: {}, announcements: [], event: { upcoming: [] } } });
            });
            const page = await context.newPage();
            page.on('pageerror', error => errors.push(error.message));
            await page.goto(origin);
            await page.waitForFunction(() => window.URP?.store.getState().currentUsername === 'offline');
            if (template === 'legacy') {
                // Reproduce the previous HTML structure before the first lazy import.
                await page.locator('#lab-tabs').evaluate(tabs => tabs.closest('.lx-filters').replaceWith(tabs));
                await page.evaluate(() => {
                    document.querySelector('#lab-upload-preview').remove();
                    document.querySelector('#lab-file').accept = '.pdf,.jpg,.jpeg,.png';
                    document.querySelector('#lab-file-hint').textContent = '选择图片或 PDF';
                });
            }
            await page.evaluate(() => switchPage('lab'));
            const list = page.locator('#lab-list');
            const tab = name => page.locator(`#lab-tabs [data-lab-tab="${name}"]`);
            const row = kind => list.locator(`.lx-row[data-kind="${kind}"]`);
            const reportKind = page.getByRole('radio', { name: '实验报告', exact: true });
            const preKind = page.getByRole('radio', { name: '预习报告', exact: true });
            const info = page.locator('#lab-info-modal');
            const mode = page.getByLabel('查看方式', { exact: true });
            const ready = page.locator('#lab-refresh:enabled');
            await row('report').getByText('待评阅').waitFor();
            await ready.waitFor();
            assert.equal(logins, 1);
            assert.equal(statusReads, 1);
            // 一次只展示当前类型，两份报告各自选择有内容的状态页签。
            assert.ok(await reportKind.isChecked() && await row('pre').isHidden());
            assert.equal(await tab('submitted').getAttribute('aria-pressed'), 'true');
            assert.match(await tab('todo').innerText(), /0/);
            assert.match(await tab('submitted').innerText(), /1/);
            assert.match(await tab('all').innerText(), /1/);
            assert.ok(await page.locator('#lab-kinds label').evaluateAll(labels =>
                labels.every(label => label.offsetHeight >= 44 && label.scrollWidth <= label.clientWidth + 1)));
            const account = page.locator('#lab-account-open');
            await account.click();
            await info.waitFor();
            assert.ok(await info.locator('#lab-disconnect').isEnabled());
            await info.locator('#lab-disconnect').click();
            const cancelUnbind = info.getByRole('button', { name: '取消', exact: true });
            assert.ok(await cancelUnbind.evaluate(el => document.activeElement === el));
            await cancelUnbind.click();
            assert.ok(await info.locator('#lab-disconnect').evaluate(el => document.activeElement === el));
            await page.keyboard.press('Escape');
            assert.ok(await account.evaluate(el => el === document.activeElement));
            await reportKind.focus();
            await page.keyboard.press('ArrowRight');
            assert.ok(await preKind.isChecked() && await preKind.evaluate(el => el === document.activeElement));
            assert.ok(await row('report').isHidden());
            assert.equal(await tab('todo').getAttribute('aria-pressed'), 'true');
            assert.doesNotMatch(await row('pre').innerText(), /未提交/);
            assert.ok(await row('pre').locator('[data-lab-upload="pre"]').isEnabled());
            assert.ok(await row('pre').locator('[data-lab-verify="pre"]').isVisible());
            assert.match(await tab('todo').innerText(), /1/);
            assert.match(await tab('submitted').innerText(), /0/);
            assert.match(await tab('all').innerText(), /1/);
            await tab('submitted').click();
            await list.getByRole('button', { name: '查看全部预习报告' }).click();
            assert.ok(await row('pre').isVisible() && await row('report').isHidden());
            await reportKind.check();
            assert.ok(await row('pre').isHidden());
            assert.match(await row('report').innerText(), /待评阅/);
            await row('report').locator('[data-lab-detail]').click();
            await info.waitFor();
            const details = await info.innerText();
            for (const value of ['公差配合与测量技术 [01435011]', '课序号', '01', '实验教师', '工业工程班',
                reports.report.file_name, reports.report.attachment_name]) assert.ok(details.includes(value), value);
            assert.ok(await info.locator('#lab-info-body').evaluate(body => body.scrollWidth <= body.clientWidth + 1));
            await page.keyboard.press('Escape');
            assert.ok(await row('report').locator('[data-lab-detail]').evaluate(el => el === document.activeElement));
            assert.equal(statusReads, 1, '切换状态和打开详情只读取已有数据');

            await mode.selectOption({ label: '按实验项目' });
            await page.getByText('请选择课程查看实验项目', {exact:true}).waitFor();
            assert.ok(await page.locator('#lab-kinds').isHidden());
            await page.locator('#lab-course').selectOption('c1');
            await row('report').getByText('长度测量').waitFor();
            await ready.waitFor();
            assert.ok(await preKind.isDisabled() && await reportKind.isChecked());
            assert.match(await row('report').innerText(), /已退回/);
            assert.match(await row('report').locator('[data-lab-upload]').innerText(), /重新提交/);
            assert.match(await tab('all').innerText(), /1/, '未提供入口的预习报告不影响报告份数');
            await tab('all').click();
            assert.equal(await list.locator('[data-lab-upload="pre"]').count(), 0);
            await row('report').locator('[data-lab-detail]').click();
            await info.waitFor();
            assert.match(await info.innerText(), /预习报告/);
            assert.match(await info.innerText(), /未提供.*入口/);
            await info.getByRole('button', {name:'关闭', exact:true}).click();
            await mode.selectOption({ label: '按课程' });
            await row('report').getByText('待评阅').waitFor();
            await ready.waitFor();
            await tab('all').click();
            assert.ok(await page.locator('#lab-course').isHidden());
            assert.equal(await page.locator('#lab-connection').isVisible(), false);
            assert.match(await row('report').innerText(), /实验报告[\s\S]*待评阅[\s\S]*长文件名/);
            assert.equal(await row('report').getByText(reports.report.attachment_name, {exact:false}).count(), 1);
            assert.ok(await row('pre').isHidden());
            assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), `${width}/${theme} overflow`);
            const buttons = await page.locator('#lab-results button:visible').evaluateAll(buttons => buttons.map(b => b.getBoundingClientRect().height));
            assert.ok(buttons.every(height => height >= 44));
            const dialog = page.getByRole('dialog', { name: '重新提交实验报告' });
            const submit = page.locator('#lab-upload-submit');
            const previewButton = dialog.getByRole('button', { name: '预览 PDF', exact: true });
            const previewLink = dialog.getByRole('link', { name: '在新标签页查看 PDF', exact: true });
            const trigger = page.getByRole('button', { name: '重新提交实验报告', exact: true });
            const preview = `${output}/${width}-${theme}-${colorScheme}`;
            const openPreview = async (control, screenshot) => {
                const url = await previewLink.getAttribute('href');
                const opened = context.waitForEvent('page');
                await control.click();
                const popup = await opened;
                await popup.waitForURL(url, { waitUntil: 'commit', timeout: 5000 });
                assert.equal(await popup.evaluate(() => window.opener), null);
                if (screenshot) {
                    await popup.bringToFront();
                    await popup.waitForLoadState('load');
                    // Chromium 的 PDF 扩展在标签页 load 事件之后异步绘制页面。
                    await popup.waitForTimeout(1500);
                    const rendered = await popup.screenshot({ path: `${preview}-preview-tab.png` });
                    assert.ok(popup.frames().some(frame => frame.url().startsWith(pdfViewer)));
                    assert.ok(rendered.length > 10000, 'PDF 查看器未绘制，只有空白背景');
                }
                await popup.close();
                await page.bringToFront();
            };
            await page.screenshot({ path: `${preview}-all.png` });
            await preKind.check();
            assert.match(await row('pre').innerText(), /预习报告[\s\S]*未见已上传文件/);
            assert.equal(await list.getByText(reports.report.attachment_name, {exact:false}).count(), 0);
            assert.ok(await row('report').isHidden());
            await page.screenshot({ path: `${preview}-pre.png` });
            const preTrigger = page.getByRole('button', { name: '提交预习报告', exact: true });
            await preTrigger.click();
            await page.getByRole('dialog', { name: '提交预习报告' }).waitFor();
            assert.ok(await page.locator('#lab-attachment-slot').isHidden());
            await page.keyboard.press('Escape');
            assert.ok(await preTrigger.evaluate(el => el === document.activeElement));
            await reportKind.check();
            await trigger.click();
            await dialog.waitFor();
            await page.mouse.click(2, 2);
            assert.ok(await dialog.isHidden());
            assert.equal(await trigger.evaluate(element => element === document.activeElement), true);
            await trigger.click();
            await dialog.waitFor();
            assert.ok(await submit.isDisabled());
            assert.ok(await previewLink.isHidden());
            assert.ok(await page.locator('#lab-attachment-slot').isVisible());
            assert.match(await page.locator('#lab-upload-context').innerText(), /公差配合与测量技术.*2026-2027学年秋/s);
            assert.match(await page.locator('#lab-upload-existing-hint').innerText(), /原站已有附件/);
            const close = dialog.getByRole('button', { name: '关闭', exact: true });
            const closeSize = await close.boundingBox();
            assert.deepEqual([closeSize.width, closeSize.height], [72, 44]);
            await page.keyboard.press('Tab');
            assert.equal(await page.evaluate(() => document.activeElement.id), 'lab-upload-close');
            await page.keyboard.press('Shift+Tab');
            assert.equal(await page.evaluate(() => document.activeElement.id), 'lab-upload-cancel');
            const box = await page.locator('#lab-upload-form').boundingBox();
            if (width <= 768) {
                assert.ok(box.width >= width - 2 && Math.abs(box.y + box.height - 600) <= 1);
                assert.ok(await page.locator('.lab-upload-drag-copy').first().isHidden());
                assert.ok((await page.locator('#lab-file-choose').boundingBox()).height >= 48);
            } else {
                assert.ok(box.width > 520 && box.width <= 541);
                assert.ok(Math.abs(box.x + box.width / 2 - width / 2) <= 1);
                assert.ok(await page.locator('.lab-upload-drag-copy').first().isVisible());
            }
            await page.screenshot({ path: `${preview}-empty.png` });
            if (width > 768) {
                const transfer = await page.evaluateHandle(file => {
                    const source = new DataTransfer();
                    source.items.add(new File(['%PDF-1.7'], file.name, { type: file.mimeType }));
                    return source;
                }, { name: report.name, mimeType: report.mimeType });
                await page.locator('#lab-file-drop').dispatchEvent('drop', { dataTransfer: transfer });
                await transfer.dispose();
            } else {
                const chooser = page.waitForEvent('filechooser');
                await page.locator('#lab-file-choose').click();
                await (await chooser).setFiles(report);
            }
            await page.locator('#lab-attachment').setInputFiles(attachment);
            assert.equal(uploads, 0);
            assert.equal(await submit.textContent(), '确认提交报告与附件');
            await previewLink.waitFor({ state: 'visible' });
            assert.ok(await submit.isEnabled());
            assert.ok(await previewButton.isHidden());
            if (template === 'legacy') {
                await openPreview(previewLink);
                assert.equal(uploads, 0);
            }
            assert.equal(await previewLink.getAttribute('target'), '_blank');
            assert.match(await previewLink.getAttribute('href'), /^blob:/);
            assert.equal(await dialog.locator('iframe, img').count(), 0);
            assert.equal(await page.locator('#lab-file-name').textContent(), report.name);
            assert.ok(await page.locator('#lab-upload-form').evaluate(form =>
                [form, ...form.querySelectorAll('.lab-upload-file-info, .lab-upload-body')]
                    .every(element => element.scrollWidth <= element.clientWidth + 1)));
            assert.ok(await page.locator('.lab-upload-file-actions button').evaluateAll(buttons =>
                buttons.every(button => button.offsetWidth >= 44 && button.offsetHeight >= 44)));
            if (width === 320) {
                const pinned = await page.locator('#lab-upload-form').evaluate(form => {
                    const header = form.querySelector('header');
                    const footer = form.querySelector('footer');
                    const body = form.querySelector('.lab-upload-body');
                    const before = [header.offsetTop, footer.offsetTop];
                    body.scrollTop = body.scrollHeight;
                    return before.every((offset, index) => offset === [header.offsetTop, footer.offsetTop][index]);
                });
                assert.ok(pinned);
            }
            await page.screenshot({ path: `${preview}-selected.png` });
            await submit.click();
            await page.getByText('附件校验失败，请重新选择', { exact: true }).waitFor();
            assert.equal(uploads, 1);
            assert.equal(await page.locator('#lab-file-name').textContent(), report.name);
            assert.ok(await page.locator('#lab-attachment-name').isHidden());
            await page.locator('#lab-attachment').setInputFiles(attachment);
            await submit.click();
            await page.getByText('文件已送达服务器，正在提交至实验站…', { exact: true }).waitFor();
            assert.equal(await page.locator('#lab-upload-progress').evaluate(element => element.value), 100);
            assert.ok(await close.isDisabled());
            assert.ok(await page.locator('#lab-upload-cancel').isDisabled());
            assert.ok(await submit.isDisabled());
            await page.keyboard.press('Escape');
            await page.mouse.click(2, 2);
            await page.locator('#lab-upload-form').dispatchEvent('submit');
            assert.ok(await dialog.isVisible());
            assert.equal(uploads, 2);
            await page.screenshot({ path: `${preview}-uploading.png` });
            releaseUpload();
            await page.getByText('文件已发送，但提交状态刷新失败，请刷新任务或到实验站核对，勿重复提交', { exact: true }).waitFor();
            assert.ok(await dialog.isHidden());
            const verify = row('report').locator('[data-lab-verify]');
            await verify.waitFor();
            assert.equal(await row('report').locator('[data-lab-upload]:enabled').count(), 0);
            await preKind.check();
            assert.ok(await preTrigger.isEnabled(), '结果待核实只锁定这一份报告');
            await reportKind.check();
            assert.ok(await verify.isEnabled());
            failedStatus = true;
            const readsBeforeVerify = statusReads;
            await verify.click();
            await ready.waitFor();
            assert.equal(statusReads, readsBeforeVerify + 1);
            assert.match(await row('report').innerText(), /待核实/);
            assert.ok(await verify.isEnabled());
            assert.equal(await row('report').locator('[data-lab-upload]:enabled').count(), 0);
            await row('report').locator('[data-lab-detail]').click();
            await info.waitFor();
            assert.match(await info.innerText(), /状态读取失败，请刷新重试/);
            assert.equal(await info.getByRole('button', {name:/^(重新)?提交实验报告/}).count(), 0);
            await page.keyboard.press('Escape');
            assert.equal(uploads, 2, '核实结果失败不能自动重传');
            failedStatus = false;
            await page.locator('#lab-refresh').click();
            await ready.waitFor();
            await tab('submitted').click();
            await trigger.waitFor();
            assert.ok(await trigger.isEnabled());
            assert.ok(await verify.isHidden());
            await trigger.click();
            await dialog.waitFor();
            if (theme === 'workspace' && (width === 390 || width === 1440)) {
                const large = width === 390;
                const firstName = large ? '02-first.jpg' : `02-${'图'.repeat(82)}.jpg`;
                const expectedName = large ? '02-first-合并.pdf' : '实验报告-合并.pdf';
                assert.notEqual(await page.locator('#lab-file').getAttribute('multiple'), null);
                assert.equal(await page.locator('#lab-attachment').getAttribute('accept'), null);
                await selectImages(page, large, firstName);
                // 三张 3500px 照片会按体积多次压缩；若出错应直接报告文件校验提示。
                await previewLink.or(page.locator('#lab-file-error:not(:empty)')).waitFor();
                assert.equal(await page.locator('#lab-file-error').textContent(), '');
                await previewLink.waitFor({ state: 'visible' });
                assert.equal(await previewLink.getAttribute('target'), '_blank');
                assert.equal(await dialog.locator('iframe, img').count(), 0);
                assert.equal(await dialog.getByRole('button', { name: '下一页', exact: true }).count(), 0);
                assert.equal(await page.locator('#lab-file-name').textContent(), expectedName);
                assert.equal((await page.locator('#lab-file-size').textContent()).includes('已自动压缩'), large);
                assert.ok(await page.locator('.lab-upload-body').evaluate(body => body.scrollWidth <= body.clientWidth + 1));
                await page.screenshot({ path: `${preview}-image-selected.png` });
                assert.equal(uploads, 2);
                const pdf = await previewLink.evaluate(async link => {
                    const blob = await (await fetch(link.href)).blob();
                    return new Promise(resolve => {
                        const reader = new FileReader();
                        reader.onload = () => resolve(reader.result.split(',')[1]);
                        reader.readAsDataURL(blob);
                    });
                });
                const bytes = Buffer.from(pdf, 'base64');
                preparedReport = { name: expectedName, bytes };
                assert.ok(bytes.length <= 20 * 1024 * 1024);
                if (large) assert.ok(bytes.length <= 3.5 * 1024 * 1024, `photo PDF has ${bytes.length} bytes before form overhead`);
                assert.ok(bytes.toString('latin1', 0, 150).includes(`/Type /Pages /Count ${large ? 3 : 2}`));
                const xref = Number(bytes.subarray(-48).toString().match(/startxref\n(\d+)/)[1]);
                assert.equal(bytes.toString('ascii', xref, xref + 4), 'xref');
                fs.writeFileSync(`${preview}-image-report.pdf`, bytes);
            } else if ((theme === 'workspace' && width === 320) || (theme === 'glass' && width === 1099) || template === 'legacy') {
                const input = page.locator('#lab-file');
                assert.match(await input.getAttribute('accept'), /\.doc,\.docx/);
                assert.match(await page.locator('#lab-file-hint').innerText(), /上传至本站/);
                await page.locator('#lab-attachment').setInputFiles(attachment);
                await input.setInputFiles(word);
                await page.getByText(/正在排队转换/).waitFor();
                assert.ok(await submit.isDisabled());
                await previewLink.waitFor();
                assert.equal(uploads, 2, '转换 Word 不应自动提交报告');
                assert.equal(conversions, 1);
                assert.match(await page.locator('#lab-file-preparing').innerText(), /核对.*公式.*表格.*分页/);
                assert.ok(await page.locator('.lab-upload-body').evaluate(body => body.scrollWidth <= body.clientWidth + 1));
                assert.equal(await page.locator('#lab-attachment-name').textContent(), attachment.name);
                const name = word.name.replace('.docx', '.pdf');
                assert.equal(await page.locator('#lab-file-name').textContent(), name);
                const bytes = Buffer.from(await previewLink.evaluate(async link =>
                    Array.from(new Uint8Array(await (await fetch(link.href)).arrayBuffer()))));
                assert.deepEqual(bytes, wordPdf);
                preparedReport = { name, bytes };
                assert.ok(await page.locator('#lab-file-preparing').evaluate(status =>
                    status.getBoundingClientRect().bottom <= status.closest('.lab-upload-body').getBoundingClientRect().bottom + 1));
                await page.screenshot({ path: `${preview}-word-selected.png` });
                assert.equal(cleanups, 1);
            } else {
                await page.locator('#lab-file').setInputFiles(report);
            }
            await page.locator('#lab-attachment').setInputFiles(attachment);
            if (preparedReport) {
                const form = page.locator('#lab-upload-form');
                const verifyLocked = async () => {
                    assert.ok(await previewButton.isVisible());
                    assert.ok(await submit.isHidden() && await submit.isDisabled());
                    await form.dispatchEvent('submit');
                    await form.evaluate(form => form.requestSubmit());
                    assert.equal(uploads, 2);
                };
                await verifyLocked();
                if (template === 'legacy') {
                    await page.evaluate(() => { window.originalOpen = window.open; window.open = () => null; });
                    await previewButton.click();
                    assert.match(await page.locator('#lab-upload-status').textContent(), /预览未打开/);
                    await verifyLocked();
                    await page.evaluate(() => { window.open = window.originalOpen; });
                }
                await openPreview(previewButton, width === 1099);
                assert.equal(uploads, 2);
                assert.ok(await submit.isVisible() && await submit.isEnabled());
                assert.match(await submit.textContent(), /已预览.*确认提交报告与附件/);
                assert.equal(await page.locator('#lab-attachment-name').textContent(), attachment.name);
                await form.evaluate(form => form.requestSubmit());
                assert.equal(uploads, 2);
                await page.screenshot({ path: `${preview}-confirm.png` });
                if (template === 'legacy') {
                    await page.locator('#lab-file').setInputFiles(word);
                    await previewButton.waitFor();
                    await verifyLocked();
                    await openPreview(previewLink);
                    await page.locator('#lab-upload-cancel').click();
                    assert.equal(uploads, 2);
                    await trigger.click();
                    await page.locator('#lab-file').setInputFiles(word);
                    await previewButton.waitFor();
                    await verifyLocked();
                    await openPreview(previewButton);
                    await page.locator('#lab-attachment').setInputFiles(attachment);
                }
            }
            await submit.click();
            await page.getByText('文件已发送并已刷新状态，请核对下方文件名与原站状态', { exact: true }).waitFor();
            assert.ok(await dialog.isHidden());
            assert.equal(await page.locator('#lab-message').evaluate(el => el.classList.contains('lab-error')), false);
            assert.equal(await trigger.isDisabled(), false);
            expire = true;
            await page.locator('#lab-semester').selectOption('spring');
            await page.locator('#lab-password').waitFor({ state: 'visible' });
            assert.equal(await page.locator('#lab-password').evaluate(el => el === document.activeElement), true);
            assert.equal(await page.locator('#lab-unbind').isEnabled(), true);
            assert.equal(uploads, 3);
            assert.deepEqual(errors, []);
            await context.close();
        }
        console.log(`Lab submission: ${scenarios.length} desktop/tablet/mobile/theme scenarios passed; previews: ${output}`);
    } finally {
        await browser.close();
        server.close();
    }
})().catch(error => { console.error(error); process.exit(1); });
