// 供首页同步调用的渲染函数。列表事件由反馈页挂载时绑定，随页面卸载一起清理。
export function feedbackIcon(name) {
    const sprite = document.getElementById?.('feedback-list-content')?.dataset?.icons || '/static/icons/lucide.svg';
    return `<svg class="ui-icon" aria-hidden="true"><use href="${escapeHtml(sprite)}#${name}"/></svg>`;
}

export function formatFeedbackContent(value) {
    return escapeHtml(value).replace(/\n/g, '<br>');
}

export function formatFeedbackTime(value) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
        return '';
    }
    return date.toLocaleString('zh-CN', {
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit'
    });
}

export function renderRetryState(container, message, retry) {
    if (!container) return;
    container.innerHTML = `
        <div class="ui-retry-state" role="alert">
            <p>${escapeHtml(message || '加载失败')}</p>
            <button class="btn-secondary" type="button">重新加载</button>
        </div>`;
    const retryButton = container.querySelector('.ui-retry-state button');
    if (retryButton && typeof retry === 'function') {
        retryButton.addEventListener('click', () => { void retry(); });
    }
}

export function toggleReplyBox(feedbackId, restoreFocus = true) {
    const box = document.getElementById(`reply-box-${feedbackId}`);
    if (!box) return;
    const opening = box.hidden;
    box.hidden = !opening;
    const trigger = document.getElementById(`reply-toggle-${feedbackId}`);
    if (trigger) {
        trigger.setAttribute('aria-expanded', String(opening));
        const draft = box.querySelector('textarea').value.trim();
        trigger.querySelector('span').textContent = opening ? '收起回复' : draft ? '继续回复' : '回复';
    }
    if (opening) {
        box.querySelector('textarea').focus();
        box.scrollIntoView({ block: 'nearest' });
    } else if (restoreFocus) {
        trigger?.focus();
    }
}

export function feedbackMoreButton(scope, page) {
    if (!page?.next) return '';
    const label = scope === 'mine' ? '加载更多我的反馈' : '加载更多公开讨论';
    return `<button type="button" class="btn-secondary feedback-more" data-scope="${scope}"
        data-cursor="${escapeHtml(page.next)}">${label}</button>`;
}

export function displayFeedbackList(myFeedbacks, publicFeedbacks, pages = {}) {
    const contentDiv = document.getElementById('feedback-list-content');
    const mine = Number(pages.mine?.total) || myFeedbacks.length;
    const shared = Number(pages.public?.total) || publicFeedbacks.length;
    contentDiv.innerHTML = `
        <div class="feedback-filters" role="group" aria-label="筛选反馈">
            <button type="button" data-feedback-scope="all">全部</button>
            <button type="button" data-feedback-scope="mine">我的反馈 <span class="feedback-count">${mine}</span></button>
            <button type="button" data-feedback-scope="public">公开讨论 <span class="feedback-count">${shared}</span></button>
        </div>
        ${feedbackSection('mine', '我的反馈', myFeedbacks, pages.mine)}
        ${feedbackSection('public', '公开讨论', publicFeedbacks, pages.public)}
        <div class="feedback-empty" role="status" hidden>
            ${feedbackIcon('message-square')}
            <strong></strong>
            <p></p>
        </div>`;
    filterFeedback(contentDiv, 'all');
}

// 两组共享首屏请求。仅切换可见性，保留分页位置、已展开的回复和草稿。
export function filterFeedback(list, scope) {
    for (const filter of list.querySelectorAll('[data-feedback-scope]')) {
        filter.setAttribute('aria-pressed', String(filter.dataset.feedbackScope === scope));
    }
    for (const section of list.querySelectorAll('[data-feedback-section]')) {
        section.hidden = !section.childElementCount || (scope !== 'all' && section.dataset.feedbackSection !== scope);
    }
    const empty = list.querySelector('.feedback-empty');
    empty.hidden = !!list.querySelector('[data-feedback-section]:not([hidden])');
    if (!empty.hidden) {
        const [title, hint] = {
            all: ['还没有反馈', '写下第一个问题或建议，回复会显示在这里。'],
            mine: ['你还没有提交过反馈', '提交后，公开和私密反馈都可以在这里查看。'],
            public: ['暂时没有公开讨论', '其他同学公开的反馈会显示在这里。'],
        }[scope];
        empty.querySelector('strong').textContent = title;
        empty.querySelector('p').textContent = hint;
    }
}

