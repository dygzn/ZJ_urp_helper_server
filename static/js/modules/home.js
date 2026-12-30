import { buildHomeAgenda, getBeijingDiffDays } from './home-agenda.js?v=3';
import { chinaDateTime } from './schedule-time.js';
import { pageResources } from './lifecycle.js';
import { state, store, watchBoundAccount } from './store.js';
import { getDeviceId } from './auth.js';
import { updateScheduleTimeline } from './schedule.js';
const resources = pageResources('home');
const memberPreviewResources = pageResources('home-member-preview');
let homeAccountWatcherInstalled = false;
let memberPreviewUsername = null;
let memberPreviewVersion = 0;

export function mountHome() {
    if (!homeAccountWatcherInstalled) {
        // The account card remains available after leaving home.
        store.subscribe((_state, key) => {
            const changed = key === 'currentUsername'
                || (key === 'user' && state.currentUsername !== state.academicCacheUsername);
            if (changed || (key === 'isGuestMode' && state.isGuestMode)) {
                // 别的页面也可能发现换号，隐藏的首页不能保留旧账号的安排。
                homeRequest?.controller.abort();
                homeRequest = null;
                clearHomeReminder();
                clearHomeStatus();
                document.getElementById('urgent-content').innerHTML = '';
                setHomeRefreshing(false);
            }
            if (changed || key === 'isGuestMode') loadHomeMemberPreview();
            // 会员页加载期间会短暂置空状态，同账号保留已确认的结果，换号时单独清空。
            if (key === 'currentMemberStatus' && state.currentMemberStatus) {
                memberPreviewVersion++;
                applyMemberPreviewUi(state.currentMemberStatus);
            }
        });
        homeAccountWatcherInstalled = true;
    }
    loadHomeMemberPreview();
    // 考试弹窗能在不离开首页时发现换号。等账号缓存切换完成再重读一次。
    resources.addCleanup(watchBoundAccount(loadUrgentEvent));
    resources.listen(document, 'visibilitychange', () => {
        if (document.visibilityState !== 'visible') return;
        // 回到前台时另一台设备可能刚改过计划。跨日或换室已触发的请求会自动合并。
        syncHomeClock();
        loadUrgentEvent();
    });
    return loadUrgentEvent();
}

export function unmountHome() {
    resources.dispose();
    homeRequest = homeSnapshot = null;
    syncHomeClock = () => {};
    setHomeRefreshing(false);
    state.countdownTimer = state.nextCountdownTimer = null;
}

export function homeIcon(name) {
    return `<svg class="home-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><use href="#home-icon-${name}"/></svg>`;
}

function renderHomeDate(eventData = {}) {
    const today = document.getElementById('home-today-date');
    if (!today) return;
    const date = getCalendarChinaToday();
    today.dateTime = date;
    const label = new Date(`${date}T00:00:00Z`).toLocaleDateString('zh-CN', {
        timeZone: 'UTC', month: 'long', day: 'numeric', weekday: 'long',
    }).replace(/日(?=星期)/, '日 ');
    const week = eventData.current_week;
    const weekLabel = Number.isInteger(week) && week > 0 ? `第 ${week} 周`
        : week === 0 ? '未开学' : week === null ? '周次未设置' : '';
    today.textContent = weekLabel ? `${label} · ${weekLabel}` : label;
}

export function renderHomeState(kind, message, stale = false, hasLaterExams = false) {
    const states = {
        empty: {
            title: hasLaterExams && !stale ? '今明两天暂无安排' : '暂无后续安排',
            message: stale ? '请先更新本学期课表。' : hasLaterExams
                ? '更晚的课程请查看完整课表。未来两周的考试见「近期考试」。'
                : '今明两天暂未查到课程。其他日期可在日程表查看。',
            icon: 'calendar', action: "openHomeShortcut('schedule')", button: stale ? '去更新课表' : '查看课表',
        },
        guest: { title: '登录后查看你的安排', message: '课程、考试和自习安排会显示在这里。', icon: 'calendar', action: 'showLoginModal()', button: '登录教务账号' },
        error: { title: '安排暂时未能读取', message: '请检查网络后重试。', icon: 'warning', action: 'refreshUrgentEvent()', button: '重试' },
    };
    const state = states[kind];
    return `<div class="home-state home-state-${kind}"${kind === 'error' ? ' role="alert"' : ''}>
        <span class="home-state-icon">${homeIcon(state.icon)}</span>
        <div><strong>${state.title}</strong><p>${escapeHtml(message || state.message)}</p>
        <button class="${kind === 'guest' ? 'btn-primary' : 'btn-secondary'}" type="button" onclick="${state.action}">${state.button}</button></div>
    </div>`;
}

