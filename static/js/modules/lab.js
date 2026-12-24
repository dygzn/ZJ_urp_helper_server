import { getDeviceId } from './auth.js';
import { convertImageReport } from './lab-report-pdf.js?v=3';
import { pageResources } from './lifecycle.js';
import { store } from './store.js';
import { closeUiModal, openUiModal, registerModalCleanup } from './ui.js';

const resources = pageResources('lab');

let pending = null;
let busy = false;
let taskButtons = [];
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

function focusElement(node) {
    if (!node || typeof node.focus !== 'function') return;
    try { node.focus({ preventScroll: true }); } catch { node.focus(); }
}

function message(value, error = false) {
    const box = el('lab-message');
    box.textContent = value;
    box.classList.toggle('lab-error', error);
}

function isTaskActive(task) {
    return Boolean(task && (task.status === 'queued' || task.status === 'uploading'));
}

function isSlotLocked(key) {
    if (uploadStates.has(key)) return true;
    const task = backgroundTasks.get(key);
    return isTaskActive(task) || task?.status === 'unverified';
}

function setBusy(value) {
    busy = value;
    ['lab-query', 'lab-semester', 'lab-mode', 'lab-course', 'lab-refresh', 'lab-disconnect'].forEach(id => { el(id).disabled = value; });
    el('lab-unbind').disabled = value || el('lab-disconnect').hidden;
    taskButtons.forEach(({ button, available, key }) => {
        button.disabled = value || !available || isSlotLocked(key);
    });
}

