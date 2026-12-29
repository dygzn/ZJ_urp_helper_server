// 站内入口只持有数量和回复编号，反馈正文留在反馈页。
import { state, store } from './store.js';
import { getDeviceId } from './auth.js';
import { showUiToast } from './ui.js';

let feedbackBadge = { count: 0, latest: 0 };
let feedbackRevision = 0;
let feedbackSession = 0;
let feedbackSequence = 0;
let lastFeedbackSummary = 0;
let feedbackOwner = null;
const feedbackListeners = new Set();

function feedbackAccount() {
    return !state.isGuestMode && !state.chatSessionStale && state.currentUsername
        && (!state.temporarySessionExpiresAt || state.temporarySessionExpiresAt > Date.now())
        ? state.currentUsername : null;
}

export function getFeedbackBadge() { return feedbackBadge; }

export function watchFeedbackBadge(listener) {
    feedbackListeners.add(listener);
    return () => feedbackListeners.delete(listener);
}

function renderFeedbackBadge(count, latest, expired = false) {
    feedbackBadge = { count, latest };
    const text = count ? `${count} 条新回复` : '';
    const home = document.getElementById('home-feedback-alert');
    if (home) {
        home.hidden = !count;
        const label = home.querySelector?.('strong');
        if (label) label.textContent = count ? `你的反馈有 ${text}` : '';
    }
    const mobile = document.getElementById('mobile-feedback-count');
    if (mobile) {
        mobile.textContent = text || '我的反馈';
        mobile.classList.toggle('mh-count', count > 0);
    }
    const nav = document.getElementById('nav-feedback-count');
    if (nav) {
        nav.hidden = !count;
        nav.textContent = text;
    }
    for (const [id, title] of [['desktop-more-trigger', '更多'], ['menu-trigger', '打开导航菜单']]) {
        const entry = document.getElementById(id);
        if (!entry) continue;
        entry.classList.toggle('has-feedback-unread', count > 0);
        entry.setAttribute('aria-label', count ? `${title}，反馈有 ${text}` : title);
    }
    for (const listener of feedbackListeners) listener(feedbackBadge, expired);
}

function resetFeedbackBadge(expired = false) {
    feedbackOwner = null;
    feedbackRevision++;
    feedbackSession++;
    renderFeedbackBadge(0, 0, expired);
}

export function initializeFeedbackIndicators(onChange) {
    watchFeedbackBadge(onChange);
    store.subscribe((_, key) => {
        if (!['user', 'currentUsername', 'academicCacheGeneration', 'isGuestMode',
            'temporarySessionExpiresAt', 'chatSessionStale'].includes(key)) return;
        if (!feedbackAccount() || (feedbackOwner && (feedbackOwner.account !== feedbackAccount()
            || feedbackOwner.generation !== state.academicCacheGeneration))) resetFeedbackBadge();
    });
}

export function captureFeedbackCheck() {
    const account = feedbackAccount();
    const device = account ? getDeviceId() : null;
    if (feedbackOwner && (account !== feedbackOwner.account || device !== feedbackOwner.device)) resetFeedbackBadge();
    if (!account || !device) return null;
    return {account, device, generation: state.academicCacheGeneration, revision: feedbackRevision,
        session: feedbackSession, sequence: ++feedbackSequence};
}

export function isFeedbackSessionActive(ticket) {
    return Boolean(ticket && ticket.session === feedbackSession && ticket.account === feedbackAccount()
        && ticket.device === getDeviceId() && ticket.generation === state.academicCacheGeneration);
}

// 轮询和详情都可能跨越换号或已读回执，旧摘要不应重新点亮已清除的提醒。
export function applyFeedbackSummary(ticket, summary, source = 'poll') {
    if (!summary || !isFeedbackSessionActive(ticket)) return false;
    if (summary.code === 'AUTH_EXPIRED' || (summary.account && summary.account !== ticket.account)) {
        resetFeedbackBadge(true);
        return false;
    }
    if (ticket.revision !== feedbackRevision || ticket.sequence < lastFeedbackSummary) {
        // 并发已读已经写到了服务器。使旧轮询失效，由调用方重新取一次最新数量。
        if (source === 'read') feedbackRevision++;
        return false;
    }
    const count = summary.unread_count;
    const latest = summary.latest_reply_id;
    if (!summary.success || !Number.isSafeInteger(count) || count < 0
        || !Number.isSafeInteger(latest) || latest < 0 || Boolean(count) !== Boolean(latest)) return false;
    const arriving = feedbackOwner && latest > feedbackBadge.latest && source === 'poll';
    lastFeedbackSummary = ticket.sequence;
    feedbackOwner = ticket;
    if (source === 'read') feedbackRevision++;
    if (count === feedbackBadge.count && latest === feedbackBadge.latest) return true;
    renderFeedbackBadge(count, latest);
    if (arriving && !['home', 'more'].includes(state.currentPage) && !state.uiModalState.activeModal) {
        showUiToast(state.currentPage === 'feedback' ? '收到新回复，可在页面顶部查看。' : '你的反馈收到新回复，可在「更多」中查看。');
    }
    return true;
}
