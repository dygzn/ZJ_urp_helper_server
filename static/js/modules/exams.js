import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { rememberBoundUsername } from './auth.js';
import { loadSchedule, setDetailDayAction } from './schedule.js';
import { closeUiModal, focusUiElement, openUiModal, showUiToast } from './ui.js';
import { currentSemesterStartValue } from './calendar.js';
import { readCalendarSnapshot } from './calendar-snapshot.js';
const resources = pageResources('exams');
const examPanel = pageResources('schedule-exam-list');
let examView = null;

// 课表接口已返回和 /api/exams 一致的考试字段。切换视图只读本地安排，
// “刷新显示”重新读取缓存，“更新考试”才主动向教务系统发起请求。
export function setScheduleExamVisible(visible) {
    const view = document.getElementById('schedule-exam-view');
    if (!view) return;
    view.hidden = !visible;
    if (!visible) {
        examPanel.dispose();
        return;
    }
    if (examView) return;
    const scope = examPanel.activate();
    examView = view;
    view.innerHTML = `
        <div class="schedule-exam-heading">
            <h2>本学期考试安排</h2>
            <button type="button" class="btn-secondary" data-exam-refresh>刷新显示</button>
        </div>
        <p class="schedule-exam-status" role="status" hidden></p>
        <ol class="schedule-exam-list" aria-label="本学期考试列表"></ol>`;
    const refresh = view.querySelector('[data-exam-refresh]');
    setExamBusy(!!examUpdate);
    scope.listen(refresh, 'click', () => loadExams(false, examPanel));
    scope.listen(view, 'click', event => {
        const button = event.target.closest('[data-exam-index]');
        if (!button) return;
        const exam = state.cachedScheduleExams[Number(button.dataset.examIndex)];
        if (exam && !state.scheduleExamsStale) openExamDetail(exam, button);
    });
    scope.addCleanup(store.subscribe((_, key) => {
        if (key === 'academicCacheGeneration') {
            const modal = state.uiModalState.activeModal;
            if (modal?.id === 'course-detail-modal' && state.uiModalState.returnFocus?.dataset?.examIndex != null) {
                closeUiModal(modal, { restoreFocus: false, animate: false });
            }
            view.querySelector('.schedule-exam-list').replaceChildren();
            examStatus('');
        }
        if (['cachedScheduleExams', 'scheduleExamsStale', 'semesterStart'].includes(key)) renderExamList();
    }));
    scope.addCleanup(() => {
        view.hidden = true;
        view.replaceChildren();
        examView = null;
    });
    scope.addCleanup(pageResources('schedule').addCleanup(() => scope.dispose()));
    if (state.cachedSchedule || state.scheduleExamsStale || examUpdate) {
        renderExamList();
        if (examUpdate) examStatus('正在更新考试安排…');
        return;
    }
    return loadExams(false, examPanel);
}

function examStatus(text, failed = false) {
    if (!examView) return;
    const status = examView.querySelector('.schedule-exam-status');
    status.hidden = !text;
    status.textContent = text;
    status.classList.toggle('is-error', failed);
}

// 更新和刷新期间保留旧列表供阅读，防止打开已更改的考场或座位。
function setExamBusy(busy) {
    if (!examView) return;
    examView.querySelector('[data-exam-refresh]').disabled = busy;
    examView.querySelector('.schedule-exam-list').inert = busy;
}

function examInfo(exam) {
    const semester = currentSemesterStartValue();
    const date = getCalendarDate(semester, exam.week, exam.day);
    const dayName = ['', '周一', '周二', '周三', '周四', '周五', '周六', '周日'][Number(exam.day)] || '星期待定';
    const weekText = Number(exam.week) > 0 ? `第${exam.week}周 ${dayName}` : dayName;
    const location = exam.location || [exam.campus, exam.building, exam.room].filter(Boolean).join('');
    const days = date ? (Date.parse(date) - Date.parse(getCalendarChinaToday())) / 86400000 : null;
    const countdown = days === null ? '' : days < 0 ? '已结束' : days === 0 ? '今天考试' : `${days}天后考试`;
    const dateLabel = date ? `${date}（${weekText}）`
        : `${semester ? '考试日期待定' : '学期起始日期待核对'}（${weekText}）`;
    const rows = [
        ['日期', dateLabel], ['时间', exam.time], ['考场', location], ['校区', exam.campus],
        ['教学楼', exam.building], ['教室', exam.room], ['座位号', exam.seat],
    ].filter(([, value]) => value !== null && value !== undefined && value !== '');
    return { date, dayName, weekText, location, days, countdown, rows };
}

