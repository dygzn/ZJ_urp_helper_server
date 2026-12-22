// ==================== 全局变量 ====================
let adminSession = null;
let adminExpiryTimer = null;
let adminAuthGeneration = 0;
const adminUi = typeof URPUI !== 'undefined' ? URPUI : null;
const adminModalState = {
    activeModal: null,
    returnFocus: null,
};

function showAdminToast(message, type = 'info') {
    const region = document.getElementById('admin-toast-region');
    if (!region) return;
    const toast = document.createElement('div');
    toast.className = `admin-toast admin-toast-${type}`;
    toast.setAttribute('role', type === 'error' ? 'alert' : 'status');
    toast.textContent = message || '';
    region.appendChild(toast);
    window.setTimeout(() => toast.remove(), 3600);
}

function adminGetFocusable(container) {
    if (adminUi && typeof adminUi.getFocusableElements === 'function') {
        return adminUi.getFocusableElements(container);
    }
    if (!container || typeof container.querySelectorAll !== 'function') return [];
    return Array.from(container.querySelectorAll(
        'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])',
    )).filter(element => !element.disabled && !element.hidden);
}

function adminSyncOverlay() {
    const overlay = document.getElementById('overlay');
    const shouldShow = Boolean(
        adminModalState.activeModal
        && adminModalState.activeModal.classList.contains('active'),
    );
    overlay?.classList.toggle('active', shouldShow);
    document.body?.classList.toggle('admin-ui-locked', shouldShow);
}

function adminOpenModal(modal, initialFocusSelector = '') {
    if (!modal) return;
    if (adminModalState.activeModal && adminModalState.activeModal !== modal) {
        adminCloseModal(adminModalState.activeModal, false);
    }
    if (!adminModalState.activeModal) {
        adminModalState.returnFocus = document.activeElement || null;
    }
    adminModalState.activeModal = modal;
    modal.classList.add('active');
    modal.setAttribute('aria-hidden', 'false');
    adminSyncOverlay();

    const initial = initialFocusSelector && modal.querySelector(initialFocusSelector);
    const focusable = adminGetFocusable(modal);
    (initial || focusable[0])?.focus?.({ preventScroll: true });
}

function adminCloseModal(modal, restoreFocus = true) {
    if (!modal) return;
    if (modal.id === 'urp-recovery-modal') modal.querySelector('form').reset();
    modal.classList.remove('active');
    modal.setAttribute('aria-hidden', 'true');
    if (adminModalState.activeModal === modal) {
        adminModalState.activeModal = null;
        const returnFocus = adminModalState.returnFocus;
        adminModalState.returnFocus = null;
        if (restoreFocus && returnFocus?.isConnected !== false) {
            returnFocus.focus?.({ preventScroll: true });
        }
    }
    adminSyncOverlay();
}

function adminHandleOverlayClick(event) {
    if (event?.target !== event?.currentTarget) return;
    adminCloseModal(adminModalState.activeModal);
}

function adminHandleKeydown(event) {
    const modal = adminModalState.activeModal;
    if (!modal) return;
    if (event.key === 'Escape') {
        adminCloseModal(modal);
        return;
    }
    if (event.key !== 'Tab') return;

    const focusable = adminGetFocusable(modal);
    if (!focusable.length) {
        event.preventDefault();
        return;
    }
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus?.({ preventScroll: true });
    } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus?.({ preventScroll: true });
    }
}

document.addEventListener('keydown', adminHandleKeydown);

// ==================== 页面初始化 ====================
document.addEventListener('DOMContentLoaded', function() {
    document.querySelector('.tabs')?.addEventListener('keydown', event => {
        if (!event.target.classList.contains('tab-btn')) return;
        const buttons = Array.from(event.currentTarget.querySelectorAll('.tab-btn'));
        const index = buttons.indexOf(event.target);
        let nextIndex;
        if (event.key === 'ArrowRight' || event.key === 'ArrowDown') nextIndex = (index + 1) % buttons.length;
        else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') nextIndex = (index - 1 + buttons.length) % buttons.length;
        else if (event.key === 'Home') nextIndex = 0;
        else if (event.key === 'End') nextIndex = buttons.length - 1;
        else return;
        event.preventDefault();
        const next = buttons[nextIndex];
        switchTab(next.dataset.tab);
        next.focus();
        next.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    });
    const nav = document.querySelector('.admin-nav-toggle');
    const selected = document.querySelector('.tab-btn.active');
    if (nav && selected) nav.firstElementChild.textContent = selected.textContent.trim();
    initializeUrpRoutingForm();
    restoreAdminLogin();
});

// ==================== 管理员登录 ====================
async function adminFetch(url, options = {}) {
    const session = adminSession;
    const response = await fetch(url, {
        ...options, cache: 'no-store', mode: 'same-origin',
        headers: { ...options.headers, ...session?.headers },
    });
    if (session && session === adminSession && response.status === 403
            && response.headers.get('X-Admin-Auth') === 'denied') {
        closeAdminSession('expired');
    }
    return response;
}

function saveAdminKey(key) {
    try {
        if (key) sessionStorage.setItem('admin_key', key);
        else sessionStorage.removeItem('admin_key');
    } catch { /* 禁用存储时仍可在当前页面使用密钥。 */ }
}

function showAdminLogin(message = '') {
    document.getElementById('admin-panel').style.display = 'none';
    document.getElementById('admin-login').style.display = 'flex';
    document.getElementById('admin-login-status').hidden = true;
    document.getElementById('admin-login-form').hidden = false;
    document.getElementById('login-error').textContent = message;
}

async function verifyAdmin(headers) {
    const response = await fetch('/api/admin/auth', {
        cache: 'no-store', mode: 'same-origin', headers, signal: AbortSignal.timeout?.(10000),
    });
    if (response.status === 403) return null;
    const result = await response.json();
    if (!response.ok || !result.success) throw new Error('验证失败');
    return result;
}

function enterAdmin(headers, result) {
    const key = headers['X-Admin-Key'];
    adminSession = { headers };
    saveAdminKey(key);
    if (!key && Number.isFinite(result.expires_in)) {
        adminExpiryTimer = setTimeout(() => closeAdminSession('expired'),
            result.expires_in * 1000);
    }
    document.getElementById('admin-key').value = '';
    document.getElementById('admin-login').style.display = 'none';
    document.getElementById('admin-panel').style.display = 'block';
    document.querySelector('.logout-btn').textContent = key ? '退出' : '返回首页';
    switchTab('users');
}

async function restoreAdminLogin() {
    const reason = new URLSearchParams(window.location.search).get('login');
    if (['changed', 'expired', 'logout'].includes(reason)) {
        window.history.replaceState(null, '', window.location.pathname);
        showAdminLogin(reason === 'changed' ? '首页登录状态已变化，请刷新后重新验证。'
            : reason === 'expired' ? '管理权限已失效，请重新登录。' : '');
        document.getElementById('admin-key').focus();
        return;
    }
    const generation = ++adminAuthGeneration;
    let deviceId, key;
    try { deviceId = localStorage.getItem('device_id'); } catch { /* 密钥登录仍可用 */ }
    try { key = sessionStorage.getItem('admin_key'); } catch { /* 忽略 */ }
    const candidates = [];
    // 非安全页面无法保存 Secure Cookie，不消耗已有登录的首次领取机会。
    if (deviceId && window.isSecureContext) candidates.push({ 'X-Device-ID': deviceId });
    if (key) candidates.push({ 'X-Admin-Key': key });
    let error = '';
    for (const headers of candidates) {
        try {
            const result = await verifyAdmin(headers);
            if (generation !== adminAuthGeneration) return;
            if (result) return enterAdmin(headers, result);
            if (headers['X-Admin-Key']) saveAdminKey(null);
        } catch {
            if (generation !== adminAuthGeneration) return;
            error = '暂时无法验证登录状态，请刷新或使用管理员密钥。';
        }
    }
    showAdminLogin(error);
}

async function handleAdminLogin(event) {
    event.preventDefault();
    const submit = document.querySelector('#admin-login-form button[type="submit"]');
    if (submit.disabled) return;
    const generation = ++adminAuthGeneration;
    const headers = { 'X-Admin-Key': document.getElementById('admin-key').value };
    submit.disabled = true;
    submit.textContent = '登录中…';
    document.getElementById('login-error').textContent = '';
    try {
        const result = await verifyAdmin(headers);
        if (generation !== adminAuthGeneration) return;
        if (result) enterAdmin(headers, result);
        else showAdminLogin('管理员密钥错误');
    } catch {
        if (generation === adminAuthGeneration) showAdminLogin('网络错误，请重试');
    } finally {
        submit.disabled = false;
        submit.textContent = '登录';
    }
}

window.addEventListener?.('storage', event => {
    if (event.key !== null && !['device_id', 'urp_chat_session_change'].includes(event.key)) return;
    if (adminSession?.headers['X-Device-ID']) {
        closeAdminSession('changed');
    } else if (!adminSession && document.getElementById('admin-login-form').hidden) {
        restoreAdminLogin();
    }
});

window.addEventListener?.('pagehide', () => {
    document.getElementById('admin-panel').style.display = 'none';
});
window.addEventListener?.('pageshow', event => {
    if (event.persisted) window.location.reload();
});

function adminLogout() {
    if (adHasChanges() && !confirm('退出将丢弃未保存的广告草稿，确认退出？')) return;
    closeAdminSession(adminSession?.headers['X-Device-ID'] ? 'home' : 'logout');
}

function closeAdminSession(reason) {
    ++adminAuthGeneration;
    clearTimeout(adminExpiryTimer);
    adminSession = null;
    saveAdminKey(null);
    document.getElementById('admin-panel').style.display = 'none';
    adminCloseModal(adminModalState.activeModal, false);
    resetAdvertisementDraft();
    // 丢弃旧页面中的敏感数据及未完成的请求，失效后不再自动重试。
    window.location.replace(reason === 'home' ? '/' : '/admin?login=' + reason);
}

// ==================== 标签页切换 ====================
function toggleAdminNavigation(button, open = button.getAttribute('aria-expanded') !== 'true') {
    button.setAttribute('aria-expanded', String(open));
    button.lastElementChild.textContent = open ? '收起栏目' : '切换栏目';
    document.getElementById('admin-nav').classList.toggle('expanded', open);
}

function switchTab(tabName) {
    const toggle = document.querySelector('.admin-nav-toggle');
    if (toggle) {
        const current = document.querySelector(`.tab-btn[data-tab="${tabName}"]`);
        if (current) document.getElementById('admin-nav-current').textContent = current.textContent.trim();
        if (toggle.offsetWidth && !document.activeElement?.matches('.tab-btn:focus-visible')) {
            toggleAdminNavigation(toggle, false);
        }
    }
    if (tabName !== 'users') {
        stopUserGrowthRefresh();
        if (typeof AdminForecast !== 'undefined') AdminForecast.stop();
    }
    if (tabName !== 'chat' && typeof AdminChat !== 'undefined') AdminChat.unmount();
    const tabBtns = document.querySelectorAll('.tab-btn');
    const tabContents = document.querySelectorAll('.tab-content');
    if (adminUi && typeof adminUi.syncTabAriaState === 'function') {
        adminUi.syncTabAriaState(tabBtns, tabContents, tabName);
    } else {
        tabBtns.forEach(btn => {
            const isSelected = btn.dataset.tab === tabName;
            btn.classList.toggle('active', isSelected);
            btn.setAttribute('aria-selected', String(isSelected));
        });
        tabContents.forEach(content => {
            const isSelected = content.id === `tab-${tabName}`;
            content.classList.toggle('active', isSelected);
        });
    }

    // 加载对应数据
    if (tabName === 'users') {
        loadUsers();
    } else if (tabName === 'wechat') {
        loadWechatBindings();
    } else if (tabName === 'ad-stats') {
        loadAdvertisement();
        loadAdStats();
    } else if (tabName === 'announcements') {
        loadAnnouncements();
    } else if (tabName === 'chat' && typeof AdminChat !== 'undefined') {
        AdminChat.mount();
    } else if (tabName === 'service-status') {
        loadAdminServiceStatus();
    } else if (tabName === 'feedback') {
        loadAdminFeedbacks();
    } else if (tabName === 'activity') {
        loadTodayActivity();
    } else if (tabName === 'config') {
        loadSystemConfig();
    } else if (tabName === 'members') {
        refreshMemberPanel();
        loadConfig();
    } else if (tabName === 'withdrawals') {
        refreshWithdrawals();
    }
}

// ==================== 个人状态 ====================
function updateServiceStatusPresetSelection(statusText) {
    document.querySelectorAll('.admin-service-status-preset').forEach(button => {
        button.classList.toggle('active', button.dataset.serviceStatus === statusText);
    });
}

function selectServiceStatus(statusText) {
    const input = document.getElementById('admin-service-status-text');
    input.value = statusText;
    input.focus();
    updateServiceStatusPresetSelection(statusText);
}

function showAdminServiceStatusUpdatedAt(updatedAt) {
    const updated = document.getElementById('admin-service-status-updated');
    updated.textContent = ServiceStatusUI.formatUpdatedAt(updatedAt);
}

async function loadAdminServiceStatus() {
    const message = document.getElementById('admin-service-status-message');
    message.className = 'hint-message';
    message.textContent = '正在加载...';

    try {
        const response = await adminFetch('/api/admin/service-status');
        const result = await response.json();
        if (!response.ok || !result.success) {
            throw new Error(result.message || '状态加载失败');
        }

        const data = result.data || {};
        const input = document.getElementById('admin-service-status-text');
        input.value = data.status_text || '';
        document.getElementById('admin-accepting-orders').checked = data.accepting_orders === true;
        updateServiceStatusPresetSelection(input.value);
        showAdminServiceStatusUpdatedAt(data.updated_at);
        message.textContent = '';
    } catch (error) {
        console.error('加载个人状态失败:', error);
        message.className = 'hint-message config-inline-status-error';
        message.textContent = error.message || '状态加载失败';
    }
}

async function saveAdminServiceStatus(event) {
    event.preventDefault();
    const input = document.getElementById('admin-service-status-text');
    const message = document.getElementById('admin-service-status-message');
    const statusText = input.value.trim();
    const acceptingOrders = document.getElementById('admin-accepting-orders').checked;

    if (!statusText) {
        message.className = 'hint-message config-inline-status-error';
        message.textContent = '状态文字不能为空';
        input.focus();
        return;
    }

    message.className = 'hint-message';
    message.textContent = '正在保存...';

    try {
        const response = await adminFetch('/api/admin/service-status', {
            method: 'PUT',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                status_text: statusText,
                accepting_orders: acceptingOrders
            })
        });
        const result = await response.json();
        if (!response.ok || !result.success) {
            throw new Error(result.message || '状态保存失败');
        }

        input.value = result.data.status_text;
        updateServiceStatusPresetSelection(result.data.status_text);
        showAdminServiceStatusUpdatedAt(result.data.updated_at);
        message.className = 'hint-message config-inline-status-success';
        message.textContent = result.message || '状态已更新';
    } catch (error) {
        console.error('保存个人状态失败:', error);
        message.className = 'hint-message config-inline-status-error';
        message.textContent = error.message || '状态保存失败';
    }
}

// ==================== 用户统计仪表盘 ====================