export function formatHomeCourseClock(course,includeStartDate=true) {
    const start=chinaDateTime(course.start_at),end=chinaDateTime(course.end_at);
    if(!start || !end || start.slice(0,10)===end.slice(0,10))return course.time_range || course.time || '';
    const date=value=>`${start.slice(0,4)!==end.slice(0,4)?value.slice(0,4)+'年':''}${Number(value.slice(5,7))}月${Number(value.slice(8,10))}日`;
    return `${includeStartDate?date(start)+' ':''}${start.slice(11)} 至 ${date(end)} ${end.slice(11)}`;
}

function formatRelativeDayBadge(diffDays) {
    if (!Number.isInteger(diffDays) || diffDays < 0) return '';
    if (diffDays === 0) return '今天';
    if (diffDays === 1) return '明天';
    if (diffDays === 2) return '后天';
    return `${diffDays}天后`;
}

function homeDateLabel(date, today) {
    const value = new Date(date + 'T00:00:00Z');
    if (Number.isNaN(value.getTime())) return date;
    const year = date.slice(0, 4) === today.slice(0, 4) ? '' : date.slice(0, 4) + '年';
    return `${year}${value.getUTCMonth() + 1}月${value.getUTCDate()}日 周${'日一二三四五六'[value.getUTCDay()]}`;
}

function examPriority(days) {
    return days === 0 ? ' exam-today' : days === 1 ? ' exam-tomorrow' : '';
}

function courseProgress(course) {
    const minutes = (Date.parse(course.end_at) - Date.parse(course.start_at)) / 60000;
    if (!(minutes > 0) || !Number.isFinite(course.remaining)) return '';
    return `<progress id="home-course-progress" aria-label="${course.type === 'study' ? '自习进度' : course.type === 'exam' ? '考试进度' : '本节课进度'}" max="${minutes}" value="${Math.max(0, minutes - course.remaining)}"></progress>`;
}

function updateHomeProgress(left) {
    const bar = document.getElementById('home-course-progress');
    if (bar) bar.value = Math.max(0, bar.max - left);
}

function renderHomeExams(exams = []) {
    const section = document.getElementById('home-exams');
    const list = document.getElementById('home-exams-list');
    if (!section || !list) return;

    const todayStr = getCalendarChinaToday();
    section.hidden = exams.length === 0;
    list.innerHTML = exams.map(exam => {
        const date = exam.date;
        const clock = [exam.start, exam.end].filter(Boolean).join('-') || '时间待定';
        const days = getBeijingDiffDays(date, todayStr);
        const dayBadge = formatRelativeDayBadge(days);
        const seatHtml = exam.seat ? `<span class="home-exam-seat">座位号 ${escapeHtml(exam.seat)}</span>` : '';
        return `<li class="home-agenda-item home-exam-item${examPriority(days)}">
            <time><strong>${escapeHtml(homeDateLabel(date, todayStr))}</strong>${escapeHtml(clock)}</time>
            <div><strong>${escapeHtml(exam.title)}</strong><span class="home-agenda-location">${escapeHtml(exam.location || '地点待确认')}${seatHtml}</span></div>
            ${dayBadge ? `<span class="home-exam-days">${escapeHtml(dayBadge)}</span>` : ''}
        </li>`;
    }).join('');
}

let homeRequest = null;
let homeSnapshot = null;
let syncHomeClock = () => {};

function setHomeRefreshing(busy) {
    const button = document.querySelector?.('#page-home .refresh-btn');
    if (!button) return;
    const label = busy ? '刷新中' : '刷新提醒';
    button.setAttribute('aria-busy', String(busy));
    button.setAttribute('aria-disabled', String(busy));
    button.setAttribute('aria-label', label);
    const text = button.querySelector('span');
    if (text) text.textContent = label;
}

function clearHomeReminder() {
    homeSnapshot = null;
    syncHomeClock = () => {};
    if (state.countdownTimer) resources.clearInterval(state.countdownTimer);
    state.countdownTimer = null;
    renderHomeDate();
    renderHomeExams();
    const source = document.getElementById('home-source');
    if (source) { source.hidden = true; source.textContent = ''; }
}

