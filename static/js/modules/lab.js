import { getDeviceId } from './auth.js';
import { convertImageReport } from './lab-report-pdf.js?v=3';
import { convertWordReport } from './lab-word-pdf.js?v=1';
import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { closeUiModal, openUiModal, registerModalCleanup } from './ui.js';
import { buildLabRows, byCourse, isTaskActive, kindLabel, labButton, labFieldList, labNode, labRowElement, optionLabel, reportKinds } from './lab-reports.js';

const resources = pageResources('lab');

let pending = null;
let busy = false;
let rows = [];
let reportKind = 'report';
let tab = null;
let info = null;
const tabButtons = new Map();
let currentListing = null;
let currentStudentId = '';
let pollTimerId = null;
let pollingInFlight = false;
let allBackgroundTasks = [];
let accountWatcherBound = false;
const backgroundTasks = new Map();
const uploadStates = new Map();
const el = id => document.getElementById(id);
const headers = () => ({ 'X-Device-ID': getDeviceId() });
const uploadModal = () => el('lab-upload-modal');
const uploadFields = ['file', 'attachment'];
const maxFileSize = 20 * 1024 * 1024;
const POLL_INTERVAL_MS = 2500;
const unverifiedMessage = '未能确认文件上传结果，请先刷新任务或到实验站核对，勿重复提交';
const acceptedFallbackMessage = '文件已传至服务器，正在后台提交至教务，现在可以离开页面';
const lockedMessage = '这份报告正在提交或待核实，请关闭后核对状态，勿重复提交。';

function focusElement(node) {
    if (!node || typeof node.focus !== 'function') return;
    try { node.focus({ preventScroll: true }); } catch { node.focus(); }
}

function message(value, error = false, reportKey = '') {
    const box = el('lab-message');
    box.textContent = value;
    box.classList.toggle('lab-error', error);
    if (reportKey) {
        box.append(labButton('查看结果', 'lx-inline-action', event => {
            const row = rows.find(entry => entry.key === reportKey);
            showInfo(row ? 'detail' : 'history', event.currentTarget, row);
        }));
    }
}

function isSlotLocked(key) {
    if (uploadStates.has(key)) return true;
    const task = backgroundTasks.get(key);
    return isTaskActive(task) || task?.status === 'unverified';
}

function setBusy(value) {
    busy = value;
    for (const id of ['lab-query', 'lab-refresh', 'lab-disconnect', 'lab-account-open', 'lab-history-open', 'lab-save']) {
        el(id).disabled = value;
    }
    for (const id of ['lab-semester', 'lab-mode', 'lab-course']) {
        const select = el(id);
        select.disabled = value || select.children.length < 2;
    }
    el('lab-unbind').disabled = value || el('lab-disconnect').hidden;
    el('lab-list').setAttribute('aria-busy', String(value));
    for (const kind of reportKinds) {
        el('lab-kind-' + kind).disabled = value || !rows.some(row => row.kind === kind);
    }
    for (const button of tabButtons.values()) button.disabled = value;
    for (const row of rows) {
        if (row.name) row.name.disabled = value;
        if (row.primary) row.primary.disabled = value || row.status === 'sending';
        if (row.verify) row.verify.disabled = value;
    }
}

function showResults(visible) {
    el('lab-results').hidden = !visible;
    el('lab-format-hint').hidden = visible;
    el('lab-refresh').hidden = !visible;
    el('lab-account-open').hidden = !visible;
}

function showLabLogin() {
    el('lab-connection').hidden = false;
    showResults(false);
    renderBackgroundTasks();
    el('lab-password').focus?.();
}

async function api(url, options = {}) {
    const operation = resources.capture();
    const response = await operation.wait(resources.fetch(url, { ...options, headers: { ...headers(), ...(options.headers || {}) } }));
    const type = response.headers.get('content-type') || '';
    const data = type.includes('application/json') ? await operation.wait(response.json()) : null;
    if (!response.ok || !data || !data.success) {
        if (data?.code === 'LAB_SESSION_EXPIRED') showLabLogin();
        throw new Error(data?.message || '实验站请求失败');
    }
    return data;
}

function resultSummary(data) {
    const kind = byCourse(data) ? '条课程实验任务（按课程）' : '项实验项目';
    return `已查询到 ${data.items.length} ${kind}`;
}

function fillSelect(id, options = [], value) {
    const select = el(id);
    select.replaceChildren();
    options.forEach(item => {
        const option = document.createElement('option');
        option.value = item.value;
        option.textContent = item.label;
        select.append(option);
    });
    select.value = value ?? options[0]?.value ?? '';
    const field = el(id + '-field');
    field.hidden = !options.length;
    field.classList.toggle('is-single', options.length < 2);
    select.disabled = busy || options.length < 2;
    const label = optionLabel(options, select.value);
    el(id + '-label').textContent = id === 'lab-semester' ? shortSemester(label)
        : id === 'lab-course' && !select.value ? '选择课程' : label;
}

function shortSemester(label) {
    const term = /^(\d{4})\s*[-–—]\s*(\d{4})\s*学年\s*([秋春])(?:季|学期)?(?:[（(]两学期[）)])?$/.exec(label);
    return term ? (term[3] === '秋' ? term[1] : term[2]) + ' ' + term[3] + '季' : label;
}

function listingQuery(semester, mode, course) {
    let query = 'semester=' + encodeURIComponent(semester);
    if (mode) query += '&mode=' + encodeURIComponent(mode);
    if (course != null) query += '&course=' + encodeURIComponent(course);
    return query;
}

function slotKey(semester, mode, course, taskKey, kind) {
    return JSON.stringify([currentStudentId, semester || '', mode || '', course ?? '', taskKey || '', kind || '']);
}

function uploadKey(data, item, kind) {
    const course = data.courses?.length ? (data.course ?? '') : '';
    return slotKey(data.semester, data.mode, course, item.task_key || item.id, kind);
}

function taskKeyForRecord(task) {
    return slotKey(task.semester, task.mode, task.course ?? '', task.task_key || task.item_id, task.kind);
}

function statusMeta(task) {
    if (task.status === 'queued' || task.status === 'uploading') {
        return {
            tone: 'is-active',
            badge: '后台提交中',
            text: task.message || acceptedFallbackMessage,
        };
    }
    if (task.status === 'succeeded') {
        return {
            tone: 'is-success',
            badge: '后台提交成功',
            text: task.message || '已提交至教务并刷新状态',
        };
    }
    if (task.status === 'unverified') {
        return {
            tone: 'is-warning',
            badge: '提交结果待核实',
            text: task.error_detail || task.message || unverifiedMessage,
        };
    }
    return {
        tone: 'is-failed',
        badge: '后台提交失败',
        text: task.error_detail || task.message || '后台提交失败，请重新提交',
    };
}

function clearPollTimer() {
    if (pollTimerId !== null) {
        resources.clearTimeout(pollTimerId);
        pollTimerId = null;
    }
}

function hasActiveBackgroundTasks() {
    return allBackgroundTasks.some(isTaskActive);
}

function scheduleBackgroundPoll() {
    clearPollTimer();
    if (!hasActiveBackgroundTasks()) return;
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
    pollTimerId = resources.setTimeout(() => {
        pollTimerId = null;
        return fetchBackgroundTasks({ announceTransitions: true });
    }, POLL_INTERVAL_MS);
}