let userStatsData = null;
let bindingArchivePreview = null;
let bindingArchiveBatch = null;

async function previewBindingArchive() {
    const status = document.getElementById('binding-archive-status');
    const previewButton = document.getElementById('archive-preview-button');
    const executeButton = document.getElementById('archive-execute-button');
    previewButton.disabled = true;
    executeButton.disabled = true;
    bindingArchivePreview = null;
    bindingArchiveBatch = null;
    document.getElementById('binding-archive-prepared').checked = false;
    status.textContent = '正在读取当前数据库…';
    try {
        const response = await adminFetch('/api/admin/bindings/archive');
        const result = await response.json();
        if (!response.ok || !result.success) throw new Error(result.message || '预览失败');
        const data = result.data;
        if (!data || data.protocol_version !== 2) {
            throw new Error('归档模块版本不一致：服务器仍返回旧版数据。请完整更新服务代码、重启所有进程并强制刷新页面，暂勿执行清理。');
        }
        if (!data.enabled) {
            status.textContent = '当前使用 SQLite，此功能仅用于服务器 MySQL，无法执行清理。';
            return;
        }
        bindingArchivePreview = data;
        // randomUUID 在普通 HTTP 的服务器后台不可用，使用 getRandomValues 生成 UUID。
        const bytes = crypto.getRandomValues(new Uint8Array(16));
        bytes[6] = (bytes[6] & 15) | 64;
        bytes[8] = (bytes[8] & 63) | 128;
        const hex = Array.from(bytes, n => n.toString(16).padStart(2, '0')).join('');
        bindingArchiveBatch = `${hex.slice(0,8)}-${hex.slice(8,12)}-${hex.slice(12,16)}-${hex.slice(16,20)}-${hex.slice(20)}`;
        const count = data.counts;
        status.textContent = `目标：${data.target.host}:${data.target.port}/${data.target.database}。处理后保留 ${data.unique_users} 个用户，每个学号一条。已有 user_account ${data.archived_records} 个；旧版复数表 ${data.legacy_compact_records || 0} 条。待清理：绑定 ${count.users} 条、换绑请求 ${count.pending_requests} 条、微信绑定 ${count.wechat_bindings} 条、会话 ${count.wechat_sessions} 条、旧版用户归档 ${count.user_account_archive || 0} 条、旧版关联明细 ${count.binding_record_archive || 0} 条。`;
        // 旧版复数账号表不计入设备清理 counts，但只要它还有记录，
        // 仍然需要执行一次合并，否则它会一直占用数据库并绕过新主表。
        const hasLegacyAccounts = Number(data.legacy_compact_records || 0) > 0;
        executeButton.disabled = !hasLegacyAccounts && !Object.values(count).some(n => n > 0);
    } catch (error) {
        status.textContent = error.message;
    } finally {
        previewButton.disabled = false;
    }
}

async function executeBindingArchive() {
    if (!bindingArchivePreview || !bindingArchiveBatch) return;
    if (!document.getElementById('binding-archive-prepared').checked) {
        showAdminToast('请先完成数据库备份并暂停其他实例及用户入口', 'error');
        return;
    }
    const target = bindingArchivePreview.target;
    if (!confirm(`确认将 ${target.host}:${target.port}/${target.database} 的用户资料按学号合并为 ${bindingArchivePreview.unique_users} 条？仅保留账号、最近绑定的密码和时间信息；旧设备、会话及旧归档明细将清除，用户需重新登录绑定。`)) return;
    const button = document.getElementById('archive-execute-button');
    const previewButton = document.getElementById('archive-preview-button');
    const status = document.getElementById('binding-archive-status');
    button.disabled = true;
    previewButton.disabled = true;
    status.textContent = '正在归档、核对并清理，请勿关闭页面…';
    try {
        const response = await adminFetch('/api/admin/bindings/archive', {
            method: 'POST', headers: { 'Content-Type': 'application/json'},
            body: JSON.stringify({protocol_version: 2, fingerprint: bindingArchivePreview.fingerprint, batch_id: bindingArchiveBatch, prepared: true})
        });
        const result = await response.json();
        if (!response.ok || !result.success) {
            if (response.status === 409) bindingArchivePreview = null;
            throw new Error(result.message || '归档失败');
        }
        if (!result.data || result.data.protocol_version !== 2 || !Number.isInteger(result.data.account_count)
            || result.data.account_count < 0 || !Number.isInteger(result.data.counts?.users)) {
            const batch = result.data?.batch_id || bindingArchiveBatch;
            bindingArchivePreview = null;
            throw new Error(`服务器返回旧版或不完整结果，未确认精简成功。批次 ${batch}。请核对旧归档表并完整更新、重启服务，暂勿再次清理。`);
        }
        status.textContent = `${result.message || '用户资料已合并保存'}。精简用户 ${result.data.account_count} 个，每个学号一条；清理绑定 ${result.data.counts.users} 条；批次 ${result.data.batch_id}。`;
        bindingArchivePreview = null;
        bindingArchiveBatch = null;
        await loadUsers();
    } catch (error) {
        status.textContent = bindingArchivePreview
            ? `${error.message} 如遇网络中断，可点击执行按钮使用同一批次重试。`
            : error.message;
        button.disabled = !bindingArchivePreview;
    } finally {
        previewButton.disabled = false;
    }
}

let userChartMode = 'new';

let usersPending = null;
let userGrowthTimer = null;
let userStatsClockOffset = null;

function isUserGrowthVisible() {
    return adminSession && document.visibilityState !== 'hidden'
        && document.getElementById('tab-users').classList.contains('active');
}

function stopUserGrowthRefresh() {
    if (userGrowthTimer !== null) clearTimeout(userGrowthTimer);
    userGrowthTimer = null;
}

function scheduleUserGrowthRefresh() {
    stopUserGrowthRefresh();
    if (userStatsClockOffset === null || !isUserGrowthVisible()) return;
    // 用服务端快照校准浏览器时钟，只在北京时间下一个零点读取一次。
    const beijingTime = Date.now() + userStatsClockOffset + 8 * 3600000;
    const untilMidnight = 86400000 - beijingTime % 86400000;
    userGrowthTimer = setTimeout(() => {
        userGrowthTimer = null;
        if (isUserGrowthVisible()) return loadUsers();
    }, untilMidnight);
}

document.addEventListener('visibilitychange', () => {
    if (!isUserGrowthVisible()) return stopUserGrowthRefresh();
    if (userStatsClockOffset === null || !userStatsData) return;
    const beijingTime = Date.now() + userStatsClockOffset + 8 * 3600000;
    const today = new Date(beijingTime).toISOString().slice(0, 10);
    if (today !== userStatsData.date) {
        loadUsers();
    } else {
        scheduleUserGrowthRefresh();
    }
});

document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') return;
    if (adminSession && urpVpnCompareState.data && document.getElementById('tab-config')?.classList.contains('active')) {
        renderUrpVpnComparison(urpVpnCompareState.data, {
            staleRefresh: urpVpnCompareState.staleRefresh,
            fromTimer: true,
        });
    }
});

function loadUsers() {
    if (typeof AdminForecast !== 'undefined') AdminForecast.refresh();
    if (usersPending) return usersPending;
    stopUserGrowthRefresh();
    const container = document.getElementById('users-list');
    const status = document.getElementById('users-stats-status');
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    container.innerHTML = '<div class="loading">加载中</div>';
    status.textContent = '正在刷新用户统计...';
    usersPending = (async () => {
        try {
            const response = await adminFetch('/api/admin/users', {
                cache: 'no-store', signal: controller.signal
            });
            const raw = await response.text();
            let data;
            try {
                data = JSON.parse(raw);
            } catch (_) {
                const snippet = raw.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 300);
                throw new Error(`接口返回的不是 JSON，HTTP ${response.status}：${snippet || raw.slice(0, 300)}`);
            }
            if (!response.ok || !data.success) throw new Error(data.message || '加载失败');
            userStatsData = data;
            renderUserDashboard();
            if (!data.generated_at) {
                status.textContent = '已刷新用户统计。';
                return;
            }
            userStatsClockOffset = Date.parse(data.generated_at) - Date.now();
            const time = new Intl.DateTimeFormat('zh-CN', {
                timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
                hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'
            }).format(new Date(data.generated_at));
            status.textContent = `统计截至：${time}（北京时间）`;
            scheduleUserGrowthRefresh();
        } catch (error) {
            const message = error.name === 'AbortError' ? '请求超时，请刷新重试' : error.message || '加载失败';
            container.innerHTML = `<p style="text-align:center;color:var(--error);">${escapeHtml(message)}</p>`;
            status.textContent = '刷新失败，请点击刷新重试。';
        } finally {
            clearTimeout(timeout);
            usersPending = null;
        }
    })();
    return usersPending;
}

async function loadAdStats() {
    const container = document.getElementById('ad-stats');
    if (!container) return;
    container.innerHTML = '<div class="loading">加载中</div>';
    try {
        const response = await adminFetch('/api/admin/ad_stats');
        const data = await response.json();
        if (!data.success) {
            container.innerHTML = `<p style="color:var(--error);text-align:center;">${escapeHtml(data.message || '加载失败')}</p>`;
            return;
        }
        renderAdStats(data.data || {});
    } catch (error) {
        container.innerHTML = `<p style="color:var(--error);text-align:center;">${escapeHtml(error.message || '加载失败')}</p>`;
    }
}

function renderAdStats(stats) {
    const container = document.getElementById('ad-stats');
    if (!container) return;

    const impressions = Number(stats.total_impressions) || 0;
    const clicks = Number(stats.total_clicks) || 0;
    const copies = Number(stats.total_copies) || 0;
    const dismissals = Number(stats.total_dismissals) || 0;
    const clickRate = Number(stats.click_through_rate) || 0;
    const detailRate = Number(stats.detail_conversion_rate) || 0;
    const overallRate = Number(stats.overall_conversion_rate) || 0;
    const copyUsernames = Array.isArray(stats.copy_usernames) ? stats.copy_usernames : [];
    const daily = Array.isArray(stats.daily) ? stats.daily : [];
    const rows = daily.slice().reverse().map(item => {
        const date = escapeHtml(String(item.date || '-'));
        const dayImpressions = Number(item.impressions) || 0;
        const dayClicks = Number(item.clicks) || 0;
        const dayCopies = Number(item.copies) || 0;
        return `<div class="ad-stats-row"><span class="ad-stats-row-date">${date}</span><span class="ad-stats-row-metrics"><span>展示 ${dayImpressions}</span><span>点击 ${dayClicks}</span><strong>复制 ${dayCopies}</strong></span></div>`;
    }).join('');

    const copyUsers = copyUsernames.map(username => (
        `<span class="ad-copy-user">${escapeHtml(String(username))}</span>`
    )).join('');

    container.innerHTML = `<div class="ud-cards ad-stats-cards">
        <div class="ud-card"><div class="ud-card-value">${impressions}</div><div class="ud-card-label">广告展示</div></div>
        <div class="ud-card ud-card-blue"><div class="ud-card-value">${clicks}</div><div class="ud-card-label">详情点击 · 横幅点击率 ${clickRate}%</div></div>
        <div class="ud-card ud-card-green"><div class="ud-card-value">${copies}</div><div class="ud-card-label">微信复制 · 详情转化率 ${detailRate}%</div></div>
        <div class="ud-card"><div class="ud-card-value">${overallRate}%</div><div class="ud-card-label">完整转化率</div></div>
    </div>
    <div class="ud-section ad-stats-section">
        <div class="ud-section-header"><span class="ud-section-title">最近 14 天</span><span class="ad-stats-hint">关闭 ${dismissals} 次 · 漏斗次数按天汇总</span></div>
        <div class="ad-stats-daily">${rows || '<div class="empty-state"><div class="empty-state-text">暂无广告记录</div></div>'}</div>
    </div>
    <div class="ud-section ad-stats-section">
        <div class="ud-section-header"><span class="ud-section-title">曾复制的学号</span><span class="ad-stats-hint">共 ${copyUsernames.length} 人 · 每个学号只显示一次</span></div>
        <div class="ad-copy-users">${copyUsers || '<div class="empty-state"><div class="empty-state-text">暂时还没有学号记录</div></div>'}</div>
    </div>`;
}

