import { pageResources } from './lifecycle.js';
import { state } from './store.js';
import { focusUiElement } from './ui.js';
import { openHomeShortcut } from './router.js';
import { showLoginModal } from './auth.js';

const resources = pageResources('grade-alerts');

const GRADE_ALERTS_ENDPOINT = '/api/grade-alerts';
const GRADE_ALERTS_VALID_STATES = new Set([
    'off',
    'active',
    'paused',
    'expired',
    'relogin',
    'unbound',
    'nonmember',
    'unavailable',
]);
const GRADE_ALERTS_EDITABLE_STATES = new Set(['off', 'active', 'paused', 'expired']);
const GRADE_ALERTS_EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;
const GRADE_ALERTS_DEFAULT_COOLDOWN_SECONDS = 60;

const GRADE_ALERTS_STATE_META = {
    loading: {
        badge: '读取中',
        tone: 'neutral',
        defaultDesc: '正在获取出分提醒状态…',
    },
    off: {
        badge: '未开启',
        tone: 'neutral',
        defaultDesc: '有新成绩发布时发送邮件通知，默认仅提示出分。',
        toggleLabel: '开启提醒',
        panelTitle: '开启出分邮箱提醒',
        submitLabel: '验证并开启提醒',
        submittingLabel: '正在开启…',
    },
    active: {
        badge: '已开启',
        tone: 'success',
        defaultDesc: '新成绩发布后将自动邮件通知。',
        toggleLabel: '管理设置',
        panelTitle: '更换接收邮箱或调整通知内容',
        submitLabel: '验证并更新设置',
        submittingLabel: '正在更新…',
    },
    paused: {
        badge: '已暂停',
        tone: 'warning',
        defaultDesc: '出分提醒已暂停，可重新验证邮箱恢复或关闭提醒。',
        toggleLabel: '管理设置',
        panelTitle: '重新验证并恢复提醒',
        submitLabel: '验证并恢复提醒',
        submittingLabel: '正在恢复…',
    },
    expired: {
        badge: '已到期',
        tone: 'warning',
        defaultDesc: '出分提醒已到期，请续费会员或重新验证邮箱开启。',
        toggleLabel: '重新开启',
        panelTitle: '重新验证并开启提醒',
        submitLabel: '验证并重新开启',
        submittingLabel: '正在开启…',
    },
    relogin: {
        badge: '需重新登录',
        tone: 'danger',
        defaultDesc: '教务登录状态已失效，重新登录后可继续使用出分提醒。',
    },
    unbound: {
        badge: '未绑定账号',
        tone: 'warning',
        defaultDesc: '临时登录无法后台检查成绩，请先绑定教务账号。',
    },
    nonmember: {
        badge: '会员专享',
        tone: 'accent',
        defaultDesc: '出分邮箱提醒仅对会员开放，开通后可自动检查并发送邮件通知。',
    },
    unavailable: {
        badge: '暂不可用',
        tone: 'danger',
        defaultDesc: '出分提醒服务暂时不可用，请稍后重试。',
    },
    load_error: {
        badge: '获取失败',
        tone: 'danger',
        defaultDesc: '未能获取出分提醒状态，请稍后重试。',
    },
};

const gradeAlertsStore = {
    status: 'idle',
    state: 'loading',
    masked_email: '',
    last_checked_at: null,
    include_scores: false,
    message: '',
    errorMessage: '',
    authError: false,
    panelOpen: false,
    disableConfirmOpen: false,
    busyAction: null,
    feedbackText: '',
    feedbackTone: 'info',
    cooldownUntil: 0,
    cooldownIntervalId: null,
    sentCodeOnce: false,
};

function gradeAlertsGetRoot() {
    if (typeof document === 'undefined' || typeof document.querySelector !== 'function') return null;
    return document.querySelector('[data-grade-alerts-root]');
}

function gradeAlertsGetEl(id) {
    return typeof document !== 'undefined' ? document.getElementById(id) : null;
}

function gradeAlertsCleanText(value) {
    return String(value ?? '').replace(/\u00b7/g, ' ').trim();
}

export function gradeAlertsFormatCheckedAt(value) {
    if (value === null || value === undefined || value === '') return '';
    const raw = String(value).trim();
    if (!raw) return '';
    const naiveMatch = raw.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?$/);
    if (naiveMatch) {
        return `${naiveMatch[1]} ${naiveMatch[2]}`;
    }
    const numeric = /^\d{10,13}$/.test(raw) ? Number(raw.length === 10 ? `${raw}000` : raw) : raw;
    const date = new Date(numeric);
    if (Number.isNaN(date.getTime())) return gradeAlertsCleanText(raw);
    try {
        const parts = new Intl.DateTimeFormat('en-CA', {
            timeZone: 'Asia/Shanghai',
            year: 'numeric',
            month: '2-digit',
            day: '2-digit',
            hour: '2-digit',
            minute: '2-digit',
            hour12: false,
        }).formatToParts(date);
        const map = Object.fromEntries(parts.map(part => [part.type, part.value]));
        if (map.year && map.month && map.day && map.hour && map.minute) {
            const hour = map.hour === '24' ? '00' : map.hour;
            return `${map.year}-${map.month}-${map.day} ${hour}:${map.minute}`;
        }
    } catch {
        // Fallback to manual UTC+8 formatting when Intl timezone data is unavailable.
    }
    const shifted = new Date(date.getTime() + 8 * 60 * 60 * 1000);
    const pad = n => String(n).padStart(2, '0');
    return `${shifted.getUTCFullYear()}-${pad(shifted.getUTCMonth() + 1)}-${pad(shifted.getUTCDate())} ${pad(shifted.getUTCHours())}:${pad(shifted.getUTCMinutes())}`;
}