function applyTaskReportToListing(task, justFinished) {
    if (!currentListing || !task.report_status) return;
    const key = taskKeyForRecord(task);
    const matches = currentListing.items.filter(item => uploadKey(currentListing, item, task.kind) === key);
    if (matches.length !== 1) return;
    const matched = matches[0];
    // 老的后台任务快照不能覆盖后来在实验站读到的退回、评阅或新文件。
    if (!justFinished && matched.reports?.[task.kind]) return;
    if (!matched.reports) matched.reports = {};
    matched.reports[task.kind] = task.report_status;
}

function syncTaskIndex(tasks, { announceTransitions = false } = {}) {
    const previousById = new Map(allBackgroundTasks.map(item => [item.task_id, item]));
    const latestBySlot = new Map();
    const deduped = [];
    for (const task of tasks) {
        const key = taskKeyForRecord(task);
        if (!latestBySlot.has(key)) {
            latestBySlot.set(key, task);
            deduped.push(task);
        }
    }
    backgroundTasks.clear();
    for (const [key, task] of latestBySlot.entries()) {
        backgroundTasks.set(key, task);
        if (task.status === 'succeeded' || task.status === 'failed') {
            if (uploadStates.get(key) === 'uploading') uploadStates.delete(key);
        }
    }
    allBackgroundTasks = deduped;

    let transitionNotice = null;
    for (const task of deduped) {
        const prev = previousById.get(task.task_id);
        if (task.status === 'succeeded' && task.report_status) {
            applyTaskReportToListing(task, isTaskActive(prev));
        }
        if (announceTransitions && prev && isTaskActive(prev) && !isTaskActive(task)) {
            const label = kindLabel(task.kind);
            const titlePrefix = task.task_title ? `${task.task_title} ` : '';
            if (task.status === 'succeeded') {
                transitionNotice = { text: `${titlePrefix}${label}已后台提交至教务`, error: false, key: taskKeyForRecord(task) };
            } else if (task.status === 'unverified') {
                transitionNotice = { text: `${titlePrefix}${label}：${task.message || unverifiedMessage}`, error: true };
            } else {
                transitionNotice = {
                    text: `${titlePrefix}${label}后台提交失败：${task.error_detail || task.message || '请重新提交'}`,
                    error: true,
                };
            }
        }
    }
    if (transitionNotice) message(transitionNotice.text, transitionNotice.error, transitionNotice.key);
}

function upsertSingleTask(task) {
    if (!task?.task_id) return;
    const filtered = allBackgroundTasks.filter(item => item.task_id !== task.task_id && taskKeyForRecord(item) !== taskKeyForRecord(task));
    syncTaskIndex([task, ...filtered], { announceTransitions: false });
}

function renderBackgroundTasks() {
    const panel = el('lab-bg-tasks');
    const list = el('lab-bg-tasks-list');
    const title = el('lab-bg-tasks-title');
    const note = el('lab-bg-tasks-note');
    if (!panel || !list) return;

    const activeTasks = allBackgroundTasks.filter(isTaskActive);
    const focusedTask = document.activeElement?.dataset?.dismissLabTask;
    const waiting = allBackgroundTasks.filter(task => task.status === 'unverified').length;
    el('lab-history-bar').hidden = el('lab-results').hidden && !allBackgroundTasks.length;
    el('lab-history-summary').textContent = activeTasks.length ? activeTasks.length + ' 份提交中'
        : waiting ? waiting + ' 份待核实' : allBackgroundTasks.length ? '查看记录' : '暂无记录';
    panel.hidden = info?.type !== 'history';
    if (panel.hidden) return;
    list.replaceChildren();
    if (!allBackgroundTasks.length) {
        title.textContent = '暂无后台提交记录';
        note.textContent = '';
        return;
    }

    if (title) {
        title.textContent = activeTasks.length
            ? `后台提交中（${activeTasks.length} 项）`
            : '最近后台提交结果';
    }
    if (note) {
        note.textContent = activeTasks.length
            ? '文件已传至服务器，现在可以离开页面，回来可查看结果'
            : '离开页面期间完成的提交状态已保存';
    }

    allBackgroundTasks.forEach(task => {
        const meta = statusMeta(task);
        const row = document.createElement('div');
        row.className = `lab-bg-row ${meta.tone}`;

        const main = document.createElement('div');
        main.className = 'lab-bg-row-main';

        const head = document.createElement('div');
        head.className = 'lab-bg-row-head';

        const badge = document.createElement('span');
        badge.className = `lab-bg-badge ${meta.tone}`;
        badge.textContent = meta.badge;
        head.append(badge);

        const rowTitle = document.createElement('span');
        rowTitle.className = 'lab-bg-row-title';
        rowTitle.textContent = task.task_title ? `${task.task_title} ${kindLabel(task.kind)}` : kindLabel(task.kind);
        head.append(rowTitle);
        main.append(head);

        const fileMeta = document.createElement('div');
        fileMeta.className = 'lab-bg-row-meta';
        fileMeta.textContent = task.attachment_filename
            ? `报告：${task.report_filename} 附件：${task.attachment_filename}`
            : `报告：${task.report_filename}`;
        main.append(fileMeta);

        const detail = document.createElement('div');
        detail.className = 'lab-bg-row-detail';
        detail.textContent = meta.text;
        main.append(detail);

        row.append(main);

        if (!isTaskActive(task)) {
            const dismiss = document.createElement('button');
            dismiss.type = 'button';
            dismiss.className = 'btn-secondary lab-bg-dismiss';
            dismiss.dataset.dismissLabTask = task.task_id;
            dismiss.textContent = '关闭提示';
            dismiss.onclick = () => dismissBackgroundTask(task);
            row.append(dismiss);
        }

        list.append(row);
        if (focusedTask === task.task_id) focusElement(row.querySelector('.lab-bg-dismiss'));
    });
    panel.hidden = false;
}

async function dismissBackgroundTask(task) {
    const taskId = task.task_id;
    const operation = resources.capture();
    try {
        await operation.wait(api(`/api/lab/upload-tasks/${encodeURIComponent(taskId)}`, { method: 'DELETE' }));
        if (task.status === 'unverified' && backgroundTasks.get(taskKeyForRecord(task))?.task_id === taskId) {
            uploadStates.set(taskKeyForRecord(task), 'unverified');
        }
        allBackgroundTasks = allBackgroundTasks.filter(item => item.task_id !== taskId);
        syncTaskIndex(allBackgroundTasks, { announceTransitions: false });
        if (currentListing && !el('lab-results').hidden) render(currentListing);
        else renderBackgroundTasks();
        if (info?.type === 'history') focusElement(el('lab-info-close'));
    } catch (error) {
        if (error.name === 'AbortError') return;
        message(error.message, true);
    }
}

function clearBackgroundTaskCache() {
    backgroundTasks.clear();
    allBackgroundTasks = [];
    clearPollTimer();
    const list = el('lab-bg-tasks-list');
    if (list) list.replaceChildren();
    const panel = el('lab-bg-tasks');
    if (panel) panel.hidden = true;
    el('lab-history-bar').hidden = true;
    el('lab-history-summary').textContent = '';
}