function renderUserDashboard() {
    const { total, daily } = userStatsData;
    const container = document.getElementById('users-list');

    if (total === 0) {
        container.innerHTML = '<div class="empty-state"><div class="empty-state-text">暂无用户，无法计算会员率</div></div>';
        return;
    }

    // 以本次服务端快照的北京时间日期为准，不使用浏览器时钟划分统计日。
    const today = userStatsData.date || new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit'
    }).format(new Date());
    const anchor = Date.parse(`${today}T00:00:00Z`);
    const dayBefore = days => new Date(anchor - days * 86400000).toISOString().slice(0, 10);
    const todayNew = (daily.find(d => d.date === today) || {}).count || 0;
    const cutWeek = dayBefore(6);
    const cutMonth = dayBefore(29);
    const weekNew = daily.filter(d => d.date >= cutWeek && d.date <= today).reduce((s, d) => s + d.count, 0);
    const monthNew = daily.filter(d => d.date >= cutMonth && d.date <= today).reduce((s, d) => s + d.count, 0);

    // ── 概况卡片 ──
    let html = `<div class="ud-cards">
        <div class="ud-card">
            <div class="ud-card-value">${total}</div>
            <div class="ud-card-label">总用户</div>
        </div>
        <div class="ud-card ud-card-green">
            <div class="ud-card-value">+${todayNew}</div>
            <div class="ud-card-label">今日新增</div>
        </div>
        <div class="ud-card ud-card-blue">
            <div class="ud-card-value">+${weekNew}</div>
            <div class="ud-card-label">近 7 日</div>
        </div>
        <div class="ud-card ud-card-orange">
            <div class="ud-card-value">+${monthNew}</div>
            <div class="ud-card-label">近 30 日</div>
        </div>
    </div>`;

    if (userStatsData.membership_growth) {
        const growth = userStatsData.membership_growth;
        const delta = typeof growth.delta === 'number' ? growth.delta : (growth.current - growth.previous);
        const deltaText = `${delta > 0 ? '+' : ''}${delta} 人`;
        const rate = growth.rate === null ? '—' : `${growth.rate > 0 ? '+' : ''}${growth.rate.toFixed(1)}%`;
        const baselineLabel = growth.baseline_date ? escapeHtml(growth.baseline_date) : '7 天前';
        const desc = growth.rate === null
            ? `7 天前（${baselineLabel} 日终）有效会员为 0，无法计算增长率。当前共 ${growth.current} 位有效会员，近 7 日净增 ${deltaText}。`
            : `按当前有效会员总数对比 7 天前（${baselineLabel} 日终）有效会员总数计算（含新开通、续费重开、到期失效及后台调整）。`;
        html += `<section class="ud-section member-growth" aria-labelledby="member-growth-title">
            <div class="ud-section-header"><span class="ud-section-title" id="member-growth-title">近 7 日会员增长</span></div>
            <div class="member-growth-values"><strong>${rate}</strong><span>近 7 日增长 <b>${deltaText}</b></span><span>当前会员 <b>${growth.current} 人</b></span><span>7 天前 <b>${growth.previous} 人</b></span></div>
            <p class="config-desc">${desc}</p>
        </section>`;
    }

    // ── 增长趋势 ──
    const N = 14;
    const chartData = [];
    const firstDay = dayBefore(N - 1);
    const counts = new Map(daily.map(d => [d.date, d.count]));
    let cumulative = daily.filter(d => d.date < firstDay).reduce((sum, d) => sum + d.count, 0);
    for (let i = N - 1; i >= 0; i--) {
        const date = dayBefore(i);
        const count = counts.get(date) || 0;
        cumulative += count;
        chartData.push({ date, count, total: cumulative });
    }

    const isNew   = userChartMode === 'new';
    const vals    = chartData.map(d => isNew ? d.count : d.total);
    const maxVal  = Math.max(...vals, 1);
    const minVal  = isNew ? 0 : Math.min(...vals);
    const range   = maxVal - minVal || 1;

    html += `<div class="ud-section">
        <div class="ud-section-header">
            <span class="ud-section-title">增长趋势</span>
            <div class="ud-toggle" role="group" aria-label="增长趋势视图">
                <button type="button" data-chart-mode="new" aria-pressed="${isNew}" class="${isNew ? 'active':''}" onclick="switchChartMode('new')">每日新增</button>
                <button type="button" data-chart-mode="total" aria-pressed="${!isNew}" class="${!isNew ? 'active':''}" onclick="switchChartMode('total')">累计总量</button>
            </div>
        </div>`;

    if (isNew) {
        html += `<div class="ud-bar-chart">`;
        chartData.forEach(d => {
            const h = (d.count / maxVal * 100).toFixed(1);
            const label = d.date.substring(5).replace('-', '/');
            html += `<div class="ud-col">
                <div class="ud-col-label">${d.count > 0 ? '+'+d.count : ''}</div>
                <div class="ud-col-track"><div class="ud-col-bar" style="height:${h}%"></div></div>
                <div class="ud-col-date">${label}</div>
            </div>`;
        });
        html += `</div>`;
    } else {
        // SVG 折线图 — 固定 viewBox 宽高，等比缩放
        const svgW = 560, svgH = 168;
        const pad  = { t: 32, b: 28, l: 16, r: 16 };
        const plotW = svgW - pad.l - pad.r;
        const plotH = svgH - pad.t - pad.b;

        const pts = chartData.map((d, i) => {
            const x = pad.l + (i / (N - 1)) * plotW;
            const y = pad.t + plotH - ((d.total - minVal) / range) * plotH;
            return { x: +x.toFixed(2), y: +y.toFixed(2), val: d.total, date: d.date.substring(5).replace('-', '/') };
        });
        const line = pts.map(p => `${p.x},${p.y}`).join(' ');
        const area = `${pts[0].x},${svgH - pad.b} ${line} ${pts[pts.length-1].x},${svgH - pad.b}`;

        html += `<svg class="ud-line-svg" viewBox="0 0 ${svgW} ${svgH}">
            <defs>
                <linearGradient id="lg" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stop-color="var(--ui-accent)" stop-opacity="0.18"/>
                    <stop offset="100%" stop-color="var(--ui-accent)" stop-opacity="0"/>
                </linearGradient>
            </defs>
            <polygon points="${area}" fill="url(#lg)"/>
            <polyline points="${line}" fill="none" stroke="var(--ui-accent)" stroke-width="2" stroke-linejoin="round"/>
            ${pts.map(p => `<circle cx="${p.x}" cy="${p.y}" r="3.5" fill="var(--ui-accent)"><title>${p.date}：${p.val}</title></circle>`).join('')}
            ${pts.map((p, i) => i % 2 === 0 ? `<text x="${p.x}" y="${svgH - 6}" text-anchor="middle" fill="var(--ui-subtle)" font-size="12">${p.date}</text>` : '').join('')}
            ${pts.map((p, i) => `<text x="${p.x}" y="${p.y - (i % 2 === 0 ? 8 : 20)}" text-anchor="middle" fill="var(--ui-muted)" font-size="12">${p.val}</text>`).join('')}
        </svg>`;
    }
    html += `</div>`;

    // 饼图只负责人数构成，右侧文字同时提供准确人数和会员率。
    const grades = userStatsData.membership_rates?.grades;
    if (Array.isArray(grades) && grades.length) {
        const colors = ['#2055a2', '#4b77b5', '#7698c5', '#9db5d3', '#c1cfe1', '#536982', '#8a9ba9', '#a4adbb'];
        const gradeTotal = grades.reduce((sum, grade) => sum + grade.users, 0);
        let offset = 0;
        const segments = grades.map((grade, index) => {
            const start = offset;
            offset += gradeTotal ? grade.users / gradeTotal * 100 : 0;
            return `${colors[index % colors.length]} ${start}% ${offset}%`;
        });
        const rows = grades.map((grade, index) => {
            const label = grade.grade ? `${grade.grade} 级` : '未识别';
            const rate = grade.users ? `${(grade.members / grade.users * 100).toFixed(1)}%` : '—';
            return `<div class="grade-stat-row">
                <span class="grade-stat-name"><span class="grade-stat-swatch" style="background:${colors[index % colors.length]}" aria-hidden="true"></span>${escapeHtml(label)}</span>
                <span>${grade.users} 人</span><span>会员 ${grade.members} / ${grade.users} 人</span><strong>${rate}</strong>
            </div>`;
        }).join('');
        html += `<section class="ud-section grade-stats" aria-labelledby="grade-stats-title">
            <div class="ud-section-header"><span class="ud-section-title" id="grade-stats-title">年级人数分布与会员率</span></div>
            <p class="config-desc">饼图显示各年级人数占比；会员率为有效会员数 ÷ 该年级用户数。年级依据学号推断。</p>
            <div class="grade-stats-content">
                <div class="grade-pie" role="img" aria-label="年级人数分布，具体人数见下方列表" style="background:conic-gradient(${segments.join(',')})"><div><strong>${gradeTotal}</strong><span>总用户</span></div></div>
                <div class="grade-stats-list">${rows}</div>
            </div>
        </section>`;
    } else {
        html += '<div class="ud-section grade-stats"><p class="config-desc">年级统计暂不可用，请刷新重试。</p></div>';
    }

    container.innerHTML = html;
}

function switchChartMode(mode) {
    userChartMode = mode;
    renderUserDashboard();
    document.querySelector?.(`.ud-toggle button[data-chart-mode="${mode}"]`)?.focus?.({ preventScroll: true });
}

// ==================== 系统配置管理 ====================
function loadSystemConfig() {
    loadConfig();
    loadUrpRouting();
}

async function loadConfig() {
    const status = document.getElementById('system-config-status');
    if (status) status.textContent = '';
    try {
        const response = await adminFetch('/api/admin/config');

        const data = await response.json();

        if (data.success) {
            displayConfig(data.config);
        } else {
            if (status) status.textContent = '数据库、学期及功能设置加载失败，请刷新。';
        }
    } catch (error) {
        console.error('加载配置失败:', error);
        if (status) status.textContent = '数据库、学期及功能设置加载失败，请刷新。';
    }
}

function displayConfig(config) {
    // 填充学期起始日期
    const semesterInput = document.getElementById('semester-start');
    if (semesterInput && config.semester_start) {
        semesterInput.value = config.semester_start;
    }
    const gradesMemberRequired = document.getElementById('grades-member-required');
    const gradesMemberStatus = document.getElementById('grades-member-status');
    if (gradesMemberRequired) {
        const required = config.grades_require_member !== false;
        gradesMemberRequired.checked = required;
        if (gradesMemberStatus) {
            gradesMemberStatus.textContent = required ? '当前：需要基础会员' : '当前：无需会员';
        }
    }
    const memberPageEnabled = document.getElementById('member-page-enabled');
    const memberPageStatus = document.getElementById('member-page-status');
    if (memberPageEnabled) {
        const enabled = config.member_page_enabled !== false;
        memberPageEnabled.checked = enabled;
        if (memberPageStatus) {
            memberPageStatus.textContent = enabled ? '当前：显示' : '当前：隐藏';
        }
    }
    fillDatabaseConfig(config.database || {});
}



function fillDatabaseConfig(database) {
    const type = database.type || 'sqlite';
    const mysql = database.mysql || {};
    const typeEl = document.getElementById('database-type');
    if (!typeEl) return;

    typeEl.value = type;
    document.getElementById('database-sqlite-path').value = database.sqlite_path || 'data/urp_helper.db';
    document.getElementById('database-mysql-host').value = mysql.host || '';
    document.getElementById('database-mysql-port').value = mysql.port || 3306;
    document.getElementById('database-mysql-name').value = mysql.database || 'urp_helper';
    document.getElementById('database-mysql-user').value = mysql.user || '';
    document.getElementById('database-mysql-password').value = mysql.password || '';
    toggleDatabaseFields();
}

function toggleDatabaseFields() {
    const type = document.getElementById('database-type')?.value || 'sqlite';
    const sqliteFields = document.getElementById('database-sqlite-fields');
    const mysqlFields = document.getElementById('database-mysql-fields');
    if (sqliteFields) sqliteFields.style.display = type === 'sqlite' ? '' : 'none';
    if (mysqlFields) mysqlFields.style.display = type === 'mysql' ? '' : 'none';
}

async function handleUpdateDatabase(event) {
    event.preventDefault();
    const status = document.getElementById('database-config-status');
    const type = document.getElementById('database-type').value;
    const payload = {
        type,
        sqlite_path: document.getElementById('database-sqlite-path').value.trim() || 'data/urp_helper.db',
        mysql: {
            host: document.getElementById('database-mysql-host').value.trim(),
            port: parseInt(document.getElementById('database-mysql-port').value, 10) || 3306,
            database: document.getElementById('database-mysql-name').value.trim(),
            user: document.getElementById('database-mysql-user').value.trim(),
            password: document.getElementById('database-mysql-password').value
        }
    };

    if (type === 'mysql' && (!payload.mysql.host || !payload.mysql.database || !payload.mysql.user)) {
        showAdminToast('请填写 MySQL 主机、数据库名和用户名', 'error');
        return;
    }

    if (status) {
        status.textContent = '正在测试连接并初始化表结构...';
        status.className = 'config-inline-status';
    }

    try {
        const response = await adminFetch('/api/admin/config/database', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(payload)
        });
        const data = await response.json();
        if (data.success) {
            if (status) {
                status.textContent = data.message || '数据库配置已保存';
                status.className = 'config-inline-status config-inline-status-success';
            }
            if (data.config) {
                displayConfig(data.config);
            }
        } else {
            if (status) {
                status.textContent = data.message || '保存失败';
                status.className = 'config-inline-status config-inline-status-error';
            }
            showAdminToast(data.message || '保存失败', 'error');
        }
    } catch (error) {
        console.error('保存数据库配置失败:', error);
        if (status) {
            status.textContent = '网络错误，请重试';
            status.className = 'config-inline-status config-inline-status-error';
        }
    }
}

async function handleMigrateSqliteData() {
    const status = document.getElementById('database-config-status');
    const sqlitePath = document.getElementById('database-sqlite-path').value.trim() || 'data/urp_helper.db';
    if (!confirm('确定要把本机 SQLite 数据导入当前数据库吗？已有相同主键的数据会被覆盖。若包含实验站绑定，请确保 LAB_CREDENTIAL_KEY 与源库一致。')) {
        return;
    }
    if (status) {
        status.textContent = '正在导入 SQLite 数据...';
        status.className = 'config-inline-status';
    }
    try {
        const response = await adminFetch('/api/admin/config/database/migrate_sqlite', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ sqlite_path: sqlitePath })
        });
        const data = await response.json();
        if (data.success) {
            const total = Object.values(data.data || {}).reduce((sum, value) => sum + (typeof value === 'number' ? value : 0), 0);
            if (status) {
                status.textContent = `${data.message || '导入完成'}，共导入 ${total} 条记录，其中实验站绑定 ${data.data?.lab_credentials || 0} 条`;
                status.className = 'config-inline-status config-inline-status-success';
            }
        } else {
            if (status) {
                status.textContent = data.message || '导入失败';
                status.className = 'config-inline-status config-inline-status-error';
            }
            showAdminToast(data.message || '导入失败', 'error');
        }
    } catch (error) {
        console.error('导入 SQLite 数据失败:', error);
        if (status) {
            status.textContent = '网络错误，请重试';
            status.className = 'config-inline-status config-inline-status-error';
        }
    }
}
async function handleUpdateGradesMemberRequired() {
    const checkbox = document.getElementById('grades-member-required');
    const status = document.getElementById('grades-member-status');
    const required = !!checkbox.checked;
    checkbox.disabled = true;
    if (status) {
        status.textContent = '保存中...';
    }

    try {
        const response = await adminFetch('/api/admin/config/grades_member', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ grades_require_member: required })
        });
        const data = await response.json();
        if (data.success) {
            if (status) {
                status.textContent = required ? '当前：需要基础会员' : '当前：无需会员';
            }
        } else {
            checkbox.checked = !required;
            if (status) {
                status.textContent = '保存失败';
            }
            showAdminToast(data.message || '保存失败', 'error');
        }
    } catch (error) {
        checkbox.checked = !required;
        if (status) {
            status.textContent = '保存失败';
        }
        console.error('保存查成绩权限失败:', error);
    } finally {
        checkbox.disabled = false;
        showAdminToast('网络错误，请重试', 'error');
    }
}

async function handleUpdateMemberPageEnabled() {
    const checkbox = document.getElementById('member-page-enabled');
    const status = document.getElementById('member-page-status');
    if (!checkbox) return;

    const enabled = !!checkbox.checked;
    checkbox.disabled = true;
    if (status) {
        status.textContent = '保存中...';
    }

    try {
        const response = await adminFetch('/api/admin/config/member_page', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ member_page_enabled: enabled })
        });
        const data = await response.json();
        if (response.ok && data.success) {
            if (status) {
                status.textContent = enabled ? '当前：显示（刷新前端后生效）' : '当前：隐藏（刷新前端后生效）';
            }
        } else {
            checkbox.checked = !enabled;
            if (status) {
                status.textContent = '保存失败';
            }
            showAdminToast(data.message || '保存失败', 'error');
        }
    } catch (error) {
        checkbox.checked = !enabled;
        if (status) {
            status.textContent = '保存失败';
        }
        console.error('保存前端充值页面显示设置失败:', error);
        showAdminToast('网络错误，请重试', 'error');
    } finally {
        checkbox.disabled = false;
    }
}

const urpRoutingState = { request: null, loaded: false, dirty: false };
const urpVpnCompareState = {
    request: null,
    data: null,
    staleRefresh: false,
    nextSeq: 0,
    lastAppliedConfigSeq: 0,
    lastConfigChangeSeq: 0,
    lastUpdateToken: 0,
    pendingConfigSync: false,
    expiryTimer: null,
    clockOffsetMs: 0,
    expectedConfigKey: null,
};
const urpVpnStatusLabels = new Map([
    ['ok', '可用'],
    ['failed', '失败'],
    ['unknown', '未知'],
    ['stale', '已过期'],
    ['unsupported', '不支持'],
    ['disabled', '已停用'],
]);
const urpRoutingStatusLabels = new Map([
    ['ready', '可分流（未验证）'],
    ['unverified', '待验证登录'],
    ['verified', '登录已验证'],
    ['quarantined', '已隔离'],
    ['cooldown', '冷却中'],
    ['probing', '探测中'],
    ['disabled', '已停用'],
    ['standby', '待用'],
]);