export function gradeAlertsReadCsrfToken() {
    if (typeof document !== 'undefined') {
        const meta = document.querySelector?.('meta[name="csrf-token"], meta[name="x-csrf-token"]');
        const metaValue = meta?.getAttribute?.('content')?.trim();
        if (metaValue) return metaValue;
    }
    const globalToken = globalThis.window?.__CSRF_TOKEN__
        || globalThis.window?.csrfToken
        || globalThis.CSRF_TOKEN;
    if (typeof globalToken === 'string' && globalToken.trim()) {
        return globalToken.trim();
    }
    const cookieSource = typeof document !== 'undefined' ? String(document.cookie || '') : '';
    const cookieMatch = cookieSource.match(/(?:^|;\s*)(?:csrf_token|XSRF-TOKEN|csrftoken)=([^;]+)/);
    if (cookieMatch?.[1]) {
        try {
            const decoded = decodeURIComponent(cookieMatch[1]).trim();
            if (decoded) return decoded;
        } catch {
            return cookieMatch[1].trim();
        }
    }
    return '';
}

function gradeAlertsRequestHeaders(method) {
    const headers = {};
    if (method && method.toUpperCase() !== 'GET') {
        const csrfToken = gradeAlertsReadCsrfToken();
        if (csrfToken) headers['X-CSRF-Token'] = csrfToken;
    }
    return headers;
}

function gradeAlertsHasMemberPage() {
    return Boolean(gradeAlertsGetEl('page-member'));
}

function gradeAlertsScrollEntryIntoView() {
    const root = gradeAlertsGetRoot();
    if (!root || typeof root.getBoundingClientRect !== 'function' || typeof root.scrollIntoView !== 'function') return;
    const rect = root.getBoundingClientRect();
    if (rect.top < 12) {
        root.scrollIntoView({ block: 'start', behavior: 'auto' });
    }
}

function gradeAlertsRemainingCooldownSeconds() {
    if (!gradeAlertsStore.cooldownUntil) return 0;
    const diff = gradeAlertsStore.cooldownUntil - Date.now();
    return diff > 0 ? Math.ceil(diff / 1000) : 0;
}

function gradeAlertsStopCooldownInterval() {
    if (gradeAlertsStore.cooldownIntervalId !== null) {
        resources.clearInterval(gradeAlertsStore.cooldownIntervalId);
        gradeAlertsStore.cooldownIntervalId = null;
    }
}

function gradeAlertsSyncSendCodeButton() {
    const button = gradeAlertsGetEl('grade-alerts-send-code');
    if (!button) return;
    const remaining = gradeAlertsRemainingCooldownSeconds();
    if (gradeAlertsStore.busyAction === 'send-code') {
        button.disabled = true;
        button.textContent = '发送中…';
        return;
    }
    if (remaining > 0) {
        button.disabled = true;
        button.textContent = `${remaining} 秒后重发`;
        return;
    }
    gradeAlertsStore.cooldownUntil = 0;
    gradeAlertsStopCooldownInterval();
    button.disabled = gradeAlertsStore.busyAction !== null;
    button.textContent = gradeAlertsStore.sentCodeOnce ? '重新发送' : '发送验证码';
}

function gradeAlertsStartCooldown(seconds = GRADE_ALERTS_DEFAULT_COOLDOWN_SECONDS) {
    const parsed = Number(seconds);
    const duration = Number.isFinite(parsed) && parsed > 0
        ? Math.min(Math.ceil(parsed), 600)
        : GRADE_ALERTS_DEFAULT_COOLDOWN_SECONDS;
    gradeAlertsStore.cooldownUntil = Date.now() + duration * 1000;
    gradeAlertsStore.sentCodeOnce = true;
    gradeAlertsStopCooldownInterval();
    gradeAlertsSyncSendCodeButton();
    gradeAlertsStore.cooldownIntervalId = resources.setInterval(() => {
        gradeAlertsSyncSendCodeButton();
    }, 500);
}

function gradeAlertsParseCooldown(payload, response) {
    const candidates = [
        payload?.cooldown_seconds,
        payload?.retry_after,
        payload?.cooldown,
        response?.headers?.get?.('Retry-After'),
    ];
    for (const candidate of candidates) {
        const numeric = Number(candidate);
        if (Number.isFinite(numeric) && numeric > 0) return Math.ceil(numeric);
    }
    return null;
}

function gradeAlertsSetFieldError(fieldId, errorId, message) {
    const input = gradeAlertsGetEl(fieldId);
    const errorNode = gradeAlertsGetEl(errorId);
    const text = gradeAlertsCleanText(message);
    if (input) {
        if (text) {
            input.setAttribute('aria-invalid', 'true');
            input.setAttribute('aria-describedby', errorId);
        } else {
            input.removeAttribute('aria-invalid');
            if (input.getAttribute('aria-describedby') === errorId) {
                input.removeAttribute('aria-describedby');
            }
        }
    }
    if (errorNode) {
        errorNode.textContent = text;
        errorNode.hidden = !text;
    }
}

