import { pageResources } from './lifecycle.js';
import { state, watchBoundAccount } from './store.js';
import { getDeviceId } from './auth.js';
import { closeUiModal, openUiModal } from './ui.js';
import { initializeFeedbackIndicators, getFeedbackBadge, captureFeedbackCheck, applyFeedbackSummary } from './feedback-indicators.js';
const resources = pageResources('announcements');
let initialized = false;
let waitingForBinding = false;
let indicatorRequest = null;
let chatIndicator = null;
let announcementPreview = null;
let announcementDevice = null;
let summaryVersion = 0;
let dialogLoadId = 0;
let announcementUnreadCount = 0;
let chatHasUnread = false;

export const locallyReadAnnouncementIds = new Set();

const indicatorsHidden = () => document.hidden || document.visibilityState === 'hidden';
const readingAnnouncements = () => state.uiModalState.activeModal?.id === 'announcement-dialog';

function cancelIndicatorRequest() {
    indicatorRequest?.controller.abort();
    indicatorRequest = null;
}

export function initializeAnnouncements(binding) {
    if (!initialized) {
        initialized = true;
        initializeFeedbackIndicators(updateMoreIndicator);
        // 反馈提醒不依赖聊天室是否启用。
        resources.addCleanup(watchBoundAccount(loadAnnouncementIndicator));
        resources.listen(document, 'visibilitychange', loadAnnouncementIndicator);
        resources.listen(window, 'pagehide', cancelIndicatorRequest);
        resources.listen(window, 'pageshow', event => {
            if (event.persisted !== false) loadAnnouncementIndicator();
        });
        resources.listen(window, 'offline', cancelIndicatorRequest);
        resources.listen(window, 'online', loadAnnouncementIndicator);
        resources.setInterval(loadAnnouncementIndicator, 60_000);
        // 绑定期间账号切换、聊天订阅和页面事件都会触发检查。等身份确定后合并首次请求。
        if (binding) {
            waitingForBinding = true;
            const resume = () => {
                waitingForBinding = false;
                return loadAnnouncementIndicator();
            };
            return binding.then(resume, resume);
        }
    }
    return loadAnnouncementIndicator();
}

// 聊天未启用时不注册。换号或进入聊天室后，旧请求不能再更新聊天提示。
export function registerChatIndicator(indicator) {
    chatIndicator = indicator;
    return () => {
        const pending = indicatorRequest?.chat;
        if (pending) cancelIndicatorRequest();
        if (state.academicCacheUsername && state.currentUsername !== state.academicCacheUsername) return;
        if (pending || indicator.shouldPoll()) loadAnnouncementIndicator();
    };
}

export function updateAnnouncementIndicator(items = state.announcementItems) {
    renderAnnouncementIndicator(items.filter(item => !item.is_read).length,
        items.find(item => !item.is_read) || items[0]);
}