function setUrpRoutingMessage(id, text, error = false) {
    const message = document.getElementById(id);
    message.textContent = text;
    message.classList.toggle('is-error', error);
}

function markUrpRoutingDirty() {
    urpRoutingState.dirty = true;
    setUrpRoutingMessage('urp-routing-config-status', '');
}

function updateUrpDirectLineLabels() {
    const lines = document.getElementById('urp-routing-direct-lines').children;
    Array.from(lines).forEach((line, index) => {
        const label = `直连地址 ${index + 1}`;
        line.querySelector('.urp-routing-line-label').textContent = label;
        line.querySelector('[name="enabled"]').setAttribute('aria-label', `启用${label}`);
        line.querySelector('button').setAttribute('aria-label', `移除${label}`);
    });
    document.getElementById('urp-routing-direct-empty').hidden = lines.length > 0;
}

function appendUrpDirectLine({ url, enabled }) {
    const template = document.getElementById('urp-routing-direct-line');
    const line = template.content.firstElementChild.cloneNode(true);
    const input = line.querySelector('[name="direct_url"]');
    input.value = url;
    line.querySelector('[name="enabled"]').checked = enabled;
    line.querySelector('button').addEventListener('click', () => {
        const neighbor = line.nextElementSibling || line.previousElementSibling;
        line.remove();
        updateUrpDirectLineLabels();
        markUrpRoutingDirty();
        (neighbor?.querySelector('input') || document.getElementById('urp-routing-add')).focus();
    });
    document.getElementById('urp-routing-direct-lines').append(line);
    return input;
}

function initializeUrpRoutingForm() {
    const form = document.getElementById('urp-routing-form');
    if (!form) return;
    form.addEventListener('input', markUrpRoutingDirty);
    document.getElementById('urp-routing-add').addEventListener('click', () => {
        const input = appendUrpDirectLine({ url: '', enabled: true });
        updateUrpDirectLineLabels();
        markUrpRoutingDirty();
        input.focus();
    });
    document.getElementById('urp-routing-refresh').addEventListener('click', loadUrpRouting);
    document.getElementById('urp-vpn-compare-refresh')?.addEventListener('click', refreshUrpVpnComparison);
    const modal = document.getElementById('urp-recovery-modal');
    modal.addEventListener('click', adminHandleOverlayClick);
    modal.querySelectorAll('button[type="button"]').forEach(button => {
        button.addEventListener('click', () => adminCloseModal(modal));
    });
    modal.querySelector('form').addEventListener('submit', event => {
        event.preventDefault();
        const fields = event.currentTarget.elements;
        const account = {
            username: fields.username.value.trim(),
            password: fields.password.value,
            allow_http: fields.allow_http.checked,
        };
        adminCloseModal(modal);
        requestUrpRouting({ recovery: { url: modal.dataset.url, account } });
    });
    form.addEventListener('submit', event => {
        event.preventDefault();
        const directUrls = Array.from(form.querySelectorAll('.urp-routing-direct-line'), line => ({
            url: line.querySelector('[name="direct_url"]').value.trim(),
            enabled: line.querySelector('[name="enabled"]').checked,
        }));
        requestUrpRouting({ settings: { transport: form.elements.transport.value, direct_urls: directUrls } });
    });
}

function renderUrpRoutingStatus(form, settings, health) {
    const option = Array.from(form.elements.transport.options).find(item => item.value === settings.transport);
    const effective = document.getElementById('urp-routing-effective');
    effective.textContent = `生效模式　${option?.textContent || '未知'}`;
    effective.dataset.transport = settings.transport || '';
    const status = document.getElementById('urp-routing-health');
    if (typeof health?.online !== 'boolean') {
        status.textContent = 'V5VPN 服务状态未知';
        return;
    }
    const details = [health.online ? 'V5VPN 服务在线' : 'V5VPN 服务离线'];
    if (Array.isArray(health.ports) && health.ports.length) details.push(`端口 ${health.ports.join('、')}`);
    if (Number.isFinite(health.latency_ms)) details.push(`${health.latency_ms} ms`);
    if (Number.isFinite(health.checked_at)) {
        const checked = new Date(health.checked_at * 1000).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' });
        details.push(`检测于 ${checked}（北京时间）`);
    }
    status.textContent = details.join('　');
}