function renderExamList() {
    if (!examView) return;
    const list = examView.querySelector('.schedule-exam-list');
    const returnIndex = state.uiModalState.returnFocus?.dataset?.examIndex;
    const exams = state.scheduleExamsStale ? [] : state.cachedScheduleExams;
    examStatus(state.scheduleExamsStale ? '已切换学期，请点击“更新考试”获取本学期安排。'
        : exams.length ? '' : '暂无考试安排');
    const items = exams.map((exam, index) => {
        const info = examInfo(exam);
        // 待定场次保留在即将考试与已结束之间，便于核实；过往考试最近的排在前面。
        const order = !info.date ? 1 : info.days < 0 ? 2 : 0;
        const time = parseCalendarExamTime(exam.time)?.start || '99:99';
        return { exam, index, info, order, stamp: (info.date || '') + time };
    });
    items.sort((a, b) => a.order - b.order || (a.order === 2 ? -1 : 1) * a.stamp.localeCompare(b.stamp));
    list.innerHTML = items.map(({ exam, index, info }) => {
        const { date, weekText, dayName, days, countdown, location } = info;
        const label = date ? `${Number(date.slice(5, 7))}月${Number(date.slice(8))}日` : '日期待定';
        const seat = String(exam.seat ?? '').trim();
        return `<li>
            <button type="button" class="schedule-exam-row${days < 0 ? ' is-past' : ''}" data-exam-index="${index}" aria-haspopup="dialog">
                <span class="schedule-exam-date">
                    <strong>${label}</strong>${escapeHtml(date ? dayName : weekText)}
                    ${countdown ? `<span>${escapeHtml(countdown)}</span>` : ''}
                </span>
                <span class="schedule-exam-info">
                    <strong>${escapeHtml(exam.course || '未命名课程')}</strong>
                    <span>${escapeHtml(exam.time || '时间待定')}</span>
                    <span>${escapeHtml(location || '考场待定')}${seat ? ` · ${escapeHtml(seat)} 号座位` : ''}</span>
                </span>
            </button>
        </li>`;
    }).join('');
    // 刷新返回时，用户可能已点开旧列表中的详情。保留关闭后的焦点目标。
    if (returnIndex != null) {
        state.uiModalState.returnFocus = list.querySelector(`[data-exam-index="${Number(returnIndex)}"]`)
            || examView.querySelector('[data-exam-refresh]');
    }
}

function openExamDetail(exam, button) {
    const { rows, date } = examInfo(exam);
    const modal = document.getElementById('course-detail-modal');
    document.getElementById('course-detail-name').textContent = exam.course || '考试详情';
    if (exam.exam_name) rows.push(['考试名', exam.exam_name]);
    document.getElementById('course-detail-body').innerHTML = rows.map(([label, value]) =>
        `<div class="course-detail-row"><span class="course-detail-label">${label}</span><span>${escapeHtml(value)}</span></div>`
    ).join('');
    if (date) setDetailDayAction(Number(exam.week), Number(exam.day));
    else setDetailDayAction();
    focusUiElement(button);
    openUiModal(modal);
    window.courseDetailTransition?.open(modal, button);
}

export function mountExams() {
    const scope = resources.activate();
    if (state.currentPage) pageResources(state.currentPage).addCleanup(() => scope.dispose());
    if (examUpdate) {
        document.getElementById('exams-content').textContent = '正在更新考试安排…';
        return examUpdate;
    }
    return loadExams();
}

export function unmountExams() { resources.dispose(); }

// 切换周、日、考试视图不能中断整个日程页持有的更新。
let examUpdate = null;

export function updateExamsData() {
    if (examUpdate) return examUpdate;
    const owner = state.currentPage === 'schedule' ? pageResources('schedule') : resources;
    const operation = owner.capture();
    if (!operation.isActive()) return;
    const generation = state.academicCacheGeneration;
    const buttons = ['schedule-update-exams', 'update-exams-btn']
        .map(id => document.getElementById(id)).filter(Boolean);
    const labels = buttons.map(button => button.querySelector?.('span') || button);
    const original = labels.map(label => label.textContent);
    buttons.forEach((button, index) => {
        button.disabled = true;
        labels[index].textContent = button.id === 'schedule-update-exams' ? '更新中…' : '更新考试中…';
    });
    setExamBusy(true);

    if (state.uiModalState.activeModal?.id !== 'exams-modal') showUiToast('正在更新考试安排…', 'info');
    examUpdate = (async () => {
        const response = await owner.api.request('/api/update_exams', { method: 'POST', timeout: 60000 });
        const data = await response.json();
        if (!operation.isActive() || generation !== state.academicCacheGeneration) return;
        if (!data.success) throw new Error(data.message || '更新考试安排失败，请重试。');

        // The POST returns raw school fields. Read the normalized list once,
        // including an empty list, without triggering another automatic update.
        const fresh = await loadExams(true, owner);
        if (!fresh || generation !== state.academicCacheGeneration) return;
        if (state.currentPage === 'schedule') await loadSchedule(state.currentWeek, true);
        if (generation === state.academicCacheGeneration && operation.isActive()) {
            showUiToast('考试安排更新成功', 'success');
        }
    })().catch(error => {
        if (error.name === 'AbortError' || generation !== state.academicCacheGeneration) return;
        const message = error.message || '更新考试安排失败，请重试。';
        examStatus(message, true);
        if (state.uiModalState.activeModal?.id === 'exams-modal') {
            if (state.cachedExams?.length) displayExams(state.cachedExams);
            else document.getElementById('exams-content').textContent = message;
        }
        showUiToast(message, 'error');
    }).finally(() => {
        buttons.forEach((button, index) => {
            button.disabled = false;
            labels[index].textContent = original[index];
        });
        setExamBusy(false);
        examUpdate = null;
    });
    return examUpdate;
}