function clearHomeStatus() {
    const status = document.getElementById('home-refresh-status');
    if (status) { status.hidden = true; status.textContent = ''; }
    return status;
}

export async function loadUrgentEvent() {
    const operation = resources.capture();
    const generation = state.academicCacheGeneration;
    const username = state.currentUsername;
    const day = getCalendarChinaToday();
    // Never retain another account's reminders or yesterday's relative times.
    const matches = entry => entry && entry.generation === generation && entry.username === username
        && entry.day === day && !state.isGuestMode;
    if (matches(homeRequest)) return;
    const contentDiv = document.getElementById('urgent-content');
    const status = clearHomeStatus();
    const retain = matches(homeSnapshot);
    if (!retain) clearHomeReminder();
    if (state.isGuestMode) {
        homeRequest = null;
        setHomeRefreshing(false);
        contentDiv.innerHTML = renderHomeState('guest');
        return;
    }

    const deadline = new AbortController();
    const request = { generation, username, day, controller: deadline };
    homeRequest = request;
    const isCurrent = () => homeRequest === request && generation === state.academicCacheGeneration
        && username === state.currentUsername && !state.isGuestMode;
    const reportError = message => {
        if (!matches(homeSnapshot)) {
            clearHomeReminder();
            contentDiv.innerHTML = renderHomeState('error', message);
        } else if (status) {
            status.textContent = '刷新失败，当前显示上次读取的安排。' + message;
            status.hidden = false;
        }
    };
    setHomeRefreshing(true);
    if (!retain) contentDiv.innerHTML = '<div class="home-events-loading" role="status" aria-label="正在读取课程、考试和自习安排"><span></span><span></span><p>正在读取安排…</p></div>';

    // 首页只读本地缓存。页面作用域的 fetch 会把同一个取消信号保留到正文读取结束。
    const timer = operation.setTimeout(() => deadline.abort(), 10000);
    try {
        const response = await operation.fetch('/api/urgent_event', {
            signal: deadline.signal,
            headers: { 'X-Device-ID': getDeviceId() },
        });
        const data = await response.json();
        if (!isCurrent()) return;
        if (day !== getCalendarChinaToday()) return loadUrgentEvent();

        if (data.success && data.event) {
            updateScheduleTimeline(data.event.is_freshman);
            displayUrgentEvent(data.event);
            homeSnapshot = request;
            if (status && data.event.study_unavailable) {
                status.textContent = '自习安排暂时无法读取，请稍后刷新提醒。';
                status.hidden = false;
            } else if (status && data.event.study_exams_unverified) {
                status.textContent = '已保存的自习尚未核对最新考试，请先更新考试安排。';
                status.hidden = false;
            } else if (status && data.event.study_unchecked) {
                status.textContent = '尚无本学期课表，无法核对自习与课程是否冲突。请前往日程表更新课表。';
                status.hidden = false;
            }
            const staleParts = [];
            if (data.event.schedule_cache_stale) staleParts.push('更新课程表');
            if (data.event.exams_cache_stale) staleParts.push('更新考试安排');
            if (data.event.semester_start_invalid) staleParts.push('联系管理员校正学期起始日期');
            if (staleParts.length) {
                const notice = document.createElement('p');
                notice.className = 'calendar-cache-notice';
                notice.textContent = data.event.semester_start_invalid
                    ? '后台学期起始日期无效，请联系管理员校正后再查看或导出日程。'
                    : `后台已切换学期，请到对应页面${staleParts.join('、')}后查看日程。`;
                contentDiv.prepend(notice);
            }
        } else if (data.success) {
            clearHomeReminder();
            updateScheduleTimeline(data.is_freshman);
            contentDiv.innerHTML = renderHomeState('empty');
        } else {
            reportError(data.message || '查询失败，请重试。');
        }
    } catch (error) {
        if (error?.name === 'AbortError' && !deadline.signal.aborted) return;
        if (!operation.isActive() || !isCurrent()) return;
        if (day !== getCalendarChinaToday()) return loadUrgentEvent();
        if (!deadline.signal.aborted) console.error('加载紧急事件失败:', error);
        reportError('请检查网络后重试。');
    } finally {
        operation.clearTimeout(timer);
        if (homeRequest === request) {
            homeRequest = null;
            setHomeRefreshing(false);
        }
    }
}