function gradeAlertsSetFormError(message) {
    const node = gradeAlertsGetEl('grade-alerts-form-error');
    if (!node) return;
    const text = gradeAlertsCleanText(message);
    node.textContent = text;
    node.hidden = !text;
}

function gradeAlertsClearFormErrors() {
    gradeAlertsSetFieldError('grade-alerts-email', 'grade-alerts-email-error', '');
    gradeAlertsSetFieldError('grade-alerts-code', 'grade-alerts-code-error', '');
    gradeAlertsSetFieldError('grade-alerts-consent', 'grade-alerts-consent-error', '');
    gradeAlertsSetFormError('');
}

function gradeAlertsSetFeedback(message = '', tone = 'info') {
    gradeAlertsStore.feedbackText = gradeAlertsCleanText(message);
    gradeAlertsStore.feedbackTone = tone;
    const node = gradeAlertsGetEl('grade-alerts-feedback');
    if (!node) return;
    node.textContent = gradeAlertsStore.feedbackText;
    node.dataset.tone = tone;
    node.setAttribute('role', tone === 'error' ? 'alert' : 'status');
    node.hidden = !gradeAlertsStore.feedbackText;
}

function gradeAlertsBuildMetaItem(label, value) {
    const item = document.createElement('span');
    item.className = 'grade-alerts-meta-item';
    const labelEl = document.createElement('span');
    labelEl.className = 'grade-alerts-meta-label';
    labelEl.textContent = label;
    const valueEl = document.createElement('span');
    valueEl.className = 'grade-alerts-meta-value';
    valueEl.textContent = value;
    item.append(labelEl, valueEl);
    return item;
}

function gradeAlertsCreateActionButton({ id = '', label, className = 'btn-secondary grade-alerts-action', action = '', expanded = null, controls = '', disabled = false }) {
    const button = document.createElement('button');
    if (id) button.id = id;
    button.type = 'button';
    button.className = className;
    button.textContent = label;
    button.disabled = Boolean(disabled);
    if (action) button.dataset.gradeAlertsAction = action;
    if (expanded !== null) button.setAttribute('aria-expanded', String(Boolean(expanded)));
    if (controls) button.setAttribute('aria-controls', controls);
    return button;
}

function gradeAlertsCanDisable() {
    return gradeAlertsStore.state === 'active'
        || gradeAlertsStore.state === 'paused'
        || (gradeAlertsStore.state === 'expired' && Boolean(gradeAlertsStore.masked_email));
}

function gradeAlertsSyncFormControls() {
    const stateKey = gradeAlertsStore.state;
    const meta = GRADE_ALERTS_STATE_META[stateKey] || GRADE_ALERTS_STATE_META.off;
    const titleEl = gradeAlertsGetEl('grade-alerts-panel-title');
    const noteEl = gradeAlertsGetEl('grade-alerts-panel-note');
    const submitBtn = gradeAlertsGetEl('grade-alerts-submit');
    const cancelBtn = gradeAlertsGetEl('grade-alerts-cancel');
    const disableZone = gradeAlertsGetEl('grade-alerts-disable-zone');
    const disableRow = gradeAlertsGetEl('grade-alerts-disable-row');
    const disableConfirmBox = gradeAlertsGetEl('grade-alerts-disable-confirm-box');
    const disableTrigger = gradeAlertsGetEl('grade-alerts-disable-trigger');
    const disableConfirmBtn = gradeAlertsGetEl('grade-alerts-disable-confirm');
    const disableCancelBtn = gradeAlertsGetEl('grade-alerts-disable-cancel');

    if (titleEl) titleEl.textContent = meta.panelTitle || '出分邮箱提醒设置';
    if (noteEl) {
        if (gradeAlertsStore.masked_email && stateKey === 'active') {
            const contentLabel = gradeAlertsStore.include_scores ? '包含具体分数' : '仅提示出分';
            noteEl.textContent = `当前接收邮箱 ${gradeAlertsStore.masked_email}，当前邮件内容为${contentLabel}。验证新邮箱并提交即可完成换绑或更新设置。`;
            noteEl.hidden = false;
        } else if (gradeAlertsStore.masked_email && (stateKey === 'paused' || stateKey === 'expired')) {
            noteEl.textContent = `原接收邮箱 ${gradeAlertsStore.masked_email}，验证邮箱后可重新开启提醒。`;
            noteEl.hidden = false;
        } else {
            noteEl.textContent = '';
            noteEl.hidden = true;
        }
    }

    const isBusy = gradeAlertsStore.busyAction !== null;
    if (submitBtn) {
        submitBtn.disabled = isBusy;
        submitBtn.textContent = gradeAlertsStore.busyAction === 'enable'
            ? (meta.submittingLabel || '正在保存…')
            : (meta.submitLabel || '验证并开启提醒');
    }
    if (cancelBtn) cancelBtn.disabled = isBusy;

    const showDisable = gradeAlertsCanDisable();
    if (disableZone) disableZone.hidden = !showDisable;
    if (disableRow) disableRow.hidden = !showDisable || gradeAlertsStore.disableConfirmOpen;
    if (disableConfirmBox) disableConfirmBox.hidden = !showDisable || !gradeAlertsStore.disableConfirmOpen;
    if (disableTrigger) disableTrigger.disabled = isBusy;
    if (disableConfirmBtn) {
        disableConfirmBtn.disabled = isBusy;
        disableConfirmBtn.textContent = gradeAlertsStore.busyAction === 'disable' ? '正在关闭…' : '确认关闭提醒';
    }
    if (disableCancelBtn) disableCancelBtn.disabled = isBusy;

    gradeAlertsSyncSendCodeButton();
}

