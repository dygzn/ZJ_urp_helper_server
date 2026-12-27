import { pageResources } from './lifecycle.js';
import { state } from './store.js';
import { getDeviceId } from './auth.js';
import { closeUiModal, openUiModal } from './ui.js';
const resources = pageResources('announcements');
let initialized = false;
let indicatorRequest = null;
let dialogLoadId = 0;
let announcementUnreadCount = 0;
let chatHasUnread = false;

export const locallyReadAnnouncementIds = new Set();

export function initializeAnnouncements() {
    const refresh = () => {
        if (document.visibilityState === 'hidden'
            || state.uiModalState.activeModal?.id === 'announcement-dialog') return;
        return loadAnnouncementIndicator();
    };
    if (!initialized) {
        initialized = true;
        resources.listen(document, 'visibilitychange', refresh);
        resources.listen(window, 'pageshow', refresh);
        resources.setInterval(refresh, 60_000);
    }
    return refresh();
}

export function updateAnnouncementIndicator(items = state.announcementItems) {
    const trigger = document.getElementById('announcement-trigger');
    const unreadCount = items.filter(item => !item.is_read).length;
    trigger?.classList.toggle('has-unread', unreadCount > 0);
    trigger?.setAttribute('aria-label', unreadCount > 0
        ? `系统公告，${unreadCount} 条未读`
        : '系统公告，无未读公告');
    announcementUnreadCount = unreadCount;
    updateMoreIndicator();
    const count = document.getElementById('mobile-announcement-count');
    if (count) {
        count.hidden = !unreadCount;
        count.textContent = unreadCount > 0 ? `${unreadCount} 条未读` : '';
    }
    const preview = document.getElementById('mobile-announcement-preview');
    if (preview) {
        const first = items.find(item => !item.is_read) || items[0];
        preview.textContent = String(first?.title ?? '').trim();
        preview.hidden = !preview.textContent;
    }
}

export function setChatUnreadIndicator(unread) {
    chatHasUnread = unread;
    updateMoreIndicator();
}

function updateMoreIndicator() {
    const more = document.getElementById('mobile-nav-more');
    if (!more) return;
    const parts = ['更多功能与账号'];
    if (announcementUnreadCount) parts.push(`${announcementUnreadCount} 条未读公告`);
    if (chatHasUnread) parts.push('聊天室有新消息');
    more.classList.toggle('has-unread', announcementUnreadCount > 0 || chatHasUnread);
    more.setAttribute('aria-label', parts.join('，'));
}

export function rememberAnnouncements(items) {
    state.announcementItems = items.map(item => ({
        ...item,
        is_read: item.is_read || locallyReadAnnouncementIds.has(item.id),
    })).sort((a, b) => (Date.parse(b.create_time) || 0) - (Date.parse(a.create_time) || 0));
    updateAnnouncementIndicator();
    return state.announcementItems;
}

export function loadAnnouncementIndicator() {
    if (indicatorRequest) return indicatorRequest;
    const operation = resources.capture();
    const initialLoadId = dialogLoadId;
    indicatorRequest = (async () => {
        try {
            const response = await operation.wait(resources.api.request('/api/announcements', {
                headers: { 'X-Device-ID': getDeviceId() },
                cache: 'no-store',
            }));
            const data = await operation.wait(response.json());
            if (data.success && initialLoadId === dialogLoadId && state.uiModalState.activeModal?.id !== 'announcement-dialog') {
                rememberAnnouncements(data.announcements || []);
            }
        } catch (error) {
            if (error?.name === 'AbortError') return;
            console.error('更新公告提示失败:', error);
        }
    })().finally(() => { indicatorRequest = null; });
    return indicatorRequest;
}

export async function openAnnouncementDialog() {
    const operation = resources.capture();
    const modal = document.getElementById('announcement-dialog');
    if (!modal) return;
    document.getElementById('announcement-trigger')?.focus?.({preventScroll:true});
    openUiModal(modal, { initialFocusSelector: '#announcement-dialog-close' });
    await operation.wait(loadAnnouncementsForDialog());
}

export function closeAnnouncementDialog() {
    closeUiModal(document.getElementById('announcement-dialog'));
}

// 关闭后才返回的请求不得把用户没有看过的公告标为已读。
export function cancelAnnouncementDialogLoad() {
    dialogLoadId++;
}