export function resetLabState() {
    unmountLab();
    uploadStates.clear();
    currentStudentId = '';
    showResults(false);
    el('lab-connection').hidden = true;
    el('lab-password').value = '';
    el('lab-save').checked = false;
    el('lab-disconnect').hidden = true;
    for (const id of ['lab-student', 'lab-bound', 'lab-info-content', 'lab-upload-context',
        'lab-upload-old-report', 'lab-upload-old-attachment', 'lab-file-name', 'lab-attachment-name',
        'lab-course-label', 'lab-semester-label', 'lab-mode-label', 'lab-mode', 'lab-course', 'lab-semester']) {
        el(id).replaceChildren();
    }
    message('');
}

async function fetchBackgroundTasks({ announceTransitions = false } = {}) {
    if (pollingInFlight) return;
    pollingInFlight = true;
    const operation = resources.capture();
    const snapshot = allBackgroundTasks;
    try {
        const response = await operation.wait(resources.fetch('/api/lab/upload-tasks', { headers: headers() }));
        if (!response.ok) {
            if (response.status >= 500 && hasActiveBackgroundTasks()) scheduleBackgroundPoll();
            else if (response.status === 401 || response.status === 403) clearPollTimer();
            return;
        }
        const type = response.headers.get('content-type') || '';
        const payload = type.includes('application/json') ? await operation.wait(response.json()) : null;
        // 请求在途时可能已受理新报告、核实或移除旧记录。旧响应不能撤销新锁。
        if (snapshot !== allBackgroundTasks || !payload?.success || !Array.isArray(payload.data?.tasks)) {
            if (hasActiveBackgroundTasks()) scheduleBackgroundPoll();
            return;
        }
        syncTaskIndex(payload.data.tasks, { announceTransitions });
        if (pending && !pending.uploading && isSlotLocked(pending.key)) {
            pending.conflict = true;
            pending.reportPreparation?.abort();
            el('lab-file-preparing').textContent = '';
            syncUploadDialog();
            uploadStatus(lockedMessage, true);
        }
        if (currentListing && !el('lab-results').hidden) render(currentListing);
        else renderBackgroundTasks();
        if (payload.data.has_active || hasActiveBackgroundTasks()) scheduleBackgroundPoll();
        else clearPollTimer();
    } catch (error) {
        if (error.name === 'AbortError') return;
        if (hasActiveBackgroundTasks()) scheduleBackgroundPoll();
    } finally {
        if (operation.isActive()) pollingInFlight = false;
    }
}

// 只筛选列表视图。后台回写、核实和上传仍然使用完整的两类报告。
function kindRows() {
    return rows.filter(row => row.kind === reportKind);
}

function selectedTab(reports = kindRows()) {
    if (tab) return tab;
    return reports.some(r => r.group === 'todo') ? 'todo' : reports.some(r => r.group === 'submitted') ? 'submitted' : 'all';
}

function pickTab(value) {
    if (busy) return;
    tab = value;
    drawRows();
    focusElement(tabButtons.get(value));
}

function uploadLabel(row) {
    return (row.resubmit ? '重新提交' : '提交') + kindLabel(row.kind);
}

function startReport(row) {
    if (busy || pending || !rows.includes(row) || !row.available || isSlotLocked(row.key)) return;
    // 也可能从跨分栏的「查看结果」进入，此时列表里没有这份报告的按钮。
    const opener = info ? state.uiModalState.returnFocus : row.primary;
    if (info) closeUiModal(el('lab-info-modal'));
    const data = currentListing;
    openLabUpload(opener, row.report, {
        itemId: row.item.id, taskKey: row.item.task_key, semester: data.semester,
        mode: data.mode, course: data.courses?.length ? data.course : null,
        taskTitle: row.title, kind: row.kind, key: row.key, label: uploadLabel(row), resubmit: row.resubmit,
        summary: row.summary,
    });
}

function verificationButton(row, css) {
    const button = labButton('刷新核实', css, () => verifyReport(row));
    button.dataset.labVerify = row.kind;
    return button;
}

function reportAction(row) {
    if (row.status === 'verify') return verificationButton(row, 'lx-btn');
    if (!row.available) {
        return labButton('查看详情', 'lx-btn', event => showInfo('detail', event.currentTarget, row));
    }
    const uploading = row.status === 'sending';
    const css = row.status === 'not_submitted' ? 'lx-hot' :
        ['returned', 'failed'].includes(row.status) ? 'lx-tinted' : '';
    const button = labButton(uploading ? '提交中' : row.resubmit ? '重新提交' : '提交报告',
        'lx-btn ' + css, () => startReport(row));
    button.dataset.labUpload = row.kind;
    button.setAttribute('aria-label', uploading ? '后台提交中' : uploadLabel(row));
    button.setAttribute('aria-haspopup', 'dialog');
    button.disabled = uploading || busy;
    return button;
}

function drawRows() {
    const list = el('lab-list');
    const reports = kindRows();
    const selected = selectedTab(reports);
    el('lab-kinds').hidden = !reports.length;
    for (const kind of reportKinds) el('lab-kind-' + kind).checked = kind === reportKind;
    for (const [value, button] of tabButtons) {
        const count = value === 'all' ? reports.length : reports.filter(r => r.group === value).length;
        button.setAttribute('aria-pressed', String(value === selected));
        button.replaceChildren(button.dataset.label, labNode('span', '', count));
    }
    el('lab-tabs').hidden = !reports.length;
    list.replaceChildren();
    for (const row of rows) row.name = row.primary = row.verify = null;
    const visible = reports.filter(row => selected === 'all' || row.group === selected);
    const readOnly = selected === 'all' ? rows.filter(row => !row.kind) : [];
    if (!visible.length && !readOnly.length) {
        const empty = labNode('div', 'lx-empty');
        const data = currentListing;
        const reason = byCourse(data) ? '当前条件下暂无课程实验任务'
            : data.courses?.length && !data.course ? '请选择课程查看实验项目' : '当前条件下暂无实验项目';
        empty.append(labNode('h3', '', !rows.length ? reason
            : selected === 'todo' ? '当前没有待处理的报告' : '还没有已提交的报告'));
        if (rows.length) empty.append(labButton('查看全部' + kindLabel(reportKind), 'lx-btn', () => pickTab('all')));
        list.append(empty);
    }
    function appendRow(row) {
        row.primary = reportAction(row);
        row.verify = row.status === 'unknown' ? verificationButton(row, 'lx-inline-action') : null;
        const { article, name } = labRowElement(row, () => showInfo('detail', row.name, row),
            row.primary, row.verify, row.task && statusMeta(row.task));
        row.name = name;
        list.append(article);
    }
    visible.forEach(appendRow);
    // 无入口的任务保留在「全部」下方，不计入任一类型的报告份数。
    if (visible.length && readOnly.length) list.append(labNode('h3', 'lx-readonly-title', '仅可查看的实验任务'));
    readOnly.forEach(appendRow);
    setBusy(busy);
}