export function formatMinutes(minutes) {
    if (minutes >= 60) {
        const h = Math.floor(minutes / 60);
        const m = minutes % 60;
        return m > 0 ? `${h}小时${m}分钟` : `${h}小时`;
    }
    return `${minutes} 分钟`;
}

function renderHomeSource(data, hasPlan) {
    const source = document.getElementById('home-source');
    if (!source) return;
    const today = getCalendarChinaToday();
    const stamp = value => {
        if (!value) return '暂无更新记录';
        const date = value.slice(0, 10);
        const label = date === today ? '今天' : homeDateLabel(date, today).split(' ')[0];
        return `${label} ${value.slice(11, 16)} 更新`;
    };
    const schedule = data.schedule_cache_stale ? '需更新' : stamp(data.schedule_cached_at);
    const exams = data.exams_cache_stale ? '需更新' : stamp(data.exams_cached_at);
    const summary = schedule === exams ? `课表与考试 ${schedule}` : `课表 ${schedule} · 考试 ${exams}`;
    source.hidden = false;
    source.innerHTML = `<span>${escapeHtml(summary)}</span>
        <div>${hasPlan ? `<button type="button" onclick="openHomeShortcut('schedule')">${data.schedule_cache_stale ? '去更新课表' : '查看课表'}</button>` : ''}
        ${document.getElementById('home-exams')?.hidden ? `<button type="button" onclick="openHomeShortcut('exams')">${data.exams_cache_stale ? '去更新考试' : '全部考试'}</button>` : ''}</div>`;
}

function homePlanStatus(item, plan) {
    const live = item.status === 'current';
    if (!live && item !== plan.next) return '';
    const exam = item.type === 'exam', study = item.type === 'study';
    let label, clock = '';
    if (live) {
        label = exam ? '正在考试' : study ? '正在自习' : '正在上课';
        if (item === plan.current && Number.isFinite(item.remaining)) {
            const action = plan.transfer ? '换教室' : exam ? '考试结束' : study ? '结束自习' : '下课';
            clock = `<span class="home-plan-countdown">${homeIcon('clock')}<span id="current-remaining">${item.remaining} 分钟</span>后${action}</span>`;
        }
    } else {
        label = exam ? '下一场考试' : plan.transfer ? '下一间教室' : study ? '下一段自习' : '下一节课';
        if (!plan.transfer && item.date === plan.today && Number.isFinite(item.countdown)) {
            const action = exam ? '考试' : study ? '自习' : '上课';
            clock = `<span class="home-plan-countdown${item.countdown <= 10 ? ' is-urgent' : ''}">${homeIcon('clock')}<span id="next-remaining">${formatMinutes(item.countdown)}</span>后${action}</span>`;
        }
    }
    return `<div class="home-plan-status"><span>${label}</span>${clock}</div>`;
}

function homePlanRow(item, plan) {
    const exam = item.type === 'exam';
    const current = item === plan.current;
    const spotlight = current || (!plan.current && item === plan.next);
    const title = exam && !item.title.endsWith('考试') ? item.title + '考试' : item.title;
    const seat = item.seat ? `<span class="home-plan-seat"> · ${escapeHtml(item.seat)} 号座位</span>` : '';
    const days = getBeijingDiffDays(item.date, plan.today);
    const dateLabel = !exam && days >= 0 && days <= 2 ? formatRelativeDayBadge(days) : homeDateLabel(item.date, plan.today);
    const crossDay = item.endDate !== item.date;
    const clock = crossDay ? formatHomeCourseClock(item) : [item.start, item.end].filter(Boolean).join('-');
    const clockLabel = crossDay ? clock : dateLabel + ' ' + clock;
    return `<li class="home-plan-row${spotlight ? ' is-focus' : ''}${exam ? examPriority(days) : ''}" data-kind="${item.type}">
        ${homePlanStatus(item, plan)}
        <div class="home-plan-entry">
            <div class="home-plan-time" role="group" aria-label="${escapeHtml(clockLabel)}">
                <strong>${escapeHtml(item.start || '待定')}</strong>
                ${item.end ? `<span>${escapeHtml(item.end)}</span>` : ''}
            </div>
            <div class="home-plan-info">
                <strong>${escapeHtml(title)}</strong>
                <span>${spotlight ? homeIcon('pin') : ''}${escapeHtml(item.location || '地点待确认')}${seat}</span>
                ${crossDay ? `<small>${escapeHtml(clock)}</small>` : ''}
            </div>
        </div>
        ${current ? courseProgress(item) : ''}
    </li>`;
}

