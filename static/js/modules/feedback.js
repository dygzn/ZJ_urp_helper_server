import { pageResources } from './lifecycle.js';
import { showUiToast } from './ui.js';
import { captureFeedbackCheck, applyFeedbackSummary, isFeedbackSessionActive, watchFeedbackBadge } from './feedback-indicators.js';
import { mountFeedbackInbox } from './feedback-inbox.js';
import { buildFeedbackCard, displayFeedbackList, formatFeedbackContent, formatFeedbackTime, renderRetryState, toggleReplyBox } from './feedback-format.js';
import { feedbackIcon, feedbackMoreButton, filterFeedback, feedbackReplyCount, feedbackRepliesHtml } from './feedback-format.js';
export { buildFeedbackCard, displayFeedbackList, formatFeedbackContent, formatFeedbackTime, renderRetryState, toggleReplyBox };
const resources = pageResources('feedback');

export function mountFeedback(page, { showReplies = false } = {}) {
    const form = document.getElementById('feedback-form');
    const toggle = page?.querySelector?.('.feedback-compose-toggle');
    if (toggle) {
        function setExpanded(open) {
            toggle.setAttribute('aria-expanded', String(open));
            const draft = form.querySelector('textarea').value.trim();
            toggle.querySelector('span').textContent = open ? '收起表单' : draft ? '继续写反馈' : '写反馈';
        }
        setExpanded(true);
        resources.listen(toggle, 'click', () => {
            const open = toggle.getAttribute('aria-expanded') !== 'true';
            setExpanded(open);
            if (open) form.querySelector('textarea').focus();
        });
    }
    resources.listen(form, 'submit', event => {
        event.preventDefault();
        void submitNewFeedback();
    });
    resources.listen(page, 'input', event => {
        const editor = event.target.closest('.feedback-new-box, .feedback-reply-box');
        if (editor && event.target.matches('textarea')) setFeedbackStatus(editor, '');
    });
    resources.listen(page, 'keydown', event => {
        if (event.key !== 'Escape' || event.isComposing) return;
        const box = event.target.closest('.feedback-reply-box');
        if (box) toggleReplyBox(box.dataset.thread);
    });
    if (form) {
        form.hidden = false;
        setFeedbackStatus(form, '');
        resources.addCleanup(watchFeedbackBadge((_, expired) => {
            if (!expired) return;
            form.reset();
            form.hidden = true;
            toggle.hidden = true;
            renderRetryState(document.getElementById('feedback-list-content'),
                '账号已切换或登录已失效，请重新加载网页。', () => window.location.reload());
        }));
        toggle.hidden = false;
    }
    resources.listen(document.getElementById('feedback-list-content'), 'click', handleFeedbackListClick);
    const initial = loadFeedbackPage();
    mountFeedbackInbox(resources.capture(), {
        openOnEntry: showReplies, request: feedbackJson, formatTime: formatFeedbackTime,
        initial, viewThread: showFeedbackThread, icon: feedbackIcon,
    });
    return initial;
}
export function unmountFeedback() { resources.dispose(); }

function setFeedbackStatus(editor, message, tone = '') {
    const status = editor.querySelector('.feedback-form-status');
    status.dataset.tone = tone;
    status.textContent = message;
    const input = editor.querySelector('textarea');
    if (tone === 'invalid') input.setAttribute('aria-invalid', 'true');
    else input.removeAttribute('aria-invalid');
    if (tone === 'error' && editor.closest('[hidden]')) {
        showUiToast('回复未确认，已保留草稿。请展开回复查看。', 'error');
    }
}

// 禁用按钮后 Chromium 会把焦点交给 body，WebKit 可能保留在可聚焦的祖先上。
// 请求期间用户转去其他控件时不抢回焦点。
function followFeedbackAction(editor) {
    const initial = document.activeElement;
    return () => document.activeElement === document.body || document.activeElement === initial
        || editor.contains(document.activeElement);
}

let feedbackGeneration = 0;
async function feedbackJson(url, body, withSummary = false) {
    const operation = resources.capture();
    const generation = feedbackGeneration;
    const identity = captureFeedbackCheck();
    if (!identity) throw new DOMException('登录状态已变化', 'AbortError');
    try {
        const response = await operation.fetch(url, {
            cache: 'no-store',
            headers: { 'X-Device-ID': identity.device, 'X-Feedback-Account': encodeURIComponent(identity.account),
                ...(body && { 'Content-Type': 'application/json' }),
                ...(withSummary && { 'X-Feedback-Summary': '1' }) },
            ...(body && { method: 'POST', body: JSON.stringify(body) }),
        });
        const data = await operation.wait(response.json());
        const summary = data.feedback_summary;
        if (data.code === 'AUTH_EXPIRED' || summary?.code === 'AUTH_EXPIRED'
            || (summary?.account && summary.account !== identity.account)) {
            applyFeedbackSummary(identity, {code: 'AUTH_EXPIRED'});
        }
        return data;
    } finally {
        // 列表重试只淘汰旧的读取结果，已经发出的提交仍须处理回执。
        const staleList = !body && url !== '/api/feedback/unread' && generation !== feedbackGeneration;
        if (!operation.isActive() || staleList || !isFeedbackSessionActive(identity)) {
            throw new DOMException('登录状态或页面已变化', 'AbortError');
        }
    }
}