function render(data) {
    const active = document.activeElement;
    const modal = state.uiModalState;
    const previous = rows.find(row => row.name && [row.name, row.primary, row.verify].includes(modal.returnFocus || active));
    if (data !== currentListing || el('lab-list').hidden) {
        fillSelect('lab-semester', data.semesters, data.semester);
        fillSelect('lab-mode', data.modes, data.mode);
        fillSelect('lab-course', data.courses, data.course);
        el('lab-picker-divider').hidden = !data.semesters?.length || !data.modes?.length;
        el('lab-course-title').hidden = Boolean(data.courses?.length);
        el('lab-course-title').textContent = byCourse(data) ? '课程实验任务' : '实验项目';
    }
    currentListing = data;
    rows = buildLabRows(data, uploadKey, backgroundTasks, uploadStates);
    for (const row of rows) {
        row.group = row.status === 'submitted' ? 'submitted' : row.status === 'readonly' ? 'readonly' : 'todo';
    }
    if (!rows.some(row => row.kind === reportKind)) {
        reportKind = rows.find(row => row.kind)?.kind || 'report';
        tab = null;
    }
    showResults(true);
    el('lab-connection').hidden = true;
    drawRows();
    if (previous) {
        const next = rows.find(r => r.key === previous.key && r.item.id === previous.item.id);
        const old = modal.returnFocus || active;
        const control = old === previous.primary ? next?.primary : old === previous.verify ? next?.verify : next?.name;
        const replacement = (control && !control.disabled ? control : next?.name) || tabButtons.get(selectedTab());
        if (modal.returnFocus) modal.returnFocus = replacement;
        else if (!busy) focusElement(replacement);
    }
    if (info?.type === 'detail') {
        const current = rows.find(r => r.key === info.key && r.item.id === info.itemId);
        if (current) renderDetail(current);
        else closeUiModal(el('lab-info-modal'));
    }
    renderBackgroundTasks();
}

function renderDetail(row) {
    const content = el('lab-info-content');
    const focusedAction = content.contains?.(document.activeElement) ? document.activeElement.textContent : null;
    const identity = labNode('div', 'lx-identity');
    identity.append(labNode('strong', '', row.title), labNode('span', '', row.summary));
    const fields = [...row.fields];
    for (const kind of reportKinds) {
        const report = row.item.reports?.[kind];
        const label = kindLabel(kind);
        if (report?.label || row.item[kind]) fields.push([label, report?.label || '尚未查询']);
        if (report?.file_name) fields.push([label + '文件', report.file_name]);
        if (report?.attachment_name) fields.push([label + '附件', report.attachment_name]);
        if (!row.item[kind]) fields.push([label + '入口', '实验站未提供提交入口']);
    }
    content.replaceChildren(identity, labFieldList(fields));
    if (row.task) content.append(labNode('p', 'lx-caption', statusMeta(row.task).text));
    if (row.status === 'verify') content.append(labNode('p', 'lx-guard', unverifiedMessage));
    if (!row.available) content.append(labNode('p', 'lx-caption', '请到实验站核对提交要求。'));
    const actions = labNode('div', 'lx-actions');
    if (['unknown', 'verify'].includes(row.status)) actions.append(verificationButton(row, 'lx-btn'));
    if (row.available && !isSlotLocked(row.key)) {
        actions.append(labButton(uploadLabel(row), 'lx-btn lx-hot', () => startReport(row)));
    }
    if (actions.children.length) content.append(actions);
    if (focusedAction) {
        focusElement(Array.from(actions.children).find(button => button.textContent === focusedAction) || el('lab-info-close'));
    }
}

function showInfo(type, trigger, row) {
    if (busy || pending) return;
    info = { type, key: row?.key, itemId: row?.item.id };
    const content = el('lab-info-content');
    content.replaceChildren();
    el('lab-info-title').textContent = type === 'account' ? '实验站账号'
        : type === 'history' ? '后台提交记录' : kindLabel(row.kind) + '详情';
    el('lab-account-actions').hidden = type !== 'account' || el('lab-disconnect').hidden;
    el('lab-bg-tasks').hidden = type !== 'history';
    if (type === 'account') {
        content.append(labFieldList([['学号', el('lab-student').textContent], ['登录状态', '已连接'],
            ['密码绑定', el('lab-bound').textContent]]));
    } else if (type === 'detail') {
        renderDetail(row);
    } else {
        renderBackgroundTasks();
    }
    focusElement(trigger);
    openUiModal(el('lab-info-modal'), { initialFocusSelector: '#lab-info-title' });
    el('lab-info-body').scrollTop = 0;
}

function confirmDisconnect() {
    if (busy || pending || info?.type !== 'account') return;
    el('lab-account-actions').hidden = true;
    el('lab-info-title').textContent = '解除密码绑定';
    const cancel = labButton('取消', 'lx-btn', () => {
        showInfo('account', el('lab-account-open'));
        focusElement(el('lab-disconnect'));
    });
    const confirm = labButton('确认解除', 'lx-btn lx-hot', () => {
        closeUiModal(el('lab-info-modal'));
        el('lab-unbind').click();
    });
    const actions = labNode('div', 'lx-actions');
    actions.append(cancel, confirm);
    el('lab-info-content').replaceChildren(
        labNode('p', '', '解除后，下次查询需要重新输入实验站密码。'), actions);
    focusElement(cancel);
}

// 发布前打开的标签页可能在发布后才加载实验模块。旧页面只有状态栏，
// 首次挂载时补齐类型选择器，保留原有状态栏、列表和表单。
function ensureKindPicker(tabs) {
    let picker = el('lab-kinds');
    if (picker && reportKinds.every(kind => el('lab-kind-' + kind))) return;
    if (!picker) {
        if (!tabs.parentElement.classList.contains('lx-filters')) {
            const filters = labNode('div', 'lx-filters');
            tabs.replaceWith(filters);
            filters.append(tabs);
        }
        // 旧样式表只有 lx-controls 和 lab-check，仍提供可点按的原生单选项。
        picker = labNode('div', 'lx-kinds lx-controls');
        picker.id = 'lab-kinds';
        picker.setAttribute('role', 'radiogroup');
        picker.setAttribute('aria-label', '报告类型');
        tabs.before(picker);
    }
    picker.hidden = true;
    picker.replaceChildren();
    for (const kind of ['report', 'pre']) {
        const label = labNode('label', 'lab-check');
        const input = labNode('input');
        Object.assign(input, { type: 'radio', name: 'lab-kind', id: 'lab-kind-' + kind, value: kind });
        input.setAttribute('aria-controls', 'lab-tabs lab-list');
        label.append(input, labNode('span', '', kindLabel(kind)));
        picker.append(label);
    }
}

function initializeLabViews() {
    const tabs = el('lab-tabs');
    ensureKindPicker(tabs);
    for (const kind of reportKinds) {
        const input = el('lab-kind-' + kind);
        resources.listen(input, 'change', () => {
            if (busy || !input.checked) return;
            reportKind = kind;
            if (tab && tab !== 'all' && !kindRows().some(row => row.group === tab)) tab = null;
            drawRows();
        });
    }
    tabButtons.clear();
    tabs.replaceChildren();
    for (const [value, name] of [['todo', '待处理'], ['submitted', '已提交'], ['all', '全部']]) {
        const button = labButton(name, '', () => pickTab(value));
        button.dataset.labTab = value;
        button.dataset.label = name;
        button.setAttribute('aria-controls', 'lab-list');
        tabButtons.set(value, button);
        tabs.append(button);
    }
    registerModalCleanup('lab-info-modal', () => {
        info = null;
        el('lab-info-content').replaceChildren();
        el('lab-bg-tasks').hidden = true;
    });
    resources.listen(el('lab-info-close'), 'click', () => closeUiModal(el('lab-info-modal')));
    resources.listen(el('lab-account-open'), 'click', () => showInfo('account', el('lab-account-open')));
    resources.listen(el('lab-history-open'), 'click', () => showInfo('history', el('lab-history-open')));
}