export function renderGradeAlerts() {
    const root = gradeAlertsGetRoot();
    if (!root) return;

    const currentState = gradeAlertsStore.status === 'error'
        ? 'load_error'
        : gradeAlertsStore.status === 'loading'
            ? 'loading'
            : gradeAlertsStore.state;
    const meta = GRADE_ALERTS_STATE_META[currentState] || GRADE_ALERTS_STATE_META.unavailable;
    root.dataset.state = currentState;

    const badge = gradeAlertsGetEl('grade-alerts-badge');
    if (badge) {
        badge.textContent = meta.badge;
        badge.dataset.tone = meta.tone;
    }

    const desc = gradeAlertsGetEl('grade-alerts-desc');
    if (desc) {
        const text = currentState === 'load_error'
            ? (gradeAlertsStore.errorMessage || meta.defaultDesc)
            : (gradeAlertsStore.message || meta.defaultDesc);
        desc.textContent = gradeAlertsCleanText(text);
    }

    const metaContainer = gradeAlertsGetEl('grade-alerts-meta');
    if (metaContainer) {
        const items = [];
        if (currentState !== 'loading' && currentState !== 'load_error') {
            if (gradeAlertsStore.masked_email) {
                items.push(gradeAlertsBuildMetaItem('接收邮箱', gradeAlertsCleanText(gradeAlertsStore.masked_email)));
            }
            if (currentState === 'active' || ((currentState === 'paused' || currentState === 'expired') && gradeAlertsStore.masked_email)) {
                items.push(gradeAlertsBuildMetaItem('通知内容', gradeAlertsStore.include_scores ? '含具体分数' : '仅提示出分'));
            }
            const formattedTime = gradeAlertsFormatCheckedAt(gradeAlertsStore.last_checked_at);
            if (formattedTime) {
                items.push(gradeAlertsBuildMetaItem('上次检查', formattedTime));
            } else if (currentState === 'active') {
                items.push(gradeAlertsBuildMetaItem('上次检查', '尚未检查'));
            }
        }
        metaContainer.replaceChildren(...items);
        metaContainer.hidden = items.length === 0;
    }

    const actionsContainer = gradeAlertsGetEl('grade-alerts-summary-actions');
    const isEditable = GRADE_ALERTS_EDITABLE_STATES.has(currentState);
    if (!isEditable) {
        gradeAlertsStore.panelOpen = false;
        gradeAlertsStore.disableConfirmOpen = false;
    }

    if (actionsContainer) {
        const buttons = [];
        if (currentState === 'loading') {
            buttons.push(gradeAlertsCreateActionButton({
                id: 'grade-alerts-toggle',
                label: '读取中',
                disabled: true,
                expanded: false,
                controls: 'grade-alerts-panel',
            }));
        } else if (currentState === 'load_error') {
            if (gradeAlertsStore.authError) {
                buttons.push(gradeAlertsCreateActionButton({
                    label: '重新登录',
                    className: 'btn-primary grade-alerts-action',
                    action: 'login',
                }));
            }
            buttons.push(gradeAlertsCreateActionButton({
                id: 'grade-alerts-retry',
                label: '重试',
                action: 'retry',
            }));
        } else if (currentState === 'unavailable') {
            buttons.push(gradeAlertsCreateActionButton({
                id: 'grade-alerts-retry',
                label: '重试',
                action: 'retry',
            }));
        } else if (currentState === 'nonmember') {
            if (gradeAlertsHasMemberPage()) {
                buttons.push(gradeAlertsCreateActionButton({
                    label: '前往开通会员',
                    className: 'btn-primary grade-alerts-action',
                    action: 'member',
                }));
            }
            buttons.push(gradeAlertsCreateActionButton({
                label: '刷新状态',
                action: 'retry',
            }));
        } else if (currentState === 'unbound') {
            buttons.push(gradeAlertsCreateActionButton({
                label: '去绑定账号',
                className: 'btn-primary grade-alerts-action',
                action: 'login',
            }));
            buttons.push(gradeAlertsCreateActionButton({
                label: '刷新状态',
                action: 'retry',
            }));
        } else if (currentState === 'relogin') {
            buttons.push(gradeAlertsCreateActionButton({
                label: '重新登录',
                className: 'btn-primary grade-alerts-action',
                action: 'login',
            }));
            buttons.push(gradeAlertsCreateActionButton({
                label: '刷新状态',
                action: 'retry',
            }));
        } else if (isEditable) {
            if (currentState === 'expired' && gradeAlertsHasMemberPage()) {
                buttons.push(gradeAlertsCreateActionButton({
                    label: '前往会员页',
                    action: 'member',
                }));
            }
            buttons.push(gradeAlertsCreateActionButton({
                id: 'grade-alerts-toggle',
                label: gradeAlertsStore.panelOpen ? '收起设置' : (meta.toggleLabel || '管理设置'),
                action: 'toggle',
                expanded: gradeAlertsStore.panelOpen,
                controls: 'grade-alerts-panel',
            }));
        }
        actionsContainer.replaceChildren(...buttons);
    }

    const feedbackNode = gradeAlertsGetEl('grade-alerts-feedback');
    if (feedbackNode) {
        feedbackNode.textContent = gradeAlertsStore.feedbackText;
        feedbackNode.dataset.tone = gradeAlertsStore.feedbackTone;
        feedbackNode.setAttribute('role', gradeAlertsStore.feedbackTone === 'error' ? 'alert' : 'status');
        feedbackNode.hidden = !gradeAlertsStore.feedbackText;
    }

    const panel = gradeAlertsGetEl('grade-alerts-panel');
    if (panel) {
        panel.hidden = !(isEditable && gradeAlertsStore.panelOpen);
    }

    gradeAlertsSyncFormControls();
}