function formatBeijingTimestamp(value, { compact = false } = {}) {
    const ms = typeof value === 'number' ? value * 1000 : Date.parse(value);
    if (!Number.isFinite(ms)) return '';
    const options = compact
        ? { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23', timeZone: 'Asia/Shanghai' }
        : { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23', timeZone: 'Asia/Shanghai' };
    return new Intl.DateTimeFormat('zh-CN', options).format(new Date(ms));
}

function setUrpVpnCompareMessage(text, { error = false, warning = false } = {}) {
    const el = document.getElementById('urp-vpn-compare-status');
    if (!el) return;
    el.textContent = text;
    el.classList.toggle('is-error', error);
    el.classList.toggle('is-warning', warning && !error);
    el.setAttribute('role', error ? 'alert' : 'status');
}

function buildVpnSummaryCard(lineKey, summary) {
    const card = document.createElement('div');
    card.className = 'urp-vpn-summary-card';
    card.dataset.vpnLine = lineKey;
    const total = Number(summary?.total) || 0;
    const available = Number(summary?.available) || 0;
    const failed = Number(summary?.failed) || 0;
    const stale = Number(summary?.stale) || 0;
    const unknown = Number(summary?.unknown) || 0;
    const unsupported = Number(summary?.unsupported) || 0;
    const disabled = Number(summary?.disabled) || 0;

    let tone = 'neutral';
    if (failed > 0) tone = 'failed';
    else if (stale > 0) tone = 'stale';
    else if (total > 0 && available === total) tone = 'ok';
    else if (unknown > 0) tone = 'unknown';
    card.dataset.vpnSummaryTone = tone;

    const head = document.createElement('div');
    head.className = 'urp-vpn-summary-head';
    const title = document.createElement('span');
    title.className = 'urp-vpn-summary-name';
    title.textContent = summary?.label || (lineKey === 'zerotier' ? 'ZeroTier' : 'V5VPN');
    const metric = document.createElement('span');
    metric.className = 'urp-vpn-summary-metric';
    const ratio = document.createElement('strong');
    ratio.className = 'urp-vpn-summary-ratio';
    ratio.textContent = `${available} / ${total}`;
    ratio.setAttribute('aria-label', `${title.textContent} 可用 ${available} / 总数 ${total}`);
    const unit = document.createElement('span');
    unit.className = 'urp-vpn-summary-unit';
    unit.textContent = '可用';
    metric.append(ratio, unit);
    head.append(title, metric);

    const breakdown = document.createElement('div');
    breakdown.className = 'urp-vpn-summary-breakdown';
    const items = [];
    if (failed > 0) items.push({ text: `失败 ${failed}`, status: 'failed' });
    if (stale > 0) items.push({ text: `已过期 ${stale}`, status: 'stale' });
    if (unknown > 0) items.push({ text: `未知 ${unknown}`, status: 'unknown' });
    if (unsupported > 0) items.push({ text: `不支持 ${unsupported}`, status: 'unsupported' });
    if (disabled > 0) items.push({ text: `已停用 ${disabled}`, status: 'disabled' });
    if (!items.length) {
        items.push({
            text: total > 0 ? '全部可用' : '暂无可检测端口',
            status: total > 0 ? 'ok' : 'unknown',
        });
    }
    items.forEach(item => {
        const badge = document.createElement('span');
        badge.className = 'urp-vpn-summary-item';
        badge.dataset.vpnStatus = item.status;
        badge.textContent = item.text;
        breakdown.append(badge);
    });

    card.append(head, breakdown);
    return card;
}

function normalizeCompareUrl(url) {
    const value = String(url || '').trim();
    return value ? `${value.replace(/\/+$/, '')}/` : '';
}

function canonicalConfigKey(directUrls) {
    if (!Array.isArray(directUrls)) return null;
    return JSON.stringify(directUrls.map(item => [normalizeCompareUrl(item?.url), Boolean(item?.enabled)]));
}

function stopUrpVpnCompareExpiryTimer() {
    if (urpVpnCompareState.expiryTimer !== null) {
        clearTimeout(urpVpnCompareState.expiryTimer);
        urpVpnCompareState.expiryTimer = null;
    }
}

function abortUrpVpnCompareRequest(seq = null) {
    if (seq !== null && seq > urpVpnCompareState.lastConfigChangeSeq) {
        urpVpnCompareState.lastConfigChangeSeq = seq;
    } else if (seq === null) {
        urpVpnCompareState.lastConfigChangeSeq = ++urpVpnCompareState.nextSeq;
    }
    if (urpVpnCompareState.request) {
        urpVpnCompareState.request.abort();
        urpVpnCompareState.request = null;
    }
    const button = document.getElementById('urp-vpn-compare-refresh');
    if (button) {
        button.disabled = false;
        button.removeAttribute('aria-busy');
        button.textContent = '刷新检测';
    }
}

function evaluateVpnCellAt(cell, { nowSec, ttl, isV5, v5RuntimeExpired, v5RuntimeChecked }) {
    const status = urpVpnStatusLabels.has(cell?.status) ? cell.status : 'unknown';
    const next = {
        status,
        latency_ms: typeof cell?.latency_ms === 'number' && Number.isFinite(cell.latency_ms) ? cell.latency_ms : null,
        checked_at: typeof cell?.checked_at === 'number' && Number.isFinite(cell.checked_at) ? cell.checked_at : null,
        expires_at: typeof cell?.expires_at === 'number' && Number.isFinite(cell.expires_at) ? cell.expires_at : null,
        runtime_checked_at: typeof cell?.runtime_checked_at === 'number' && Number.isFinite(cell.runtime_checked_at)
            ? cell.runtime_checked_at : null,
        reason: cell?.reason || '',
    };
    if (status === 'disabled' || status === 'unsupported') return next;

    const hasValidChecked = next.checked_at !== null && next.checked_at > 0 && next.checked_at <= nowSec;
    const hasFutureChecked = next.checked_at !== null && next.checked_at > nowSec;

    if (isV5 && v5RuntimeExpired) {
        return {
            status: 'stale',
            latency_ms: hasValidChecked ? next.latency_ms : null,
            checked_at: hasValidChecked ? next.checked_at : null,
            expires_at: null,
            runtime_checked_at: Number.isFinite(v5RuntimeChecked) ? v5RuntimeChecked : next.runtime_checked_at,
            reason: `V5VPN 状态已过期（超过 ${ttl} 秒未更新）`,
        };
    }

    if (hasFutureChecked) {
        return {
            status: 'unknown',
            latency_ms: null,
            checked_at: null,
            expires_at: null,
            runtime_checked_at: next.runtime_checked_at,
            reason: '检测时间异常，请重新检测',
        };
    }

    const deadline = next.expires_at !== null ? next.expires_at : (hasValidChecked ? next.checked_at + ttl : null);
    if ((status === 'ok' || status === 'failed') && hasValidChecked && deadline !== null && nowSec >= deadline) {
        const defaultReason = isV5
            ? `本地套接字检测结果已过期（超过 ${ttl} 秒）`
            : `检测结果已过期（超过 ${ttl} 秒）`;
        return {
            status: 'stale',
            latency_ms: next.latency_ms,
            checked_at: next.checked_at,
            expires_at: null,
            runtime_checked_at: next.runtime_checked_at,
            reason: status === 'failed' && next.reason
                ? `上次失败（${next.reason}），结果已过期`
                : defaultReason,
        };
    }
    return next;
}

function summarizeEffectiveVpnLine(rows, key, baseSummary) {
    const counts = { available: 0, total: 0, failed: 0, unknown: 0, stale: 0, unsupported: 0, disabled: 0 };
    rows.forEach(row => {
        const status = row[key]?.status || 'unknown';
        if (status === 'disabled') {
            counts.disabled += 1;
            return;
        }
        if (status === 'unsupported') {
            counts.unsupported += 1;
            return;
        }
        counts.total += 1;
        if (status === 'ok') counts.available += 1;
        else if (status === 'failed') counts.failed += 1;
        else if (status === 'stale') counts.stale += 1;
        else counts.unknown += 1;
    });
    return {
        ...(baseSummary || {}),
        label: baseSummary?.label || (key === 'zerotier' ? 'ZeroTier' : 'V5VPN'),
        ...counts,
    };
}

function evaluateVpnComparisonAt(raw, nowSec) {
    const ttl = Number(raw?.ttl_seconds) > 0 ? Number(raw.ttl_seconds) : 150;
    const v5Base = raw?.lines?.v5vpn || {};
    const v5RuntimeState = v5Base.runtime_state;
    const v5RuntimeChecked = typeof v5Base.runtime_checked_at === 'number' && Number.isFinite(v5Base.runtime_checked_at)
        ? v5Base.runtime_checked_at : null;
    const v5RuntimeExpired = (v5RuntimeState === 'online' || v5RuntimeState === 'offline')
        && v5RuntimeChecked !== null
        && (nowSec - v5RuntimeChecked >= ttl || v5RuntimeChecked > nowSec);

    const nextExpiryCandidates = [];
    let hasActiveV5Row = false;
    let latestCheckedSec = null;

    const rows = (raw.rows || []).map(item => {
        const zerotier = evaluateVpnCellAt(item.zerotier, {
            nowSec, ttl, isV5: false, v5RuntimeExpired: false, v5RuntimeChecked: null,
        });
        const v5vpn = evaluateVpnCellAt(item.v5vpn, {
            nowSec, ttl, isV5: true, v5RuntimeExpired, v5RuntimeChecked,
        });
        if (v5vpn.status !== 'disabled' && v5vpn.status !== 'unsupported') {
            hasActiveV5Row = true;
        }
        [zerotier, v5vpn].forEach(cell => {
            if (cell.checked_at !== null) {
                latestCheckedSec = latestCheckedSec === null ? cell.checked_at : Math.max(latestCheckedSec, cell.checked_at);
            }
            if ((cell.status === 'ok' || cell.status === 'failed') && cell.checked_at !== null && cell.checked_at <= nowSec) {
                const deadline = cell.expires_at !== null ? cell.expires_at : cell.checked_at + ttl;
                if (deadline > nowSec) nextExpiryCandidates.push(deadline);
            }
        });
        return { ...item, zerotier, v5vpn };
    });

    if (hasActiveV5Row && !v5RuntimeExpired
            && (v5RuntimeState === 'online' || v5RuntimeState === 'offline')
            && v5RuntimeChecked !== null && v5RuntimeChecked <= nowSec) {
        const runtimeDeadline = v5RuntimeChecked + ttl;
        if (runtimeDeadline > nowSec) nextExpiryCandidates.push(runtimeDeadline);
    }

    const nextExpirySec = nextExpiryCandidates.length ? Math.min(...nextExpiryCandidates) : null;
    const checkedIso = latestCheckedSec !== null
        ? new Date(latestCheckedSec * 1000).toISOString()
        : null;

    return {
        ttl_seconds: ttl,
        checked_at: checkedIso,
        snapshot_at: raw.snapshot_at || null,
        lines: {
            zerotier: summarizeEffectiveVpnLine(rows, 'zerotier', raw.lines?.zerotier),
            v5vpn: summarizeEffectiveVpnLine(rows, 'v5vpn', v5Base),
        },
        rows,
        nextExpirySec,
    };
}

function scheduleUrpVpnCompareExpiry(nextExpirySec, nowSec) {
    stopUrpVpnCompareExpiryTimer();
    if (!Number.isFinite(nextExpirySec)) return;
    const delayMs = Math.min(2147483000, Math.max(20, Math.ceil((nextExpirySec - nowSec) * 1000) + 20));
    urpVpnCompareState.expiryTimer = setTimeout(() => {
        urpVpnCompareState.expiryTimer = null;
        if (!urpVpnCompareState.data) return;
        renderUrpVpnComparison(urpVpnCompareState.data, {
            staleRefresh: urpVpnCompareState.staleRefresh,
            fromTimer: true,
        });
    }, delayMs);
}

function buildVpnCell(lineLabel, cellData) {
    const td = document.createElement('td');
    td.setAttribute('role', 'cell');
    td.className = 'urp-vpn-cell';
    const status = urpVpnStatusLabels.has(cellData?.status) ? cellData.status : 'unknown';
    td.dataset.vpnStatus = status;

    const heading = document.createElement('span');
    heading.className = 'urp-vpn-cell-heading';
    heading.setAttribute('aria-hidden', 'true');
    heading.textContent = lineLabel;

    const primary = document.createElement('div');
    primary.className = 'urp-vpn-cell-primary';
    const statusEl = document.createElement('span');
    statusEl.className = 'urp-vpn-status-label';
    statusEl.dataset.vpnStatus = status;
    statusEl.textContent = urpVpnStatusLabels.get(status);
    primary.append(statusEl);

    if (typeof cellData?.latency_ms === 'number' && Number.isFinite(cellData.latency_ms)) {
        const latency = document.createElement('span');
        latency.className = 'urp-vpn-latency';
        latency.textContent = `${cellData.latency_ms} ms`;
        primary.append(latency);
    }

    td.append(heading, primary);

    if (typeof cellData?.checked_at === 'number' && Number.isFinite(cellData.checked_at)) {
        const meta = document.createElement('div');
        meta.className = 'urp-vpn-checked-at';
        const timeEl = document.createElement('time');
        timeEl.dateTime = new Date(cellData.checked_at * 1000).toISOString();
        timeEl.title = `${formatBeijingTimestamp(cellData.checked_at)}（北京时间）`;
        timeEl.textContent = `检测 ${formatBeijingTimestamp(cellData.checked_at, { compact: true })}`;
        meta.append(timeEl);
        td.append(meta);
    }

    if (lineLabel === 'V5VPN'
            && typeof cellData?.runtime_checked_at === 'number'
            && Number.isFinite(cellData.runtime_checked_at)
            && (cellData.checked_at === null || cellData.checked_at === undefined || status === 'stale')) {
        const runtimeMeta = document.createElement('div');
        runtimeMeta.className = 'urp-vpn-checked-at urp-vpn-runtime-at';
        const runtimeTime = document.createElement('time');
        runtimeTime.dateTime = new Date(cellData.runtime_checked_at * 1000).toISOString();
        runtimeTime.title = `${formatBeijingTimestamp(cellData.runtime_checked_at)}（北京时间）`;
        runtimeTime.textContent = `服务状态 ${formatBeijingTimestamp(cellData.runtime_checked_at, { compact: true })}`;
        runtimeMeta.append(runtimeTime);
        td.append(runtimeMeta);
    }

    if (cellData?.reason) {
        const reason = document.createElement('div');
        reason.className = 'urp-vpn-reason';
        reason.dataset.vpnStatus = status;
        reason.textContent = cellData.reason;
        td.append(reason);
    }

    return td;
}

function renderUrpVpnComparison(comparison, { staleRefresh = false, fromTimer = false } = {}) {
    const summaryEl = document.getElementById('urp-vpn-compare-summary');
    const table = document.getElementById('urp-vpn-compare-table');
    const snapshotEl = document.getElementById('urp-vpn-compare-snapshot');
    const bodyEl = document.getElementById('urp-vpn-compare-body');
    if (!summaryEl || !table || !snapshotEl || !bodyEl) return;

    urpVpnCompareState.staleRefresh = Boolean(staleRefresh);
    bodyEl.dataset.staleRefresh = staleRefresh ? 'true' : 'false';

    if (!comparison || !Array.isArray(comparison.rows)) {
        stopUrpVpnCompareExpiryTimer();
        urpVpnCompareState.data = null;
        summaryEl.replaceChildren();
        summaryEl.hidden = true;
        table.tBodies[0].replaceChildren();
        table.hidden = true;
        snapshotEl.hidden = true;
        return;
    }

    if (!fromTimer) {
        urpVpnCompareState.data = comparison;
        const snapshotMs = typeof comparison.snapshot_ts === 'number' && Number.isFinite(comparison.snapshot_ts)
            ? comparison.snapshot_ts * 1000
            : (comparison.snapshot_at ? Date.parse(comparison.snapshot_at) : NaN);
        urpVpnCompareState.clockOffsetMs = Number.isFinite(snapshotMs) ? snapshotMs - Date.now() : 0;
    }

    const nowSec = (Date.now() + urpVpnCompareState.clockOffsetMs) / 1000;
    const effective = evaluateVpnComparisonAt(urpVpnCompareState.data, nowSec);

    const lines = effective.lines || {};
    summaryEl.replaceChildren(
        buildVpnSummaryCard('zerotier', lines.zerotier),
        buildVpnSummaryCard('v5vpn', lines.v5vpn),
    );
    summaryEl.hidden = false;

    const rows = effective.rows.map(item => {
        const tr = document.createElement('tr');
        tr.setAttribute('role', 'row');
        const ztStatus = item.zerotier?.status || 'unknown';
        const v5Status = item.v5vpn?.status || 'unknown';
        let rowState = 'ok';
        if (!item.enabled) rowState = 'disabled';
        else if (ztStatus === 'failed' || v5Status === 'failed') rowState = 'anomaly';
        else if (ztStatus === 'stale' || v5Status === 'stale') rowState = 'stale';
        else if (ztStatus === 'unknown' || v5Status === 'unknown') rowState = 'unknown';
        tr.dataset.vpnRowState = rowState;

        const identity = document.createElement('th');
        identity.scope = 'row';
        identity.setAttribute('role', 'rowheader');
        identity.className = 'urp-vpn-service-cell';

        const titleLine = document.createElement('div');
        titleLine.className = 'urp-vpn-service-title';
        const serviceName = document.createElement('strong');
        serviceName.textContent = item.service || 'URP 教务系统';
        const portTag = document.createElement('span');
        portTag.className = 'urp-vpn-port-tag';
        portTag.textContent = item.port ? `${item.port} 端口` : '';
        titleLine.append(serviceName);
        if (portTag.textContent) titleLine.append(portTag);
        if (!item.enabled) {
            const disabledTag = document.createElement('span');
            disabledTag.className = 'urp-vpn-disabled-tag';
            disabledTag.textContent = '已停用';
            titleLine.append(disabledTag);
        }

        const urlLine = document.createElement('span');
        urlLine.className = 'urp-vpn-service-url';
        urlLine.textContent = item.url || '';
        identity.append(titleLine, urlLine);

        tr.append(
            identity,
            buildVpnCell('ZeroTier', item.zerotier),
            buildVpnCell('V5VPN', item.v5vpn),
        );
        return tr;
    });

    table.tBodies[0].replaceChildren(...rows);
    table.hidden = rows.length === 0;

    const timeEl = snapshotEl.querySelector('time');
    const displayTs = effective.checked_at || effective.snapshot_at;
    const formatted = displayTs ? formatBeijingTimestamp(displayTs) : '';
    if (formatted) {
        snapshotEl.hidden = false;
        snapshotEl.firstChild.textContent = effective.checked_at
            ? '最近检测（北京时间） '
            : '快照时间（北京时间） ';
        timeEl.dateTime = displayTs;
        timeEl.textContent = formatted;
    } else {
        snapshotEl.hidden = true;
    }

    if (!staleRefresh) {
        if (!rows.length) {
            setUrpVpnCompareMessage('尚未配置教务线路。');
        } else if (effective.rows.every(item => !item.enabled)) {
            setUrpVpnCompareMessage('所有已配置线路均已停用。');
        } else if (!effective.checked_at) {
            setUrpVpnCompareMessage('尚未执行按线路独立检测，点击「刷新检测」开始核验。');
        } else {
            setUrpVpnCompareMessage('');
        }
    }

    scheduleUrpVpnCompareExpiry(effective.nextExpirySec, nowSec);
}

function markUrpVpnComparisonStale(reasonText) {
    if (!urpVpnCompareState.data) {
        setUrpVpnCompareMessage(reasonText || '双线路检测失败，请重试。', { error: true });
        return;
    }
    renderUrpVpnComparison(urpVpnCompareState.data, { staleRefresh: true, fromTimer: true });
    setUrpVpnCompareMessage(
        `${reasonText || '刷新失败'}，当前显示为旧快照，请重试。`,
        { error: true },
    );
}

async function refreshUrpVpnComparison() {
    if (urpVpnCompareState.request || !adminSession) return;
    const button = document.getElementById('urp-vpn-compare-refresh');
    const form = document.getElementById('urp-routing-form');
    const controller = new AbortController();
    const requestSeq = ++urpVpnCompareState.nextSeq;
    urpVpnCompareState.request = controller;
    if (button) {
        button.disabled = true;
        button.setAttribute('aria-busy', 'true');
        button.textContent = '检测中…';
    }
    setUrpVpnCompareMessage('正在按 ZeroTier 与 V5VPN 线路分别检测已配置端口…');
    try {
        const response = await adminFetch('/api/admin/urp-routing/vpn-health', {
            method: 'POST',
            cache: 'no-store',
            signal: controller.signal,
        });
        const data = await response.json();
        if (controller.signal.aborted || requestSeq < urpVpnCompareState.lastConfigChangeSeq) return;
        if (!response.ok || !data.success || !data.vpn_comparison) {
            markUrpVpnComparisonStale(data?.message || '双线路检测失败');
            return;
        }
        const incomingKey = canonicalConfigKey(data.vpn_comparison.rows);
        const remoteConfigChanged = urpVpnCompareState.expectedConfigKey !== null
            && incomingKey !== urpVpnCompareState.expectedConfigKey;
        urpVpnCompareState.expectedConfigKey = incomingKey;
        if (requestSeq > urpVpnCompareState.lastAppliedConfigSeq) {
            urpVpnCompareState.lastAppliedConfigSeq = requestSeq;
        }
        if (remoteConfigChanged && requestSeq > urpVpnCompareState.lastConfigChangeSeq) {
            urpVpnCompareState.lastConfigChangeSeq = requestSeq;
        }
        urpVpnCompareState.lastUpdateToken += 1;
        renderUrpVpnComparison(data.vpn_comparison, { staleRefresh: false });
        if (data.v5vpn && form && urpRoutingState.loaded) {
            const currentSettings = {
                transport: document.getElementById('urp-routing-effective')?.dataset.transport || form.elements.transport.value,
            };
            renderUrpRoutingStatus(form, currentSettings, data.v5vpn);
        }
        if (remoteConfigChanged) {
            if (urpRoutingState.dirty) {
                setUrpVpnCompareMessage('服务端线路配置已在其他会话更新，对照表已同步最新配置，您未保存的表单编辑已保留。', { warning: true });
            }
            if (!urpRoutingState.request) {
                urpVpnCompareState.pendingConfigSync = false;
                requestUrpRouting({ keepComparison: true });
            } else {
                // 旧 GET 仍在途时标记待补读，并在其结束时自动发起新只读同步，且旧 GET 晚到会被序判断丢弃。
                urpVpnCompareState.pendingConfigSync = true;
            }
        }
    } catch {
        if (!controller.signal.aborted && requestSeq >= urpVpnCompareState.lastConfigChangeSeq) {
            markUrpVpnComparisonStale('网络异常，未能刷新双线路状态');
        }
    } finally {
        if (urpVpnCompareState.request === controller) {
            urpVpnCompareState.request = null;
            if (button) {
                button.disabled = false;
                button.removeAttribute('aria-busy');
                button.textContent = '刷新检测';
            }
        }
    }
}

function fillUrpRoutingForm(form, settings) {
    form.elements.transport.value = settings.transport;
    document.getElementById('urp-routing-direct-lines').replaceChildren();
    settings.direct_urls.forEach(appendUrpDirectLine);
    updateUrpDirectLineLabels();
    urpRoutingState.loaded = true;
    urpRoutingState.dirty = false;
}

function urpRoutePort(address) {
    try {
        const url = new URL(address);
        return url.port || (url.protocol === 'https:' ? '443' : '80');
    } catch {
        return '';
    }
}

function recoverUrpRoute(route) {
    if (urpRoutingState.request || !adminSession) return;
    if (route.recovery === 'server') {
        return requestUrpRouting({ recovery: { url: route.url } });
    }
    if (!window.isSecureContext) {
        setUrpRoutingMessage('urp-routing-usage-status', '请通过 HTTPS 打开后台后再输入专用测试账号。', true);
        return;
    }
    const modal = document.getElementById('urp-recovery-modal');
    modal.dataset.url = route.url;
    document.getElementById('urp-recovery-url').textContent = route.url;
    const consent = modal.querySelector('[name="allow_http"]');
    consent.required = route.url.startsWith('http://');
    modal.querySelector('.urp-recovery-consent').hidden = !consent.required;
    modal.querySelector('.urp-recovery-help span').hidden = !consent.required;
    adminOpenModal(modal, '[name="username"]');
}

function renderUrpRoutingUsage(routes, generatedAt) {
    const table = document.getElementById('urp-routing-table');
    const headers = table.querySelectorAll('[data-route-field]');
    const rows = routes.map(route => {
        const row = document.createElement('tr');
        row.setAttribute('role', 'row');
        const identity = document.createElement('th');
        identity.scope = 'row';
        identity.setAttribute('role', 'rowheader');
        const name = document.createElement('strong');
        const port = urpRoutePort(route.url);
        name.textContent = port ? `直连 ${port} 端口` : '直连';
        const address = document.createElement('span');
        address.textContent = route.url;
        identity.append(name, address);
        if (route.status === 'quarantined') {
            const recover = document.createElement('button');
            recover.type = 'button';
            recover.className = 'btn-secondary urp-routing-recover';
            recover.textContent = '验证并恢复';
            recover.setAttribute('aria-label', `验证并恢复 ${route.url}`);
            recover.addEventListener('click', () => recoverUrpRoute(route));
            identity.append(recover);
        }
        row.append(identity);

        headers.forEach(header => {
            const field = header.dataset.routeField;
            const cell = document.createElement('td');
            cell.setAttribute('role', 'cell');
            const label = document.createElement('span');
            label.className = 'urp-routing-cell-label';
            label.setAttribute('aria-hidden', 'true');
            label.textContent = header.textContent;
            const value = document.createElement('span');
            if (field === 'status') {
                value.textContent = urpRoutingStatusLabels.get(route.status) || '未知';
                if (urpRoutingStatusLabels.has(route.status)) value.dataset.routeStatus = route.status;
            } else if (typeof route[field] === 'number' && Number.isFinite(route[field])) {
                value.textContent = field === 'p95_ms' ? `${route[field]} ms` : route[field];
            } else {
                value.textContent = '暂无';
            }
            cell.append(label, value);
            row.append(cell);
        });
        return row;
    });
    table.tBodies[0].replaceChildren(...rows);
    table.hidden = rows.length === 0;
    setUrpRoutingMessage('urp-routing-usage-status', routes.length ? '' : '暂无线路用量');

    const snapshot = document.getElementById('urp-routing-snapshot');
    const date = new Date(generatedAt);
    snapshot.hidden = !generatedAt || Number.isNaN(date.getTime());
    if (!snapshot.hidden) {
        const time = snapshot.querySelector('time');
        time.dateTime = generatedAt;
        time.textContent = new Intl.DateTimeFormat('zh-CN', {
            dateStyle: 'short', timeStyle: 'medium', timeZone: 'Asia/Shanghai',
        }).format(date);
    }
}

function loadUrpRouting() {
    return requestUrpRouting();
}

async function requestUrpRouting({ settings, recovery, keepComparison = false } = {}) {
    if (urpRoutingState.request || !adminSession) return;
    const saving = settings !== undefined;
    const form = document.getElementById('urp-routing-form');
    const fields = form.querySelector('fieldset');
    const submit = form.querySelector('[type="submit"]');
    const refresh = document.getElementById('urp-routing-refresh');
    const recoveryButtons = document.querySelectorAll('.urp-routing-recover');
    const restoreSubmitFocus = saving && document.activeElement === submit;
    const configStatus = 'urp-routing-config-status';
    const usageStatus = 'urp-routing-usage-status';
    const status = saving ? configStatus : usageStatus;
    const failure = recovery ? '未能确认验证结果，请刷新线路用量。'
        : saving ? '保存线路配置失败，请重试。' : '线路用量加载失败，请刷新。';
    const controller = new AbortController();
    const requestSeq = ++urpVpnCompareState.nextSeq;
    const startedUpdateToken = urpVpnCompareState.lastUpdateToken;
    urpRoutingState.request = controller;
    submit.disabled = true;
    refresh.setAttribute('aria-disabled', 'true');
    recoveryButtons.forEach(button => button.setAttribute('aria-disabled', 'true'));
    if (saving) {
        urpVpnCompareState.pendingConfigSync = false;
        abortUrpVpnCompareRequest(requestSeq);
        fields.disabled = true;
        submit.textContent = '保存中…';
    } else if (!urpRoutingState.loaded) {
        setUrpRoutingMessage(configStatus, '正在加载线路配置…');
    }
    setUrpRoutingMessage(status, recovery ? '正在验证教务登录…' : saving ? '' : '正在加载线路用量…');
    try {
        const options = {
            cache: 'no-store',
            signal: controller.signal,
        };
        let result;
        if (recovery) {
            const probe = await adminFetch('/api/admin/urp-routing/recover', {
                ...options, method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(recovery),
            });
            result = await probe.json();
            if (controller.signal.aborted) return;
        } else if (saving) {
            options.method = 'POST';
            options.headers = { 'Content-Type': 'application/json' };
            options.body = JSON.stringify(settings);
        }
        const response = await adminFetch('/api/admin/urp-routing', options);
        const data = await response.json();
        if (controller.signal.aborted) return;
        if (!response.ok || !data.success) {
            if (saving || requestSeq >= urpVpnCompareState.lastAppliedConfigSeq) {
                setUrpRoutingMessage(status, data.message || failure, true);
                if (!saving && !recovery && !keepComparison && urpVpnCompareState.data) {
                    markUrpVpnComparisonStale(data.message || '线路快照刷新失败');
                }
            }
            return;
        }
        // 统一顺序判断：已被更新响应取代的旧只读 GET 不得回填旧配置或覆盖对照表。
        const savedKey = canonicalConfigKey(data.settings?.direct_urls);
        const configChanged = urpVpnCompareState.expectedConfigKey !== null && savedKey !== urpVpnCompareState.expectedConfigKey;
        if (!saving && !recovery && requestSeq < urpVpnCompareState.lastAppliedConfigSeq) {
            if (configChanged) {
                urpVpnCompareState.pendingConfigSync = true;
                return;
            }
            if (!urpRoutingState.loaded) {
                renderUrpRoutingStatus(form, data.settings, data.v5vpn);
                fillUrpRoutingForm(form, data.settings);
                setUrpRoutingMessage(configStatus, '');
            }
            renderUrpRoutingUsage(data.routes, data.generated_at);
            return;
        }
        renderUrpRoutingStatus(form, data.settings, data.v5vpn);
        urpVpnCompareState.expectedConfigKey = savedKey;
        if (requestSeq > urpVpnCompareState.lastAppliedConfigSeq) {
            urpVpnCompareState.lastAppliedConfigSeq = requestSeq;
        }
        if (saving || configChanged) {
            abortUrpVpnCompareRequest(requestSeq);
            urpVpnCompareState.lastUpdateToken += 1;
        }
        const shouldApplyComparison = saving || configChanged
            || (!keepComparison && !urpVpnCompareState.request && urpVpnCompareState.lastUpdateToken === startedUpdateToken);
        if (shouldApplyComparison) {
            if (data.vpn_comparison) {
                renderUrpVpnComparison(data.vpn_comparison, { staleRefresh: false });
            } else if ('vpn_comparison' in data || data.vpn_comparison_error) {
                const errMsg = data.vpn_comparison_error || (saving ? '线路配置已保存，双线路状态暂不可用' : '双线路对照状态暂不可用');
                if (saving || configChanged || !urpVpnCompareState.data) {
                    renderUrpVpnComparison(null);
                    setUrpVpnCompareMessage(`${errMsg}，请稍后刷新。`, { error: true });
                } else {
                    markUrpVpnComparisonStale(errMsg);
                }
            }
        }
        if (saving && data.settings.transport !== settings.transport) {
            setUrpRoutingMessage(configStatus, '服务器返回的生效模式与所选模式不一致，请刷新并检查服务器配置。', true);
        } else if (saving || !urpRoutingState.dirty) {
            fillUrpRoutingForm(form, data.settings);
            setUrpRoutingMessage(configStatus, saving ? '线路配置已保存' : '');
        }
        const restoreRecoveryFocus = recovery && document.activeElement?.classList.contains('urp-routing-recover');
        renderUrpRoutingUsage(data.routes, data.generated_at);
        if (result) {
            setUrpRoutingMessage(usageStatus, result.message || failure, !result.success);
            if (restoreRecoveryFocus) refresh.focus({ preventScroll: true });
        }
        if (saving && data.message) setUrpRoutingMessage(usageStatus, data.message, true);
    } catch {
        if (!controller.signal.aborted && (saving || requestSeq >= urpVpnCompareState.lastAppliedConfigSeq)) {
            setUrpRoutingMessage(status, failure, true);
            if (!saving && !recovery && !keepComparison && urpVpnCompareState.data) {
                markUrpVpnComparisonStale('网络异常');
            }
        }
    } finally {
        if (urpRoutingState.request === controller) {
            urpRoutingState.request = null;
            refresh.removeAttribute('aria-disabled');
            recoveryButtons.forEach(button => button.removeAttribute('aria-disabled'));
            submit.disabled = false;
            submit.textContent = '保存线路配置';
            fields.disabled = !urpRoutingState.loaded;
            if (!urpRoutingState.loaded && !urpVpnCompareState.pendingConfigSync) {
                setUrpRoutingMessage(configStatus, '线路配置加载失败，请刷新线路用量。', true);
            }
            if (restoreSubmitFocus && document.activeElement === document.body) submit.focus();
            if (urpVpnCompareState.pendingConfigSync && adminSession) {
                urpVpnCompareState.pendingConfigSync = false;
                requestUrpRouting({ keepComparison: true });
            }
        }
    }
}

function resetUrpRouting() {
    const form = document.getElementById('urp-routing-form');
    if (!form) return;
    adminCloseModal(document.getElementById('urp-recovery-modal'), false);
    urpRoutingState.request?.abort();
    urpRoutingState.request = null;
    urpRoutingState.loaded = false;
    urpRoutingState.dirty = false;
    abortUrpVpnCompareRequest();
    stopUrpVpnCompareExpiryTimer();
    urpVpnCompareState.data = null;
    urpVpnCompareState.staleRefresh = false;
    urpVpnCompareState.lastAppliedConfigSeq = urpVpnCompareState.nextSeq;
    urpVpnCompareState.lastConfigChangeSeq = urpVpnCompareState.nextSeq;
    urpVpnCompareState.lastUpdateToken = 0;
    urpVpnCompareState.pendingConfigSync = false;
    urpVpnCompareState.clockOffsetMs = 0;
    urpVpnCompareState.expectedConfigKey = null;
    form.reset();
    form.querySelector('fieldset').disabled = true;
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = false;
    submit.textContent = '保存线路配置';
    document.getElementById('urp-routing-direct-lines').replaceChildren();
    document.getElementById('urp-routing-direct-empty').hidden = true;
    document.getElementById('urp-routing-refresh').removeAttribute('aria-disabled');
    const compareRefresh = document.getElementById('urp-vpn-compare-refresh');
    if (compareRefresh) {
        compareRefresh.disabled = false;
        compareRefresh.removeAttribute('aria-busy');
        compareRefresh.textContent = '刷新检测';
    }
    const effective = document.getElementById('urp-routing-effective');
    effective.textContent = '';
    delete effective.dataset.transport;
    document.getElementById('urp-routing-health').textContent = '';
    renderUrpVpnComparison(null);
    setUrpVpnCompareMessage('');
    renderUrpRoutingUsage([], '');
    setUrpRoutingMessage('urp-routing-config-status', '');
    setUrpRoutingMessage('urp-routing-usage-status', '');
}

async function handleUpdateSemester(event) {
    event.preventDefault();

    const dateStr = document.getElementById('semester-start').value;
    if (!dateStr) {
        showAdminToast('请选择日期', 'error');
        return;
    }

    try {
        const response = await adminFetch('/api/admin/semester', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ semester_start: dateStr })
        });

        const data = await response.json();
        if (data.success) {
            showAdminToast(data.message || '学期配置已更新', 'success');
        } else {
            showAdminToast(data.message || '更新失败', 'error');
        }
    } catch (error) {
        console.error('更新学期配置失败:', error);
        showAdminToast('网络错误，请重试', 'error');
    }
}

