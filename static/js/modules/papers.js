import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { openUiModal, closeUiModal, focusUiElement, registerModalCleanup, urpUi } from './ui.js';
import { convertImageReport } from './lab-report-pdf.js?v=4';

const byId = name => document.getElementById('papers-' + name);
const maxBytes = 20 * 1024 * 1024;
const statuses = {
    pending: '待审核', published: '已发布', rejected: '已退回', removed: '已下架', withdrawn: '已撤回',
};

function sizeLabel(bytes) {
    return bytes < 1024 * 1024 ? Math.ceil(bytes / 1024) + ' KB' : (bytes / 1024 / 1024).toFixed(1) + ' MB';
}

function node(tag, text, className) {
    const el = document.createElement(tag);
    if (text) el.textContent = text;
    if (className) el.className = className;
    return el;
}

function row(paper, mine, open, download, paused) {
    const li = node('li');
    const main = node('div');
    const heading = node('h3', paper.title);
    main.append(heading);
    if (mine) {
        const status = node('span', statuses[paper.status] || '未知状态', 'papers-tag');
        status.dataset.status = paper.status;
        heading.prepend(status);
    }
    const date = mine ? paper.created_at : paper.published_at;
    const meta = [paper.course, paper.year && paper.year + ' 年', 'PDF ' + sizeLabel(paper.size)];
    const details = node('p', meta.filter(Boolean).join(' · '));
    if (date) details.append(' · ', node('time', date.slice(0, 10) + (mine ? ' 上传' : ' 发布')));
    main.append(details);
    if (mine && paper.original_name) main.append(node('p', '原文件名：' + paper.original_name));
    if (mine && paper.reason) main.append(node('p', '原因：' + paper.reason, 'papers-error'));
    const feedback = node('p');
    feedback.setAttribute('role', 'status');
    main.append(feedback);
    li.append(main);

    const actions = node('div', '', 'papers-actions');
    const add = (label, handler, className) => {
        const button = node('button', label, 'btn-secondary');
        if (className) button.classList.add(className);
        button.type = 'button';
        button.setAttribute('aria-label', label + '《' + paper.title + '》');
        if (label !== '下载') button.setAttribute('aria-haspopup', 'dialog');
        button.addEventListener('click', () => handler(button));
        actions.append(button);
    };
    if (!mine || paper.status === 'published') add('下载', button => download(paper, button, feedback), 'papers-download');
    if (!mine) add('举报', button => open('report', button, paper, feedback), 'papers-report');
    else if (['pending', 'published'].includes(paper.status)) add('撤回', button => open('withdraw', button, paper));
    else if (!paused && paper.status === 'rejected') add('重新上传', button => open('upload', button, paper));
    if (actions.childElementCount) li.append(actions);
    return li;
}