function gradeAlertsOpenPanel() {
    if (!GRADE_ALERTS_EDITABLE_STATES.has(gradeAlertsStore.state)) return;
    gradeAlertsStore.panelOpen = true;
    gradeAlertsStore.disableConfirmOpen = false;
    gradeAlertsClearFormErrors();
    gradeAlertsSetFeedback('');

    const includeScoresInput = gradeAlertsGetEl('grade-alerts-include-scores');
    if (includeScoresInput) {
        includeScoresInput.checked = gradeAlertsStore.state === 'off'
            ? false
            : gradeAlertsStore.include_scores === true;
    }
    const consentInput = gradeAlertsGetEl('grade-alerts-consent');
    if (consentInput) {
        // Explicit consent must never be pre-selected.
        consentInput.checked = false;
    }
    renderGradeAlerts();
    focusUiElement(gradeAlertsGetEl('grade-alerts-email'));
}

function gradeAlertsClosePanel({ restoreFocus = true, clearDraft = false } = {}) {
    gradeAlertsStore.panelOpen = false;
    gradeAlertsStore.disableConfirmOpen = false;
    gradeAlertsClearFormErrors();
    if (clearDraft) {
        const emailInput = gradeAlertsGetEl('grade-alerts-email');
        const codeInput = gradeAlertsGetEl('grade-alerts-code');
        const includeScoresInput = gradeAlertsGetEl('grade-alerts-include-scores');
        const consentInput = gradeAlertsGetEl('grade-alerts-consent');
        if (emailInput) emailInput.value = '';
        if (codeInput) codeInput.value = '';
        if (includeScoresInput) includeScoresInput.checked = false;
        if (consentInput) consentInput.checked = false;
    } else {
        const consentInput = gradeAlertsGetEl('grade-alerts-consent');
        if (consentInput) consentInput.checked = false;
    }
    renderGradeAlerts();
    if (restoreFocus) {
        focusUiElement(gradeAlertsGetEl('grade-alerts-toggle'));
    }
}

async function gradeAlertsFetchJson(path, { method = 'GET', body = null, signal, timeout = 15000 } = {}) {
    const options = {
        method,
        headers: gradeAlertsRequestHeaders(method),
        credentials: 'same-origin',
        signal,
        timeout,
    };
    if (body !== null) {
        options.body = JSON.stringify(body);
    }
    const response = await resources.api.request(path, options);
    let data = null;
    try {
        data = await response.json();
    } catch (error) {
        if (error?.name === 'AbortError') throw error;
        data = null;
    }
    return { response, data };
}

export async function refreshGradeAlerts({ silent = false, preserveForm = false, keepFeedback = false } = {}) {
    const root = gradeAlertsGetRoot();
    if (!root || state.isGuestMode || !state.currentUsername) return null;

    const generation = state.academicCacheGeneration;
    const username = state.currentUsername;
    const request = resources.api.beginRequest('grade-alerts');
    const isCurrent = () => request.isCurrent()
        && generation === state.academicCacheGeneration
        && !state.isGuestMode
        && username === state.currentUsername;

    if (!silent) {
        gradeAlertsStore.status = 'loading';
        gradeAlertsStore.state = 'loading';
        gradeAlertsStore.errorMessage = '';
        gradeAlertsStore.authError = false;
        if (!keepFeedback) gradeAlertsSetFeedback('');
        renderGradeAlerts();
    }

    try {
        const { response, data } = await gradeAlertsFetchJson(GRADE_ALERTS_ENDPOINT, {
            method: 'GET',
            signal: request.signal,
            timeout: 15000,
        });
        if (!isCurrent()) return null;

        const hasValidState = Boolean(
            data
            && typeof data === 'object'
            && !Array.isArray(data)
            && GRADE_ALERTS_VALID_STATES.has(data.state),
        );

        if (hasValidState && (data.ok !== false || data.state !== 'off')) {
            gradeAlertsStore.status = 'ready';
            gradeAlertsStore.state = data.state;
            gradeAlertsStore.masked_email = String(data.masked_email || '').trim();
            gradeAlertsStore.last_checked_at = data.last_checked_at ?? null;
            gradeAlertsStore.include_scores = data.include_scores === true;
            gradeAlertsStore.message = String(data.message || '').trim();
            gradeAlertsStore.errorMessage = '';
            gradeAlertsStore.authError = false;
            if (!preserveForm || !GRADE_ALERTS_EDITABLE_STATES.has(data.state)) {
                gradeAlertsStore.panelOpen = false;
                gradeAlertsStore.disableConfirmOpen = false;
            }
            if (!keepFeedback) gradeAlertsSetFeedback('');
            renderGradeAlerts();
            return data;
        }

        gradeAlertsStore.status = 'error';
        gradeAlertsStore.errorMessage = gradeAlertsCleanText(data?.message)
            || (response.status === 401
                ? '登录状态已失效，请重新登录。'
                : '未能获取出分提醒状态，请稍后重试。');
        gradeAlertsStore.authError = response.status === 401;
        gradeAlertsStore.panelOpen = false;
        gradeAlertsStore.disableConfirmOpen = false;
        renderGradeAlerts();
        return null;
    } catch (error) {
        if (error?.name === 'AbortError' || !isCurrent()) return null;
        gradeAlertsStore.status = 'error';
        gradeAlertsStore.errorMessage = gradeAlertsCleanText(error?.message) || '网络连接失败，请检查网络后重试。';
        gradeAlertsStore.authError = false;
        gradeAlertsStore.panelOpen = false;
        gradeAlertsStore.disableConfirmOpen = false;
        renderGradeAlerts();
        return null;
    }
}