// 只有本次重新读取的原站状态才能解除待核实锁。轮询拿到的任务记录和旧列表都不是核实结果。
function pendingVerification({ includeLocal = false } = {}) {
    const keys = new Map();
    if (includeLocal) {
        for (const [key, value] of uploadStates) if (value === 'unverified') keys.set(key, null);
    }
    for (const [key, task] of backgroundTasks) if (task.status === 'unverified') keys.set(key, task.task_id);
    return keys;
}

function hasReportStatus(report) {
    return report?.status_read && ['submitted', 'not_submitted', 'returned'].includes(report.status);
}

function resolveVerification(data, readItems, pendingKeys, manualKey = '') {
    for (const item of readItems) {
        for (const kind of reportKinds) {
            const key = uploadKey(data, item, kind);
            const report = item.reports?.[kind];
            if (!pendingKeys.has(key) || !hasReportStatus(report)) continue;
            if (data.items.filter(candidate => candidate.task_key === item.task_key).length !== 1) continue;
            const task = backgroundTasks.get(key);
            if (pendingKeys.get(key) !== (task?.status === 'unverified' ? task.task_id : null)) continue;
            // 自动查询只有看到新报告才能清除后台提示。行内核实只解锁用户选中的报告。
            if (manualKey && manualKey !== key) continue;
            if (!manualKey && task?.status === 'unverified') {
                const previous = task.report_status;
                if (!hasReportStatus(previous) || !previous.file_name || report.status !== 'submitted'
                    || !report.file_name || report.file_name === previous.file_name) continue;
            }
            if (uploadStates.get(key) === 'unverified') uploadStates.delete(key);
            if (task?.status !== 'unverified') continue;
            backgroundTasks.delete(key);
            allBackgroundTasks = allBackgroundTasks.filter(entry => entry.task_id !== task.task_id);
            api('/api/lab/upload-tasks/' + encodeURIComponent(task.task_id), { method: 'DELETE' }).catch(() => {});
        }
    }
}

function scopeQuery(data) {
    return listingQuery(data.semester, data.mode, data.courses?.length ? data.course : null);
}

async function verifyReport(row) {
    if (busy || pending || !rows.includes(row)) return;
    if (info) closeUiModal(el('lab-info-modal'));
    if (!row.item.task_key) return el('lab-refresh').click();
    const operation = resources.capture();
    const listing = currentListing;
    const pendingKeys = pendingVerification({ includeLocal: true });
    setBusy(true);
    message('正在核实' + kindLabel(row.kind) + '…');
    try {
        const query = scopeQuery(listing) + '&task_key=' + encodeURIComponent(row.item.task_key);
        const result = await operation.wait(api('/api/lab/submission-status?' + query));
        if (listing !== currentListing) return;
        const matches = result.data.items.filter(item => item.task_key === row.item.task_key);
        if (scopeQuery(result.data) !== scopeQuery(listing) || matches.length !== 1) {
            throw new Error('实验任务已变化，请刷新任务与状态。');
        }
        // 原站按项目同时回读两种报告。其他项目可能只有缓存，不能替换。
        const fresh = matches[0];
        row.item.reports = fresh.reports || {};
        resolveVerification(listing, [row.item], pendingKeys, row.key);
        render(listing);
        const report = fresh.reports?.[row.kind];
        const text = [row.title, kindLabel(row.kind), report?.label, report?.file_name].filter(Boolean).join(' ');
        const verified = hasReportStatus(report);
        message(verified ? text : text + '，暂时无法核实，请到实验站核对。', !verified);
    } catch (error) {
        if (error.name !== 'AbortError') message(error.message, true);
    } finally {
        if (operation.isActive()) {
            setBusy(false);
            const updated = rows.find(r => r.key === row.key);
            if (!el('lab-results').hidden) focusElement(updated?.verify || updated?.name || tabButtons.get(selectedTab()));
        }
    }
}

async function displayTasks(data, verificationOptions) {
    const operation = resources.capture();
    if (!currentListing || scopeQuery(currentListing) !== scopeQuery(data)) tab = null;
    render(data);
    // 先读取后台任务，避免把上次已发送、尚未核实的报告当成可提交。
    await operation.wait(fetchBackgroundTasks());
    if (data.items.some(item => item.task_key)) {
        message('正在读取报告提交状态…');
        const pendingKeys = pendingVerification(verificationOptions);
        const result = await operation.wait(api('/api/lab/submission-status?' + scopeQuery(data)));
        resolveVerification(result.data, result.data.items, pendingKeys);
        render(result.data);
    }
}

export async function loadLabPage() {
    const operation = resources.capture();
    el('lab-connection').hidden = true;
    showResults(false);
    el('lab-history-bar').hidden = true;
    el('lab-bg-tasks').hidden = true;
    if (pending) closeUiModal(uploadModal(), { restoreFocus: false });
    clearPollTimer();
    setBusy(true);
    message('正在检查会员和实验站密码状态…');
    let statusVerified = false;
    try {
        const state = await operation.wait(api('/api/lab/status'));
        const nextStudent = state.student_id || '';
        if (currentStudentId && nextStudent !== currentStudentId) {
            uploadStates.clear();
            clearBackgroundTaskCache();
            reportKind = 'report';
            tab = null;
        }
        currentStudentId = nextStudent;
        statusVerified = true;
        el('lab-student').textContent = state.student_id;
        el('lab-bound').textContent = state.password_bound ? '已绑定实验站密码' : '未绑定实验站密码';
        el('lab-unbind').disabled = !state.password_bound;
        el('lab-disconnect').hidden = !state.password_bound;
        el('lab-password').value = '';
        el('lab-password').placeholder = state.password_bound ? '已绑定密码可留空' : '请输入实验站密码';
        el('lab-save').checked = false;
        if (state.logged_in && state.data) await operation.wait(displayTasks(state.data));
        else if (state.password_bound) {
            message('正在使用已绑定密码重新登录实验站…');
            const result = await operation.wait(api('/api/lab/query', {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}),
            }));
            await operation.wait(displayTasks(result.data));
        } else {
            el('lab-connection').hidden = false;
            await operation.wait(fetchBackgroundTasks({ announceTransitions: false }));
        }
        message('');
    } catch (error) {
        if (error.name === 'AbortError') return;
        if (el('lab-results').hidden) el('lab-connection').hidden = false;
        if (statusVerified) renderBackgroundTasks();
        else clearBackgroundTaskCache();
        message(error.message, true);
    } finally { if (operation.isActive()) setBusy(false); }
}

function uploadStatus(text, error = false) {
    const status = el('lab-upload-status');
    if (status.textContent !== text) status.textContent = text;
    status.classList.toggle('lab-upload-error', error);
}

