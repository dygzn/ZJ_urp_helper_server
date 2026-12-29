import { state } from './store.js';
import { loadAnnouncementIndicator } from './announcements.js';
import { applyFeedbackSummary, captureFeedbackCheck, getFeedbackBadge, isFeedbackSessionActive, watchFeedbackBadge } from './feedback-indicators.js';

// 只在用户打开新回复时读取正文。每次展示一条，不翻动用户正在阅读的普通列表。
export function mountFeedbackInbox(scope, { openOnEntry, request, formatTime, initial, viewThread, icon }) {
    const el = suffix => document.getElementById('feedback-inbox' + suffix);
    const panel = el('');
    if (!panel) return;
    const title = el('-title'), toggle = el('-toggle'), body = el('-body');
    const status = el('-status'), message = el('-message'), text = el('-text');
    const next = el('-next'), retry = el('-retry'), thread = el('-conversation');
    const identity = captureFeedbackCheck();
    const active = () => scope.isActive() && isFeedbackSessionActive(identity);
    let sequence = 0, current = null, marking = false, timer = null;

    function sync() {
        const count = getFeedbackBadge().count;
        panel.hidden = !active() || (!count && body.hidden);
        toggle.setAttribute('aria-expanded', String(!body.hidden));
        toggle.textContent = body.hidden ? '查看回复' : '收起';
        title.textContent = body.hidden ? `${count} 条新回复` :
            current?.read ? (count ? `还有 ${count} 条未读回复` : '已读完所有新回复') : '反馈新回复';
        next.hidden = !current?.read || !count;
    }

    function clearMessage() {
        sequence++;
        current = null;
        marking = false;
        thread.disabled = false;
        scope.clearTimeout(timer);
        timer = null;
        message.hidden = thread.hidden = retry.hidden = next.hidden = true;
        for (const suffix of ['-author', '-time', '-visibility', '-text', '-original', '-status']) el(suffix).textContent = '';
    }

    function collapse(restore = true) {
        clearMessage();
        body.hidden = true;
        sync();
        if (restore) {
            const target = panel.hidden ? document.getElementById('feedback-title') : toggle;
            if (target?.getClientRects().length) target.focus();
            else document.getElementById('page-title')?.focus();
        }
    }

    function covered() {
        return document.hidden || state.uiModalState.activeModal || document.querySelector('dialog[open], #sidebar.active');
    }

    function visible() {
        if (!current || body.hidden || !active() || covered()) return false;
        const bounds = text.getBoundingClientRect();
        const viewport = window.visualViewport;
        const top = Math.max(viewport?.offsetTop || 0, document.querySelector('.header')?.getBoundingClientRect().bottom || 0);
        const nav = document.getElementById('mobile-bottom-nav')?.getBoundingClientRect();
        const bottom = Math.min(nav?.height ? nav.top : window.innerHeight,
            viewport ? viewport.offsetTop + viewport.height : window.innerHeight);
        return bounds.height > 0 && Math.min(bounds.bottom, bottom) - Math.max(bounds.top, top) >= Math.min(20, bounds.height);
    }

    async function acknowledge(explicit = false) {
        if (!current || current.read || marking || !active() || covered() || (!explicit && !visible())) return;
        const item = current;
        const ticket = captureFeedbackCheck();
        marking = true;
        retry.hidden = true;
        status.textContent = '';
        try {
            const data = await request(`/api/feedback/${item.feedback.id}/read`, {reply_id: item.reply.id});
            if (!data.success || !data.feedback_summary?.success) throw new Error();
            if (!applyFeedbackSummary(ticket, data.feedback_summary, 'read') && active()) {
                await loadAnnouncementIndicator();
            }
            if (current !== item || !active()) return;
            item.read = true;
            sync();
        } catch (error) {
            if (current !== item || !active() || error?.name === 'AbortError') return;
            status.textContent = '已读状态未保存，请重试。';
            retry.hidden = false;
        } finally {
            if (current === item) marking = false;
        }
    }

    // 读回执只来自在前台实际出现的回复。快速收起、翻页、换号均不会确认未看见的内容。
    function checkVisibility() {
        if (!current || current.read || marking || !retry.hidden) return;
        if (!visible()) {
            scope.clearTimeout(timer);
            timer = null;
        } else if (timer === null) {
            timer = scope.setTimeout(() => { timer = null; void acknowledge(); }, 350);
        }
    }

    async function open(moveFocus = true) {
        clearMessage();
        const id = sequence;
        const ticket = captureFeedbackCheck();
        body.hidden = false;
        sync();
        status.textContent = '正在读取回复…';
        try {
            const data = await request('/api/feedback/unread');
            if (id !== sequence || !active()) return;
            if (!data.success || !data.feedback_summary?.success || data.feedback_summary.account !== identity.account) {
                throw new Error();
            }
            applyFeedbackSummary(ticket, data.feedback_summary, 'detail');
            if (!data.reply || !data.feedback) {
                status.textContent = '没有未读回复了。';
                if (moveFocus) toggle.focus();
                return;
            }
            const {feedback, reply} = data;
            if (!feedback.is_own || ![feedback.id, reply.id].every(n => Number.isSafeInteger(n) && n > 0)) throw new Error();
            current = {feedback, reply, read: false};
            const admin = reply.username === '管理员';
            message.classList.toggle('feedback-floor-admin', admin);
            el('-author').textContent = reply.username || '同学';
            if (admin) el('-author').insertAdjacentHTML('afterbegin', icon('badge-check'));
            const isPublic = feedback.visibility === 'public';
            el('-visibility').textContent = isPublic ? '公开' : '私密';
            el('-visibility').insertAdjacentHTML('afterbegin', icon(isPublic ? 'globe' : 'lock-keyhole'));
            el('-time').textContent = formatTime(reply.create_time);
            text.textContent = reply.content;
            el('-original').textContent = feedback.content;
            status.textContent = '';
            message.hidden = thread.hidden = false;
            if (moveFocus && (panel.contains(document.activeElement) || document.activeElement === document.body)) {
                message.focus();
            }
            checkVisibility();
        } catch (error) {
            if (id !== sequence || !active() || error?.name === 'AbortError') return;
            status.textContent = '暂时无法读取新回复，请重试。';
            retry.hidden = false;
        }
    }

    scope.listen(toggle, 'click', () => body.hidden ? open() : collapse());
    scope.listen(next, 'click', () => open());
    scope.listen(retry, 'click', () => current ? acknowledge(true) : open());
    scope.listen(thread, 'click', async () => {
        const item = current;
        if (!item || thread.disabled) return;
        thread.disabled = true;
        try {
            if (!item.read && !marking) await acknowledge(true);
            await initial;
            if (!active() || current !== item) return;
            const card = viewThread(item.feedback);
            if (!card) return;
            collapse(false);
            card.focus({preventScroll: true});
            card.scrollIntoView({block: 'start'});
        } finally { if (current === item) thread.disabled = false; }
    });
    scope.listen(panel, 'keydown', event => {
        if (event.key === 'Escape' && !body.hidden) collapse();
    });
    scope.listen(document, 'visibilitychange', checkVisibility);
    scope.listen(document, 'focusin', checkVisibility);
    scope.listen(window, 'scroll', checkVisibility, {passive: true});
    scope.listen(window, 'resize', checkVisibility);
    scope.listen(window.visualViewport, 'resize', checkVisibility);
    if (typeof IntersectionObserver === 'function') {
        const observer = scope.observe(new IntersectionObserver(checkVisibility));
        observer.observe(text);
    }
    scope.addCleanup(watchFeedbackBadge(() => active() ? sync() : collapse(false)));
    scope.addCleanup(() => collapse(false));
    body.hidden = true;
    sync();
    if (openOnEntry || getFeedbackBadge().count) void open(false);
}