function gradeAlertsValidateEmail(email) {
    if (!email) return '请输入接收提醒的邮箱地址。';
    if (!GRADE_ALERTS_EMAIL_PATTERN.test(email)) return '请输入有效的邮箱地址，例如 name@example.com。';
    return '';
}

export async function gradeAlertsSendCode() {
    if (gradeAlertsStore.busyAction !== null) return;
    if (gradeAlertsRemainingCooldownSeconds() > 0) return;

    const emailInput = gradeAlertsGetEl('grade-alerts-email');
    const email = String(emailInput?.value || '').trim();
    const emailError = gradeAlertsValidateEmail(email);
    gradeAlertsSetFieldError('grade-alerts-email', 'grade-alerts-email-error', emailError);
    gradeAlertsSetFormError('');
    if (emailError) {
        focusUiElement(emailInput);
        return;
    }

    const generation = state.academicCacheGeneration;
    const username = state.currentUsername;
    const request = resources.api.beginRequest('grade-alerts-action');
    const isCurrent = () => request.isCurrent()
        && generation === state.academicCacheGeneration
        && !state.isGuestMode
        && username === state.currentUsername;

    gradeAlertsStore.busyAction = 'send-code';
    gradeAlertsSyncFormControls();

    try {
        const { response, data } = await gradeAlertsFetchJson(`${GRADE_ALERTS_ENDPOINT}/send-code`, {
            method: 'POST',
            body: { email },
            signal: request.signal,
            timeout: 15000,
        });
        if (!isCurrent()) return;

        gradeAlertsStore.busyAction = null;
        const ok = Boolean(response.ok && data && data.ok === true);
        if (ok) {
            const cooldown = gradeAlertsParseCooldown(data, response) || GRADE_ALERTS_DEFAULT_COOLDOWN_SECONDS;
            gradeAlertsStartCooldown(cooldown);
            gradeAlertsSetFormError('');
            gradeAlertsSetFeedback(data.message || '验证码已发送，请查收邮件。', 'success');
            gradeAlertsSyncFormControls();
            focusUiElement(gradeAlertsGetEl('grade-alerts-code'));
            void refreshGradeAlerts({ silent: true, preserveForm: true, keepFeedback: true });
            return;
        }

        const retryCooldown = gradeAlertsParseCooldown(data, response);
        if (retryCooldown) {
            gradeAlertsStartCooldown(retryCooldown);
        }
        gradeAlertsSetFormError(data?.message || '验证码发送失败，请检查邮箱地址后重试。');
        gradeAlertsSyncFormControls();
    } catch (error) {
        if (error?.name === 'AbortError' || !isCurrent()) return;
        gradeAlertsStore.busyAction = null;
        gradeAlertsSetFormError(error?.message || '网络异常，验证码发送失败，请稍后重试。');
        gradeAlertsSyncFormControls();
    }
}