function renderHomePlan(plan, stale, expanded) {
    const { rows, today, completed } = plan;
    if (!rows.length && !completed.length) return renderHomeState('empty', '', stale, plan.exams.length > 0);
    const groups = new Map();
    for (const item of rows) {
        const date = item.status === 'current' ? today : item.date;
        if (!groups.has(date)) groups.set(date, []);
        groups.get(date).push(item);
    }
    let html = '';
    if (!groups.has(today)) {
        html += `<p class="home-plan-rest">${completed.length ? '今天的安排已结束' : '今天暂无后续安排'}</p>`;
    }
    for (const [date, items] of groups) {
        const name = date === today ? '今日日程' : formatRelativeDayBadge(getBeijingDiffDays(date, today)) + ' · ' + homeDateLabel(date, today);
        if (date !== today) html += `<h3 class="home-plan-date">${escapeHtml(name)}</h3>`;
        html += `<ol class="home-plan-list" aria-label="${escapeHtml(name)}">${items.map(item => homePlanRow(item, plan)).join('')}</ol>`;
    }
    if (completed.length) {
        html += `<details class="home-plan-history"${expanded ? ' open' : ''}>
            <summary>今天已结束的安排（${completed.length}）</summary>
            <ol class="home-plan-list">${completed.map(item => homePlanRow(item, plan)).join('')}</ol>
        </details>`;
    }
    return `<div class="event-card home-day-plan">${html}</div>`;
}

export function displayUrgentEvent(eventData) {
    const contentDiv = document.getElementById('urgent-content');
    const todayStr = getCalendarChinaToday();
    const plan = buildHomeAgenda(eventData, todayStr);
    const {current, next} = plan;
    const history = contentDiv.querySelector?.('.home-plan-history');
    const restoreSummary = history && history.contains(document.activeElement);
    renderHomeDate(eventData);
    renderHomeExams(plan.exams);
    renderHomeSource(eventData, plan.rows.length || plan.completed.length);
    contentDiv.innerHTML = renderHomePlan(plan, eventData.schedule_cache_stale, history?.open);
    if (restoreSummary) contentDiv.querySelector('.home-plan-history summary')?.focus({preventScroll:true});

    if (state.countdownTimer) resources.clearInterval(state.countdownTimer);
    // 以真实起止时刻为准。保留对只返回相对分钟数的旧数据的支持。
    const received = Date.now();
    const at = (instant, minutes) => Date.parse(instant) || (Number.isFinite(minutes) ? received + minutes * 60000 : null);
    const currentEnd = current && at(current.end_at, current.remaining);
    const nextStart = next?.date === todayStr ? at(next.start_at, next.countdown) : null;
    const boundary = Math.min(...[nextStart, ...plan.live.map(item => at(item.end_at, item.remaining))].filter(Number.isFinite));
    syncHomeClock = () => {
        const now = Date.now();
        if (todayStr !== getCalendarChinaToday() || now >= boundary) {
            resources.clearInterval(state.countdownTimer);
            state.countdownTimer = null;
            syncHomeClock = () => {};
            // 过期内容不能作为下一次请求的失败回退。
            homeRequest = homeSnapshot = null;
            loadUrgentEvent();
            return;
        }
        const currentLabel = document.getElementById('current-remaining');
        if (currentEnd && currentLabel) {
            const left = Math.ceil((currentEnd - now) / 60000);
            currentLabel.textContent = `${left} 分钟`;
            updateHomeProgress(left);
        }
        const el = document.getElementById('next-remaining');
        if (nextStart && el) {
            const left = Math.ceil((nextStart - now) / 60000);
            el.textContent = formatMinutes(left);
            el.closest('.home-plan-countdown')?.classList.toggle('is-urgent', left <= 10);
        }
    };
    state.countdownTimer = resources.setInterval(syncHomeClock, 30000);
}