// ==================== 公告管理 ====================
let currentAnnouncementId = null;

async function loadAnnouncements() {
    const listDiv = document.getElementById('announcements-list');
    listDiv.innerHTML = '<div class="loading">加载中...</div>';

    try {
        const response = await adminFetch('/api/admin/announcements');

        const data = await response.json();

        if (data.success) {
            if (data.announcements && data.announcements.length > 0) {
                displayAnnouncements(data.announcements);
            } else {
                listDiv.innerHTML = `
                    <div class="empty-state">
                        <div class="empty-state-icon">
                            <svg class="ui-empty-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><use href="/static/icons/lucide.svg#bell"/></svg>
                        </div>
                        <div class="empty-state-text">暂无公告</div>
                    </div>
                `;
            }
        } else {
            listDiv.innerHTML = '<p style="text-align:center;color:var(--error);">加载失败</p>';
        }
    } catch (error) {
        console.error('加载公告失败:', error);
        listDiv.innerHTML = '<p style="text-align:center;color:var(--error);">加载失败</p>';
    }
}

let cachedAdminAnnouncements = new Map();

function displayAnnouncements(announcements) {
    const listDiv = document.getElementById('announcements-list');
    cachedAdminAnnouncements = new Map();

    let html = '';
    announcements.forEach(ann => {
        const annId = Number(ann.id);
        cachedAdminAnnouncements.set(annId, ann);
        const createTime = new Date(ann.create_time).toLocaleString('zh-CN');
        const statusClass = ann.is_active ? 'active' : 'inactive';
        const statusText = ann.is_active ? '启用' : '禁用';

        html += `
            <div class="announcement-card">
                <div class="announcement-header">
                    <h3>${escapeHtml(ann.title)}</h3>
                    <span class="announcement-status ${statusClass}">${statusText}</span>
                </div>
                <div class="announcement-content">
                    ${escapeHtml(ann.content).replace(/\n/g, '<br>')}
                </div>
                <div class="announcement-footer">
                    <span class="announcement-time">发布时间: ${escapeHtml(createTime)}</span>
                    <div class="announcement-actions">
                        <button class="edit-btn" type="button" onclick="showEditAnnouncementModal(${annId})">编辑</button>
                        <button class="delete-btn" type="button" onclick="deleteAnnouncement(${annId})">删除</button>
                    </div>
                </div>
            </div>
        `;
    });

    listDiv.innerHTML = html;
}

function showCreateAnnouncementModal() {
    currentAnnouncementId = null;
    document.getElementById('announcement-modal-title').textContent = '发布新公告';
    document.getElementById('announcement-title').value = '';
    document.getElementById('announcement-content').value = '';
    document.getElementById('announcement-active').checked = true;

    const modal = document.getElementById('announcement-modal');
    adminOpenModal(modal);
}

function showEditAnnouncementModal(id, announcement) {
    const item = announcement || cachedAdminAnnouncements.get(Number(id));
    if (!item) return;
    currentAnnouncementId = id;
    document.getElementById('announcement-modal-title').textContent = '编辑公告';
    document.getElementById('announcement-title').value = item.title || '';
    document.getElementById('announcement-content').value = item.content || '';
    document.getElementById('announcement-active').checked = Boolean(item.is_active);

    const modal = document.getElementById('announcement-modal');
    adminOpenModal(modal);
}

function closeAnnouncementModal() {
    const modal = document.getElementById('announcement-modal');
    adminCloseModal(modal);
    currentAnnouncementId = null;
}

async function handleAnnouncementSubmit(event) {
    event.preventDefault();

    const title = document.getElementById('announcement-title').value.trim();
    const content = document.getElementById('announcement-content').value.trim();
    const isActive = document.getElementById('announcement-active').checked;
    const submitBtn = document.querySelector?.('#announcement-form button[type="submit"]') || null;
    if (submitBtn?.disabled) return;

    if (!title || !content) {
        showAdminToast('标题和内容不能为空', 'error');
        return;
    }

    const isEdit = currentAnnouncementId !== null;
    const url = isEdit ? `/api/admin/announcements/${currentAnnouncementId}` : '/api/admin/announcements';
    const method = isEdit ? 'PUT' : 'POST';

    if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = '保存中...';
    }

    try {
        const response = await adminFetch(url, {
            method: method,
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                title: title,
                content: content,
                is_active: isActive
            })
        });

        const data = await response.json();

        if (data.success) {
            showAdminToast(data.message || (isEdit ? '公告更新成功' : '公告发布成功'), 'success');
            closeAnnouncementModal();
            loadAnnouncements();
        } else {
            showAdminToast(data.message || '操作失败', 'error');
        }
    } catch (error) {
        console.error('保存公告失败:', error);
        showAdminToast('网络错误，请重试', 'error');
    } finally {
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.textContent = '保存';
        }
    }
}