function syncUploadDialog() {
    const { files, uploading } = pending;
    uploadModal().dataset.dismissible = String(!uploading);
    el('lab-upload-close').disabled = uploading;
    el('lab-upload-cancel').disabled = uploading;
    for (const field of uploadFields) {
        const file = files[field];
        el(`lab-${field}-choose`).hidden = Boolean(file);
        el(`lab-${field}-selection`).hidden = !file;
        el(`lab-${field}-name`).textContent = file?.name || '';
        const size = file ? formatUploadSize(file.size) : '';
        el(`lab-${field}-size`).textContent = field === 'file' && pending.preview?.compressed ? `${size} · 已自动压缩` : size;
        for (const action of ['choose', 'replace', 'remove']) {
            el(`lab-${field}-${action}`).disabled = uploading || Boolean(pending.conflict);
        }
    }
    const locked = uploading || !files.file || Boolean(pending.conflict) || isSlotLocked(pending.key);
    const needsPreview = Boolean(pending.preview?.source && !pending.preview.opened);
    const preview = el('lab-upload-preview');
    preview.hidden = !needsPreview;
    preview.disabled = locked || !needsPreview;
    const submit = el('lab-upload-submit');
    submit.hidden = needsPreview;
    submit.disabled = locked || needsPreview;
    const label = files.attachment ? '确认提交报告与附件' : pending.resubmit ? '确认重新提交' : '确认提交报告';
    submit.textContent = pending.preview?.opened ? '已预览，' + label : label;
}

function formatUploadSize(size) {
    if (size < 1024) return `${size} B`;
    if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
    return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function clearReportPreview(task) {
    const link = el('lab-report-preview-open');
    link.hidden = true;
    link.removeAttribute('href');
    el('lab-file-hint').hidden = false;
    if (task.preview) URL.revokeObjectURL(task.preview.fileUrl);
    task.preview = null;
}

function setReportFile(task, { file, compressed = false }, source = '') {
    const fileUrl = URL.createObjectURL(file.type === 'application/pdf' ? file : new Blob([file], { type: 'application/pdf' }));
    const link = el('lab-report-preview-open');
    task.preview = { compressed, fileUrl, source, opened: false };
    task.files.file = file;
    link.href = fileUrl;
    link.hidden = false;
    el('lab-file-hint').hidden = Boolean(source);
}

function previewConvertedReport(event) {
    const preview = pending?.preview;
    if (!preview?.source) return; // 用户直接选的 PDF 保留原生链接，预览可选。
    event.preventDefault();
    if (pending.uploading || pending.conflict || isSlotLocked(pending.key)) return;
    let tab;
    try {
        // 带 noopener 的 window.open 成功也会返回 null。先检查新窗口，再断开 opener 并导航。
        tab = window.open('about:blank', '_blank');
        if (!tab || tab.closed) throw new Error();
        tab.opener = null;
        tab.location.replace(preview.fileUrl);
    } catch {
        tab?.close();
        uploadStatus('预览未打开，请允许本站打开新标签页后重试。', true);
        return;
    }
    preview.opened = true;
    uploadStatus('');
    el('lab-file-preparing').textContent = '请核对预览内容。满意后再确认提交，也可以更换报告或取消。';
    syncUploadDialog();
    focusElement(el('lab-report-preview-open'));
}

function openLabUpload(button, report, task) {
    pending = { ...task, files: {}, uploading: false };
    el('lab-upload-title').textContent = task.label;
    el('lab-upload-context').replaceChildren(labNode('strong', '', task.taskTitle), labNode('span', '', task.summary));
    el('lab-attachment-slot').hidden = !report?.supports_attachment;
    el('lab-attachment-hint').textContent = report?.attachment_hint
        ? `${report.attachment_hint.replace(/^[（(]|[）)]$/g, '')} · 格式由实验站判定`
        : '最大 20 MB · 格式由实验站判定';
    const previous = [['report', report?.file_name, '已交报告'], ['attachment', report?.attachment_name, '已有附件']];
    for (const [field, name, label] of previous) {
        const line = el(`lab-upload-old-${field}`);
        line.hidden = !name;
        line.textContent = name ? `${label}：${name}` : '';
    }
    el('lab-upload-existing').hidden = !previous.some(([, name]) => name);
    const warning = el('lab-upload-existing-hint');
    warning.hidden = !report?.attachment_name && Boolean(report?.status_read);
    warning.textContent = report?.attachment_name
        ? '原站已有附件。重新提交可能影响旧附件，请保留备份并在提交后核对。'
        : '未能核实原站提交与附件状态。如需附带附件或核对旧附件，请关闭弹窗后先点击“刷新任务与状态”。';
    el('lab-upload-progress').hidden = true;
    clearReportPreview(pending);
    el('lab-file-preparing').textContent = '';
    for (const field of uploadFields) el(`lab-${field}-error`).textContent = '';
    uploadStatus('');
    syncUploadDialog();
    focusElement(button && button.isConnected !== false ? button : el('lab-refresh'));
    openUiModal(uploadModal(), { initialFocusSelector: '#lab-upload-title' });
    el('lab-upload-body').scrollTop = 0;
}

function selectAttachment(files) {
    const file = files[0];
    let error = '';
    if (files.length > 1) error = '每次只能选择一份附件';
    else if (file && !file.size) error = '附件是空文件，请重新选择';
    else if (file?.size > maxFileSize) error = '附件大小不能超过 20 MB';
    pending.files.attachment = error ? null : file;
    el('lab-attachment-error').textContent = error;
    syncUploadDialog();
    focusElement(el(`lab-attachment-${pending.files.attachment ? 'replace' : 'choose'}`));
}

async function selectReport(files) {
    const task = pending;
    task.reportPreparation?.abort();
    task.reportPreparation = null;
    task.files.file = null;
    clearReportPreview(task);
    const status = el('lab-file-preparing');
    const error = el('lab-file-error');
    status.textContent = '';
    error.textContent = '';
    const focused = document.activeElement;
    const canMoveFocus = () => document.activeElement === focused || document.activeElement === document.body;
    syncUploadDialog();
    if (!files.length) {
        focusElement(el('lab-file-choose'));
        return;
    }

    const preparation = new AbortController();
    task.reportPreparation = preparation;
    const { signal } = preparation;
    const active = () => pending === task && !signal.aborted;
    const preparing = text => {
        const message = text + '完成后请预览 PDF，不会自动提交。';
        if (!active() || status.textContent === message) return;
        const starting = !status.textContent;
        status.textContent = message;
        if (starting) status.scrollIntoView?.({ block: 'nearest' });
    };
    try {
        const [file] = files;
        if (files.some(entry => !entry.size)) throw new Error('所选报告中有空文件，请重新选择');
        if (files.length === 1 && /\.pdf$/i.test(file.name)) {
            if (file.size > maxFileSize) throw new Error('PDF 报告大小不能超过 20 MB');
            if (await file.slice(0, 5).text() !== '%PDF-') throw new Error('无法读取这份 PDF，请重新选择有效的 PDF 报告');
            if (active()) setReportFile(task, { file });
        } else if (files.every(entry => /\.(jpe?g|png)$/i.test(entry.name))) {
            preparing('正在本机按图片顺序自动生成 PDF…');
            const result = await convertImageReport(files, maxFileSize, {
                signal,
                onCompress: () => preparing('正在压缩图片报告…'),
            });
            if (active()) setReportFile(task, result, 'images');
        } else if (files.length === 1 && /\.docx?$/i.test(file.name)) {
            const pdf = await convertWordReport(file, maxFileSize, {
                signal, headers: headers(), student: currentStudentId || state.currentUsername,
                onStatus: preparing,
            });
            if (active()) setReportFile(task, { file: pdf }, 'word');
        } else {
            throw new Error('请选择一份 Word 或 PDF 文档，或选择一张或多张 JPG、PNG 图片');
        }
    } catch (reason) {
        if (active()) {
            clearReportPreview(task);
            error.textContent = reason.message || '无法准备报告，请重新选择文件';
        }
    } finally {
        if (active()) {
            task.reportPreparation = null;
            const source = task.preview?.source;
            status.textContent = source === 'word' ? 'Word 已转为 PDF，尚未提交。请先预览，核对中文字体、公式、表格和分页。'
                : source === 'images' ? '图片已转为 PDF，尚未提交。请先预览，核对清晰度和页面顺序。' : '';
            syncUploadDialog();
            if (canMoveFocus()) {
                focusElement(el(source ? 'lab-upload-preview' : task.preview ? 'lab-report-preview-open' : 'lab-file-choose'));
                if (source) status.scrollIntoView?.({ block: 'nearest' });
                if (error.textContent) error.scrollIntoView?.({ block: 'nearest' });
            }
        }
    }
}

function selectUploadFile(field, files) {
    if (!pending || pending.uploading || el(`lab-${field}-slot`).hidden) return;
    if (pending.conflict) return uploadStatus(lockedMessage, true);
    uploadStatus('');
    return field === 'file' ? selectReport(files) : selectAttachment(files);
}

function sendLabUpload(form, task) {
    return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open('POST', '/api/lab/upload');
        xhr.responseType = 'json';
        xhr.timeout = 300000;
        xhr.setRequestHeader('X-Device-ID', getDeviceId());
        const progress = el('lab-upload-progress');
        xhr.upload.onprogress = event => {
            if (pending !== task || !event.lengthComputable || !event.total) return;
            const percent = Math.floor(100 * event.loaded / event.total);
            progress.value = percent;
            uploadStatus(`正在上传文件 ${percent}%…`);
        };
        xhr.upload.onload = () => {
            if (pending !== task) return;
            progress.value = 100;
            uploadStatus('文件已送达服务器，正在提交至实验站…');
        };
        xhr.onload = () => {
            if (xhr.status >= 200 && xhr.status < 500 && xhr.response?.success !== undefined) resolve(xhr.response);
            else if (xhr.status === 413) resolve({ success: false, field: 'request',
                message: '上传请求超过服务器大小限制，请检查报告和附件大小后重试' });
            else reject(new Error(unverifiedMessage));
        };
        xhr.onabort = xhr.onerror = xhr.ontimeout = () => reject(new Error(unverifiedMessage));
        xhr.send(form);
    });
}

