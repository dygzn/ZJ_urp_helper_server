import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { rejectAccountMismatch } from './auth.js';
import { loadSchedule } from './schedule.js';
import { invalidateHomeCache, rejectExamSession } from './home.js';
import { showUiToast } from './ui.js';
import { currentSemesterStartValue } from './calendar.js';
const resources = pageResources('exams');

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

// A menu update belongs to the schedule, even when the exam dialog has never
// opened (or has already been closed). Both entry points share the same POST.
let examUpdate = null;
let resetExamUpdate = null;
store.subscribe((_state, key) => {
    if (['currentUsername', 'user', 'academicCacheGeneration', 'isGuestMode'].includes(key)) {
        resetExamUpdate?.();
        state.cachedExams = null;
        state.cachedScheduleExams = [];
        const modal = document.getElementById('exams-content');
        if (modal) modal.textContent = '';
        globalThis.apiClient?.cancelRequest?.('exam-list');
    }
});

function rejectChangedExamAccount(response, data, username) {
    if (rejectAccountMismatch(data, username)) return true;
    if (response.status !== 401 && !data?.requires_relogin && data?.code !== 'AUTH_EXPIRED') return false;
    rejectExamSession('登录已失效，请重新登录。');
    return true;
}

export function updateExamsData() {
    if (state.isGuestMode) return;
    if (examUpdate) return examUpdate;
    const owner = state.currentPage === 'schedule'
        ? pageResources('schedule')
        : state.currentPage === 'home'
            ? pageResources('home')
            : resources;
    const operation = owner.capture();
    if (!operation.isActive()) return;
    const generation = state.academicCacheGeneration;
    const username = state.currentUsername;
    const buttons = ['schedule-update-exams', 'update-exams-btn']
        .map(id => document.getElementById(id)).filter(Boolean);
    const labels = buttons.map(button => button.textContent);
    buttons.forEach(button => {
        button.disabled = true;
        button.textContent = '更新考试中…';
    });

    const reset = () => {
        if (resetExamUpdate !== reset) return;
        buttons.forEach((button, index) => {
            button.disabled = false;
            button.textContent = labels[index];
        });
        examUpdate = resetExamUpdate = null;
    };
    resetExamUpdate = reset;
    const isCurrent = () => resetExamUpdate === reset && operation.isActive()
        && generation === state.academicCacheGeneration && username === state.currentUsername;
    if (state.uiModalState.activeModal?.id !== 'exams-modal') showUiToast('正在更新考试安排…', 'info');
    examUpdate = (async () => {
        const response = await owner.api.request('/api/update_exams', {
            method: 'POST', timeout: 60000, headers: username ? { 'X-Account': username } : {},
        });
        const data = await response.json();
        if (!isCurrent()) return;
        if (rejectChangedExamAccount(response, data, username)) return;
        if (!data.success) throw new Error(data.message || '更新考试安排失败，请重试。');

        // The committed POST invalidates both views even if either follow-up GET fails.
        const onHome = state.currentPage === 'home';
        state.cachedExams = null;
        state.cachedScheduleExams = [];
        document.getElementById('exams-content').textContent = '正在读取最新考试安排…';
        const homeRead = invalidateHomeCache({ reload: onHome });
        if (state.currentPage === 'schedule') await loadSchedule(state.currentWeek, true);
        if (!isCurrent()) return;
        const [list, home] = await Promise.allSettled([loadExams(true, owner), homeRead]);
        if (!isCurrent()) return;
        if (list.status === 'rejected') {
            if (list.reason?.name === 'AbortError') return;
            throw new Error('考试已更新，列表读取失败。' + (list.reason?.message || '请重新打开考试安排。'));
        }
        if (!list.value) return;
        if (state.currentPage === 'schedule') await loadSchedule(state.currentWeek, true);
        if (onHome && (home.status === 'rejected' || !home.value)) {
            showUiToast('考试已更新，首页提醒读取失败，请重试。', 'error');
            return;
        }
        if (isCurrent()) {
            showUiToast('考试安排更新成功', 'success');
        }
    })().catch(error => {
        if (!isCurrent() || error.name === 'AbortError') return;
        const message = error.message || '更新考试安排失败，请重试。';
        if (state.uiModalState.activeModal?.id === 'exams-modal') {
            if (state.cachedExams?.length) displayExams(state.cachedExams);
            else document.getElementById('exams-content').textContent = message;
        }
        showUiToast(message, 'error');
    }).finally(reset);
    return examUpdate;
}