export async function gradeAlertsSubmitEnable(event) {
    event?.preventDefault?.();
    if (gradeAlertsStore.busyAction !== null) return;

    const emailInput = gradeAlertsGetEl('grade-alerts-email');
    const codeInput = gradeAlertsGetEl('grade-alerts-code');
    const includeScoresInput = gradeAlertsGetEl('grade-alerts-include-scores');
    const consentInput = gradeAlertsGetEl('grade-alerts-consent');

    const email = String(emailInput?.value || '').trim();
    const code = String(codeInput?.value || '').trim();
    const consent = Boolean(consentInput?.checked);
    const includeScores = Boolean(includeScoresInput?.checked);

    const emailError = gradeAlertsValidateEmail(email);
    const codeError = !code
        ? '请输入邮件中收到的验证码。'
        : code.length < 4
            ? '验证码长度不足，请核对邮件中的验证码。'
            : '';
    const consentError = consent ? '' : '请先勾选同意授权，再开启出分提醒。';

    gradeAlertsSetFieldError('grade-alerts-email', 'grade-alerts-email-error', emailError);
    gradeAlertsSetFieldError('grade-alerts-code', 'grade-alerts-code-error', codeError);
    gradeAlertsSetFieldError('grade-alerts-consent', 'grade-alerts-consent-error', consentError);
    gradeAlertsSetFormError('');

    if (emailError) {
        focusUiElement(emailInput);
        return;
    }
    if (codeError) {
        focusUiElement(codeInput);
        return;
    }
    if (consentError) {
        focusUiElement(consentInput);
        return;
    }

    const generation = state.academicCacheGeneration;
    const username = state.currentUsername;
    const request = resources.api.beginRequest('grade-alerts-action');
    const isCurrent = () => request.isCurrent()
        && generation === state.academicCacheGeneration
        && !state.isGuestMode
        && username === state.currentUsername;

    gradeAlertsStore.busyAction = 'enable';
    gradeAlertsSyncFormControls();

    try {
        const { response, data } = await gradeAlertsFetchJson(`${GRADE_ALERTS_ENDPOINT}/enable`, {
            method: 'POST',
            body: {
                email,
                code,
                consent: true,
                include_scores: includeScores,
            },
            signal: request.signal,
            timeout: 15000,
        });
        if (!isCurrent()) return;

        gradeAlertsStore.busyAction = null;
        const ok = Boolean(response.ok && data && data.ok === true);
        if (ok) {
            const successMessage = data.message || '出分邮箱提醒设置已生效。';
            gradeAlertsSetFeedback(successMessage, 'success');
            gradeAlertsClosePanel({ restoreFocus: false, clearDraft: true });
            await refreshGradeAlerts({ silent: true, preserveForm: false, keepFeedback: true });
            if (isCurrent()) {
                gradeAlertsScrollEntryIntoView();
                focusUiElement(gradeAlertsGetEl('grade-alerts-toggle') || gradeAlertsGetEl('grade-alerts-heading'));
            }
            return;
        }

        gradeAlertsSetFormError(data?.message || '开启失败，请核对验证码后重试。');
        gradeAlertsSyncFormControls();
    } catch (error) {
        if (error?.name === 'AbortError' || !isCurrent()) return;
        gradeAlertsStore.busyAction = null;
        gradeAlertsSetFormError(error?.message || '网络异常，设置未能保存，请稍后重试。');
        gradeAlertsSyncFormControls();
    }
}

export async function gradeAlertsConfirmDisable() {
    if (gradeAlertsStore.busyAction !== null) return;

    const generation = state.academicCacheGeneration;
    const username = state.currentUsername;
    const request = resources.api.beginRequest('grade-alerts-action');
    const isCurrent = () => request.isCurrent()
        && generation === state.academicCacheGeneration
        && !state.isGuestMode
        && username === state.currentUsername;

    gradeAlertsStore.busyAction = 'disable';
    gradeAlertsSetFormError('');
    gradeAlertsSyncFormControls();

    try {
        const { response, data } = await gradeAlertsFetchJson(`${GRADE_ALERTS_ENDPOINT}/disable`, {
            method: 'POST',
            body: {},
            signal: request.signal,
            timeout: 15000,
        });
        if (!isCurrent()) return;

        gradeAlertsStore.busyAction = null;
        const ok = Boolean(response.ok && data && data.ok === true);
        if (ok) {
            const successMessage = data.message || '已关闭出分邮箱提醒。';
            gradeAlertsSetFeedback(successMessage, 'success');
            gradeAlertsClosePanel({ restoreFocus: false, clearDraft: true });
            await refreshGradeAlerts({ silent: true, preserveForm: false, keepFeedback: true });
            if (isCurrent()) {
                gradeAlertsScrollEntryIntoView();
                focusUiElement(gradeAlertsGetEl('grade-alerts-toggle') || gradeAlertsGetEl('grade-alerts-heading'));
            }
            return;
        }

        gradeAlertsSetFormError(data?.message || '关闭提醒失败，请稍后重试。');
        gradeAlertsSyncFormControls();
    } catch (error) {
        if (error?.name === 'AbortError' || !isCurrent()) return;
        gradeAlertsStore.busyAction = null;
        gradeAlertsSetFormError(error?.message || '网络异常，关闭提醒失败，请稍后重试。');
        gradeAlertsSyncFormControls();
    }
}

function gradeAlertsGoToMember() {
    resources.api.cancelRequest('grade-alerts');
    resources.api.cancelRequest('grade-alerts-action');
    if (typeof openHomeShortcut === 'function') {
        openHomeShortcut('member');
        return;
    }
    globalThis.window?.openHomeShortcut?.('member');
}

function gradeAlertsGoToLogin() {
    resources.api.cancelRequest('grade-alerts');
    resources.api.cancelRequest('grade-alerts-action');
    if (typeof showLoginModal === 'function') {
        showLoginModal();
        return;
    }
    globalThis.window?.showLoginModal?.();
}