function showLabLogin() {
    el('lab-connection').hidden = false;
    el('lab-results').hidden = true;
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

function byCourse(data) {
    return (data.modes?.find(option => option.value === data.mode)?.label || data.mode) === '按课程';
}

function resultSummary(data) {
    const kind = byCourse(data) ? '条课程实验任务（按课程）' : '项实验项目';
    return `已查询到 ${data.items.length} ${kind}`;
}

function fillSelect(select, options, value) {
    select.replaceChildren();
    options.forEach(item => {
        const option = document.createElement('option');
        option.value = item.value;
        option.textContent = item.label;
        select.append(option);
    });
    select.value = value ?? options[0]?.value ?? '';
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

function kindLabel(kind) {
    return kind === 'pre' ? '预习报告' : '实验报告';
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

function applyTaskReportToListing(task) {
    if (!currentListing || !task?.report_status) return false;
    if (currentListing.semester !== task.semester) return false;
    if (task.mode && currentListing.mode && currentListing.mode !== task.mode) return false;
    const listingCourse = currentListing.courses?.length ? (currentListing.course ?? '') : '';
    if ((task.course ?? '') !== listingCourse) return false;
    const matched = currentListing.items?.find(item => (item.task_key || item.id) === (task.task_key || task.item_id));
    if (!matched) return false;
    if (!matched.reports) matched.reports = {};
    matched.reports[task.kind] = task.report_status;
    return true;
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

    let listingUpdated = false;
    let transitionNotice = null;
    for (const task of deduped) {
        const prev = previousById.get(task.task_id);
        if (task.status === 'succeeded' && task.report_status) {
            if (applyTaskReportToListing(task)) listingUpdated = true;
        }
        if (announceTransitions && prev && isTaskActive(prev) && !isTaskActive(task)) {
            const label = kindLabel(task.kind);
            const titlePrefix = task.task_title ? `${task.task_title} ` : '';
            if (task.status === 'succeeded') {
                transitionNotice = { text: `${titlePrefix}${label}已后台提交至教务`, error: false };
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
    if (transitionNotice) message(transitionNotice.text, transitionNotice.error);
    return listingUpdated;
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

    const resultsHidden = Boolean(el('lab-results')?.hidden);
    const activeTasks = allBackgroundTasks.filter(isTaskActive);
    const visibleSlots = new Set();
    if (!resultsHidden && currentListing?.items) {
        for (const item of currentListing.items) {
            for (const kind of ['pre', 'report']) visibleSlots.add(uploadKey(currentListing, item, kind));
        }
    }
    const itemsToShow = allBackgroundTasks.filter(task => {
        if (resultsHidden) return true;
        return !visibleSlots.has(taskKeyForRecord(task));
    }).slice(0, 6);

    list.replaceChildren();
    if (!itemsToShow.length) {
        panel.hidden = true;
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

    itemsToShow.forEach(task => {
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
            dismiss.textContent = '关闭提示';
            resources.listen(dismiss, 'click', () => dismissBackgroundTask(task.task_id));
            row.append(dismiss);
        }

        list.append(row);
    });
    panel.hidden = false;
}

async function dismissBackgroundTask(taskId) {
    const operation = resources.capture();
    try {
        await operation.wait(api(`/api/lab/upload-tasks/${encodeURIComponent(taskId)}`, { method: 'DELETE' }));
        allBackgroundTasks = allBackgroundTasks.filter(item => item.task_id !== taskId);
        syncTaskIndex(allBackgroundTasks, { announceTransitions: false });
        renderBackgroundTasks();
        if (currentListing && !el('lab-results').hidden) render(currentListing);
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
}

export function resetLabState() {
    uploadStates.clear();
    clearBackgroundTaskCache();
    currentStudentId = '';
    currentListing = null;
    pending = null;
    pollingInFlight = false;
}

function clearResolvedUnverifiedTasks() {
    if (!currentListing?.items?.length) return [];
    const resolvedIds = [];
    for (const item of currentListing.items) {
        for (const kind of ['pre', 'report']) {
            const report = item.reports?.[kind];
            if (!report?.status_read) continue;
            const key = uploadKey(currentListing, item, kind);
            if (uploadStates.get(key) === 'unverified') uploadStates.delete(key);
            const bgTask = backgroundTasks.get(key);
            if (bgTask?.status === 'unverified') {
                backgroundTasks.delete(key);
                allBackgroundTasks = allBackgroundTasks.filter(entry => entry.task_id !== bgTask.task_id);
                resolvedIds.push(bgTask.task_id);
            }
        }
    }
    return resolvedIds;
}

async function fetchBackgroundTasks({ announceTransitions = false } = {}) {
    if (pollingInFlight) return;
    pollingInFlight = true;
    const operation = resources.capture();
    try {
        const response = await operation.wait(resources.fetch('/api/lab/upload-tasks', { headers: headers() }));
        if (!response.ok) {
            if (response.status >= 500 && hasActiveBackgroundTasks()) scheduleBackgroundPoll();
            else if (response.status === 401 || response.status === 403) clearPollTimer();
            return;
        }
        const type = response.headers.get('content-type') || '';
        const payload = type.includes('application/json') ? await operation.wait(response.json()) : null;
        if (!payload?.success || !Array.isArray(payload.data?.tasks)) return;
        syncTaskIndex(payload.data.tasks, { announceTransitions });
        const resolvedIds = clearResolvedUnverifiedTasks();
        renderBackgroundTasks();
        if (currentListing && !el('lab-results').hidden) render(currentListing);
        for (const taskId of resolvedIds) {
            api(`/api/lab/upload-tasks/${encodeURIComponent(taskId)}`, { method: 'DELETE' }).catch(() => {});
        }
        if (payload.data.has_active || hasActiveBackgroundTasks()) scheduleBackgroundPoll();
        else clearPollTimer();
    } catch (error) {
        if (error.name === 'AbortError') return;
        if (hasActiveBackgroundTasks()) scheduleBackgroundPoll();
    } finally {
        if (operation.isActive()) pollingInFlight = false;
    }
}

function render(data) {
    currentListing = data;
    fillSelect(el('lab-semester'), data.semesters, data.semester);
    fillSelect(el('lab-mode'), data.modes || [], data.mode);
    el('lab-mode-field').hidden = !data.modes?.length;
    fillSelect(el('lab-course'), data.courses || [], data.course);
    el('lab-course-field').hidden = !data.courses?.length;
    const list = el('lab-list');
    list.replaceChildren();
    taskButtons = [];
    if (!data.items.length) list.textContent = byCourse(data) ? '当前条件下暂无课程实验任务'
        : (data.courses?.length && !data.course ? '请选择课程查看实验项目' : '当前条件下暂无实验项目');
    data.items.forEach(item => {
        const card = document.createElement('article');
        card.className = 'lab-item';
        const title = document.createElement('strong');
        const headers = data.headers || [];
        const preferred = byCourse(data) ? /课程名称|^课程$/ : /项目名称|实验项目|实验名称|^项目$/;
        let titleIndex = headers.findIndex(header => preferred.test(header));
        if (titleIndex < 0) titleIndex = headers.findIndex(header => /课程|项目|实验名称/.test(header));
        const fallbackIndex = item.cells.findIndex(value => value && !/^\d+$/.test(value));
        const nameIndex = titleIndex >= 0 && item.cells[titleIndex] ? titleIndex : fallbackIndex;
        title.textContent = item.cells[nameIndex] || '实验任务';
        card.append(title);
        const controls = document.createElement('div');
        controls.className = 'lab-actions';
        [['pre', '提交预习报告'], ['report', '提交实验报告']].forEach(([kind, label]) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'btn-primary';
            const report = item.reports?.[kind];
            const key = uploadKey(data, item, kind);
            const bgTask = backgroundTasks.get(key);
            if (isTaskActive(bgTask)) {
                button.textContent = '后台提交中';
            } else {
                button.textContent = report?.status === 'submitted' ? label.replace('提交', '重新提交') : label;
            }
            button.disabled = busy || !item[kind] || isSlotLocked(key);
            taskButtons.push({ button, available: item[kind], key });
            if (!item[kind]) button.title = '实验站未提供此报告入口';
            resources.listen(button, 'click', () => {
                if (busy || isSlotLocked(key)) return;
                const semesterLabel = data.semesters.find(option => option.value === data.semester)?.label || data.semester;
                const courseLabel = data.courses?.find(option => option.value === data.course)?.label;
                const context = [...new Set([courseLabel, title.textContent, semesterLabel].filter(Boolean))].join(' · ');
                openLabUpload(button, report, context, {
                    itemId: item.id, taskKey: item.task_key, semester: data.semester,
                    mode: data.mode, course: data.courses?.length ? data.course : null,
                    taskTitle: title.textContent, kind, key,
                });
            });
            controls.append(button);
        });
        card.append(controls);
        const details = document.createElement('div');
        details.className = 'lab-item-details';
        item.cells.forEach((value, index) => {
            if (!value || index === nameIndex || /^(预习报告\s*)?(实验报告)?$/.test(value)) return;
            const detail = document.createElement('span');
            detail.textContent = headers[index] ? `${headers[index]}：${value}` : value;
            details.append(detail);
        });
        if (!item.pre && !item.report) {
            const note = document.createElement('span');
            note.textContent = '实验站未提供提交入口';
            details.append(note);
        }
        if (item.task_key || item.reports || ['pre', 'report'].some(kind => {
            const key = uploadKey(data, item, kind);
            return uploadStates.has(key) || backgroundTasks.has(key);
        })) {
            const statuses = document.createElement('div');
            statuses.className = 'lab-report-statuses';
            [['pre', '预习报告'], ['report', '实验报告']].forEach(([kind, label]) => {
                const report = item.reports?.[kind];
                const key = uploadKey(data, item, kind);
                const bgTask = backgroundTasks.get(key);
                const status = document.createElement('span');
                status.className = `lab-report-state${report?.status === 'submitted' ? ' lab-submitted' : ''}`;
                status.textContent = `${label}：${report?.label || '尚未查询'}${report?.file_name ? `  文件：${report.file_name}` : ''}`;
                statuses.append(status);
                if (report?.attachment_name) {
                    const attachment = document.createElement('span');
                    attachment.className = 'lab-report-attachment';
                    attachment.textContent = `附件：${report.attachment_name}`;
                    statuses.append(attachment);
                }
                if (bgTask) {
                    const meta = statusMeta(bgTask);
                    const box = document.createElement('div');
                    box.className = `lab-bg-status ${meta.tone}`;

                    const head = document.createElement('div');
                    head.className = 'lab-bg-status-head';
                    const badge = document.createElement('span');
                    badge.className = `lab-bg-badge ${meta.tone}`;
                    badge.textContent = `${label}${meta.badge}`;
                    head.append(badge);

                    const showFile = !(bgTask.status === 'succeeded' && report?.file_name === bgTask.report_filename && !bgTask.attachment_filename);
                    if (showFile) {
                        const fileSpan = document.createElement('span');
                        fileSpan.className = 'lab-bg-status-file';
                        fileSpan.textContent = bgTask.attachment_filename
                            ? `${bgTask.report_filename}  附件：${bgTask.attachment_filename}`
                            : bgTask.report_filename;
                        head.append(fileSpan);
                    }
                    box.append(head);

                    const text = document.createElement('span');
                    text.className = 'lab-bg-status-text';
                    text.textContent = isTaskActive(bgTask)
                        ? '正在后台提交至教务，现在可以离开页面'
                        : meta.text;
                    box.append(text);
                    statuses.append(box);
                } else if (uploadStates.get(key) === 'unverified') {
                    const warning = document.createElement('span');
                    warning.className = 'lab-report-unverified';
                    warning.textContent = `${label}提交结果待核实，请刷新任务与状态`;
                    statuses.append(warning);
                }
            });
            details.append(statuses);
        }
        card.append(details);
        list.append(card);
    });
    el('lab-results').hidden = false;
    el('lab-connection').hidden = true;
    renderBackgroundTasks();
}

async function displayTasks(data) {
    render(data);
    if (data.items.some(item => item.task_key)) {
        message('正在读取报告提交状态…');
        const query = listingQuery(data.semester, data.mode, data.courses?.length ? data.course : null);
        const result = await api(`/api/lab/submission-status?${query}`);
        const toDismiss = [];
        for (const item of result.data.items) {
            for (const kind of ['pre', 'report']) {
                const report = item.reports?.[kind];
                const key = uploadKey(result.data, item, kind);
                if (uploadStates.get(key) === 'unverified' && report?.status_read) uploadStates.delete(key);
                const bgTask = backgroundTasks.get(key);
                if (bgTask?.status === 'unverified' && report?.status_read) {
                    backgroundTasks.delete(key);
                    allBackgroundTasks = allBackgroundTasks.filter(entry => entry.task_id !== bgTask.task_id);
                    toDismiss.push(bgTask.task_id);
                }
            }
        }
        render(result.data);
        for (const taskId of toDismiss) {
            await api(`/api/lab/upload-tasks/${encodeURIComponent(taskId)}`, { method: 'DELETE' }).catch(() => {});
        }
    }
    await fetchBackgroundTasks({ announceTransitions: false });
}

export async function loadLabPage() {
    const operation = resources.capture();
    el('lab-connection').hidden = true;
    el('lab-results').hidden = true;
    if (el('lab-bg-tasks')) el('lab-bg-tasks').hidden = true;
    pending = null;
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
        }
        currentStudentId = nextStudent;
        statusVerified = true;
        el('lab-student').textContent = state.student_id;
        el('lab-bound').textContent = state.password_bound ? '已绑定实验站密码' : '未绑定实验站密码';
        el('lab-unbind').disabled = !state.password_bound;
        el('lab-disconnect').hidden = !state.password_bound;
        el('lab-password').value = '';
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
        el('lab-connection').hidden = false;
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
        for (const action of ['choose', 'replace', 'remove']) el(`lab-${field}-${action}`).disabled = uploading;
    }
    const submit = el('lab-upload-submit');
    submit.disabled = uploading || !files.file;
    submit.textContent = files.attachment ? '确认提交报告与附件' : '确认提交报告';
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
    if (task.preview) URL.revokeObjectURL(task.preview.fileUrl);
    task.preview = null;
}

function setReportFile(task, { file, compressed = false }) {
    const fileUrl = URL.createObjectURL(file.type === 'application/pdf' ? file : new Blob([file], { type: 'application/pdf' }));
    const link = el('lab-report-preview-open');
    task.preview = { compressed, fileUrl };
    task.files.file = file;
    link.href = fileUrl;
    link.hidden = false;
}

function openLabUpload(button, report, context, task) {
    pending = { ...task, files: {}, uploading: false };
    el('lab-upload-title').textContent = button.textContent;
    el('lab-upload-context').textContent = context;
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
    button.focus?.();
    openUiModal(uploadModal(), { initialFocusSelector: '#lab-upload-title' });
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
    syncUploadDialog();
    if (!files.length) {
        focusElement(el('lab-file-choose'));
        return;
    }

    const preparation = new AbortController();
    task.reportPreparation = preparation;
    const { signal } = preparation;
    const active = () => pending === task && !signal.aborted;
    try {
        const [file] = files;
        if (files.some(entry => !entry.size)) throw new Error('所选报告中有空文件，请重新选择');
        if (files.length === 1 && /\.pdf$/i.test(file.name)) {
            if (file.size > maxFileSize) throw new Error('PDF 报告大小不能超过 20 MB');
            if (await file.slice(0, 5).text() !== '%PDF-') throw new Error('无法读取这份 PDF，请重新选择有效的 PDF 报告');
            if (active()) setReportFile(task, { file });
        } else if (files.every(entry => /\.(jpe?g|png)$/i.test(entry.name))) {
            status.textContent = '正在生成 PDF…';
            const result = await convertImageReport(files, maxFileSize, {
                signal,
                onCompress: () => { if (active()) status.textContent = '正在压缩图片报告…'; },
            });
            if (active()) setReportFile(task, result);
        } else if (files.length === 1 && /\.docx?$/i.test(file.name)) {
            throw new Error('请先将 Word 文档导出为 PDF，再选择该 PDF');
        } else {
            throw new Error('请选择一份 PDF，或选择一张或多张 JPG、PNG 图片');
        }
    } catch (reason) {
        if (active()) {
            clearReportPreview(task);
            error.textContent = reason.message || '无法准备报告，请重新选择文件';
        }
    } finally {
        if (active()) {
            task.reportPreparation = null;
            status.textContent = '';
            const canMoveFocus = document.activeElement === focused || document.activeElement === document.body;
            syncUploadDialog();
            if (canMoveFocus) focusElement(el(task.preview ? 'lab-report-preview-open' : 'lab-file-choose'));
        }
    }
}

function selectUploadFile(field, files) {
    if (!pending || pending.uploading || el(`lab-${field}-slot`).hidden) return;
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

    const accepted = Boolean(response.success && response.accepted && response.data?.task);
    const inProgress = response.code === 'LAB_UPLOAD_IN_PROGRESS';
    const refreshed = Boolean(response.success && response.data?.status_refreshed);
    const unverified = !accepted && !inProgress && (
        response.code === 'LAB_UPLOAD_UNVERIFIED'
        || (response.success && response.data?.confirmed === false && !refreshed)
    );
    if (unverified) uploadStates.set(task.key, 'unverified');
    else uploadStates.delete(task.key);

    if (accepted || (inProgress && response.data?.task)) {
        upsertSingleTask(response.data.task);
    }

    if (!operation.isActive() || pending !== task) return;

    task.uploading = false;
    el('lab-upload-progress').hidden = true;
    setBusy(false);
    syncUploadDialog();

    if (accepted) {
        closeUiModal(uploadModal(), { restoreFocus: false });
        if (currentListing) render(currentListing);
        else renderBackgroundTasks();
        message(response.message || acceptedFallbackMessage, false);
        scheduleBackgroundPoll();
        focusElement(el('lab-refresh'));
        return;
    }

    if (inProgress) {
        closeUiModal(uploadModal(), { restoreFocus: false });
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
            const trigger = taskButtons.find(entry => entry.key === task.key)?.button;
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

function initializeLabUpload() {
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
    initializeLabUpload();
    resources.listen(document, 'visibilitychange', () => {
        if (document.visibilityState === 'hidden') {
            clearPollTimer();
        } else if (hasActiveBackgroundTasks() || currentListing) {
            fetchBackgroundTasks({ announceTransitions: true });
        }
    });
    resources.listen(el('lab-disconnect'), 'click', () => el('lab-unbind').click());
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
            el('lab-semester').focus?.();
        } catch (error) {
            if (error.name === 'AbortError') return;
            message(error.message, true);
        } finally { if (operation.isActive()) setBusy(false); }
    });
    const refreshTasks = async (semester, mode, course) => {
        if (busy) return;
        const operation = resources.capture();
        setBusy(true);
        pending = null;
        el('lab-list').hidden = true;
        message('正在查询实验任务…');
        try {
            const result = await operation.wait(api(`/api/lab/experiments?${listingQuery(semester, mode, course)}`));
            await operation.wait(displayTasks(result.data));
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
    const refreshCourse = () => refreshTasks(el('lab-semester').value, currentListing?.mode,
        currentListing?.courses?.length ? el('lab-course').value : null);
    resources.listen(el('lab-course'), 'change', refreshCourse);
    resources.listen(el('lab-refresh'), 'click', refreshCourse);
    resources.listen(el('lab-unbind'), 'click', async () => {
        if (busy) return;
        const operation = resources.capture();
        try {
            await operation.wait(api('/api/lab/credential', { method: 'DELETE' }));
            uploadStates.clear();
            backgroundTasks.clear();
            allBackgroundTasks = [];
            clearPollTimer();
            renderBackgroundTasks();
            el('lab-bound').textContent = '未绑定实验站密码';
            el('lab-unbind').disabled = true;
            el('lab-disconnect').hidden = true;
            el('lab-connection').hidden = false;
            pending = null;
            el('lab-password').focus?.();
            el('lab-results').hidden = true;
            message('已解除密码绑定，请输入密码重新查询');
        } catch (error) {
            if (error.name === 'AbortError') return; message(error.message, true);
        }
    });
}

export function mountLab() {
    initializeLab();
    return loadLabPage();
}
export function unmountLab() {
    if (pending) closeUiModal(uploadModal(), { restoreFocus: false });
    clearBackgroundTaskCache();
    resources.dispose();
    pending = null;
    taskButtons = [];
    currentListing = null;
    pollingInFlight = false;
    el('lab-list').hidden = false;
    busy = false;
}
