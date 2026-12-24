import { resetScheduleEditor } from './schedule-editor.js';
import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { closeCalendarExport } from './calendar.js';
import { boundUsernameStorageKey } from './ad.js';
import { closeSidebar } from './navigation.js';
import { switchPage, unmountCurrentPage } from './router.js';
import { loadAnnouncementIndicator } from './announcements.js';
import { closeUiModal, focusUiElement, openUiModal, requestUiConfirmation, resolveUiConfirmation, showUiToast } from './ui.js';
const resources = pageResources('auth');
// 登录、解绑可能已在服务器生效，不能随旧账号的读取请求一起中止。
const sessionWrites = pageResources('auth-write');

export const pendingInvitationTokenKey = 'pending_invitation_token';

export const ownInvitationTokenKey = 'own_invitation_token';
export const chatSessionChangeKey = 'urp_chat_session_change';
const rebindFlashKey = 'urp_rebind_flash';
let sessionMarker;
let sessionWriteInFlight = false;
let sessionReloadPending = false;

function consumeRebindFlash() {
    try {
        const message = (globalThis.sessionStorage?.getItem(rebindFlashKey) || '').trim();
        if (!message) return '';
        globalThis.sessionStorage?.removeItem(rebindFlashKey);
        return message;
    } catch {
        return '';
    }
}

function clearOwnInvitationState() {
    let ownToken = '';
    try {
        ownToken = (globalThis.sessionStorage?.getItem(ownInvitationTokenKey) || '').trim();
        globalThis.sessionStorage?.removeItem(ownInvitationTokenKey);
    } catch {
        // 存储不可用时无需阻断解绑。
    }
    const pendingToken = getPendingInvitationToken();
    try {
        const currentUrl = new URL(window.location.href);
        const cleanParams = new URLSearchParams();
        if (pendingToken && pendingToken !== ownToken) {
            cleanParams.set('invite', pendingToken);
        }
        const query = cleanParams.toString();
        const cleanUrl = `${currentUrl.pathname || '/'}${query ? `?${query}` : ''}${currentUrl.hash || ''}`;
        const currentPath = `${currentUrl.pathname || '/'}${currentUrl.search}${currentUrl.hash || ''}`;
        if (cleanUrl !== currentPath && window.history && typeof window.history.replaceState === 'function') {
            window.history.replaceState(window.history.state || null, '', cleanUrl);
        }
    } catch {
        // 地址栏清理失败时不影响解绑结果。
    }
}

// 沿用旧版聊天室的通知键。只有主动登录、解绑才发布，恢复绑定时不回写通知。
function readSessionMarker() {
    try {
        return JSON.stringify([getDeviceId(), localStorage.getItem(chatSessionChangeKey)]);
    } catch {
        return null;
    }
}

function announceSessionChange() {
    try {
        const nonce = window.crypto.getRandomValues(new Uint32Array(4)).join('.');
        localStorage.setItem(chatSessionChangeKey, nonce);
        sessionMarker = readSessionMarker();
    } catch {
        // The server still verifies the session context on subsequent chat requests.
    }
}

function finishSessionWrite() {
    sessionWriteInFlight = false;
    if (sessionReloadPending) window.location.reload();
}

function invalidateOtherTabSession() {
    if (sessionReloadPending || (state.chatSessionStale && !sessionWriteInFlight)) return;
    state.chatSessionStale = true;
    resources.activate(); // 取消此前的绑定检查和邀请链接请求，避免旧响应写回。
    clearOwnInvitationState();
    if (state.currentPage === 'chat' && !sessionWriteInFlight) {
        expireChatSession('账号会话已在其他页面变更，请重新登录。');
        return;
    }
    sessionReloadPending = true;
    document.getElementById('login-modal')?.classList.remove('active');
    leaveWorkspace('checking');
    setTemporarySession(null);
    state.currentUsername = null;
    rememberBoundUsername(null, { syncStorage: false });
    if (!sessionWriteInFlight) window.location.reload();
}