function renderAnnouncementIndicator(unreadCount, first) {
    announcementPreview = first;
    const trigger = document.getElementById('announcement-trigger');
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
    const feedbackCount = getFeedbackBadge().count;
    if (feedbackCount) parts.push(`反馈有 ${feedbackCount} 条新回复`);
    more.classList.toggle('has-unread', parts.length > 1);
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

function announcementDeviceId() {
    const device = getDeviceId();
    if (announcementDevice !== null && announcementDevice !== device) {
        locallyReadAnnouncementIds.clear();
        state.announcementItems = [];
        updateAnnouncementIndicator();
    }
    announcementDevice = device;
    return device;
}

async function pollIndicators({ controller, chat, announcements, feedback, loadId }) {
    const { signal } = controller;
    const device = announcementDeviceId();
    const headers = { 'X-Device-ID': device };
    if (announcements) headers['X-Announcement-Summary'] = '1';
    if (feedback) {
        headers['X-Feedback-Summary'] = '1';
        headers['X-Feedback-Account'] = encodeURIComponent(feedback.account);
    }
    const options = { headers, cache: 'no-store', signal };
    const stillCurrent = () => !signal.aborted && !indicatorsHidden() && device === getDeviceId();
    let readCount = locallyReadAnnouncementIds.size;
    let payload;
    if (chat) {
        // 聊天轮询的 401 仅清除聊天提示，不能触发全局 api:auth-expired。
        const chatController = new AbortController();
        const abortChat = () => chatController.abort();
        signal.addEventListener('abort', abortChat, { once: true });
        const timeout = resources.setTimeout(abortChat, 10_000);
        try {
            const response = await resources.fetch('/api/chat/unread', { ...options, signal: chatController.signal });
            payload = await response.json();
            if (stillCurrent()) applyFeedbackSummary(feedback, payload.feedback_summary);
            if (stillCurrent() && chatIndicator.shouldPoll()) chatIndicator.apply(payload, response.status);
        } catch {
            // 聊天请求超时或代理返回非 JSON 时，仍尝试独立读取公告。
        } finally {
            signal.removeEventListener('abort', abortChat);
            resources.clearTimeout(timeout);
        }
    }
    const canUpdate = () => announcements && stillCurrent() && loadId === dialogLoadId && !readingAnnouncements();
    // 正在阅读公告时不刷新公告内容，反馈仍复用同一次前台检查。
    if (!canUpdate() && !(feedback && !payload && stillCurrent())) return;
    // 兼容旧服务端。未识别合并请求时仍通过原公告接口刷新。
    if (!payload?.announcement_summary || readCount !== locallyReadAnnouncementIds.size) {
        readCount = locallyReadAnnouncementIds.size;
        const response = await resources.api.request('/api/announcements', options);
        payload = await response.json();
        if (stillCurrent()) applyFeedbackSummary(feedback, payload.feedback_summary);
        if (!canUpdate()) return;
    }
    const summary = payload.announcement_summary;
    if (summary?.success) {
        // 请求期间确认的已读状态优先于先前生成的摘要。
        if (readCount !== locallyReadAnnouncementIds.size) return;
        if (!summary.items && summary.unread_count && locallyReadAnnouncementIds.has(summary.preview?.id)) return;
        summaryVersion++;
        if (Array.isArray(summary.items)) {
            // 旧数据可能混合本地时间和不同时区的时间戳。使用和详情相同的浏览器排序。
            rememberAnnouncements(summary.items);
            return;
        }
        renderAnnouncementIndicator(summary.unread_count, summary.preview);
    } else if (payload.success && Array.isArray(payload.announcements)) {
        rememberAnnouncements(payload.announcements);
    }
}

export function loadAnnouncementIndicator() {
    if (waitingForBinding) return;
    if (indicatorsHidden()) return cancelIndicatorRequest();
    const chat = Boolean(chatIndicator?.shouldPoll());
    const announcements = !readingAnnouncements();
    const feedback = captureFeedbackCheck();
    if (!chat && !announcements && !feedback) return;
    if (indicatorRequest) {
        if (indicatorRequest.chat === chat && indicatorRequest.announcements === announcements
            && indicatorRequest.feedback?.revision === feedback?.revision
            && indicatorRequest.feedback?.generation === feedback?.generation
            && indicatorRequest.feedback?.device === feedback?.device
            && indicatorRequest.feedback?.account === feedback?.account
            && indicatorRequest.loadId === dialogLoadId) {
            return indicatorRequest.promise;
        }
        cancelIndicatorRequest();
    }
    const request = { controller: new AbortController(), chat, announcements, feedback, loadId: dialogLoadId };
    indicatorRequest = request;
    request.promise = pollIndicators(request).catch(error => {
        if (error?.name !== 'AbortError') console.error('更新未读提示失败:', error);
    }).finally(() => {
        if (indicatorRequest === request) indicatorRequest = null;
    });
    return request.promise;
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
        const device = announcementDeviceId();
        const preview = fromMore && announcementPreview;
        const response = await operation.wait(resources.fetch('/api/announcements', {
            headers: { 'X-Device-ID': device }, cache: 'no-store',
        }));
        const data = await operation.wait(response.json());
        if (requestId !== dialogLoadId) return;
        if (device !== announcementDeviceId()) {
            status.textContent = '公告加载失败，请重试';
            retry.hidden = false;
            return;
        }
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
        const device = getDeviceId();
        if (device !== announcementDevice) return;
        const previousVersion = summaryVersion;
        const response = await operation.wait(resources.fetch(`/api/announcements/${item.id}/read`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Device-ID': device },
            body: JSON.stringify({ never_show: false }),
        }));
        const data = await operation.wait(response.json());
        if (!data.success) throw new Error(data.message || '标记已读失败');
        if (device !== getDeviceId()) return;
        locallyReadAnnouncementIds.add(item.id);
        state.announcementItems.forEach(announcement => {
            if (announcement.id === item.id) announcement.is_read = true;
        });
        // 弹窗关闭后若已收到更新的摘要，不能用旧列表覆盖新发布的公告。
        if (previousVersion !== summaryVersion && !readingAnnouncements()) {
            await indicatorRequest?.promise;
            return loadAnnouncementIndicator();
        }
        updateAnnouncementIndicator();
    } catch (error) {
        if (error?.name === 'AbortError') return;
        console.error('标记公告已读失败:', error);
    }
}