async function deleteAnnouncement(id) {
    if (!confirm('确定要删除这条公告吗？')) {
        return;
    }

    try {
        const response = await adminFetch(`/api/admin/announcements/${id}`, {
            method: 'DELETE',
        });

        const data = await response.json();

        if (data.success) {
            showAdminToast('公告删除成功', 'success');
            loadAnnouncements();
        } else {
            showAdminToast(data.message || '删除失败', 'error');
        }
    } catch (error) {
        console.error('删除公告失败:', error);
        showAdminToast('网络错误，请重试', 'error');
    }
}

// ==================== 反馈管理 ====================
let currentReplyFeedbackId = null;

async function loadAdminFeedbacks() {
    const listDiv = document.getElementById('feedback-list');
    listDiv.innerHTML = '<div class="loading">加载中...</div>';

    try {
        const response = await adminFetch('/api/admin/feedback');

        const data = await response.json();

        if (data.success) {
            if (data.feedbacks && data.feedbacks.length > 0) {
                displayAdminFeedbacks(data.feedbacks);
            } else {
                listDiv.innerHTML = `
                    <div class="empty-state">
                        <div class="empty-state-icon">
                            <svg class="ui-empty-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><use href="/static/icons/lucide.svg#message-square"/></svg>
                        </div>
                        <div class="empty-state-text">暂无反馈</div>
                    </div>
                `;
            }
        } else {
            listDiv.innerHTML = '<p style="text-align:center;color:var(--error);">加载失败</p>';
        }
    } catch (error) {
        console.error('加载反馈失败:', error);
        listDiv.innerHTML = '<p style="text-align:center;color:var(--error);">加载失败</p>';
    }
}

function displayAdminFeedbacks(feedbacks) {
    const listDiv = document.getElementById('feedback-list');
    const element = (tag, className = '', text = null, css = '') => {
        const node = document.createElement(tag);
        node.className = className;
        if (text !== null) node.textContent = text;
        if (css) node.style.cssText = css;
        return node;
    };
    const cards = feedbacks.map(fb => {
        const card = element('div', 'announcement-card');
        const header = element('div', 'announcement-header');
        header.append(element('h3', '', fb.username ?? ''), element('span',
            `announcement-status ${fb.visibility === 'public' ? 'active' : 'inactive'}`,
            fb.visibility === 'public' ? '公开' : '私密'));
        const content = element('div', 'announcement-content');
        content.append(element('strong', '', '1楼', 'color:var(--accent);font-size:12px;'),
            element('div', '', fb.content ?? '', 'margin-top:4px;white-space:pre-wrap;overflow-wrap:anywhere;'));
        card.append(header, content);
        (fb.replies || []).forEach((reply, index) => {
            const isAdmin = reply.username === '管理员';
            const row = element('div', '', null,
                'margin-top:8px;padding:10px;background:var(--bg-secondary);border-radius:8px;'
                + (isAdmin ? 'border-left:2px solid var(--success);' : ''));
            const heading = element('div', '', null,
                'display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;gap:8px;');
            const author = element('span');
            author.append(element('strong', '', `${index + 2}楼 `, 'color:var(--accent);font-size:12px;'),
                element('span', '', reply.username ?? '',
                    `font-size:12px;font-weight:600;color:${isAdmin ? 'var(--success)' : 'var(--text-primary)'};overflow-wrap:anywhere;`));
            heading.append(author, element('span', '', new Date(reply.create_time).toLocaleString('zh-CN'),
                'font-size:11px;color:var(--text-tertiary);'));
            row.append(heading, element('div', '', reply.content ?? '',
                'font-size:13px;color:var(--text-secondary);line-height:1.6;white-space:pre-wrap;overflow-wrap:anywhere;'));
            card.append(row);
        });
        const footer = element('div', 'announcement-footer');
        const actions = element('div', 'announcement-actions');
        const replyButton = element('button', 'edit-btn', '回复');
        const deleteButton = element('button', 'delete-btn', '删除');
        replyButton.type = deleteButton.type = 'button';
        replyButton.addEventListener('click', () => showFeedbackReplyModal(fb.id, fb.content ?? ''));
        deleteButton.addEventListener('click', () => deleteAdminFeedback(fb.id));
        actions.append(replyButton, deleteButton);
        footer.append(element('span', 'announcement-time', new Date(fb.create_time).toLocaleString('zh-CN')), actions);
        card.append(footer);
        return card;
    });
    listDiv.replaceChildren(...cards);
}

function showFeedbackReplyModal(feedbackId, content) {
    currentReplyFeedbackId = feedbackId;
    const original = document.createElement('p');
    original.style.cssText = 'color:var(--text-secondary);font-size:13px;padding:10px;background:var(--bg-secondary);border-radius:8px;margin-bottom:12px;line-height:1.6;white-space:pre-wrap;overflow-wrap:anywhere;';
    original.textContent = content;
    document.getElementById('feedback-reply-original').replaceChildren(original);
    document.getElementById('feedback-reply-content').value = '';

    const modal = document.getElementById('feedback-reply-modal');
    adminOpenModal(modal);
}

function closeFeedbackReplyModal() {
    const modal = document.getElementById('feedback-reply-modal');
    adminCloseModal(modal);
    currentReplyFeedbackId = null;
}

async function handleFeedbackReplySubmit(event) {
    event.preventDefault();

    const content = document.getElementById('feedback-reply-content').value.trim();

    if (!content) {
        showAdminToast('回复内容不能为空', 'error');
        return;
    }

    try {
        const response = await adminFetch(`/api/admin/feedback/${currentReplyFeedbackId}/reply`, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({ content })
        });

        const data = await response.json();

        if (data.success) {
            showAdminToast('回复成功', 'success');
            closeFeedbackReplyModal();
            loadAdminFeedbacks();
        } else {
            showAdminToast(data.message || '回复失败', 'error');
        }
    } catch (error) {
        console.error('回复反馈失败:', error);
        showAdminToast('网络错误，请重试', 'error');
    }
}

async function deleteAdminFeedback(id) {
    if (!confirm('确定要删除这条反馈及其所有回复吗？')) {
        return;
    }

    try {
        const response = await adminFetch(`/api/admin/feedback/${id}`, {
            method: 'DELETE',
        });

        const data = await response.json();

        if (data.success) {
            showAdminToast('反馈删除成功', 'success');
            loadAdminFeedbacks();
        } else {
            showAdminToast(data.message || '删除失败', 'error');
        }
    } catch (error) {
        console.error('删除反馈失败:', error);
        showAdminToast('网络错误，请重试', 'error');
    }
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

function escapeHtmlAttr(text) {
    return text.replace(/'/g, "\\'").replace(/"/g, '\\"');
}

// ==================== 今日活跃 ====================

let activityPending = null;

function loadTodayActivity() {
    if (activityPending) return activityPending;
    const count = document.getElementById('today-active-count');
    const sources = ['web', 'miniprogram', 'app', 'unknown'];
    const status = document.getElementById('today-activity-status');
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    count.textContent = '-';
    sources.forEach(source => { document.getElementById(`today-active-${source}`).textContent = '-'; });
    status.textContent = '加载中...';
    activityPending = (async () => {
        try {
            const response = await adminFetch('/api/admin/activity/today', {
                cache: 'no-store', signal: controller.signal
            });
            const result = await response.json();
            if (!response.ok || !result.success) throw new Error(result.message || '读取失败');
            count.textContent = result.data.active_users;
            sources.forEach(source => { document.getElementById(`today-active-${source}`).textContent = result.data.sources[source]; });
            status.textContent = `统计日期：${result.data.date}（北京时间）`;
        } catch (error) {
            status.textContent = '今日活跃统计加载失败，请点击刷新重试。';
        } finally {
            clearTimeout(timeout);
            activityPending = null;
        }
    })();
    return activityPending;
}

// ==================== 会员管理 ====================
let memberExpiry = null;
let expiryController = null;
let memberQueryId = 0;
let memberDetail = null;
let pendingGrant = null;

function showMemberView(button) {
    document.querySelectorAll('.member-views button').forEach(item => item.setAttribute('aria-pressed', String(item === button)));
    document.querySelectorAll('.member-pane').forEach(panel => { panel.hidden = panel.dataset.pane !== button.dataset.view; });
    if (button.dataset.view === 'report') loadMemberExpiry();
}

function hideMemberActions() {
    memberDetail = null;
    const form = document.querySelector?.('.member-grant-form');
    if (form) form.hidden = true;
    const history = document.getElementById('member-history');
    if (history) {
        history.hidden = true;
        history.open = false;
        history.querySelector('.withdraw-history').replaceChildren();
    }
}

function resetMemberQuery() {
    memberQueryId++;
    hideMemberActions();
    document.getElementById('members-list').replaceChildren();
    document.getElementById('grant-member-msg').textContent = '';
}

function refreshMemberPanel(username = '') {
    if ((username || !document.querySelector('[data-pane="lookup"]').hidden)
        && (!username || document.getElementById('grant-username').value.trim() === username)) {
        loadAdminMembers(username);
    }
    if (!document.querySelector('[data-pane="report"]').hidden) loadMemberExpiry();
}

async function loadMemberExpiry() {
    const report = document.getElementById('expiry-report');
    expiryController?.abort();
    const controller = new AbortController();
    expiryController = controller;
    const timeout = setTimeout(() => controller.abort(), 10000);
    memberExpiry = null;
    report.textContent = '正在统计会员到期时间…';
    try {
        const response = await adminFetch('/api/admin/members/expiry', {
            cache: 'no-store', signal: controller.signal
        });
        const result = await response.json();
        if (controller !== expiryController) return;
        if (!response.ok || !result.success) throw new Error();
        memberExpiry = result.data;
        renderMemberExpiry();
    } catch {
        if (controller !== expiryController) return;
        memberExpiry = null;
        report.textContent = '到期分布加载失败，请点击刷新重试。';
    } finally {
        clearTimeout(timeout);
        if (controller === expiryController) expiryController = null;
    }
}

function renderMemberExpiry() {
    if (!memberExpiry) return;
    const { active, expired, invalid, unbound, durations, months, generated_at } = memberExpiry;
    const monthly = document.getElementById('expiry-view').value === 'months';
    const week = durations[0].count;
    const metrics = [['有效会员', active], ['7 天内到期', week],
        ['30 天内到期', week + durations[1].count], ['已过期', expired]];
    const bars = (monthly ? months : durations).map(({ month, max_days, count }, i) => {
        const lower = i ? durations[i - 1]?.max_days : 0;
        const label = monthly ? month : !i ? '7 天内' :
            max_days ? `${lower}–${max_days} 天` : `超过 ${lower} 天`;
        const percent = active ? count / active * 100 : 0;
        const share = percent > 0 && percent < 0.1 ? '&lt;0.1' : percent.toFixed(1);
        return `<div class="expiry-row">
            <span>${escapeHtml(label)}</span>
            <div class="expiry-track" aria-hidden="true"><div style="width:${percent}%"></div></div>
            <strong>${count} 人</strong><span>${share}%</span>
        </div>`;
    }).join('');
    const time = escapeHtml(generated_at.slice(0, 16).replace('T', ' '));
    const note = monthly ? '仅列出有会员到期的月份' : '每段含上限，不含下限，7 天内含当前时刻';
    document.getElementById('expiry-report').innerHTML = `
        <div class="expiry-metrics">${metrics.map(([name, value]) =>
            `<div>${name}<strong>${value}</strong></div>`).join('')}</div>
        ${active ? `<div class="expiry-bars">${bars}</div>` : '<p>暂无有效会员</p>'}
        <div class="config-desc">占比按有效会员计算。30 天内含 7 天内到期人数。${note}。</div>
        ${unbound ? `<div class="config-desc">有效会员中有 ${unbound} 人无历史绑定记录，不计入用户统计页的会员人数。</div>` : ''}
        <div class="config-desc">截至 ${time}（北京时间）· 按会员表每人统计一次，不含已撤销记录${invalid ? ` · 到期时间异常 ${invalid} 人，已排除` : ''}</div>`;
}

async function loadAdminMembers(usernameArg = '') {
    const listDiv = document.getElementById('members-list');
    const input = document.getElementById('grant-username');
    const username = (usernameArg || (input ? input.value : '') || '').trim();
    const queryId = ++memberQueryId;
    hideMemberActions();
    const isCurrent = () => queryId === memberQueryId && input.value.trim() === username;

    if (!username) {
        listDiv.textContent = '查询后可查看到期时间、办理续费或撤销会员。';
        return;
    }

    listDiv.innerHTML = '<div class="loading">\u67e5\u8be2\u4e2d...</div>';
    try {
        const resp = await adminFetch(`/api/admin/members?username=${encodeURIComponent(username)}`);
        const data = await resp.json();
        if (!isCurrent()) return;
        if (!data.success) {
            listDiv.textContent = data.message || '查询失败';
            return;
        }
        renderAdminMemberDetail(data.data);
    } catch (e) {
        if (!isCurrent()) return;
        listDiv.innerHTML = '<p style="color:var(--error);">\u7f51\u7edc\u9519\u8bef\uff0c\u8bf7\u91cd\u8bd5</p>';
    }
}

function queryAdminMember() {
    document.getElementById('grant-member-msg').textContent = '';
    loadAdminMembers();
}

function renderAdminMemberDetail(data) {
    const listDiv = document.getElementById('members-list');
    if (!data) {
        listDiv.innerHTML = '<div class="empty-state">\u8f93\u5165\u5b66\u53f7\u540e\u67e5\u8be2\u6216\u8c03\u6574\u4f1a\u5458\u72b6\u6001</div>';
        return;
    }

    const typeMap = { basic: '基础会员', advanced: '支持版' };
    const member = data.membership;
    let statusHtml = '<span class="member-status-expired">\u975e\u4f1a\u5458</span>';
    let memberRows = `
        <div class="withdraw-history-item"><span>\u5b66\u53f7</span><strong>${escapeHtml(data.username)}</strong></div>
        <div class="withdraw-history-item"><span>\u7528\u6237\u7ed1\u5b9a</span><strong>${data.user_exists ? '\u5df2\u7ed1\u5b9a' : '未在账号主表找到'}</strong></div>`;

    if (member) {
        const status = member.status;
        statusHtml = status.is_member
            ? '<span class="member-status-valid">有效</span>'
            : `<span class="member-status-expired">${status.invalid_expiry ? '到期时间异常' : '已过期'}</span>`;
        memberRows += `
            <div class="withdraw-history-item"><span>\u4f1a\u5458\u7c7b\u578b</span><strong>${typeMap[member.member_type] || escapeHtml(member.member_type)}</strong></div>
            <div class="withdraw-history-item"><span>\u5230\u671f\u65f6\u95f4</span><strong>${status.expire_time ? status.expire_time.slice(0, 19).replace('T', ' ') + '（北京时间）' : '-'}</strong></div>
            <div class="withdraw-history-item"><span>\u5f00\u901a\u65f6\u95f4</span><strong>${member.create_time ? escapeHtml(member.create_time.slice(0, 19).replace('T', ' ')) : '-'}</strong></div>`;
    } else {
        memberRows += '<div class="withdraw-history-item"><span>\u4f1a\u5458\u72b6\u6001</span><strong>\u6682\u65e0\u4f1a\u5458\u8bb0\u5f55</strong></div>';
    }

    let ordersHtml = '<div class="commission-muted">\u6682\u65e0\u8fd1\u671f\u8ba2\u5355</div>';
    if (data.recent_orders && data.recent_orders.length) {
        ordersHtml = data.recent_orders.map(o => `
            <div class="withdraw-history-item">
                <span>${typeMap[o.member_type] || escapeHtml(o.member_type || '-')} \u00a5${o.amount || '0'}</span>
                <strong>${escapeHtml(({ paid: '已支付', pending: '待支付', failed: '已失效' })[o.status] || o.status || '-')}</strong>
                <span class="commission-muted">${o.create_time ? o.create_time.slice(0, 10) : ''}</span>
            </div>`).join('');
    }

    listDiv.innerHTML = `
        <div class="member-table-wrap">
            <div class="commission-mini-grid">
                <span>\u5f53\u524d\u72b6\u6001</span>
                <strong>${statusHtml}</strong>
            </div>
            <div class="withdraw-history">${memberRows}</div>
        </div>`;
    memberDetail = data;
    const form = document.querySelector?.('.member-grant-form');
    if (form) {
        form.hidden = false;
        const submit = form.querySelector('button[type="submit"]');
        submit.disabled = Boolean(member?.status.invalid_expiry);
        submit.textContent = member?.status.is_member ? '确认续费' : '确认开通';
        form.querySelector('.btn-secondary').hidden = !member;
        form.querySelector('.config-desc').textContent = member?.status.is_member && member.member_type === 'advanced'
            ? '支持版仍有效，选择基础会员续费也会保留支持版。' : '有效期内从原到期日顺延，过期后从现在起算。';
        const history = document.getElementById('member-history');
        history.hidden = false;
        history.querySelector('.withdraw-history').innerHTML = ordersHtml;
    }
}

async function handleGrantMember(event) {
    event.preventDefault();
    const username = document.getElementById('grant-username').value.trim();
    const memberType = document.getElementById('grant-type').value;
    const days = document.getElementById('grant-days').valueAsNumber;
    const msgDiv = document.getElementById('grant-member-msg');
    if (!memberDetail || memberDetail.username !== username || !Number.isSafeInteger(days) || days < 1) return;
    const member = memberDetail.membership;
    const before = member?.status.expire_time;
    if (member?.status.invalid_expiry) return;
    const target = new Date(Math.max(Date.now(), before ? Date.parse(before) : 0) + days * 86400000);
    if (!Number.isFinite(target.getTime()) || new Date(target.getTime() + 8 * 3600000).getUTCFullYear() > 9999) {
        msgDiv.textContent = '天数超出可用范围。';
        return;
    }
    const newDate = new Date(target.getTime() + 8 * 3600000).toISOString().slice(0, 16).replace('T', ' ');
    const type = memberType === 'advanced' || (member?.status.is_member && member.member_type === 'advanced') ? '支持版' : '基础会员';
    const payload = { username, member_type: memberType, days, expected_expiry: member?.expire_time ?? null };
    const fingerprint = JSON.stringify(payload);
    if (!confirm(`确认为 ${username} 增加 ${days} 天${type}？\n原到期时间　${before?.slice(0, 16).replace('T', ' ') || '未开通'}\n预计到期　　${newDate}（北京时间）${memberDetail.user_exists ? '' : '\n注意：当前学号没有绑定记录。'}`)) return;
    if (pendingGrant?.fingerprint !== fingerprint) {
        const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
        pendingGrant = { fingerprint, id };
    }
    payload.request_id = pendingGrant.id;
    const submitBtn = document.querySelector?.('.member-grant-form button[type="submit"]') || null;
    if (submitBtn?.disabled) return;
    if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = '处理中...';
    }
    msgDiv.className = 'member-form-msg';
    msgDiv.textContent = '\u5904\u7406\u4e2d...';
    try {
        const resp = await adminFetch('/api/admin/members/grant', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await resp.json();
        if (memberDetail?.username !== username) return;
        if (data.success) {
            pendingGrant = null;
            msgDiv.className = 'member-form-msg member-form-msg-success';
            msgDiv.textContent = data.message;
            showAdminToast(data.message || '会员开通成功', 'success');
            refreshMemberPanel(username);
        } else {
            msgDiv.className = 'member-form-msg member-form-msg-error';
            msgDiv.textContent = data.message || '\u64cd\u4f5c\u5931\u8d25';
        }
    } catch (e) {
        if (memberDetail?.username !== username) return;
        hideMemberActions();
        document.getElementById('members-list').replaceChildren();
        msgDiv.className = 'member-form-msg member-form-msg-error';
        msgDiv.textContent = '操作结果待核实，请先查询最新到期时间，避免重复续费。';
    } finally {
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.textContent = member?.status.is_member ? '确认续费' : '确认开通';
        }
    }
}