export async function loadExams(autoFetched = false, owner = resources) {
    if (!autoFetched && examUpdate) return examUpdate;
    const operation = owner.capture();
    const request = owner.api.beginRequest('exam-list');
    let generation = state.academicCacheGeneration;
    const contentDiv = document.getElementById('exams-content');
    const inline = owner === examPanel;
    if (inline) {
        setExamBusy(true);
        examStatus('正在读取考试安排…');
    }
    else if (!autoFetched) contentDiv.innerHTML = '<div class="loading">加载中</div>';

    try {
        const data = await operation.wait(readCalendarSnapshot(owner, request, '/api/exams', autoFetched));
        if (!request.isCurrent() || generation !== state.academicCacheGeneration) return;
        if (!data.success) throw new Error(data.message || '读取考试安排失败，请重试。');

        if (data.account && data.account !== state.currentUsername) {
            state.currentUsername = data.account;
            rememberBoundUsername(state.currentUsername);
            generation = state.academicCacheGeneration;
            document.getElementById('sidebar-username').textContent = state.temporarySessionExpiresAt
                ? `${state.currentUsername} · 临时` : state.currentUsername;
        }
        if (data.cache_stale) {
            state.cachedExams = null;
            state.cachedScheduleExams = [];
            state.scheduleExamsStale = true;
            contentDiv.innerHTML = '<p style="text-align:center;color:var(--warning);">后台已切换学期，请点击“更新考试安排”获取本学期考试后再查看或导出。</p>';
            if (state.currentPage === 'schedule' && state.cachedSchedule) await loadSchedule(state.currentWeek);
            if (autoFetched) throw new Error('考试安排仍属于旧学期，请稍后重试。');
            return;
        }

        if (data.semester_start) {
            state.semesterStart = new Date(`${data.semester_start}T00:00:00`);
        }
        if (!Array.isArray(data.exams)) throw new Error('考试数据异常，请重试。');
        if (autoFetched && !data.exams.length && data.empty_verified === false) {
            throw new Error('未能确认最新考试安排，请重试。');
        }
        // 旧服务没有标志时，仍按本页的首次读取规则兜底。
        const knownEmpty = data.empty_verified === true
            || (data.empty_verified === undefined && state.cachedExams?.length === 0);
        if (!data.exams.length && !autoFetched && !inline && !knownEmpty) {
            contentDiv.innerHTML = '<p style="text-align:center">正在从教务系统获取考试安排…</p>';
            return updateExamsData();
        }
        state.cachedExams = data.exams;
        state.cachedScheduleExams = data.exams;
        state.scheduleExamsStale = false;
        if (data.exams.length) displayExams(data.exams);
        else contentDiv.innerHTML = '<p style="text-align:center;color:var(--text-tertiary);">暂无考试安排</p>';
        if (inline && state.cachedSchedule) await loadSchedule(state.currentWeek);
        return true;
    } catch (error) {
        if (error.name === 'AbortError' || !request.isCurrent() || generation !== state.academicCacheGeneration) return;
        if (autoFetched) throw error;
        const message = error.message || '读取考试安排失败，请重试。';
        if (inline) examStatus(message, true);
        else contentDiv.textContent = message;
    } finally {
        if (inline && request.isCurrent() && !examUpdate) setExamBusy(false);
    }
}

export function displayExams(exams) {
    const contentDiv = document.getElementById('exams-content');
    const examGroups = new Map();
    exams.forEach(exam => {
        const examName = exam.exam_name || '其他考试';
        if (!examGroups.has(examName)) examGroups.set(examName, []);
        examGroups.get(examName).push(exam);
    });
    let html = '';
    examGroups.forEach((examList, examName) => {
        html += `
            <div class="exam-group">
                <div class="exam-group-title">${escapeHtml(examName)}</div>
                <div class="exam-group-content">
        `;
        examList.forEach(exam => {
            const { days, countdown, rows } = examInfo(exam);
            const urgencyClass = days === null || days > 7 ? 'exam-normal'
                : days < 0 ? 'exam-ended' : days <= 3 ? 'exam-urgent' : 'exam-soon';
            const tone = { 'exam-normal': 'accent', 'exam-ended': 'muted', 'exam-urgent': 'danger', 'exam-soon': 'warning' }[urgencyClass];
            html += `
                <div class="exam-card ${urgencyClass}">
                    <div class="exam-course">${escapeHtml(exam.course || '未命名课程')}</div>
                    <div class="exam-info">
                        ${rows.map(([label, value]) =>
                            `<div class="exam-info-item"><strong>${label}：</strong><span>${escapeHtml(value)}</span></div>`
                        ).join('')}
                    </div>
                    ${countdown ? `<div class="exam-countdown" style="color:var(--ui-${tone});">${countdown}</div>` : ''}
                </div>
            `;
        });

        html += `
                </div>
            </div>
        `;
    });

    contentDiv.innerHTML = html;
}