export async function loadAnnouncementsForDialog() {
    const operation = resources.capture();
    const requestId = ++dialogLoadId;
    const fromMore = document.getElementById('mobile-announcement-slot')?.contains?.(
        document.getElementById('announcement-trigger')
    );
    const preview = fromMore && (state.announcementItems.find(item => !item.is_read) || state.announcementItems[0]);
    const status = document.getElementById('announcement-dialog-status');
    const article = document.getElementById('announcement-dialog-article');
    const retry = document.getElementById('announcement-retry');
    const previous = document.getElementById('announcement-previous');
    const next = document.getElementById('announcement-next');
    if (!status || !article || !retry || !previous || !next) return;

    status.hidden = false;
    status.textContent = '加载中...';
    article.hidden = true;
    retry.hidden = true;
    previous.disabled = true;
    next.disabled = true;
    next.textContent = '下一条';

    try {
        const response = await operation.wait(resources.fetch('/api/announcements', {
            headers: { 'X-Device-ID': getDeviceId() },
        }));
        const data = await operation.wait(response.json());
        if (requestId !== dialogLoadId) return;
        if (!data.success) throw new Error(data.message || '公告加载失败');
        const items = rememberAnnouncements(data.announcements || []);
        if (items.length === 0) {
            status.textContent = '暂无公告';
            return;
        }
        // 加载弹窗期间可能有新公告发布，优先打开用户刚刚点到的标题。
        let index = fromMore ? items.findIndex(item => item.id === preview?.id) : 0;
        if (index < 0) index = items.findIndex(item => !item.is_read);
        await operation.wait(showAnnouncementAt(Math.max(0, index)));
    } catch (error) {
        if (error?.name === 'AbortError' || requestId !== dialogLoadId) return;
        console.error('加载公告失败:', error);
        status.textContent = '公告加载失败，请重试';
        retry.hidden = false;
    }
}

export async function showAnnouncementAt(index) {
    const operation = resources.capture();
    if (index < 0 || index >= state.announcementItems.length) return;
    state.announcementDialogIndex = index;
    const item = state.announcementItems[index];
    const date = new Date(item.create_time);
    const time = document.getElementById('announcement-dialog-time');
    const status = document.getElementById('announcement-dialog-status');
    const article = document.getElementById('announcement-dialog-article');
    const scroll = document.getElementById('announcement-dialog-scroll');

    status.hidden = true;
    article.hidden = false;
    time.textContent = Number.isNaN(date.getTime()) ? '' : date.toLocaleString('zh-CN');
    document.getElementById('announcement-dialog-title').textContent = String(item.title ?? '');
    document.getElementById('announcement-dialog-content').textContent = String(item.content ?? '');
    document.getElementById('announcement-dialog-position').textContent = `${index + 1} / ${state.announcementItems.length}`;
    document.getElementById('announcement-previous').disabled = index === 0;
    const next = document.getElementById('announcement-next');
    const following = state.announcementItems[index + 1];
    next.disabled = !following;
    next.textContent = state.currentPage === 'more' && following && !following.is_read ? '下一条未读' : '下一条';
    if (scroll) scroll.scrollTop = 0;
    await operation.wait(markAnnouncementRead(item));
}

export function showPreviousAnnouncement() {
    return showAnnouncementAt(state.announcementDialogIndex - 1);
}

export function showNextAnnouncement() {
    return showAnnouncementAt(state.announcementDialogIndex + 1);
}

export async function markAnnouncementRead(item) {
    const operation = resources.capture();
    if (item.is_read) return;
    try {
        const response = await operation.wait(resources.fetch(`/api/announcements/${item.id}/read`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Device-ID': getDeviceId() },
            body: JSON.stringify({ never_show: false }),
        }));
        const data = await operation.wait(response.json());
        if (!data.success) throw new Error(data.message || '标记已读失败');
        locallyReadAnnouncementIds.add(item.id);
        state.announcementItems.forEach(announcement => {
            if (announcement.id === item.id) announcement.is_read = true;
        });
        updateAnnouncementIndicator();
    } catch (error) {
        if (error?.name === 'AbortError') return;
        console.error('标记公告已读失败:', error);
    }
}
