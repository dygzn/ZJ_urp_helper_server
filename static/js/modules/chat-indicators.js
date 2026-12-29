import { registerChatIndicator, setChatUnreadIndicator } from './announcements.js';
import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';

const indicatorResources = pageResources('chat-indicator');
const seenPrefix = 'urp_chat_last_seen_id:';
const readInMemory = new Map();
const indicatorEl = id => document.getElementById(id);
let viewerKey = '';
let latestUnreadId = 0;
export let chatEnabled = true;
const eligible = () => Boolean(state.currentUsername && !state.isGuestMode && !state.chatSessionStale
    && (!state.temporarySessionExpiresAt || state.temporarySessionExpiresAt > Date.now()));

function seenId(key) {
    if (!key) return 0;
    const memory = readInMemory.get(key) || 0;
    try {
        return Math.max(memory, Number(localStorage.getItem(seenPrefix + key)) || 0);
    } catch {
        return memory;
    }
}

function setUnread(unread) {
    const entry = indicatorEl('more-chat-entry');
    const dot = entry?.querySelector('.chat-entry-dot');
    if (dot) dot.hidden = !unread;
    if (entry) entry.setAttribute('aria-label', unread ? '公共聊天室，有新消息' : '公共聊天室');
    setChatUnreadIndicator(unread);
}

export function markChatRead(key, cursor) {
    const id = Math.max(cursor, seenId(key));
    readInMemory.set(key, id);
    try { localStorage.setItem(seenPrefix + key, String(id)); } catch { /* 保留本页已读状态。 */ }
    viewerKey = key;
    setUnread(latestUnreadId > id);
}

export function noteLatestChatId(id) {
    latestUnreadId = Math.max(latestUnreadId, id || 0);
}

export function disableChatIndicators() {
    chatEnabled = false;
    document.querySelectorAll('[data-page="chat"]').forEach(entry => { entry.hidden = true; });
    setUnread(false);
}

export function initializeChatIndicators() {
    if (!indicatorEl('page-chat')) return;
    const refreshAccount = registerChatIndicator({
        shouldPoll: () => chatEnabled && eligible() && state.currentPage !== 'chat',
        apply(payload, status) {
            if (payload.code === 'CHAT_DISABLED' || payload.data?.enabled === false) {
                disableChatIndicators();
            } else if (payload.success && payload.data) {
                viewerKey = payload.data.viewer_key;
                latestUnreadId = payload.data.latest_id || 0;
                setUnread(latestUnreadId > seenId(viewerKey));
            } else if (status === 401) {
                latestUnreadId = 0;
                setUnread(false);
            }
        },
    });
    const syncAccount = () => {
        const entry = indicatorEl('home-chat-entry');
        if (entry) entry.hidden = !chatEnabled || !eligible();
        viewerKey = '';
        latestUnreadId = 0;
        setUnread(false);
        refreshAccount();
    };
    indicatorResources.addCleanup(store.subscribe((_value, key) => {
        if (['user', 'currentUsername', 'isGuestMode', 'temporarySessionExpiresAt', 'chatSessionStale'].includes(key)) syncAccount();
        if (key === 'currentPage' && state.currentPage === 'chat') refreshAccount();
    }));
    indicatorResources.listen(window, 'storage', event => {
        if (event.key === seenPrefix + viewerKey) setUnread(eligible() && latestUnreadId > seenId(viewerKey));
    });
    syncAccount();
}