export async function loadFeedbackPage() {
    ++feedbackGeneration;
    const ticket = captureFeedbackCheck();
    const contentDiv = document.getElementById('feedback-list-content');
    contentDiv.innerHTML = '<div class="loading" role="status">加载中…</div>';
    try {
        const data = await feedbackJson('/api/feedback?page_size=20', null, true);
        if (data.success) {
            applyFeedbackSummary(ticket, data.feedback_summary, 'list');
            displayFeedbackList(data.my_feedbacks || [], data.public_feedbacks || [], data.pages);
        } else {
            renderRetryState(contentDiv, data.message || '反馈加载失败', loadFeedbackPage);
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        renderRetryState(contentDiv, '反馈加载失败，请重试', loadFeedbackPage);
    }
}

export async function submitNewFeedback() {
    const operation = resources.capture();
    const contentInput = document.getElementById('new-feedback-content');
    const form = contentInput?.form;
    const submitButton = form?.querySelector('.feedback-submit-btn');
    if (!submitButton || submitButton.disabled) return;
    const content = contentInput.value.trim();
    const audience = form.querySelector('.feedback-audience');
    const visibility = form.elements['feedback-visibility'].value;
    const toggle = document.querySelector('.feedback-compose-toggle');

    if (!content) {
        setFeedbackStatus(form, '请先填写反馈内容。', 'invalid');
        contentInput.focus();
        return;
    }

    const label = submitButton.querySelector('span');
    setFeedbackStatus(form, '');
    contentInput.readOnly = audience.disabled = submitButton.disabled = true;
    toggle.disabled = true;
    label.textContent = '提交中…';
    const shouldFollow = followFeedbackAction(form);

    try {
        const data = await feedbackJson('/api/feedback?preview=1', { content, visibility });
        if (data.success) {
            contentInput.value = '';
            setFeedbackStatus(form, '反馈已提交，可在「我的反馈」查看回复。', 'success');
            const list = document.getElementById('feedback-list-content');
            const mine = list.querySelector('[data-feedback-section="mine"]');
            if (data.feedback && mine) {
                showSubmittedFeedback(list, mine, data.feedback, shouldFollow());
            } else {
                await operation.wait(loadFeedbackPage());
            }
        } else {
            setFeedbackStatus(form, data.message || '提交失败，请稍后重试。', 'error');
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        console.error('提交反馈失败:', error);
        setFeedbackStatus(form, '未收到提交结果，请重新进入本页核对后再试。', 'error');
    } finally {
        contentInput.readOnly = audience.disabled = submitButton.disabled = false;
        toggle.disabled = false;
        label.textContent = '提交反馈';
    }
}

function showSubmittedFeedback(list, mine, feedback, follow) {
    // 首屏或重试可能先于提交回执返回，并且已经包含这条留言。
    const existing = mine.querySelector(`[data-feedback-id="${Number(feedback.id)}"]`);
    if (!existing) {
        const count = list.querySelector('[data-feedback-scope="mine"] .feedback-count');
        count.textContent = Number(count.textContent) + 1;
        mine.insertAdjacentHTML('afterbegin', buildFeedbackCard(feedback));
    }
    const current = list.querySelector('[data-feedback-scope][aria-pressed="true"]').dataset.feedbackScope;
    filterFeedback(list, follow && current === 'public' ? 'mine' : current);
    if (follow) (existing || mine.firstElementChild).focus();
}

// 旧帖可能不在已加载的页内。只补入对应会话，不丢弃其他帖已展开的内容和草稿。
function showFeedbackThread(feedback) {
    const list = document.getElementById('feedback-list-content');
    const mine = list.querySelector('[data-feedback-section="mine"]');
    if (!mine) {
        showUiToast('请先重新加载反馈列表。', 'error');
        return false;
    }
    let card = mine.querySelector(`[data-feedback-id="${feedback.id}"]`);
    if (!card) {
        mine.insertAdjacentHTML('afterbegin', buildFeedbackCard(feedback));
        card = mine.firstElementChild;
    } else if (feedback.reply_count > Number(card.querySelector('.feedback-replies')?.lastElementChild?.dataset.position || 0)) {
        updateFeedbackReplies(card, feedback.id, feedback);
    }
    filterFeedback(list, 'mine');
    return card;
}

function updateFeedbackReplies(card, feedbackId, data) {
    const replies = card.querySelector('.feedback-replies');
    const last = replies.lastElementChild;
    const overlap = data.replies.findIndex(reply => reply.id === Number(last?.dataset.replyId));
    if (overlap >= 0 && data.reply_count - data.replies.length + overlap + 1 === Number(last.dataset.position)) {
        // 新旧片段相接，保留已展开的历史和原有楼层。
        const added = { ...data, replies: data.replies.slice(overlap + 1) };
        replies.insertAdjacentHTML('beforeend', feedbackRepliesHtml(feedbackId, added, false));
    } else {
        replies.innerHTML = feedbackRepliesHtml(feedbackId, data);
    }
    card.querySelector('.feedback-reply-count').textContent = feedbackReplyCount(data);
}

export async function submitFeedbackReply(feedbackId) {
    const textarea = document.getElementById(`reply-input-${feedbackId}`);
    if (!textarea) return;
    const content = textarea.value.trim();
    const box = document.getElementById(`reply-box-${feedbackId}`);
    const sendButton = box?.querySelector('button');
    if (!sendButton || sendButton.disabled) return;

    if (!content) {
        setFeedbackStatus(box, '请先填写回复内容。', 'invalid');
        textarea.focus();
        return;
    }

    setFeedbackStatus(box, '');
    textarea.readOnly = sendButton.disabled = true;
    sendButton.textContent = '发送中…';
    const shouldFollow = followFeedbackAction(box);

    try {
        const data = await feedbackJson(`/api/feedback/${feedbackId}/reply?preview=1`, { content });
        if (data.success) {
            showUiToast('回复已发送', 'success');
            if (!textarea.isConnected) return;
            if (!Array.isArray(data.replies)) return loadFeedbackPage();
            const card = box.closest('.feedback-card');
            updateFeedbackReplies(card, feedbackId, data);
            textarea.value = '';
            if (!box.hidden) toggleReplyBox(feedbackId, shouldFollow());
            else card.querySelector('.feedback-reply-btn span').textContent = '回复';
        } else {
            setFeedbackStatus(box, data.message || '回复失败，请稍后重试。', 'error');
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        console.error('回复失败:', error);
        setFeedbackStatus(box, '未收到发送结果，请确认回复是否已发出。', 'error');
    } finally {
        textarea.readOnly = sendButton.disabled = false;
        sendButton.textContent = '发送回复';
    }
}

async function handleFeedbackListClick(event) {
    const filter = event.target.closest('[data-feedback-scope]');
    if (filter) {
        filter.focus({ preventScroll: true });
        filterFeedback(event.currentTarget, filter.dataset.feedbackScope);
        return;
    }
    const button = event.target.closest('.feedback-more');
    if (!button || button.disabled) return;
    const { scope, cursor, thread, before } = button.dataset;
    const count = scope && event.currentTarget.querySelector(`[data-feedback-scope="${scope}"] .feedback-count`);
    const previousTotal = count?.textContent;
    const label = button.textContent;
    button.disabled = true;
    button.textContent = '加载中…';
    const shouldFollow = followFeedbackAction(button);
    try {
        const url = scope
            ? `/api/feedback?page_size=20&scope=${scope}&cursor=${encodeURIComponent(cursor)}`
            : `/api/feedback/${thread}/replies?before=${before}&page_size=20`;
        const data = await feedbackJson(url);
        if (!button.isConnected) return;
        if (!data.success) throw new Error();
        const previous = button.previousElementSibling;
        const parent = button.parentElement;
        if (scope) {
            const rows = scope === 'mine' ? data.my_feedbacks : data.public_feedbacks;
            const page = data.pages[scope];
            // 翻页结果和发帖回执可能乱序到达，同一条新帖只由发帖回执计数。
            const posting = scope === 'mine' && document.querySelector('.feedback-submit-btn').disabled;
            if (!posting && count.textContent === previousTotal) count.textContent = page.total;
            const fresh = rows.filter(row => !parent.querySelector(`[data-feedback-id="${Number(row.id)}"]`));
            button.insertAdjacentHTML('beforebegin', fresh.map(buildFeedbackCard).join('') + feedbackMoreButton(scope, page));
        } else {
            button.insertAdjacentHTML('beforebegin', feedbackRepliesHtml(Number(thread), data));
        }
        button.remove();
        const first = previous ? previous.nextElementSibling : parent.firstElementChild;
        const target = first?.matches('.feedback-more') ? first.nextElementSibling : first;
        if (!parent.closest('[hidden]') && shouldFollow()) {
            (target || parent).focus();
        }
    } catch (error) {
        if (error?.name !== 'AbortError') showUiToast('加载失败，请重试', 'error');
    } finally {
        button.disabled = false;
        button.textContent = label;
    }
}