export function mountPapers() {
    const scope = pageResources('papers').capture();
    const account = state.currentUsername;
    const generation = state.academicCacheGeneration;
    const status = byId('status');
    const list = byId('list');
    const query = byId('query');
    const retry = byId('retry');
    const pages = byId('pages');
    const refresh = byId('refresh');
    let mine = false;
    let search = '';
    let page = 1;
    let reading;

    async function request(path, options = {}) {
        const response = await scope.request('/api/papers' + path, {
            cache: 'no-store',
            headers: { 'X-Paper-Account': encodeURIComponent(account) },
            ...options,
        }, globalThis.apiClient.request);
        if (response.ok && path.endsWith('/download') && /^application\/pdf\b/i.test(response.headers.get('Content-Type'))) {
            return { file: await response.blob(), disposition: response.headers.get('Content-Disposition') };
        }
        const result = await response.json().catch(() => null);
        if (!response.ok || !result?.success || path.endsWith('/download')) {
            const fallback = response.status === 413 ? '上传文件过大，请选择较小的 PDF。' : '无法确认请求结果，请刷新后核对。';
            throw new Error(result?.message || fallback);
        }
        return result.data;
    }

    async function download(paper, button, feedback) {
        if (button.disabled) return;
        button.disabled = true;
        button.textContent = '下载中…';
        feedback.textContent = '';
        try {
            const pdf = await request('/' + paper.id + '/download', { timeout: 60000 });
            if (!scope.isActive()) return;
            urpUi.savePaperPdf(pdf, paper.download_name);
        } catch (error) {
            feedback.className = 'papers-error';
            feedback.textContent = error.message;
        } finally {
            button.disabled = false;
            button.textContent = '下载';
        }
    }

    async function load(target = 1, focus = false, notice = '') {
        reading?.abort();
        reading = new AbortController();
        const { signal } = reading;
        page = target;
        list.replaceChildren();
        pages.hidden = retry.hidden = refresh.disabled = true;
        status.classList.remove('papers-error');
        status.textContent = notice + '正在读取试卷…';
        if (focus) {
            status.focus({ preventScroll: true });
            status.scrollIntoView({ block: 'start' });
        }
        try {
            const params = new URLSearchParams({ page, page_size: 12, q: search });
            const data = await request((mine ? '/mine?' : '?') + params, { signal });
            if (!scope.isActive() || signal.aborted) return;
            const last = Math.max(1, Math.ceil(data.total / data.page_size));
            if (page > last) return load(last, focus, notice);
            byId('upload').disabled = Boolean(data.upload_paused);
            byId('paused').hidden = !data.upload_paused;
            list.replaceChildren(...data.items.map(item => row(item, mine, open, download, data.upload_paused)));
            const summary = data.total
                ? (search ? '“' + search + '” · ' : '') + '共 ' + data.total + ' 份试卷'
                : search ? '没有找到匹配的试卷，请换个关键词。'
                    : mine ? '你还没有上传试卷。上传后可在这里查看审核进度。' : '还没有已发布的试卷。欢迎上传历年试卷，管理员审核通过后即可下载。';
            status.textContent = notice + summary;
            byId('page').textContent = page + ' / ' + last;
            byId('prev').disabled = page <= 1;
            byId('next').disabled = page >= last;
            pages.hidden = last <= 1;
        } catch (error) {
            if (!scope.isActive() || signal.aborted) return;
            status.textContent = notice + error.message;
            status.classList.add('papers-error');
            retry.hidden = false;
        } finally {
            if (scope.isActive() && !signal.aborted) refresh.disabled = false;
        }
    }

    function select(personal, notice = '') {
        mine = personal;
        byId('public').setAttribute('aria-pressed', String(!mine));
        byId('mine').setAttribute('aria-pressed', String(mine));
        search = query.value = '';
        return load(1, false, notice);
    }

    const open = setupDialog(scope, request, action => {
        if (action === 'upload') select(true, '已提交审核。');
        if (action === 'withdraw') load(page, true, '已撤回试卷。');
    });
    scope.listen(byId('public'), 'click', () => select(false));
    scope.listen(byId('mine'), 'click', () => select(true));
    scope.listen(byId('upload'), 'click', event => open('upload', event.currentTarget));
    scope.listen(byId('search'), 'submit', event => {
        event.preventDefault();
        search = query.value.trim();
        load();
    });
    scope.listen(query, 'input', () => {
        if (!query.value && search) { search = ''; load(); }
    });
    scope.listen(retry, 'click', () => load(page, true));
    scope.listen(refresh, 'click', () => load(page));
    scope.listen(byId('prev'), 'click', () => load(page - 1, true));
    scope.listen(byId('next'), 'click', () => load(page + 1, true));
    scope.addCleanup(() => {
        reading?.abort();
        list.replaceChildren();
        pages.hidden = retry.hidden = true;
        byId('paused').hidden = true;
        byId('upload').disabled = false;
        query.value = status.textContent = byId('page').textContent = '';
    });
    scope.addCleanup(store.subscribe(current => {
        if (current.isGuestMode || current.currentUsername !== account || current.academicCacheGeneration !== generation) {
            scope.dispose();
            status.textContent = '账号已切换，请重新进入此页面。';
        }
    }));
    return select(false);
}

