import { state, store } from './store.js';
import { closeUiModal, focusUiElement, openUiModal } from './ui.js';
import { showRebindDialog } from './auth.js';

// 只控制「更多」里的显示，不改账号值，也不复用聊天室的公开学号偏好。
export function maskMoreAccount(username) {
    const chars = Array.from(String(username || ''));
    if (chars.length < 5) return '••••';
    const prefix = chars.length >= 8 ? 4 : 2;
    return chars.slice(0, prefix).join('') + '••••' + chars.slice(-2).join('');
}

function sessionLabel(expiresAt) {
    if (!expiresAt) return '本机已绑定 · 长期登录';
    const end = new Date(expiresAt + 8 * 3600000).toISOString();
    const day = end.slice(0, 10) === getCalendarChinaToday() ? '' : end.slice(5, 10).replace('-', '/') + ' ';
    return `临时登录 · ${day}${end.slice(11, 16)} 到期`;
}

export function initializeMoreAccount(scope) {
    const byId = id => document.getElementById(id);
    const name = byId('more-account-name');
    if (!name) return;
    const toggle = byId('more-account-toggle');
    const caption = byId('more-account-visibility');
    const binding = byId('more-account-binding');
    const manage = byId('more-account-manage');
    const modal = byId('more-account-modal');
    const rebind = byId('more-account-rebind');
    const session = byId('more-session-detail');
    const account = byId('more-account-detail');
    const note = byId('more-account-note');
    const loggedIn = () => !!state.currentUsername && !state.isGuestMode;
    let showing = false;

    function renderIdentity() {
        const bound = loggedIn();
        const value = bound ? (showing ? state.currentUsername : maskMoreAccount(state.currentUsername)) : '访客';
        name.textContent = value;
        if (account) account.textContent = value;
        if (toggle) {
            toggle.disabled = !bound;
            toggle.setAttribute('aria-pressed', String(showing));
            toggle.setAttribute('aria-label', bound ? `${showing ? '隐藏学号' : '显示完整学号'}，${value}` : '尚未登录');
        }
        if (caption) {
            caption.hidden = !bound;
            caption.textContent = showing ? '隐藏' : '显示';
        }
    }

    function conceal() {
        showing = false;
        renderIdentity();
    }

    function syncAccount() {
        conceal();
        const bound = loggedIn();
        const temporary = Boolean(state.temporarySessionExpiresAt);
        const status = bound ? sessionLabel(state.temporarySessionExpiresAt) : '未登录';
        if (binding) binding.textContent = status;
        if (session) session.textContent = temporary ? status : bound ? '长期登录' : '未登录';
        if (note) note.textContent = temporary
            ? '临时登录到期后会自动退出。提前退出后需要重新登录。'
            : '这台设备已绑定当前教务账号。更换账号时需要先解除本机绑定。';
        if (manage) manage.textContent = bound ? '账号管理' : '登录账号';
        if (rebind) rebind.textContent = temporary ? '退出本次登录' : '更换绑定账号';
    }

    function openAccount(initialFocusSelector = '#more-account-close') {
        focusUiElement(manage);
        openUiModal(modal, { initialFocusSelector });
    }

    scope.listen(toggle, 'click', () => {
        if (!loggedIn()) return;
        showing = !showing;
        renderIdentity();
    });
    scope.listen(manage, 'click', () => {
        if (loggedIn()) openAccount();
        else showRebindDialog();
    });
    scope.listen(byId('more-account-close'), 'click', () => closeUiModal(modal));
    scope.listen(rebind, 'click', async () => {
        const generation = state.academicCacheGeneration;
        closeUiModal(modal);
        try {
            const confirmed = await showRebindDialog();
            if (confirmed === false && generation === state.academicCacheGeneration && loggedIn()
                && state.currentPage === 'more' && !state.uiModalState.activeModal) {
                openAccount('#more-account-rebind');
            }
        } catch (error) {
            // 其他标签页已更改登录状态，原来的确认流程不再有效。
            if (error?.name !== 'AbortError') throw error;
        }
    });
    scope.listen(document, 'visibilitychange', () => { if (document.hidden) conceal(); });
    scope.listen(window, 'pagehide', conceal);
    scope.addCleanup(store.subscribe((_, key) => {
        if (key === 'currentPage') {
            if (state.currentPage === 'more') syncAccount();
            else if (showing) conceal();
        }
        if (['currentUsername', 'isGuestMode', 'temporarySessionExpiresAt', 'academicCacheGeneration'].includes(key)) {
            if (modal && state.uiModalState.activeModal === modal) closeUiModal(modal, {restoreFocus:false});
            syncAccount();
        }
    }));
    syncAccount();
}