export function capturePendingInvitationToken() {
    try {
        const token = (new URLSearchParams(window.location.search).get('invite') || '').trim();
        const ownToken = (sessionStorage.getItem(ownInvitationTokenKey) || '').trim();
        if (token && token.length <= 128 && token !== ownToken) {
            sessionStorage.setItem(pendingInvitationTokenKey, token);
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        // 隐私模式或禁用存储时不影响普通登录。
    }
}

export function getPendingInvitationToken() {
    try {
        const token = (sessionStorage.getItem(pendingInvitationTokenKey) || '').trim();
        return token.length > 0 && token.length <= 128 ? token : '';
    } catch (error) {
        if (error?.name === 'AbortError') return;
        return '';
    }
}

export function clearPendingInvitationToken() {
    try {
        sessionStorage.removeItem(pendingInvitationTokenKey);
    } catch (error) {
        if (error?.name === 'AbortError') return;
        // 存储不可用时无需阻断登录结果。
    }
}

export function sanitizeIndexUrl() {
    try {
        const currentUrl = new URL(window.location.href);
        const cleanParams = new URLSearchParams();
        ['page', 'invite'].forEach(key => {
            const value = currentUrl.searchParams.get(key);
            if (value) cleanParams.set(key, value);
        });

        const cleanSearch = cleanParams.toString();
        const cleanUrl = `${currentUrl.pathname || '/'}${cleanSearch ? `?${cleanSearch}` : ''}${currentUrl.hash || ''}`;
        const currentPath = `${currentUrl.pathname || '/'}${currentUrl.search}${currentUrl.hash || ''}`;
        if (cleanUrl !== currentPath && window.history && typeof window.history.replaceState === 'function') {
            window.history.replaceState(window.history.state || null, '', cleanUrl);
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        // 地址栏清理失败时不影响正常使用。
    }
}

export function setOwnInvitationTokenInUrl(token) {
    const normalizedToken = String(token || '').trim();
    if (!normalizedToken || normalizedToken.length > 128) return false;

    try {
        const currentUrl = new URL(window.location.href);
        const cleanParams = new URLSearchParams();
        const page = currentUrl.searchParams.get('page');
        if (page) cleanParams.set('page', page);
        cleanParams.set('invite', normalizedToken);

        const query = cleanParams.toString();
        const cleanUrl = `${currentUrl.pathname || '/'}${query ? `?${query}` : ''}${currentUrl.hash || ''}`;
        if (window.history && typeof window.history.replaceState === 'function') {
            window.history.replaceState(window.history.state || null, '', cleanUrl);
            return true;
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        // 地址栏同步失败时不影响正常使用。
    }
    return false;
}

export async function ensureOwnInvitationTokenInUrl() {
    const operation = resources.capture();
    try {
        const response = await operation.wait(resources.fetch('/api/invitation/link', {
            method: 'POST',
            headers: { 'X-Device-ID': getDeviceId() },
        }));
        const data = await operation.wait(response.json().catch(() => ({ success: false })));
        if (!response.ok || !data.success || !data.data || !data.data.invite_url) {
            return false;
        }

        const inviteUrl = new URL(data.data.invite_url, window.location.origin);
        const token = inviteUrl.searchParams.get('invite');
        const updated = setOwnInvitationTokenInUrl(token);
        if (!updated) return false;

        try {
            sessionStorage.setItem(ownInvitationTokenKey, token);
            if (getPendingInvitationToken() === token) {
                clearPendingInvitationToken();
            }
        } catch (error) {
        if (error?.name === 'AbortError') return;
            // 存储不可用时不影响地址栏同步。
        }
        return true;
    } catch (error) {
        if (error?.name === 'AbortError') return;
        return false;
    }
}

let temporarySessionWarningTimer = null;
let syncLoginFormState = null;

export function setTemporarySession(expiresAt) {
    if (state.temporarySessionTimer) clearTimeout(state.temporarySessionTimer);
    if (temporarySessionWarningTimer) clearTimeout(temporarySessionWarningTimer);
    state.temporarySessionTimer = null;
    temporarySessionWarningTimer = null;
    state.temporarySessionExpiresAt = expiresAt ? Number(expiresAt) * 1000 : null;
    if (!state.temporarySessionExpiresAt) return;
    const remaining = state.temporarySessionExpiresAt - Date.now();
    if (remaining <= 0) {
        window.location.reload();
        return;
    }
    if (remaining > 65000 && typeof setTimeout === 'function') {
        temporarySessionWarningTimer = setTimeout(() => {
            showUiToast('临时登录将在 1 分钟后到期，请注意保存内容。', 'info');
        }, remaining - 60000);
    }
    state.temporarySessionTimer = setTimeout(expireTemporarySession, remaining + 50);
}

function expireTemporarySession() {
    if (state.currentPage === 'chat') expireChatSession();
    else window.location.reload();
}

export function expireChatSession(message = '登录已失效，请重新输入学号和密码。') {
    const returnToMore = document.getElementById('chat-back')?.hidden === false;
    setTemporarySession(null);
    state.isGuestMode = true;
    state.currentUsername = null;
    rememberBoundUsername(null, { syncStorage: false });
    state.loginStatusResult = null;
    state.temporaryReloginPromptShown = true;
    document.getElementById('sidebar-username').textContent = '未登录';
    switchPage('chat', { returnToMore });
    document.getElementById('login-error').textContent = message;
    showLoginModal();
}

// Invalidate auth inspection immediately, including the gap before binding bookkeeping.
store.subscribe((_state, key) => {
    if (key === 'currentUsername' || key === 'user') globalThis.apiClient?.resetAuthState?.();
});

export function isAcademicAuthExpired(response, data) {
    if (response?.status === 401) return true;
    if (data?.requires_relogin === true) return true;
    if (!data || data.success !== false) return false;
    if (['EXPIRED', 'AUTH_EXPIRED', 'SESSION_EXPIRED', 'TOKEN_EXPIRED', 'UNAUTHORIZED', 'URP_LOGIN_REQUIRED'].includes(data.code)) {
        return true;
    }
    return /登录(?:已)?(?:失效|过期)|请先绑定账号|未绑定账号|设备未绑定/.test(data.message || '');
}

export function rejectAcademicSession(response, data, username) {
    if (username !== state.currentUsername) return true;
    // Schedule and exam reads reserve HTTP 409 for a binding mismatch.
    if (rejectAccountMismatch(response.status === 409 ? { code: 'ACCOUNT_MISMATCH' } : data, username)) return true;
    if (!isAcademicAuthExpired(response, data)) return false;
    expireWorkspaceSession('登录已失效，请重新登录后查看安排。');
    return true;
}

export function rejectAccountMismatch(data, username) {
    if (data?.code !== 'ACCOUNT_MISMATCH' && !(username && data?.account && data.account !== username)) return false;
    if (username !== state.currentUsername) return true;
    expireWorkspaceSession('当前登录账号已变更，请重新登录后查看安排。');
    return true;
}

function expireWorkspaceSession(message) {
    resources.activate();
    document.getElementById('ui-toast-region')?.replaceChildren?.();
    setTemporarySession(null);
    state.loginStatusResult = null;
    state.currentUsername = null;
    state.isGuestMode = true;
    rememberBoundUsername(null, { syncStorage: false });
    const sidebar = document.getElementById('sidebar-username');
    if (sidebar) sidebar.textContent = '未登录';
    const error = document.getElementById('login-error');
    if (error) error.textContent = message;
    if (document.getElementById('login-modal')) showLoginModal();
}

export function rememberBoundUsername(username, { syncStorage = true } = {}) {
    const normalized = String(username || '').trim();
    const previous = String(state.academicCacheUsername || '').trim();
    if (state.academicCacheUsername !== normalized) {
        state.academicCacheGeneration++;
        if (typeof apiClient !== 'undefined') {
            apiClient.resetAuthState();
            apiClient.cancelRequest('schedule');
            apiClient.cancelRequest('grades');
            apiClient.cancelRequest('grades-picker');
            apiClient.cancelRequest('login-status');
            state.loginStatusPromise = null;
        }
        state.temporaryReloginPromptShown = false;
        state._examSessions = null;
        state.currentMemberStatus = null;
        state.unevaluatedCoursesData = [];
        state._withdrawAvailable = 0;
        if (previous && normalized && previous !== normalized) {
            clearOwnInvitationState();
        }
        if (state.calendarExportKind) closeCalendarExport();
        state.cachedSchedule = null;
        state.scheduleReference = null;
        state.scheduleRevision = 0;
        state.scheduleSemesterKey = null;
        state.scheduleOwnerToken = null;
        state.personalScheduleNotices = [];
        resetScheduleEditor();
        state.currentScheduleMap.clear();
        state.cachedExams = null;
        state.cachedScheduleExams = [];
        state.scheduleExamsStale = false;
        state.semesterStart = null;
        state.calendarExportData = null;
        state.calendarExportAccount = '';
        state.academicCacheUsername = normalized;
        if (typeof document.querySelectorAll === 'function') {
            document.querySelectorAll('.schedule-week-panel .schedule-days').forEach(el => { el.innerHTML = ''; });
            document.querySelectorAll('.schedule-unplaced-exams').forEach(el => { el.innerHTML = ''; el.hidden = true; });
            document.querySelectorAll('[data-schedule-date]').forEach(el => { el.textContent = ''; });
            document.querySelectorAll('.schedule-day-today').forEach(el => el.classList.remove('schedule-day-today'));
            for (const id of ['course-detail-name', 'course-detail-body', 'schedule-message', 'historical-schedule-body']) {
                const node = document.getElementById(id);
                if (node) node.textContent = '';
            }
            const examsContent = document.getElementById('exams-content');
            if (examsContent) examsContent.innerHTML = '<div class="loading">加载中...</div>';
            if (previous) {
                for (const id of ['new-feedback-content', 'lab-password', 'withdraw-real-name', 'withdraw-alipay', 'cs-local-search']) {
                    const input = document.getElementById(id);
                    if (input && 'value' in input) input.value = '';
                }
                for (const id of ['feedback-form-status', 'lab-message', 'pay-error', 'withdraw-error', 'more-account-name', 'home-member-expiry']) {
                    const node = document.getElementById(id);
                    if (node) node.textContent = '';
                }
                for (const id of ['feedback-list-content', 'grades-content', 'member-status-card', 'member-orders-content', 'invitation-link-content', 'invitation-earnings-content', 'withdraw-available']) {
                    const panel = document.getElementById(id);
                    if (panel) panel.innerHTML = '<div class="loading">加载中...</div>';
                }
                for (const id of ['withdraw-history', 'lab-list', 'lab-bg-tasks-list', 'evaluation-content']) {
                    const panel = document.getElementById(id);
                    if (panel) panel.innerHTML = '';
                }
                for (const id of ['lab-results', 'lab-connection', 'lab-bg-tasks', 'more-account-member', 'tools-unlocked', 'cs-available-panel', 'cs-feedback']) {
                    const box = document.getElementById(id);
                    if (box) box.hidden = true;
                }
                window.URP?.lab?.resetLabState?.();
                const publicVisibility = document.querySelector?.('input[name="feedback-visibility"][value="public"]');
                if (publicVisibility) publicVisibility.checked = true;
            }
        }
    }
    if (!syncStorage) return;
    try {
        if (normalized && !state.temporarySessionExpiresAt) {
            localStorage.setItem(boundUsernameStorageKey, normalized);
        } else {
            localStorage.removeItem(boundUsernameStorageKey);
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        // 本地存储不可用时不影响登录和广告浏览。
    }
}

export function getDeviceId() {
    return apiClient.getDeviceId();
}

export function checkLoginStatus() {
    // 并发调用者等待同一次检查，避免提前返回让后续查询抢跑。
    if (state.loginStatusPromise) return state.loginStatusPromise;
    const cached = state.loginStatusResult;
    if (cached && cached.generation === state.academicCacheGeneration
        && Date.now() - cached.at >= 0 && Date.now() - cached.at < 30000
        && (!state.temporarySessionExpiresAt || Date.now() < state.temporarySessionExpiresAt)) {
        return Promise.resolve(cached.data);
    }
    const pending = performLoginStatusCheck().finally(() => {
        if (state.loginStatusPromise === pending) state.loginStatusPromise = null;
    });
    state.loginStatusPromise = pending;
    return pending;
}

export async function performLoginStatusCheck() {
    const operation = resources.capture();
    const request = apiClient.beginRequest('login-status');
    const generation = state.academicCacheGeneration;
    try {
        const response = await operation.wait(apiClient.request('/api/check_login_status', { signal: request.signal, timeout: 60000 }));
        const data = await operation.wait(response.json());
        if (!request.isCurrent() || generation !== state.academicCacheGeneration) return;
        state.loginStatusResult = data.success && data.logged_in
            ? { generation, at: Date.now(), data } : null;
        return data;
    } catch (error) {
        if (error?.name === 'AbortError') return;
        if (!request.isCurrent() || generation !== state.academicCacheGeneration || error.name === 'AbortError') return;
        console.error('检查登录状态失败:', error);
    }
}

export async function checkBindStatus() {
    const operation = resources.capture();
    const generation = state.academicCacheGeneration;
    try {
        const response = await operation.wait(resources.api.request('/api/check_bind', {
            cache: 'no-store', timeout: 15000,
        }));
        const data = await operation.wait(response.json());

        if (generation !== state.academicCacheGeneration) return;
        if (data.success && data.bound) {
            setTemporarySession(data.temporary ? data.expires_at : null);
            state.adminEntryAccount = data.show_admin_entry === true ? data.username : null;
            state.currentUsername = data.username;
            rememberBoundUsername(state.currentUsername);
            state.chatSessionStale = false;
            state.isGuestMode = false;
            document.getElementById('sidebar-username').textContent = data.temporary
                ? `${state.currentUsername} · 临时` : state.currentUsername;
            if (!data.temporary) ensureOwnInvitationTokenInUrl();

            hideLoginModal();
            switchPage('home');
            loadAnnouncementIndicator();
        } else {
            const wasTemporary = Boolean(state.temporarySessionExpiresAt);
            setTemporarySession(null);
            state.currentUsername = null;
            rememberBoundUsername(null);
            state.isGuestMode = true;
            document.getElementById('sidebar-username').textContent = '未登录';
            if (wasTemporary) {
                window.location.reload();
                return;
            }
            showLoginModal();
            const flash = consumeRebindFlash();
            if (flash) showUiToast(flash, 'success');
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        console.error('检查绑定状态失败:', error);
        document.getElementById('login-error').textContent = error.name === 'ApiError'
            ? error.message : '无法检查登录状态，请刷新页面或重新登录。';
        showLoginModal();
    }
}

function leaveWorkspace(view) {
    state.adminEntryAccount = null;
    document.body.setAttribute('data-auth-view', view);
    const modal = state.uiModalState.activeModal;
    if (modal?.id === 'ui-confirm-modal') resolveUiConfirmation(false);
    else if (modal) closeUiModal(modal, { restoreFocus: false, animate: false });
    closeSidebar({ restoreFocus: false });
    unmountCurrentPage();
    state.isGuestMode = true;
}

async function loadLoginStats(page) {
    const stats = page.querySelector('.login-stats');
    if (!stats) return;
    try {
        const response = await fetch('/api/site-stats', { credentials: 'omit' });
        if (!response.ok) return;
        const { data, success } = await response.json();
        if (!success || !data) return;
        const days = data.active_days;
        const validDays = Number.isInteger(days) && days >= 1 && days <= 7;
        for (const item of stats.querySelectorAll('[data-stat]')) {
            const key = item.dataset.stat;
            const value = data[key];
            item.hidden = !Number.isSafeInteger(value) || value < 0 || (key === 'active_users' && !validDays);
            if (item.hidden) continue;
            if (key === 'active_users') {
                item.querySelector('dt').textContent = days === 1 ? '今日活跃' : `近 ${days} 日活跃`;
            }
            item.querySelector('dd').textContent = value.toLocaleString('zh-CN');
        }
        stats.hidden = !stats.querySelector('div:not([hidden])');
    } catch {
        // 汇总不可用时不打断登录，也不显示占位数字。
        stats.hidden = true;
    }
}

// The sign-in screen stays mounted underneath help dialogs. Only a confirmed
// session reveals the workspace, including on the first device check.
export function showLoginModal() {
    const page = document.getElementById('login-modal');
    if (sessionReloadPending || page.classList.contains('active')) return;

    leaveWorkspace('login');
    syncLoginFormState?.();
    page.classList.add('active');
    loadLoginStats(page);
    page.scrollTop = 0;
    // Do not open the mobile keyboard over the feature summary on arrival.
    focusUiElement(document.getElementById('login-modal-title'));
}

function hideLoginModal() {
    const modal = state.uiModalState.activeModal;
    if (modal?.classList.contains('login-info')) closeUiModal(modal, { restoreFocus: false });
    document.getElementById('login-modal')?.classList.remove('active');
    document.body.removeAttribute('data-auth-view');
}

function syncLoginErrorAccessibility(hasError) {
    for (const id of ['username', 'password']) {
        const input = document.getElementById(id);
        if (!input) continue;
        if (hasError) {
            input.setAttribute('aria-invalid', 'true');
            input.setAttribute('aria-describedby', 'login-error');
        } else {
            input.removeAttribute('aria-invalid');
            input.removeAttribute('aria-describedby');
        }
    }
}

export function initializeLoginPage() {
    const page = document.getElementById('login-modal');
    if (!page) return;

    const form = page.querySelector('form');
    const reveal = document.getElementById('login-reveal');
    const usernameInput = document.getElementById('username');
    const password = document.getElementById('password');
    const bind = document.getElementById('bind-account');
    const note = document.getElementById('login-session-note');
    const errorDiv = document.getElementById('login-error');
    const temporaryNote = note.textContent;
    function setRevealed(visible) {
        password.type = visible ? 'text' : 'password';
        reveal.setAttribute('aria-pressed', String(visible));
        reveal.setAttribute('aria-label', visible ? '隐藏密码' : '显示密码');
    }
    function updateNote() {
        note.textContent = bind.checked
            ? '勾选即同意加密保存密码，请勿在公共设备上勾选。'
            : temporaryNote;
    }
    function clearErrorOnInput() {
        if (errorDiv && errorDiv.textContent) errorDiv.textContent = '';
        syncLoginErrorAccessibility(false);
    }
    syncLoginFormState = () => {
        setRevealed(password.type === 'text');
        updateNote();
    };
    reveal.addEventListener('click', () => setRevealed(password.type === 'password'));
    bind.addEventListener('change', updateNote);
    usernameInput?.addEventListener('input', clearErrorOnInput);
    password?.addEventListener('input', clearErrorOnInput);
    form.addEventListener('reset', () => {
        setRevealed(false);
        note.textContent = temporaryNote;
        syncLoginErrorAccessibility(false);
        queueMicrotask(updateNote);
    });
    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
        window.addEventListener('pageshow', syncLoginFormState);
    }
    syncLoginFormState();
    for (const trigger of page.querySelectorAll('[data-login-info]')) {
        trigger.setAttribute('aria-haspopup', 'dialog');
        trigger.setAttribute('aria-controls', trigger.dataset.loginInfo);
        trigger.addEventListener('click', () => {
            focusUiElement(trigger);
            openUiModal(document.getElementById(trigger.dataset.loginInfo), { initialFocusSelector: '.modal-close' });
        });
    }
}

function loginResponseError(response) {
    const status = response.status;
    const message = status === 504
        ? '登录服务响应超时（HTTP 504），请稍后重试。'
        : !response.ok
            ? `登录服务暂不可用（HTTP ${status}），请稍后重试或联系管理员。`
            : '登录服务返回了异常响应，请刷新页面后重试。';
    const error = new Error(message);
    error.name = 'LoginResponseError';
    return error;
}

export async function handleLogin(event) {
    const operation = sessionWrites.capture();
    event.preventDefault();
    if (sessionWriteInFlight || sessionReloadPending) return;

    const username = document.getElementById('username').value;
    const password = document.getElementById('password').value;
    const bindControl = document.getElementById('bind-account');
    // 没有控件时按旧版客户端处理，避免旧页面升级期间意外失去绑定能力。
    const bindAccount = bindControl ? Boolean(bindControl.checked) : true;
    const invitationToken = bindAccount ? getPendingInvitationToken() : null;
    const errorDiv = document.getElementById('login-error');
    const submitBtn = document.querySelector?.('#login-form button[type="submit"]') || null;
    const originalBtnText = submitBtn ? submitBtn.textContent : '';

    sessionWriteInFlight = true;
    if (bindControl) bindControl.disabled = true;
    if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = '登录中...';
    }
    errorDiv.textContent = '';
    syncLoginErrorAccessibility(false);
    let response;
    let loginConfirmed = false;

    try {
        response = await operation.wait(operation.fetch('/api/login', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Device-ID': getDeviceId()
            },
            body: JSON.stringify({
                username,
                password,
                bind_account: bindAccount,
                invitation_token: invitationToken,
            })
        }));

        let data;
        try {
            data = await operation.wait(response.json());
        } catch (error) {
            if (error?.name === 'AbortError') throw error;
            throw loginResponseError(response);
        }
        if (!data || typeof data !== 'object' || Array.isArray(data)
                || typeof data.success !== 'boolean' || (!response.ok && data.success)) {
            throw loginResponseError(response);
        }

        if (data.success) {
            if (data.bound === false && !data.temporary) {
                errorDiv.textContent = '登录状态未生效，请重新登录。';
                return;
            }
            loginConfirmed = true;
            document.getElementById('password').value = '';
            document.getElementById('login-form')?.reset();
            announceSessionChange();
            const isBound = data.bound !== false;
            if (isBound) clearPendingInvitationToken();
            if (sessionReloadPending) {
                // 刷新时不能把本次绑定已消费的邀请从地址栏重新读回。
                if (isBound) clearOwnInvitationState();
                return;
            }
            state.temporaryReloginPromptShown = false;
            apiClient.resetAuthState();
            apiClient.cancelRequest('login-status');
            state.loginStatusPromise = null;
            state.loginStatusResult = null;
            hideLoginModal();

            setTemporarySession(data.temporary ? data.expires_at : null);
            if (data.temporary) {
                state.cachedSchedule = null;
                state.cachedExams = null;
                state.cachedScheduleExams = [];
            }
            state.adminEntryAccount = data.show_admin_entry === true ? data.username : null;
            state.currentUsername = data.username;
            rememberBoundUsername(state.currentUsername);
            state.chatSessionStale = false;
            state.isGuestMode = false;
            if (isBound) ensureOwnInvitationTokenInUrl();
            document.getElementById('sidebar-username').textContent = data.temporary
                ? `${state.currentUsername} · 临时` : state.currentUsername;
            switchPage('home');
            loadAnnouncementIndicator();
            if (data.offline) {
                showUiToast(data.message || '已登录教务助手。教务系统暂不可用，实时查询和更新请稍后重试。', 'info');
            } else if (data.temporary) {
                showUiToast(data.message || '已登录，本次输入的密码不会保存。登录失效后请重新输入。', 'info');
            }
        } else {
            errorDiv.textContent = data.message || '登录失败';
            syncLoginErrorAccessibility(/(?:学号|账号|用户名|密码).{0,8}(?:错误|不正确|不存在|不能为空)/.test(data.message || ''));
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        console.error('登录失败:', error);
        errorDiv.textContent = loginConfirmed
            ? '账号已登录，但页面加载异常，请刷新页面。'
            : error?.name === 'LoginResponseError' || error?.name === 'ApiError'
                ? error.message
                : !response && error?.name === 'TypeError'
                    ? '网络连接失败，请检查网络后重试。'
                    : '登录过程中发生异常，请刷新页面后重试。';
        syncLoginErrorAccessibility(false);
    } finally {
        finishSessionWrite();
        if (bindControl) bindControl.disabled = false;
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.textContent = originalBtnText || '立即登录';
        }
    }
}

export async function showRebindDialog() {
    if (state.isGuestMode || !state.currentUsername) {
        showLoginModal();
        return;
    }
    const operation = resources.capture();
    const confirmed = await operation.wait(requestUiConfirmation({
        title: '重新绑定账号',
        message: '解绑后需要重新输入新账号密码，确定继续吗？',
        confirmText: '继续解绑',
        danger: true,
    }));
    if (!confirmed) {
        return;
    }
    await operation.wait(unbindForRebind());
}

export function closeRebindDialog() {
    const modal = document.getElementById('rebind-modal');
    closeUiModal(modal);
}

export async function handleRebind(event) {
    const operation = resources.capture();
    event.preventDefault();
    await operation.wait(unbindForRebind());
}

export async function unbindForRebind() {
    if (sessionWriteInFlight || sessionReloadPending) return;
    const operation = sessionWrites.capture();
    const rebindModal = document.getElementById('rebind-modal');
    const rebindModalVisible = Boolean(rebindModal?.classList?.contains('active'));
    const errorDiv = rebindModalVisible ? document.getElementById('rebind-error') : null;
    if (errorDiv) errorDiv.textContent = '';

    sessionWriteInFlight = true;
    try {
        const response = await operation.wait(operation.fetch('/api/request_rebind', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-Device-ID': getDeviceId()
            },
            body: JSON.stringify({})
        }));
        const data = await operation.wait(response.json());

        if (!data.success) {
            if (errorDiv) errorDiv.textContent = data.message || '解绑失败';
            else showUiToast(data.message || '解绑失败', 'error');
            return;
        }

        announceSessionChange();
        if (sessionReloadPending) return;
        const message = data.message || '当前设备已解绑，请重新绑定新账号';
        setTemporarySession(null);
        state.currentUsername = null;
        rememberBoundUsername(null);
        state.isGuestMode = true;
        clearOwnInvitationState();
        closeRebindDialog();
        try {
            globalThis.sessionStorage?.setItem(rebindFlashKey, message);
        } catch {
            // 存储不可用时直接刷新回登录页。
        }
        if (typeof window !== 'undefined' && typeof window.location?.reload === 'function') {
            window.location.reload();
            return;
        }
        const sidebarUser = document.getElementById('sidebar-username');
        if (sidebarUser) sidebarUser.textContent = '未登录';
        if (state.currentPage === 'chat') {
            switchPage('chat', { returnToMore: document.getElementById('chat-back')?.hidden === false });
        }
        showLoginModal();
        showUiToast(message, 'success');
    } catch (error) {
        if (error?.name === 'AbortError') return;
        console.error('解绑失败:', error);
        if (errorDiv) errorDiv.textContent = '网络错误，请重试';
        else showUiToast('网络错误，请重试', 'error');
    } finally {
        finishSessionWrite();
    }
}

function initializeSessionSync() {
    if (!globalThis.window?.addEventListener) return;
    sessionMarker = readSessionMarker();
    window.addEventListener('storage', event => {
        if (event.storageArea && event.storageArea !== localStorage) return;
        if (event.key === null || ([chatSessionChangeKey, 'device_id'].includes(event.key)
            && event.oldValue !== event.newValue)) invalidateOtherTabSession();
    });
    window.addEventListener('pageshow', event => {
        if (event.persisted && sessionMarker !== readSessionMarker()) invalidateOtherTabSession();
    });
}

export function initializeAuth() {
initializeSessionSync();
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible'
        && state.temporarySessionExpiresAt
        && Date.now() >= state.temporarySessionExpiresAt) {
        expireTemporarySession();
    }
});
document.addEventListener('api:auth-expired', event => {
    state.loginStatusResult = null;
    if (state.currentPage === 'chat' && event.detail.url?.startsWith('/api/chat/')) {
        expireChatSession(event.detail.message);
        return;
    }
    if (state.temporaryReloginPromptShown) return;
    expireWorkspaceSession(event.detail.message);
    state.temporaryReloginPromptShown = true;
});
}