async function submitLabUpload(event) {
    event.preventDefault();
    if (!pending?.files.file || pending.uploading || busy) return;
    // 表单回车和 requestSubmit() 也必须经过当前成品的预览和明确确认。
    if (pending.preview?.source && (!pending.preview.opened || event.submitter !== el('lab-upload-submit'))) return;
    if (pending.conflict || isSlotLocked(pending.key)) {
        syncUploadDialog();
        uploadStatus(lockedMessage, true);
        return;
    }
    const operation = resources.capture();
    const task = pending;
    const form = new FormData();
    form.append('item_id', task.itemId);
    form.append('kind', task.kind);
    form.append('semester', task.semester);
    if (task.mode) form.append('mode', task.mode);
    if (task.course != null) form.append('course', task.course);
    if (task.taskKey) form.append('task_key', task.taskKey);
    if (task.taskTitle) form.append('task_title', task.taskTitle);
    for (const field of uploadFields) if (task.files[field]) form.append(field, task.files[field]);

    task.uploading = true;
    uploadStates.set(task.key, 'uploading');
    setBusy(true);
    syncUploadDialog();
    el('lab-upload-title').focus?.();
    el('lab-upload-progress').removeAttribute('value');
    el('lab-upload-progress').hidden = false;
    uploadStatus('正在上传文件…');
    const preventUnload = event => { event.preventDefault(); event.returnValue = ''; };
    window.addEventListener?.('beforeunload', preventUnload);

    let response;
    try {
        response = await sendLabUpload(form, task);
    } catch {
        response = { success: false, code: 'LAB_UPLOAD_UNVERIFIED', message: unverifiedMessage };
    } finally {
        window.removeEventListener?.('beforeunload', preventUnload);
    }

    if (!operation.isActive() || pending !== task) return;
    const accepted = Boolean(response.success && response.accepted && response.data?.task);
    const inProgress = response.code === 'LAB_UPLOAD_IN_PROGRESS';
    const unverified = !accepted && !inProgress && (
        response.code === 'LAB_UPLOAD_UNVERIFIED'
        || (response.success && response.data?.confirmed === false)
    );
    if (unverified) uploadStates.set(task.key, 'unverified');
    else uploadStates.delete(task.key);

    if (accepted || (inProgress && response.data?.task)) {
        upsertSingleTask(response.data.task);
    }

    task.uploading = false;
    el('lab-upload-progress').hidden = true;
    setBusy(false);
    syncUploadDialog();

    if (accepted) {
        closeUiModal(uploadModal(), { restoreFocus: false });
        if (tab === 'submitted') tab = 'todo';
        if (currentListing) render(currentListing);
        else renderBackgroundTasks();
        message(response.message || acceptedFallbackMessage, false);
        scheduleBackgroundPoll();
        focusElement(el('lab-refresh'));
        return;
    }

    if (inProgress) {
        closeUiModal(uploadModal(), { restoreFocus: false });
        if (tab === 'submitted') tab = 'todo';
        if (currentListing) render(currentListing);
        else renderBackgroundTasks();
        message(response.message || '该报告正在后台提交中，无需重复上传', false);
        if (response.data?.task) scheduleBackgroundPoll();
        else fetchBackgroundTasks({ announceTransitions: false });
        focusElement(el('lab-refresh'));
        return;
    }

    if (response.success || unverified || response.code === 'LAB_SESSION_EXPIRED') {
        closeUiModal(uploadModal());
        if (response.data?.listing) render(response.data.listing);
        else if (unverified && currentListing) render(currentListing);
        if (response.code === 'LAB_SESSION_EXPIRED') showLabLogin();
        else {
            const trigger = rows.find(entry => entry.key === task.key)?.primary;
            (trigger && !trigger.disabled ? trigger : el('lab-refresh')).focus?.();
        }
        message(response.message || unverifiedMessage, !response.success || unverified);
        return;
    }
    if (uploadFields.includes(response.field)) {
        selectUploadFile(response.field, []);
        el(`lab-${response.field}-error`).textContent = response.message;
    } else {
        uploadStatus(response.message || '提交失败，请检查后重试', true);
        el('lab-upload-submit').focus?.();
    }
}

function ensurePreviewControl() {
    if (el('lab-upload-preview')) return;
    // 在发布前打开、发布后才进入实验页的旧标签中补齐必要控件和上传告知。
    const preview = labNode('button', 'btn-primary', '预览 PDF');
    Object.assign(preview, { type: 'button', id: 'lab-upload-preview', hidden: true });
    preview.setAttribute('aria-describedby', 'lab-file-preparing');
    el('lab-upload-submit').before(preview);
    el('lab-file').accept = '.doc,.docx,.pdf,.jpg,.jpeg,.png';
    const choice = el('lab-file-choose').querySelector('span');
    if (choice) choice.textContent = '选择 Word、图片或 PDF';
    el('lab-file-hint').textContent = '选中 Word 即上传至本站，图片在本机合并。两者都会自动转为 PDF，预览并确认后才提交。也可直接选 PDF。单份 Word 或 PDF 最大 20 MB。';
}