export function applyMemberPreviewUi(memberData) {
    const isGuest = Boolean(state.isGuestMode || !state.currentUsername);
    const active = Boolean(!isGuest && memberData?.is_member);
    const expired = Boolean(!isGuest && !active && memberData?.is_expired && memberData?.expire_time);
    const typeMap = { basic: '基础会员', advanced: '支持版' };
    const typeName = typeMap[memberData?.member_type] || '会员';
    const expireDate = memberData?.expire_time ? String(memberData.expire_time).slice(0, 10) : '';

    const banner = document.getElementById('home-member-banner');
    const title = document.getElementById('home-member-title');
    const expiry = document.getElementById('home-member-expiry');
    const desc = document.getElementById('home-member-desc');
    const cta = document.getElementById('home-member-cta');
    const proGroup = document.querySelector('.home-pro-group');
    const morePage = document.getElementById('page-more');

    if (banner) banner.classList.toggle('is-active-member', active);
    if (proGroup) proGroup.classList.toggle('is-member-unlocked', active);
    const unlocked = document.getElementById('tools-unlocked');
    if (unlocked) unlocked.hidden = !active;
    if (morePage) morePage.classList.toggle('is-member-unlocked', active);

    document.querySelectorAll('.home-feature-badge').forEach(badge => {
        badge.textContent = active ? '已解锁' : '会员';
    });

    if (expiry) {
        const activeExpiry = active ? expireDate : '';
        expiry.hidden = !activeExpiry;
        expiry.dateTime = activeExpiry;
        expiry.textContent = activeExpiry ? `有效期至 ${activeExpiry}` : '';
    }

    if (title && desc && cta) {
        title.dataset.defaultCopy ??= title.textContent;
        desc.dataset.defaultCopy ??= desc.textContent;
        desc.textContent = active ? '邀请同学首次付费可获得返佣' : desc.dataset.defaultCopy;
        if (active) {
            title.textContent = `${typeName}生效中`;
            cta.textContent = '续费 / 返佣';
        } else if (expired) {
            title.textContent = `会员已于 ${expireDate} 到期`;
            cta.textContent = '立即续费';
        } else {
            title.textContent = title.dataset.defaultCopy;
            cta.textContent = '开通会员';
        }
        cta.classList.toggle('btn-primary', !active);
        cta.classList.toggle('btn-secondary', active);
    }

    const moreMember = document.getElementById('more-account-member');
    const moreExpiry = document.getElementById('more-member-expiry');
    const stripTitle = document.getElementById('more-member-strip-title');
    const stripDesc = document.getElementById('more-member-strip-desc');
    const memberInfo = document.getElementById('more-member-info');
    const memberDetail = document.getElementById('more-member-detail');
    const known = !isGuest && typeof memberData?.is_member === 'boolean';
    const level = !known ? '会员权益' : memberData.invalid_expiry ? '有效期待核对'
        : active ? typeName : expired ? '会员已到期' : '普通用户';
    if (moreMember) {
        moreMember.hidden = isGuest;
        moreMember.textContent = level;
    }
    if (moreExpiry) {
        moreExpiry.textContent = active ? (expireDate ? `${expireDate} 到期` : '') : '3 元 / 180 天';
    }
    if (stripTitle) {
        stripTitle.textContent = active ? '续费与邀请' : expired ? '续费会员' : known ? '会员权益' : '查看权益';
    }
    if (stripDesc) {
        stripDesc.dataset.defaultCopy ??= stripDesc.textContent;
        stripDesc.textContent = active ? '续费顺延有效期，邀请同学享返现' : stripDesc.dataset.defaultCopy;
    }
    if (memberInfo && memberDetail) {
        memberInfo.hidden = !known;
        memberDetail.textContent = known ? (active && expireDate ? `${level} · ${expireDate} 到期` : level) : '';
    }
}

export async function loadHomeMemberPreview() {
    const operation = memberPreviewResources.activate();
    const version = memberPreviewVersion;
    const username = state.isGuestMode ? null : state.currentUsername;
    if (memberPreviewUsername !== username) {
        memberPreviewUsername = username;
        state.currentMemberStatus = null;
        applyMemberPreviewUi(null);
    }
    if (!username) return;

    // Binding updates the account and cache generation in the same turn.
    await Promise.resolve();
    if (!operation.isActive()) return;
    const generation = state.academicCacheGeneration;
    try {
        const response = await operation.fetch('/api/member/status', {
            headers: { 'X-Device-ID': getDeviceId() },
        });
        if (!response.ok) return;
        const payload = await response.json();
        if (generation !== state.academicCacheGeneration || version !== memberPreviewVersion
            || state.isGuestMode || username !== state.currentUsername) return;
        if (payload?.success && payload.data) {
            state.currentMemberStatus = payload.data;
        }
    } catch {
        // 会员预览暂不可用时保留当前显示。
    }
}

export function refreshUrgentEvent() {
    if (homeRequest) return;
    loadHomeMemberPreview();
    return loadUrgentEvent();
}