export async function loadExams(autoFetched = false, owner = resources) {
    if (state.isGuestMode) return;
    const operation = owner.capture();
    const request = owner.api.beginRequest('exam-list');
    const generation = state.academicCacheGeneration;
    const username = state.currentUsername;
    const contentDiv = document.getElementById('exams-content');
    if (!autoFetched) contentDiv.innerHTML = '<div class="loading">加载中</div>';

    try {
        const response = await operation.wait(owner.api.request('/api/exams', {
            signal: request.signal, cache: 'no-store', headers: username ? { 'X-Account': username } : {},
        }));
        const data = await operation.wait(response.json());
        if (!request.isCurrent() || generation !== state.academicCacheGeneration || username !== state.currentUsername) return;
        if (rejectChangedExamAccount(response, data, username)) return;
        if (!data.success) throw new Error(data.message || '读取考试安排失败，请重试。');

        if (data.cache_stale) {
            state.cachedExams = null;
            state.cachedScheduleExams = [];
            state.scheduleExamsStale = true;
            contentDiv.innerHTML = '<p style="text-align:center;color:var(--warning);">后台已切换学期，请点击“更新考试安排”获取本学期考试后再查看或导出。</p>';
            if (autoFetched) throw new Error('考试安排仍属于旧学期，请稍后重试。');
            return;
        }

        if (data.semester_start) {
            state.semesterStart = new Date(`${data.semester_start}T00:00:00`);
        }
        if (!Array.isArray(data.exams)) throw new Error('考试数据异常，请重试。');
        if (!data.exams.length && data.exams_status === 'unsynced') {
            if (autoFetched) throw new Error('尚未读取到新缓存，请稍后重试。');
            contentDiv.innerHTML = '<p style="text-align:center">正在从教务系统获取考试安排…</p>';
            return updateExamsData();
        }
        state.cachedExams = data.exams;
        state.cachedScheduleExams = data.exams;
        state.scheduleExamsStale = false;
        if (data.exams.length) displayExams(data.exams);
        else contentDiv.innerHTML = '<p style="text-align:center;color:var(--text-tertiary);">暂无考试安排</p>';
        return true;
    } catch (error) {
        if (error.name === 'AbortError' || username !== state.currentUsername || !request.isCurrent() || generation !== state.academicCacheGeneration) return;
        if (autoFetched) throw error;
        contentDiv.textContent = error.message || '读取考试安排失败，请重试。';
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
            const date = getCalendarDate(currentSemesterStartValue(), exam.week, exam.day);
            const dayNames = ['', '周一', '周二', '周三', '周四', '周五', '周六', '周日'];
            const dayName = dayNames[Number(exam.day)] || `星期${exam.day || '待定'}`;
            const weekText = exam.week ? `第${exam.week}周 ${dayName}` : dayName;
            const location = exam.location || [exam.campus, exam.building, exam.room].filter(Boolean).join('');
            const row = (label, value) => value
                ? `<div class="exam-info-item"><strong>${label}：</strong><span>${escapeHtml(value)}</span></div>`
                : '';
            let urgencyClass = 'exam-normal';
            let countdownHtml = '';
            if (date) {
                const today = getCalendarChinaToday();
                const diffDays = (Date.parse(`${date}T00:00:00Z`) - Date.parse(`${today}T00:00:00Z`)) / 86400000;
                if (diffDays <= 3 && diffDays >= 0) {
                    urgencyClass = 'exam-urgent';
                    countdownHtml = `<div class="exam-countdown" style="color:var(--error);">${diffDays === 0 ? '今天考试' : `${diffDays}天后考试`}</div>`;
                } else if (diffDays <= 7 && diffDays > 3) {
                    urgencyClass = 'exam-soon';
                    countdownHtml = `<div class="exam-countdown" style="color:var(--warning);">${diffDays}天后考试</div>`;
                } else if (diffDays > 7) {
                    countdownHtml = `<div class="exam-countdown" style="color:var(--accent);">${diffDays}天后考试</div>`;
                } else if (diffDays < 0) {
                    urgencyClass = 'exam-ended';
                    countdownHtml = '<div class="exam-countdown" style="color:var(--ui-subtle, var(--text-tertiary));">已结束</div>';
                }
            }

            html += `
                <div class="exam-card ${urgencyClass}">
                    <div class="exam-course">${escapeHtml(exam.course || '未命名课程')}</div>
                    <div class="exam-info">
                        ${row('日期', date ? `${date}（${weekText}）` : `学期起始日期待核对（${weekText}）`)}
                        ${row('时间', exam.time)}
                        ${row('考场', location)}
                        ${row('校区', exam.campus)}
                        ${row('教学楼', exam.building)}
                        ${row('教室', exam.room)}
                        ${row('座位号', exam.seat)}
                    </div>
                    ${countdownHtml}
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