function initializeLabUpload() {
    ensurePreviewControl();
    registerModalCleanup('lab-upload-modal', () => {
        if (pending) {
            pending.reportPreparation?.abort();
            clearReportPreview(pending);
        }
        pending = null;
    });
    const close = () => { if (!pending?.uploading) closeUiModal(uploadModal()); };
    resources.listen(el('lab-upload-close'), 'click', close);
    resources.listen(el('lab-upload-cancel'), 'click', close);
    resources.listen(el('lab-upload-preview'), 'click', previewConvertedReport);
    resources.listen(el('lab-report-preview-open'), 'click', previewConvertedReport);
    resources.listen(el('lab-upload-form'), 'submit', submitLabUpload);
    for (const field of uploadFields) {
        const input = el(`lab-${field}`);
        const drop = el(`lab-${field}-drop`);
        const choose = () => { if (pending && !pending.uploading) input.click(); };
        resources.listen(el(`lab-${field}-choose`), 'click', choose);
        resources.listen(el(`lab-${field}-replace`), 'click', choose);
        resources.listen(el(`lab-${field}-remove`), 'click', () => selectUploadFile(field, []));
        resources.listen(input, 'change', event => {
            const files = Array.from(event.target.files);
            event.target.value = '';
            if (files.length) return selectUploadFile(field, files);
        });
        resources.listen(drop, 'dragover', event => {
            event.preventDefault();
            event.dataTransfer.dropEffect = pending?.uploading ? 'none' : 'copy';
            drop.classList.toggle('is-dragging', Boolean(pending && !pending.uploading));
        });
        resources.listen(drop, 'dragleave', event => {
            if (!drop.contains(event.relatedTarget)) drop.classList.toggle('is-dragging', false);
        });
        resources.listen(drop, 'drop', event => {
            event.preventDefault();
            drop.classList.toggle('is-dragging', false);
            const files = Array.from(event.dataTransfer.files);
            if (files.length) return selectUploadFile(field, files);
        });
    }
    resources.listen(uploadModal(), 'dragover', event => event.preventDefault());
    resources.listen(uploadModal(), 'drop', event => event.preventDefault());
}

export function initializeLab() {
    if (!accountWatcherBound && typeof store?.subscribe === 'function') {
        accountWatcherBound = true;
        store.subscribe((current, key) => {
            if (key === 'currentUsername' && currentStudentId && current.currentUsername !== currentStudentId) {
                resetLabState();
            }
        });
    }
    initializeLabViews();
    initializeLabUpload();
    resources.listen(document, 'visibilitychange', () => {
        if (document.visibilityState === 'hidden') {
            clearPollTimer();
        } else if (hasActiveBackgroundTasks() || currentListing) {
            fetchBackgroundTasks({ announceTransitions: true });
        }
    });
    resources.listen(el('lab-disconnect'), 'click', confirmDisconnect);
    resources.listen(el('lab-password'), 'keydown', event => {
        if (event.key === 'Enter' && !busy) {
            event.preventDefault?.();
            el('lab-query').click();
        }
    });
    resources.listen(el('lab-query'), 'click', async () => {
        if (busy) return;
        const operation = resources.capture();
        setBusy(true);
        message('正在登录实验站并查询实验…');
        try {
            const result = await operation.wait(api('/api/lab/query', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ password: el('lab-password').value,
                    bind_password: el('lab-save').checked }),
            }));
            await operation.wait(displayTasks(result.data));
            el('lab-password').value = '';
            if (el('lab-save').checked) {
                el('lab-bound').textContent = '已绑定实验站密码';
                el('lab-unbind').disabled = false;
                el('lab-disconnect').hidden = false;
            }
            message(resultSummary(result.data));
            setBusy(false);
            focusElement(rows.length ? tabButtons.get(selectedTab()) : el('lab-course'));
        } catch (error) {
            if (error.name === 'AbortError') return;
            message(error.message, true);
        } finally { if (operation.isActive()) setBusy(false); }
    });
    const refreshTasks = async (semester, mode, course, verificationOptions) => {
        if (busy || pending) return;
        const operation = resources.capture();
        setBusy(true);
        el('lab-list').hidden = true;
        message('正在查询实验任务…');
        try {
            const result = await operation.wait(api(`/api/lab/experiments?${listingQuery(semester, mode, course)}`));
            await operation.wait(displayTasks(result.data, verificationOptions));
            message(resultSummary(result.data));
        } catch (error) {
            if (error.name === 'AbortError') return;
            if (currentListing && !el('lab-results').hidden) render(currentListing);
            message(error.message, true);
        } finally {
            if (operation.isActive()) {
                el('lab-list').hidden = false;
                setBusy(false);
            }
        }
    };
    resources.listen(el('lab-semester'), 'change', event => refreshTasks(event.target.value, currentListing?.mode));
    resources.listen(el('lab-mode'), 'change', event => refreshTasks(el('lab-semester').value, event.target.value));
    const refreshCourse = options => refreshTasks(el('lab-semester').value, currentListing?.mode,
        currentListing?.courses?.length ? el('lab-course').value : null, options);
    resources.listen(el('lab-course'), 'change', () => refreshCourse());
    resources.listen(el('lab-refresh'), 'click', () => refreshCourse({ includeLocal: true }));
    resources.listen(el('lab-unbind'), 'click', async () => {
        if (busy || pending) return;
        const operation = resources.capture();
        setBusy(true);
        try {
            await operation.wait(api('/api/lab/credential', { method: 'DELETE' }));
            uploadStates.clear();
            clearBackgroundTaskCache();
            el('lab-bound').textContent = '未绑定实验站密码';
            el('lab-unbind').disabled = true;
            el('lab-disconnect').hidden = true;
            el('lab-connection').hidden = false;
            el('lab-password').value = '';
            el('lab-save').checked = false;
            el('lab-password').focus?.();
            el('lab-password').placeholder = '请输入实验站密码';
            currentListing = null;
            rows = [];
            reportKind = 'report';
            tab = null;
            showResults(false);
            el('lab-history-bar').hidden = true;
            el('lab-list').replaceChildren();
            message('已解除密码绑定，请输入密码重新查询');
        } catch (error) {
            if (error.name !== 'AbortError') message(error.message, true);
        } finally { if (operation.isActive()) setBusy(false); }
    });
}

export function mountLab() {
    initializeLab();
    return loadLabPage();
}
export function unmountLab() {
    if (pending?.uploading) uploadStates.set(pending.key, 'unverified');
    if (pending) closeUiModal(uploadModal(), { restoreFocus: false });
    clearBackgroundTaskCache();
    resources.dispose();
    pending = null;
    if (info) closeUiModal(el('lab-info-modal'), { restoreFocus: false });
    rows = [];
    reportKind = 'report';
    tab = null;
    tabButtons.clear();
    el('lab-list').replaceChildren();
    el('lab-tabs').replaceChildren();
    currentListing = null;
    pollingInFlight = false;
    el('lab-list').hidden = false;
    busy = false;
}