export function resetGradeAlertsForAccountSwitch() {
    resources.api.cancelRequest('grade-alerts');
    resources.api.cancelRequest('grade-alerts-action');
    gradeAlertsStopCooldownInterval();
    gradeAlertsStore.status = 'idle';
    gradeAlertsStore.state = 'loading';
    gradeAlertsStore.masked_email = '';
    gradeAlertsStore.last_checked_at = null;
    gradeAlertsStore.include_scores = false;
    gradeAlertsStore.message = '';
    gradeAlertsStore.errorMessage = '';
    gradeAlertsStore.authError = false;
    gradeAlertsStore.panelOpen = false;
    gradeAlertsStore.disableConfirmOpen = false;
    gradeAlertsStore.busyAction = null;
    gradeAlertsStore.feedbackText = '';
    gradeAlertsStore.feedbackTone = 'info';
    gradeAlertsStore.cooldownUntil = 0;
    gradeAlertsStore.sentCodeOnce = false;

    const emailInput = gradeAlertsGetEl('grade-alerts-email');
    const codeInput = gradeAlertsGetEl('grade-alerts-code');
    const includeScoresInput = gradeAlertsGetEl('grade-alerts-include-scores');
    const consentInput = gradeAlertsGetEl('grade-alerts-consent');
    if (emailInput) emailInput.value = '';
    if (codeInput) codeInput.value = '';
    if (includeScoresInput) includeScoresInput.checked = false;
    if (consentInput) consentInput.checked = false;
    gradeAlertsClearFormErrors();
    renderGradeAlerts();
}

export function mountGradeAlerts() {
    const root = gradeAlertsGetRoot();
    if (!root) return;

    resources.activate();
    gradeAlertsStore.busyAction = null;
    gradeAlertsStore.panelOpen = false;
    gradeAlertsStore.disableConfirmOpen = false;
    gradeAlertsClearFormErrors();

    const consentInput = gradeAlertsGetEl('grade-alerts-consent');
    if (consentInput) consentInput.checked = false;

    const actionsContainer = gradeAlertsGetEl('grade-alerts-summary-actions');
    resources.listen(actionsContainer, 'click', event => {
        const button = event.target?.closest?.('[data-grade-alerts-action]');
        if (!button || button.disabled) return;
        const action = button.dataset.gradeAlertsAction;
        if (action === 'toggle') {
            if (gradeAlertsStore.panelOpen) gradeAlertsClosePanel({ restoreFocus: false });
            else gradeAlertsOpenPanel();
        } else if (action === 'retry') {
            void refreshGradeAlerts();
        } else if (action === 'member') {
            gradeAlertsGoToMember();
        } else if (action === 'login') {
            gradeAlertsGoToLogin();
        }
    });

    resources.listen(gradeAlertsGetEl('grade-alerts-send-code'), 'click', () => {
        void gradeAlertsSendCode();
    });
    resources.listen(gradeAlertsGetEl('grade-alerts-form'), 'submit', event => {
        void gradeAlertsSubmitEnable(event);
    });
    resources.listen(gradeAlertsGetEl('grade-alerts-cancel'), 'click', () => {
        gradeAlertsClosePanel({ restoreFocus: true });
    });
    resources.listen(gradeAlertsGetEl('grade-alerts-disable-trigger'), 'click', () => {
        gradeAlertsStore.disableConfirmOpen = true;
        gradeAlertsSetFormError('');
        gradeAlertsSyncFormControls();
        focusUiElement(gradeAlertsGetEl('grade-alerts-disable-cancel'));
    });
    resources.listen(gradeAlertsGetEl('grade-alerts-disable-cancel'), 'click', () => {
        gradeAlertsStore.disableConfirmOpen = false;
        gradeAlertsSetFormError('');
        gradeAlertsSyncFormControls();
        focusUiElement(gradeAlertsGetEl('grade-alerts-disable-trigger'));
    });
    resources.listen(gradeAlertsGetEl('grade-alerts-disable-confirm'), 'click', () => {
        void gradeAlertsConfirmDisable();
    });

    resources.listen(gradeAlertsGetEl('grade-alerts-email'), 'input', () => {
        gradeAlertsSetFieldError('grade-alerts-email', 'grade-alerts-email-error', '');
        gradeAlertsSetFormError('');
    });
    resources.listen(gradeAlertsGetEl('grade-alerts-code'), 'input', () => {
        gradeAlertsSetFieldError('grade-alerts-code', 'grade-alerts-code-error', '');
        gradeAlertsSetFormError('');
    });
    resources.listen(gradeAlertsGetEl('grade-alerts-consent'), 'change', () => {
        gradeAlertsSetFieldError('grade-alerts-consent', 'grade-alerts-consent-error', '');
        gradeAlertsSetFormError('');
    });

    const panel = gradeAlertsGetEl('grade-alerts-panel');
    resources.listen(panel, 'keydown', event => {
        if (event.key === 'Escape' && gradeAlertsStore.panelOpen) {
            event.preventDefault();
            event.stopPropagation();
            if (gradeAlertsStore.disableConfirmOpen) {
                gradeAlertsStore.disableConfirmOpen = false;
                gradeAlertsSyncFormControls();
                focusUiElement(gradeAlertsGetEl('grade-alerts-disable-trigger'));
                return;
            }
            gradeAlertsClosePanel({ restoreFocus: true });
        }
    });

    if (gradeAlertsRemainingCooldownSeconds() > 0) {
        gradeAlertsStopCooldownInterval();
        gradeAlertsStore.cooldownIntervalId = resources.setInterval(() => {
            gradeAlertsSyncSendCodeButton();
        }, 500);
    }

    renderGradeAlerts();
    void refreshGradeAlerts();
}

export function unmountGradeAlerts() {
    gradeAlertsStopCooldownInterval();
    resources.dispose();
    resources.api.cancelRequest('grade-alerts');
    resources.api.cancelRequest('grade-alerts-action');
    gradeAlertsStore.busyAction = null;
    gradeAlertsStore.panelOpen = false;
    gradeAlertsStore.disableConfirmOpen = false;
}