function setupDialog(scope, request, completed) {
    const modal = byId('modal');
    const form = byId('form');
    const submit = byId('submit');
    const close = byId('close');
    const cancel = byId('cancel');
    const fields = byId('upload-fields');
    const reason = byId('reason');
    const picker = byId('file');
    const fileStatus = byId('file-status');
    const title = byId('title');
    const course = byId('course');
    const year = byId('year');
    const check = byId('check');
    const message = byId('message');
    const modes = {
        upload: ['上传试卷', '提交审核'],
        report: ['举报试卷', '提交举报'],
        withdraw: ['撤回试卷', '确认撤回'],
    };
    let action, item, conversion, file, suggestedTitle, sending, reportFeedback;

    function clearFile() {
        conversion?.abort();
        file = null;
        if (check.href) URL.revokeObjectURL(check.href);
        check.removeAttribute('href');
        check.removeAttribute('download');
        check.hidden = true;
        fileStatus.textContent = '';
        fileStatus.classList.remove('papers-error');
        byId('confirmed').checked = false;
    }

    function lock(busy) {
        sending = busy;
        modal.dataset.dismissible = String(!busy);
        close.disabled = cancel.disabled = busy;
        submit.disabled = busy || (action === 'upload' && !file);
        fields.disabled = busy || action !== 'upload';
        reason.disabled = busy || action !== 'report';
    }

    function reset() {
        action = item = reportFeedback = null;
        suggestedTitle = '';
        clearFile();
        lock(false);
        form.reset();
        message.textContent = byId('context').textContent = '';
    }

    registerModalCleanup(modal.id, reset);
    scope.addCleanup(() => {
        if (state.uiModalState.activeModal === modal) closeUiModal(modal, { restoreFocus: false });
        registerModalCleanup(modal.id, null);
    });
    for (const button of [close, cancel]) scope.listen(button, 'click', () => closeUiModal(modal));
    scope.listen(picker, 'change', async () => {
        clearFile();
        message.textContent = '';
        submit.disabled = true;
        const files = Array.from(picker.files);
        if (!files.length) return;
        conversion = new AbortController();
        const { signal } = conversion;
        const first = files[0];
        try {
            let pdf;
            if (files.length === 1 && /\.pdf$/i.test(first.name)) {
                if (first.size > maxBytes) throw new Error('PDF 不能超过 20 MB。');
                if (await first.slice(0, 5).text() !== '%PDF-') throw new Error('文件不是有效的 PDF，请重新选择。');
                pdf = first;
            } else if (files.every(image => /\.(png|jpe?g)$/i.test(image.name))) {
                if (files.length > 200) throw new Error('一次最多选择 200 张图片。');
                fileStatus.textContent = '正在将图片合并成 PDF…';
                const result = await convertImageReport(files, maxBytes, {
                    signal, fallbackName: '试卷', preferredBytes: maxBytes,
                    onCompress: () => { fileStatus.textContent = '正在压缩图片…'; },
                });
                if (signal.aborted) return;
                pdf = result.file;
                check.href = URL.createObjectURL(pdf);
                check.download = pdf.name;
                check.hidden = false;
            } else {
                throw new Error('请选择一份 PDF，或一组 JPG、PNG 图片。两种方式不能混用。');
            }
            if (signal.aborted) return;
            file = pdf;
            if (!title.value.trim() || title.value === suggestedTitle) {
                suggestedTitle = first.name.replace(/\.[^.]+$/, '').trim().slice(0, 100);
                title.value = suggestedTitle;
            }
            fileStatus.textContent = pdf.name + ' · ' + sizeLabel(pdf.size);
            submit.disabled = false;
        } catch (error) {
            if (signal.aborted) return;
            picker.value = '';
            fileStatus.classList.add('papers-error');
            fileStatus.textContent = error.message;
        }
    });

    scope.listen(form, 'submit', async event => {
        event.preventDefault();
        if (!action || sending || !form.reportValidity()) return;
        let body;
        let path;
        message.classList.add('papers-error');
        if (action === 'upload') {
            if (!file) return;
            const name = title.value.trim().replace(/(?:\.pdf)+$/i, '').trim();
            const currentYear = new Date(Date.now() + 8 * 3600000).getUTCFullYear();
            if (!name || name.length > 100) {
                title.focus();
                message.textContent = '试卷名称请填写 1 至 100 个字。';
                return;
            }
            if (!course.value.trim()) {
                course.focus();
                message.textContent = '请填写课程名称。';
                return;
            }
            if (year.value && (Number(year.value) < 1900 || Number(year.value) > currentYear)) {
                year.focus();
                message.textContent = '年份应在 1900 至 ' + currentYear + ' 之间。';
                return;
            }
            body = new FormData();
            body.append('file', file);
            body.append('title', name);
            body.append('course', course.value.trim());
            body.append('year', year.value);
            body.append('confirmed', '1');
            path = '';
        } else {
            if (action === 'report' && !reason.value.trim()) {
                reason.focus();
                message.textContent = '请填写举报原因。';
                return;
            }
            body = JSON.stringify(action === 'report' ? { reason: reason.value.trim() } : {});
            path = '/' + item.id + '/' + action;
        }
        lock(true);
        message.classList.remove('papers-error');
        message.textContent = action === 'upload' ? '正在上传试卷，请稍候…' : '正在提交…';
        message.focus({ preventScroll: true });
        const current = action;
        try {
            await request(path, { method: 'POST', body, timeout: current === 'upload' ? 120000 : 15000 });
        } catch (error) {
            if (!scope.isActive() || action !== current) return;
            lock(false);
            message.classList.add('papers-error');
            message.textContent = ['TIMEOUT', 'NETWORK_ERROR'].includes(error.code)
                ? '网络异常，提交结果未知。请先关闭弹窗，刷新核对后再试。' : error.message;
            return;
        }
        if (!scope.isActive() || action !== current) return;
        if (current === 'report') {
            reportFeedback.className = 'papers-success';
            reportFeedback.textContent = '已向管理员提交举报。';
        }
        closeUiModal(modal);
        completed(current);
    });

    return (mode, trigger, paper, feedback) => {
        reset();
        action = mode;
        item = paper;
        reportFeedback = feedback;
        const [heading, label] = modes[mode];
        byId('modal-title').textContent = heading;
        submit.textContent = label;
        submit.classList.toggle('btn-danger', mode === 'withdraw');
        if (mode === 'upload' && paper) {
            byId('modal-title').textContent = '重新上传试卷';
            title.value = paper.title;
            course.value = paper.course;
            year.value = paper.year ?? '';
            byId('context').replaceChildren(node('strong', '上次退回原因'), node('br'), paper.reason);
        } else {
            byId('context').textContent = paper ? '《' + paper.title + '》' : '';
        }
        byId('report-field').hidden = mode !== 'report';
        byId('warning').hidden = mode !== 'withdraw';
        fields.hidden = mode !== 'upload';
        lock(false);
        modal.setAttribute('aria-describedby', mode === 'withdraw' ? 'papers-context papers-warning'
            : mode === 'report' ? 'papers-context' : paper ? 'papers-context papers-hint' : 'papers-hint');
        // WebKit 点击按钮时不一定聚焦，共享弹窗用当前焦点记住返回位置。
        focusUiElement(trigger);
        openUiModal(modal, { initialFocusSelector: mode === 'withdraw' ? '#papers-cancel' : '#papers-close' });
        form.querySelector('.papers-fields').scrollTop = 0;
    };
}