function feedbackSection(scope, title, rows, page) {
    return `<section aria-label="${title}" data-feedback-section="${scope}" tabindex="-1">
        ${rows.map(buildFeedbackCard).join('')}${feedbackMoreButton(scope, page)}
    </section>`;
}

export function feedbackReplyCount(data) {
    const count = Number(data.reply_count) || data.replies?.length || 0;
    return count ? `${count} 条回复` : '暂无回复';
}

export function feedbackRepliesHtml(feedbackId, data, includeEarlier = true) {
    const replies = data.replies || [];
    const offset = Math.max(0, (Number(data.reply_count) || 0) - replies.length);
    const before = Number(replies[0]?.id);
    let html = '';
    if (includeEarlier && offset && Number.isSafeInteger(feedbackId) && feedbackId > 0 && Number.isSafeInteger(before) && before > 0) {
        html += `<button type="button" class="btn-secondary feedback-more" data-thread="${feedbackId}"
            data-before="${before}">查看更早回复（${offset} 条）</button>`;
    }
    replies.forEach((reply, index) => {
        const isAdmin = reply.username === '管理员';
        const name = isAdmin ? feedbackIcon('badge-check') + '管理员' : escapeHtml(reply.username || '同学');
        html += `
            <div class="feedback-floor ${isAdmin ? 'feedback-floor-admin' : ''}" tabindex="-1"
                 data-reply-id="${Number(reply.id)}" data-position="${offset + index + 1}">
                <div class="feedback-floor-header">
                    <span class="feedback-username">${name}</span>
                    <span class="feedback-floor-num">${offset + index + 2}楼</span>
                    <span class="feedback-floor-time">${formatFeedbackTime(reply.create_time)}</span>
                </div>
                <div class="feedback-floor-content">${formatFeedbackContent(reply.content)}</div>
            </div>`;
    });
    return html;
}

export function buildFeedbackCard(fb) {
    // 内联事件只允许服务端的整数 ID，文本转义不能替代 JavaScript 上下文验证。
    const feedbackId = Number(fb.id);
    const canReply = Number.isSafeInteger(feedbackId) && feedbackId > 0;
    const createTime = formatFeedbackTime(fb.create_time);
    const isPublic = fb.visibility === 'public';
    const visibility = isPublic ? feedbackIcon('globe') + '公开' : feedbackIcon('lock-keyhole') + '私密';
    const authorName = fb.is_own ? '我' : escapeHtml(fb.username || '同学');

    let html = `
        <article class="feedback-card" data-feedback-id="${feedbackId}" tabindex="-1">
            <div class="feedback-floor">
                <div class="feedback-floor-header">
                    <span class="feedback-username">${authorName}</span>
                    <span class="feedback-floor-num">1楼</span>
                    <span class="feedback-floor-time">${createTime}</span>
                    <span class="feedback-visibility">${visibility}</span>
                </div>
                <div class="feedback-floor-content"${canReply ? ` id="feedback-text-${feedbackId}"` : ''}>${formatFeedbackContent(fb.content)}</div>
            </div>
    `;

    html += `<div class="feedback-replies">${feedbackRepliesHtml(feedbackId, fb)}</div>`;
    if (canReply) html += `
            <div class="feedback-reply-bar">
                <span class="feedback-reply-count">${feedbackReplyCount(fb)}</span>
                <button id="reply-toggle-${feedbackId}" class="btn-secondary feedback-reply-btn" type="button"
                    aria-expanded="false" aria-controls="reply-box-${feedbackId}" aria-describedby="feedback-text-${feedbackId}"
                    onclick="toggleReplyBox(${feedbackId})">
                    ${feedbackIcon('reply')}<span>回复</span>
                </button>
            </div>
            <div id="reply-box-${feedbackId}" class="feedback-reply-box" data-thread="${feedbackId}" hidden>
                <label for="reply-input-${feedbackId}">${isPublic ? '公开回复' : '私密回复'}</label>
                <textarea id="reply-input-${feedbackId}" rows="2" required placeholder="补充说明或回复这条反馈"
                    aria-describedby="reply-hint-${feedbackId} reply-status-${feedbackId}"></textarea>
                <p id="reply-status-${feedbackId}" class="feedback-form-status" role="status"></p>
                <span id="reply-hint-${feedbackId}" class="feedback-guidance">${isPublic ? '回复会显示你的学号。' : '只有你和管理员可见。'}</span>
                <button class="btn-primary" type="button" onclick="submitFeedbackReply(${feedbackId})">发送回复</button>
            </div>
    `;
    return html + '</article>';
}