async function handleRevokeMember() {
    const username = document.getElementById('grant-username').value.trim();
    const msgDiv = document.getElementById('grant-member-msg');
    if (!username) {
        msgDiv.className = 'member-form-msg member-form-msg-error';
        msgDiv.textContent = '\u8bf7\u5148\u8f93\u5165\u5b66\u53f7';
        return;
    }
    await revokeMember(username);
}

async function revokeMember(username) {
    if (!confirm(`\u786e\u5b9a\u8981\u64a4\u9500 ${username} \u7684\u4f1a\u5458\u8d44\u683c\u5417\uff1f`)) return;
    try {
        const resp = await adminFetch('/api/admin/members/revoke', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username })
        });
        const data = await resp.json();
        if (data.success) {
            const msgDiv = document.getElementById('grant-member-msg');
            msgDiv.className = 'member-form-msg member-form-msg-success';
            msgDiv.textContent = data.message;
            refreshMemberPanel(username);
        } else {
            showAdminToast(data.message || '\u64a4\u9500\u5931\u8d25', 'error');
        }
    } catch (e) {
        showAdminToast('\u7f51\u7edc\u9519\u8bef\uff0c\u8bf7\u91cd\u8bd5', 'error');
    }
}

// ==================== 提现审核 ====================
let cachedAdminWithdrawals = new Map();
const pendingWithdrawalReviews = new Set();

function refreshWithdrawals() {
    loadAdminWithdrawals();
    loadCommissionStats();
}

async function reconcileCommission(button) {
    if (button.disabled || !confirm('确认对历史首付订单进行核对并补记缺失的佣金和里程碑奖励？')) return;
    button.disabled = true;
    try {
        const response = await adminFetch('/api/admin/commission/reconcile', { method: 'POST' });
        const data = await response.json();
        if (!response.ok || !data.success) throw new Error();
        showAdminToast(data.message, 'success');
        refreshWithdrawals();
    } catch {
        showAdminToast('佣金核对失败，请重试', 'error');
    } finally {
        button.disabled = false;
    }
}

async function loadAdminWithdrawals() {
    const listDiv = document.getElementById('withdrawals-list');
    listDiv.innerHTML = '<div class="loading">加载中...</div>';
    try {
        const resp = await adminFetch('/api/admin/withdrawals');
        const data = await resp.json();
        if (!data.success) { listDiv.innerHTML = `<p style="color:var(--error);">${escapeHtml(data.message || '加载失败')}</p>`; return; }
        const items = data.data;
        cachedAdminWithdrawals = new Map();
        if (!items.length) { listDiv.innerHTML = '<div class="empty-state">暂无提现申请</div>'; return; }
        const statusMap = { pending: '待审核', approved: '已通过', rejected: '已拒绝' };
        const statusClass = { pending: 'status-pending', approved: 'status-approved', rejected: 'status-rejected' };
        let html = '<div class="member-table-wrap"><table class="member-table"><thead><tr><th>申请人</th><th>收款信息</th><th>提现金额</th><th>佣金情况</th><th>状态</th><th>时间</th><th>操作</th></tr></thead><tbody>';
        for (const w of items) {
            cachedAdminWithdrawals.set(Number(w.id), w);
            const amount = parseFloat(w.amount) || 0;
            const earned = parseFloat(w.earned) || 0;
            const withdrawn = parseFloat(w.withdrawn) || 0;
            const availableAfter = parseFloat(w.available_after) || 0;
            html += `<tr>
                <td data-label="申请人"><div class="commission-user">${escapeHtml(w.username)}</div></td>
                <td data-label="收款信息">
                    <div class="withdraw-payee">${escapeHtml(w.real_name)}</div>
                    <div class="commission-muted">${escapeHtml(w.alipay_account)}</div>
                </td>
                <td data-label="提现金额"><strong>¥${amount.toFixed(2)}</strong></td>
                <td data-label="佣金情况">
                    <div class="commission-mini-grid">
                        <span>累计 ¥${earned.toFixed(2)}</span>
                        <span>已占用 ¥${withdrawn.toFixed(2)}</span>
                        <span>通过后剩 ¥${availableAfter.toFixed(2)}</span>
                    </div>
                </td>
                <td data-label="状态"><span class="admin-status-pill ${statusClass[w.status] || ''}">${escapeHtml(statusMap[w.status] || w.status)}</span></td>
                <td data-label="时间">
                    <div>${escapeHtml(w.create_time ? w.create_time.slice(0, 16) : '')}</div>
                    ${w.review_time ? `<div class="commission-muted">审核 ${escapeHtml(w.review_time.slice(0, 16))}</div>` : ''}
                </td>
                <td data-label="操作">${w.status === 'pending' ? `
                    <button class="btn-sm btn-success" type="button" onclick="approveWithdrawal(${Number(w.id)})">通过</button>
                    <button class="btn-sm btn-danger" type="button" onclick="rejectWithdrawal(${Number(w.id)})">拒绝</button>
                ` : '-'}</td>
            </tr>`;
        }
        html += '</tbody></table></div>';
        listDiv.innerHTML = html;
    } catch (e) {
        listDiv.innerHTML = `<p style="color:var(--error);">${escapeHtml(e.message || '加载失败')}</p>`;
    }
}
function formatWithdrawalSummary(id) {
    const item = cachedAdminWithdrawals.get(Number(id));
    if (!item) return '';
    const amount = (parseFloat(item.amount) || 0).toFixed(2);
    return `\n学号：${item.username || '-'}\n姓名：${item.real_name || '-'}\n支付宝：${item.alipay_account || '-'}\n金额：¥${amount}`;
}
async function approveWithdrawal(id) {
    if (pendingWithdrawalReviews.has(id)) return;
    if (!confirm(`确认审核通过该提现申请？通过后需管理员手动转账。${formatWithdrawalSummary(id)}`)) return;
    pendingWithdrawalReviews.add(id);
    const triggerBtn = document.querySelector?.(`button[onclick="approveWithdrawal(${Number(id)})"]`) || null;
    if (triggerBtn) triggerBtn.disabled = true;
    try {
        const resp = await adminFetch(`/api/admin/withdrawals/${id}/approve`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' }
        });
        const data = await resp.json();
        if (data.success) {
            showAdminToast('提现审核已通过', 'success');
        } else {
            showAdminToast(data.message || '操作失败', 'error');
        }
        if (data.success || resp.status === 409) refreshWithdrawals();
    } catch (e) {
        showAdminToast('网络错误，请重试', 'error');
    } finally {
        pendingWithdrawalReviews.delete(id);
        if (triggerBtn && triggerBtn.isConnected) triggerBtn.disabled = false;
    }
}

async function rejectWithdrawal(id) {
    if (pendingWithdrawalReviews.has(id)) return;
    if (!confirm(`确认拒绝该提现申请？${formatWithdrawalSummary(id)}`)) return;
    pendingWithdrawalReviews.add(id);
    const triggerBtn = document.querySelector?.(`button[onclick="rejectWithdrawal(${Number(id)})"]`) || null;
    if (triggerBtn) triggerBtn.disabled = true;
    try {
        const resp = await adminFetch(`/api/admin/withdrawals/${id}/reject`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' }
        });
        const data = await resp.json();
        if (data.success) {
            showAdminToast('提现申请已拒绝', 'success');
        } else {
            showAdminToast(data.message || '操作失败', 'error');
        }
        if (data.success || resp.status === 409) refreshWithdrawals();
    } catch (e) {
        showAdminToast('网络错误，请重试', 'error');
    } finally {
        pendingWithdrawalReviews.delete(id);
        if (triggerBtn && triggerBtn.isConnected) triggerBtn.disabled = false;
    }
}

// ==================== 佣金统计 ====================
async function loadCommissionStats() {
    const container = document.getElementById('commission-stats');
    container.innerHTML = '<div class="loading">加载中...</div>';
    try {
        const resp = await adminFetch('/api/admin/commission_stats');
        const data = await resp.json();
        if (!data.success) { container.innerHTML = `<p style="color:var(--error);text-align:center;">${escapeHtml(data.message || '加载失败')}</p>`; return; }
        const { users, summary } = data.data;
        const s = summary || {};
        let html = `<div class="commission-summary-grid">
            <div class="commission-summary-card"><div class="commission-summary-value">¥${escapeHtml(s.total_invitee_paid || '0')}</div><div class="commission-summary-label">团队充值</div></div>
            <div class="commission-summary-card"><div class="commission-summary-value">¥${escapeHtml(s.total_earned || '0')}</div><div class="commission-summary-label">累计佣金</div></div>
            <div class="commission-summary-card"><div class="commission-summary-value">¥${escapeHtml(s.total_available || '0')}</div><div class="commission-summary-label">可提现</div></div>
            <div class="commission-summary-card"><div class="commission-summary-value">¥${escapeHtml(s.total_pending || '0')}</div><div class="commission-summary-label">审核中</div></div>
        </div>`;
        if (!users.length) {
            container.innerHTML = html + '<div class="empty-state">暂无返佣记录</div>';
            return;
        }
        html += '<div class="member-table-wrap"><table class="member-table"><thead><tr><th>邀请人</th><th>团队</th><th>充值额</th><th>累计佣金</th><th>已占用</th><th>可提现</th><th>最近收益</th></tr></thead><tbody>';
        for (const u of users) {
            const available = parseFloat(u.available) || 0;
            const pending = parseFloat(u.pending_withdraw) || 0;
            html += `<tr class="${available > 0 ? 'commission-row-active' : ''}">
                <td data-label="邀请人"><span class="commission-user">${escapeHtml(u.username)}</span></td>
                <td data-label="团队">${u.invitee_count || 0} 人 / ${u.commission_count || 0} 笔${u.milestone_count ? ` / ${u.milestone_count} 个任务奖励` : ''}</td>
                <td data-label="充值额">¥${escapeHtml(u.invitee_paid_amount)}</td>
                <td data-label="累计佣金">¥${escapeHtml(u.earned)}</td>
                <td data-label="已占用">
                    <div>¥${escapeHtml(u.withdrawn)}</div>
                    ${pending > 0 ? `<div class="commission-muted">含审核中 ¥${pending.toFixed(2)}</div>` : ''}
                </td>
                <td data-label="可提现"><strong class="commission-available">¥${escapeHtml(u.available)}</strong></td>
                <td data-label="最近收益">${escapeHtml(u.last_earning_time ? u.last_earning_time.slice(0, 16) : '-')}</td>
            </tr>`;
        }
        html += '</tbody></table></div>';
        container.innerHTML = html;
    } catch (e) {
        container.innerHTML = `<p style="color:var(--error);text-align:center;">${escapeHtml(e.message || '加载失败')}</p>`;
    }
}
