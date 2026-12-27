import { pageResources } from './lifecycle.js';
import { getNoticeDismissal, noticeFingerprint, setNoticeDismissal } from './notices.js';
import { closeUiModal, focusUiElement, openUiModal } from './ui.js';
import { state, store } from './store.js';
import { openHomeShortcut } from './router.js';
import { buildGradeTrend, gradeTermKey, gradeTrendDetail, matchGradeSemester } from './grade-trend.js';
import { openGradeAlertsModal, mountGradeAlerts, resetGradeAlertsForAccountSwitch, unmountGradeAlerts } from './grade-alerts.js';
const resources = pageResources('grades');
let retryGradeSection = null;
let lastMainGradeRetry = null;
let lastPickerGradeRetry = null;

function gradeNoticeKey() {
    return 'urp_grade_free_notice:' + noticeFingerprint(String(state.currentUsername));
}

export function syncGradesHolidayNotice() {
    const notice = document.getElementById('grades-holiday-notice');
    if (!notice) return;
    const member = state.currentMemberStatus;
    const show = !state.isGuestMode && state.currentUsername
        && gradeView.memberCheckedFor === state.currentUsername
        && member?.is_member === false && member.grades_require_member === false && !member.invalid_expiry
        && gradeView.noticeTerm && !gradeView.memberRequired
        && getNoticeDismissal(gradeNoticeKey()) !== gradeView.noticeTerm;
    const status = document.getElementById('grades-free-status');
    if (status) status.textContent = show
        ? (member.is_expired ? '会员已到期，当前仍可免费查分。' : '当前可免费查分。') : '';
    notice.hidden = !show;
}

async function refreshGradesMemberStatus() {
    const notice = document.getElementById('grades-holiday-notice');
    if (!notice || state.isGuestMode || !state.currentUsername) {
        syncGradesHolidayNotice();
        return;
    }
    const username = state.currentUsername;
    const generation = state.academicCacheGeneration;
    const request = resources.api.beginRequest('grades-member-status');
    try {
        const response = await resources.api.request('/api/member/status', {
            signal: request.signal,
            timeout: 10000,
        });
        const payload = await response.json();
        if (!request.isCurrent() || generation !== state.academicCacheGeneration
            || state.isGuestMode || username !== state.currentUsername) {
            return;
        }
        if (response.ok && payload?.success && payload.data) {
            gradeView.memberCheckedFor = username;
            state.currentMemberStatus = payload.data;
        }
    } catch (error) {
        if (error?.name !== 'AbortError') {
            syncGradesHolidayNotice();
        }
    }
}

// 仅保留本次页面内的选择。离页或换号后，不能把上一账号的成绩带入新视图。
function newGradesView() {
    return {
        query: 'summary', term: '', latest: '', trendTerm: '', terms: [],
        noticeTerm: '', memberCheckedFor: null, memberRequired: false,
        examTerm: null, exam: null, sort: 0, pending: null,
        gpa: null, failed: null, makeup: null, record: null, summaryGate: '',
    };
}
let gradeView = newGradesView();

function resetGradesView() {
    gradeView = newGradesView();
    syncGradesHolidayNotice();
    state._examSessions = null;
    state.gradesReturnFocus = null;
    retryGradeSection = lastMainGradeRetry = lastPickerGradeRetry = null;
    for (const id of ['grades-content', 'semester-picker-list', 'exam-picker-body', 'grade-record-body']) {
        const node = document.getElementById(id);
        if (node) node.innerHTML = '';
    }
    for (const id of ['grades-kpi-gpa', 'grades-kpi-credits', 'grades-kpi-count', 'grades-kpi-failed', 'grades-makeup-status',
        'grades-kpi-semester', 'grades-result-title', 'grades-gpa-note']) {
        const node = document.getElementById(id);
        if (node) node.textContent = '';
    }
    for (const id of ['grades-overview', 'grades-links', 'grades-risk']) {
        const node = document.getElementById(id);
        if (node) node.hidden = true;
    }
    for (const id of ['semester-picker-modal', 'exam-picker-modal', 'grade-record-modal']) {
        closeUiModal(document.getElementById(id), { restoreFocus: false });
    }
}

function cancelGradeQueries() {
    for (const name of ['grades', 'grades-picker', 'grades-member-status', 'grade-record']) resources.api.cancelRequest(name);
}

// 切页会主动终止请求。事件代理中的异步处理与内联操作使用同样的取消规则。
function gradesClickHandler(handler) {
    return async event => {
        try {
            await handler(event);
        } catch (error) {
            if (error?.name !== 'AbortError') throw error;
        }
    };
}

export function mountGrades() {
    resources.addCleanup(store.subscribe((_, key) => {
        if (['currentMemberStatus', 'currentUsername', 'user', 'isGuestMode'].includes(key)) syncGradesHolidayNotice();
        if (key !== 'academicCacheGeneration') return;
        cancelGradeQueries();
        resetGradeAlertsForAccountSwitch();
        resetGradesView();
    }));
    mountGradeAlerts();
    resources.listen(document.getElementById('page-grades'), 'click', gradesClickHandler(handleGradesClick));
    resources.listen(document.getElementById('grade-record-body'), 'click', gradesClickHandler(handleRecordClick));
    return gradesLoadDashboard();
}

export function unmountGrades() {
    unmountGradeAlerts();
    resources.dispose();
    cancelGradeQueries();
    resetGradesView();
}

function switchGradesTerm(preferred = '') {
    const term = gradeView.term;
    if (preferred && preferred !== term) {
        const known = matchGradeSemester(preferred, gradeView.terms);
        if (known) return gradesPickSemester(known);
        if (!gradeView.terms.length && matchGradeSemester(preferred, [gradeView.latest])) return gradesPickSemester(gradeView.latest);
        return gradesShowSemesterPicker(preferred);
    }
    return gradesLoadDashboard(term === gradeView.latest ? '' : term, true);
}

export function gradesBackToMenu({ restoreFocus = true } = {}) {
    const trigger = state.gradesReturnFocus;
    state.gradesReturnFocus = null;
    const loading = switchGradesTerm();
    if (restoreFocus) focusUiElement(trigger && trigger.isConnected !== false ? trigger : document.getElementById('grades-one-click'));
    return loading;
}

function handleGradesClick(event) {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.id === 'grades-notice-dismiss') {
        if (!gradeView.noticeTerm || !state.currentUsername) return;
        setNoticeDismissal(gradeNoticeKey(), gradeView.noticeTerm);
        syncGradesHolidayNotice();
        focusUiElement(document.getElementById('grades-one-click'));
        return;
    }
    const { gradeQuery, gpaTerm, gpaCourses } = button.dataset;
    if (gpaTerm !== undefined) {
        const plot = button.closest('.grade-trend');
        if (!plot || !gradeView.gpa?.success) return;
        plot.outerHTML = buildGradeTrend(gradeView.gpa.gpa, gpaTerm);
        const selected = document.querySelector('#grades-content .grade-trend-courses');
        gradeView.trendTerm = selected?.dataset.gpaCourses || gpaTerm;
        if (gradeView.examTerm && !matchGradeSemester(gradeView.trendTerm, [gradeView.examTerm.text])) {
            gradeView.examTerm = null;
            gradeView.exam = null;
        }
        focusUiElement(document.querySelector('#grades-content .grade-trend-term[aria-pressed="true"]'));
    } else if (gpaCourses) {
        focusUiElement(document.getElementById('grades-one-click'));
        return switchGradesTerm(gpaCourses);
    } else if (button.classList.contains('gw-sort')) {
        cycleGradesSort(button);
    } else if (button.id === 'grades-term-quick') {
        focusUiElement(button);
        return gradeView.query === 'exam' ? gradesShowExamPicker() : gradesShowSemesterPicker();
    } else if (button.id === 'grades-reload') {
        return lastMainGradeRetry?.();
    } else if (button.id === 'grades-alert-link') {
        focusUiElement(button);
        openGradeAlertsModal();
    } else if (button.id === 'grades-gpa-details' || gradeQuery === 'gpa') {
        if (gradeView.query !== 'gpa') {
            if (gradeView.query === 'exam' && gradeView.exam) gradeView.trendTerm = gradeView.examTerm.text;
            focusUiElement(document.getElementById('grades-gpa-quick'));
            return gradesLoadGpa();
        }
    } else if (gradeQuery === 'exam') {
        if (gradeView.query !== 'exam') return openExamView();
    } else if (gradeQuery === 'summary') {
        if (gradeView.query === 'exam' && gradeView.exam) return switchGradesTerm(gradeView.examTerm.text);
        if (gradeView.query === 'gpa') {
            const selected = document.querySelector('.grade-trend-courses');
            return switchGradesTerm(selected?.dataset.gpaCourses);
        }
        if (!['summary', 'semester'].includes(gradeView.query)) return switchGradesTerm();
    } else if (gradeQuery === 'failed' || gradeQuery === 'makeup') {
        focusUiElement(button);
        return openGradeRecords(gradeQuery);
    } else if (gradeQuery === 'current') {
        focusUiElement(button);
        return gradesShowCurrentSemester();
    } else if (button.classList.contains('gw-session')) {
        focusUiElement(button);
        return gradesShowExamPicker(button.dataset.term);
    }
}

function gradeTermCaption(term) {
    return String(term || '选择学期').replace(/[（(]两学期[）)]$/, '')
        .replace(/^(\d{4})-(\d{4})学年(春|秋)(学期)?$/, '$1–$2 学年 · $3季');
}

function setGradeTermCaption(term) {
    const node = document.getElementById('grades-kpi-semester');
    if (node) node.textContent = gradeTermCaption(term);
    document.getElementById('grades-term-quick')?.setAttribute?.('aria-label', term ? '切换学期，' + term : '选择学期');
}

function setGradeBusy(busy) {
    const button = document.getElementById('grades-reload');
    if (!button) return;
    button.disabled = busy;
    button.setAttribute?.('aria-busy', String(busy));
    const text = button.querySelector?.('span');
    if (text) text.textContent = busy ? '查询中…' : '重新查询';
}

export function gradesSelectQuery(query) {
    const tab = query === 'exam' || query === 'gpa' ? query : 'summary';
    document.querySelectorAll?.('.gw-nav [data-grade-query]').forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.gradeQuery === tab));
    });
    const primary = !['current', 'failed'].includes(query);
    const flags = {
        'grades-tools': !primary,
        'grades-term-quick': tab === 'gpa',
        'grades-gpa-scope': tab !== 'gpa',
        'grades-links': !primary || tab === 'gpa',
        'grades-makeup-button': false,
        'grades-risk': true,
        'grades-alert-link': true,
        'grades-result-header': primary,
        'grades-overview': true,
    };
    for (const [id,hidden] of Object.entries(flags)) {
        const node = document.getElementById(id);
        if (node) node.hidden = hidden;
    }
    const current = document.querySelector?.('.gw-links [data-grade-query="current"]');
    if (current) current.hidden = tab === 'exam';
    const picker = document.getElementById('grades-term-quick');
    if (picker) picker.disabled = false;
    setGradeTermCaption(tab === 'exam' ? gradeView.examTerm?.text : gradeView.term);
    setMakeupLabel(gradeView.makeup);
}

export function gradesShowResult(title, kind) {
    retryGradeSection = null;
    const query = kind || (title === '一键查本学期成绩' ? 'summary'
        : title === '学分绩点' ? 'gpa'
        : title === '本学期成绩' ? 'current'
        : title === '不及格成绩' ? 'failed'
        : title.startsWith('及格成绩（') ? 'semester' : 'exam');
    if (query !== 'summary' && gradeView.query !== query) state.gradesReturnFocus = document.activeElement;
    gradeView.query = query;
    gradeView.noticeTerm = '';
    syncGradesHolidayNotice();
    gradeView.sort = 0;
    gradeView.pending = null;
    gradesSelectQuery(query);
    const heading = document.getElementById('grades-result-title');
    heading.textContent = title;
    const back = document.getElementById('grades-result-back');
    if (back) {
        back.hidden = query === 'summary';
        if (query === 'current' || query === 'failed') focusUiElement(back);
    }
    const pageTitle = document.getElementById('grades-page-title');
    if (pageTitle) pageTitle.hidden = false;
    const result = document.getElementById('grades-result');
    result.style.display = '';
    const description = document.getElementById('grades-result-description');
    if (description) description.textContent = query === 'current'
        ? '教务系统单独开放的本学期查询，发布时间可能与学期成绩不同。'
        : '覆盖全部学期，曾不及格表示后来已通过。';
    document.getElementById('grades-content').innerHTML = '<div class="loading" role="status">加载中</div>';
    setGradeBusy(true);
}

function gradeSemesterKey(row, index = 0) {
    const cnTerms = { '一': 1, '二': 2, '三': 3, '四': 4 };
    const text = String(row?.['学年学期'] || '');
    const years = Array.from(text.matchAll(/(?:19|20)\d{2}/g), match => Number(match[0]));
    const year = years.length ? Math.max(...years) : -1;
    const termMatch = text.match(/第\s*([一二三四\d]+)\s*学期/) || text.match(/\d{4}-\d{4}-([1-4])(?:-|$)/);
    const rawTerm = termMatch?.[1] || '';
    const term = /^\d+$/.test(rawTerm) ? Number(rawTerm)
        : cnTerms[rawTerm] || (/[下春]/.test(text) ? 2 : /[上秋]/.test(text) ? 1 : 0);
    return [year, term, index];
}

export function gradesCurrentSemesterGpa(gpa = {}, semester = '') {
    const details = Array.isArray(gpa['学期绩点明细'])
        ? gpa['学期绩点明细']
        : Array.isArray(gpa.semester_details) ? gpa.semester_details : [];
    if (semester) {
        const matched = gradeTrendDetail(gpa, semester);
        return matched?.['学分绩点'] ?? matched?.['平均学分绩点'] ?? null;
    }
    const latest = details.reduce((selected, row, index) => {
        if (!row || typeof row !== 'object') return selected;
        if (!selected) return { row, key: gradeSemesterKey(row, index) };
        const key = gradeSemesterKey(row, index);
        for (let part = 0; part < key.length; part++) {
            if (key[part] === selected.key[part]) continue;
            return key[part] > selected.key[part] ? { row, key } : selected;
        }
        return selected;
    }, null)?.row || {};
    return latest['学分绩点'] ?? latest['平均学分绩点'] ?? gpa['学分绩点'] ?? null;
}

export function gradesTotalCredits(grades = []) {
    const total = grades.reduce((sum, grade) => {
        const credit = Number.parseFloat(grade?.credit);
        return Number.isFinite(credit) ? sum + credit : sum;
    }, 0);
    return Math.round(total * 100) / 100;
}

function requiresEvaluation(result) {
    return result?.code === 'EVALUATION_REQUIRED';
}

function hasEvaluationBlock(result) {
    return requiresEvaluation(result) || Boolean(result?.errors?.some?.(requiresEvaluation));
}

function hasPublishedOrPendingMakeupRows(data) {
    return Boolean(
        data?.latest_published?.results?.length
        || data?.latest_session?.pending_results?.length
    );
}

export function gradesBuildEvaluationNotice({ blocked = [], retryScope = 'main', spacing = false } = {}) {
    const partial = Array.isArray(blocked) && blocked.length > 0;
    const title = partial ? '部分成绩需完成教学评估后查看' : '教学评估尚未完成';
    const targetText = partial ? escapeHtml(blocked.join('和')) : '成绩';
    const scope = ['picker','record'].includes(retryScope) ? retryScope : 'main';
    return `
        <div class="grade-eval-notice${spacing ? ' is-inline' : ''}" role="status">
            <strong class="grade-eval-notice-title">${title}</strong>
            <p class="grade-eval-notice-desc">教务系统要求完成本学期教学评估后才能查看${targetText}。可前往本站“教学评估”一键评教，或在学校教务系统完成后重新查询。</p>
            <div class="grade-eval-notice-actions">
                <button class="btn-primary" type="button" onclick="gradesGoToEvaluation()">前往教学评估</button>
                <button class="btn-secondary" type="button" onclick="gradesRetryEvaluationBlockedQuery('${scope}')">重新查询</button>
            </div>
        </div>
    `.trim();
}

export function gradesGoToEvaluation() {
    cancelGradeQueries();
    for (const id of ['semester-picker-modal', 'exam-picker-modal', 'grade-record-modal']) {
        closeUiModal(document.getElementById(id), { restoreFocus: false });
    }
    if (typeof openHomeShortcut === 'function') {
        openHomeShortcut('evaluation');
        return;
    }
    globalThis.window?.openHomeShortcut?.('evaluation');
}

export function gradesRetryEvaluationBlockedQuery(scope = 'main') {
    if (scope === 'record') return reloadGradeRecords();
    if (scope === 'picker' && typeof lastPickerGradeRetry === 'function') {
        return lastPickerGradeRetry();
    }
    const retry = typeof lastMainGradeRetry === 'function' ? lastMainGradeRetry : gradesLoadDashboard;
    return retry();
}

export function gradesRetrySection(section) {
    return retryGradeSection?.(section);
}

const RETRY_LABELS = {
    summary: '重新查询成绩概览',
    failed: '重新查询未通过记录',
    gpa: '重新查询学分绩点',
    makeup: '重新查询补考成绩',
};

function gradeStatus(message, scope, failed = false) {
    const action = ['main','picker','record'].includes(scope)
        ? `gradesRetryEvaluationBlockedQuery('${scope}')` : `gradesRetrySection('${scope}')`;
    const label = RETRY_LABELS[scope] || '重新查询';
    return `<div class="grade-query-status${failed ? ' is-error' : ''}" role="status">
        <span>${escapeHtml(message)}</span>
        <button type="button" class="btn-secondary" data-retry-scope="${escapeHtml(scope)}" aria-label="${escapeHtml(label)}" onclick="${action}">重新查询</button>
    </div>`;
}

function gradeHistoryNotice(data, label, scope = 'main') {
    if (!data?.success || !data.stale || hasEvaluationBlock(data)) return '';
    const time = String(data.cached_at || '').match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/);
    const saved = time ? `，保存于 ${time[1]} ${time[2]}（北京时间）` : '，保存时间未知';
    return gradeStatus(`${label}暂时无法获取，显示历史数据${saved}。`, scope);
}

function gradeFailure(data, scope = 'main') {
    return hasEvaluationBlock(data)
        ? gradesBuildEvaluationNotice({ retryScope: scope })
        : gradeStatus(data?.message || '查询失败，请稍后重试。', scope, true);
}

async function fetchGradeData(url, signal, timeout = 35000) {
    try {
        const response = await resources.api.request(url, { signal, timeout });
        const data = await response.json();
        if (data?.require_member && !signal.aborted) {
            // 本次查分实际受限时，迟到的会员状态不能把免费提示重新打开。
            gradeView.memberRequired = true;
            syncGradesHolidayNotice();
        }
        if (requiresEvaluation(data) || (data?.stale && hasEvaluationBlock(data))) {
            return { success: false, code: 'EVALUATION_REQUIRED' };
        }
        return data || { success: false };
    } catch (error) {
        if (error?.name === 'AbortError') throw error;
        return { success: false, message: error?.message || '查询失败' };
    }
}

function dashboardGpaStatus(data) {
    if (hasEvaluationBlock(data)) return '';
    return data?.success === false
        ? gradeStatus(`学分绩点查询失败。${data.message || ''}`, 'gpa', true)
        : gradeHistoryNotice(data, '学分绩点', 'gpa');
}

function setMakeupLabel(data) {
    const label = document.getElementById('grades-makeup-status');
    if (!label) return;
    const latest = data?.latest_session;
    const status = {pending:'待发布', published:'已发布', no_results:'暂无成绩', partial:'部分场次', error:'查询失败'};
    const term = gradeTermKey(latest?.label || latest?.period);
    const [year, season] = term.split(':');
    const caption = /^\d{4}$/.test(year) && ['1', '2'].includes(season)
        ? season === '1' ? year + ' 秋' : (Number(year) + 1) + ' 春'
        : gradeTermCaption(latest?.label || latest?.period || '最新场次');
    label.textContent = !data ? (gradeView.query === 'exam' ? '查看记录' : '查询中')
        : hasEvaluationBlock(data) ? '需评教' : !data.success ? '查询失败'
        : data.stale ? '历史数据'
        : latest ? [caption, status[latest.status] || '查看记录'].join(' · ')
        : '暂无场次';
}

function updateFailedCount(data) {
    const value = document.getElementById('grades-kpi-failed');
    if (!value) return;
    const count = data?.success && Array.isArray(data.current) ? data.current.length : null;
    value.textContent = count == null ? '查看记录' : String(count);
    const label = value.parentElement;
    label?.classList?.toggle('has-failures', count > 0);
    label?.classList?.toggle('gw-attention', count > 0);
    if (label) {
        label.replaceChildren(data?.stale ? '历史记录 ' : count ? '尚有 ' : '', value, count == null ? '' : ' 门');
    }
}

function failedResult(summary) {
    return summary?.failed ? {
        success: true, fromSummary: true, stale: summary.stale, cached_at: summary.cached_at,
        current: summary.failed.current || [], past: summary.failed.past || [],
    } : null;
}

export function renderGradesDashboard(summaryData, gpaData, makeupData, failed = failedResult(summaryData)) {
    const grades = Array.isArray(summaryData?.passed) ? summaryData.passed : [];
    const semester = summaryData?.semester || '';
    const gpa = semester ? gradesCurrentSemesterGpa(gpaData?.gpa || {}, semester) : null;
    const hasCredits = grades.length && grades.every(grade => String(grade.credit ?? '').trim()
        && Number.isFinite(Number(grade.credit)));
    const overview = document.getElementById('grades-overview');
    if (overview) overview.hidden = false;
    setGradeTermCaption(semester);
    setMakeupLabel(makeupData);
    updateFailedCount(failed);
    const values = {
        'grades-kpi-gpa': gpa == null || gpa === '' ? '-' : String(gpa),
        'grades-kpi-credits': hasCredits ? String(gradesTotalCredits(grades)) : '-',
        'grades-kpi-count': String(grades.length),
    };
    for (const [id,value] of Object.entries(values)) {
        const node = document.getElementById(id);
        if (node) node.textContent = value;
    }
    const note = document.getElementById('grades-gpa-note');
    if (note) {
        note.textContent = gpaData?.success === false ? '未能获取'
            : !gpaData ? '查询中' : gpa == null || gpa === '' ? '暂无明细' : '';
        note.hidden = !note.textContent;
    }
    const blocked = [];
    if (hasEvaluationBlock(gpaData)) blocked.push('学分绩点');
    if (hasEvaluationBlock(makeupData)) blocked.push('补考成绩');
    if (hasEvaluationBlock(failed)) blocked.push('未通过记录');
    const notice = blocked.length ? gradesBuildEvaluationNotice({blocked,spacing:true}) : '';
    const makeupStatus = hasEvaluationBlock(makeupData) ? ''
        : !makeupData?.success ? gradesBuildMakeupSummary(makeupData || null)
        : gradeHistoryNotice(makeupData,'补考成绩','makeup')
            + (makeupData.errors?.length ? gradeStatus('部分补考场次查询失败，结果可能不完整。','makeup',true) : '');
    const failedStatus = failed?.fromSummary || hasEvaluationBlock(failed) ? ''
        : failed?.success === false ? gradeStatus(failed.message || '未通过记录读取失败。','failed',true)
        : gradeHistoryNotice(failed,'未通过记录','failed');
    const content = document.getElementById('grades-content');
    const keepSortFocus = document.activeElement?.classList?.contains('gw-sort') && content.contains(document.activeElement);
    content.innerHTML = notice
        + gradeHistoryNotice(summaryData, gradeView.query === 'semester' ? '及格成绩' : '及格成绩和不及格记录', 'summary')
        + dashboardGpaStatus(gpaData) + failedStatus + gradesBuildLatestSummary(summaryData) + makeupStatus;
    if (keepSortFocus) focusUiElement(content.querySelector('.gw-sort'));
}

export async function gradesLoadDashboard(semester = '', reuseAuxiliary = false) {
    lastMainGradeRetry = () => gradesLoadDashboard(semester);
    gradeView.term = semester;
    gradeView.trendTerm = semester;
    const operation = resources.capture();
    const request = resources.api.beginRequest('grades');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    gradesShowResult(semester ? '及格成绩（' + semester + '）' : '一键查本学期成绩', semester ? 'semester' : 'summary');
    if (!isCurrent()) return;
    if (!semester && !reuseAuxiliary) {
        // 新一轮查分成功可能是因为用户刚开通了会员。等本轮状态确认后再判断是否免费。
        gradeView.memberCheckedFor = null;
        gradeView.memberRequired = false;
        void refreshGradesMemberStatus();
    }
    const paths = {
        summary: semester ? 'by_semester?semester=' + encodeURIComponent(semester) : 'latest_summary',
        gpa: 'gpa', makeup: 'latest_makeup', failed: 'failed',
    };
    const results = {};
    const pending = gradeView.pending = {};
    for (const section of Object.keys(paths)) {
        const previous = gradeView[section];
        results[section] = reuseAuxiliary && section !== 'summary' && previous?.success && !previous.stale
            && !hasEvaluationBlock(previous) ? previous : null;
        pending[section] = !results[section];
    }
    // 最新学期已携带全部学期的未通过记录。指定学期及单项重试使用独立查询。
    if (!semester) {
        results.failed = null;
        pending.failed = false;
    }
    const render = () => {
        // 主查询仍在验证评教状态时，不提前展示历史补考、绩点，也不误报非加载项为查询中。
        const { summary } = results;
        gradeView.summaryGate = !summary ? 'pending' : hasEvaluationBlock(summary) ? 'blocked' : '';
        for (const section of ['gpa', 'makeup', 'failed']) {
            const value = results[section];
            gradeView[section] = gradeView.summaryGate && value?.stale ? null : value;
        }
        const { gpa, makeup } = gradeView;
        const busy = Object.values(pending).some(Boolean);
        setGradeBusy(busy);
        // 只在最新学期结果完整时提示。历史记录、评教限制和错误信息优先。
        const complete = !semester && !busy && summary?.success && !Object.values(results).some(
            item => item && (!item.success || item.stale || item.errors?.length || hasEvaluationBlock(item))
        );
        gradeView.noticeTerm = complete ? gradeTermKey(summary.semester) : '';
        syncGradesHolidayNotice();
        const makeupButton = document.getElementById('grades-makeup-button');
        if (makeupButton) makeupButton.hidden = !!gradeView.summaryGate;
        const risk = document.getElementById('grades-risk');
        if (risk) risk.hidden = !!gradeView.summaryGate;
        setMakeupLabel(makeup);
        if (summary?.success) {
            renderGradesDashboard(summary, gpa, makeup, gradeView.failed);
            return;
        }
        document.getElementById('grades-overview').hidden = true;
        updateFailedCount(gradeView.failed);
        const content = document.getElementById('grades-content');
        if (hasEvaluationBlock(summary)) {
            content.innerHTML = gradesBuildEvaluationNotice()
                + (makeup?.success && !makeup.stale && hasPublishedOrPendingMakeupRows(makeup)
                    ? gradesBuildMakeupSummary(makeup) : '');
            return;
        }
        const blocked = [];
        if (hasEvaluationBlock(gpa)) blocked.push('学分绩点');
        if (hasEvaluationBlock(makeup)) blocked.push('补考成绩');
        const gpaPendingNotice = summary && pending.gpa
            ? '<div class="grade-query-status" role="status"><span>正在重新查询学分绩点…</span></div>' : '';
        const makeupBlock = !makeup && !pending.makeup ? '' : gradesBuildMakeupSummary(makeup);
        content.innerHTML = (summary
            ? gradeStatus(`成绩概览查询失败。${summary.message || ''}`, 'summary', true)
            : '<div class="loading" role="status">正在查询最新学期成绩…</div>')
            + (blocked.length ? gradesBuildEvaluationNotice({ blocked }) : '')
            + (gpaPendingNotice || dashboardGpaStatus(gpa))
            + (summary && gpa?.success ? buildGpaResult(gpa.gpa || {}) : '')
            + makeupBlock;
    };
    const load = async section => {
        pending[section] = true;
        const data = await fetchGradeData('/api/grades/' + paths[section], request.signal,
            section === 'makeup' ? 45000 : 35000);
        if (!isCurrent()) return;
        pending[section] = false;
        if (section === 'summary') {
            if (data.success) {
                gradeView.term = semester || data.semester || '';
                gradeView.trendTerm = gradeView.term;
                if (!semester) {
                    gradeView.latest = gradeView.term;
                    results.failed = failedResult(data);
                }
            }
            results.summary = semester && data.success
                ? { ...data, passed: data.grades || [], semester } : data;
        } else {
            results[section] = data;
        }
        render();
        if (gradeView.record?.kind === section) drawGradeRecords();
    };
    retryGradeSection = async section => {
        if (!isCurrent() || !Object.hasOwn(paths, section) || pending[section]) return;
        const content = document.getElementById('grades-content');
        const hadFocusInside = Boolean(content?.contains?.(document.activeElement));
        results[section] = null;
        if (section === 'summary' && !semester) results.failed = null;
        pending[section] = true;
        render();
        await operation.wait(load(section));
        if (!isCurrent() || !hadFocusInside) return;
        const active = document.activeElement;
        if (active && active !== document.body && active !== document.documentElement) return;
        const nextBtn = content?.querySelector?.(`[data-retry-scope="${section}"]`);
        focusUiElement(nextBtn || document.getElementById('grades-page-title'));
    };
    render();
    try {
        await operation.wait(Promise.all(Object.keys(paths).filter(section => pending[section]).map(load)));
    } catch (error) {
        if (error?.name !== 'AbortError' && isCurrent()) throw error;
    }
}

export function gradesChangeView(value) {
    if (value === 'failed') return gradesLoadFailed();
    return gradesLoadDashboard();
}

export function gradesScoreClass(scoreValue) {
    if (String(scoreValue).trim() === '优秀') return 'score-high';
    const score = parseFloat(scoreValue);
    if (isNaN(score)) return 'score-medium';
    if (score >= 90) return 'score-high';
    if (score < 60) return 'score-low';
    return 'score-medium';
}

// 数字按分数比较，文字评价与待发布分别保持原序。点击第三次恢复教务顺序。
function gradeOrder(a, b, direction) {
    if (!direction) return a.index - b.index;
    const category = value => !value ? 2 : Number.isFinite(Number(value)) ? 0 : 1;
    const kind = category(a.score);
    return kind - category(b.score) || (kind ? 0 : (Number(a.score) - Number(b.score)) * direction)
        || a.index - b.index;
}

function sortAttributes(direction) {
    if (direction < 0) return ['descending', '按分数从低到高排序'];
    if (direction > 0) return ['ascending', '恢复教务顺序'];
    return ['none', '按分数从高到低排序'];
}

function cycleGradesSort(button) {
    const table = button.closest('table');
    const body = table.tBodies[0];
    const direction = gradeView.sort = gradeView.sort === 0 ? -1 : gradeView.sort === -1 ? 1 : 0;
    const items = Array.from(body.rows, row => ({
        row, index: Number(row.dataset.index), score: row.dataset.score,
    }));
    const [order, label] = sortAttributes(direction);
    items.sort((a, b) => gradeOrder(a, b, direction));
    body.replaceChildren(...items.map(item => item.row));
    button.closest('th').setAttribute('aria-sort', order);
    button.setAttribute('aria-label', label);
}

export function gradesBuildSimpleTable(grades, heading = '课程名称') {
    const hasCredit = grades.some(grade => String(grade.credit ?? '').trim());
    const [order, label] = sortAttributes(gradeView.sort);
    const items = grades.map((grade, index) => ({grade, index, score:String(grade.score ?? '').trim()}));
    if (gradeView.sort) items.sort((a, b) => gradeOrder(a, b, gradeView.sort));
    const rows = items.map(({grade, index, score}) => {
        const scoreClass = score ? gradesScoreClass(score) : 'gw-wait';
        return `<tr data-index="${index}" data-score="${escapeHtml(score)}"><td>${escapeHtml(grade.course || '-')}</td>${hasCredit ? `<td>${escapeHtml(grade.credit ?? '-')}</td>` : ''}<td class="${scoreClass}">${escapeHtml(score || '暂未发布')}</td></tr>`;
    }).join('');
    return `<div class="gw-box"><table class="grades-table grades-course-table gw-table"><thead><tr>
        <th scope="col">${escapeHtml(heading)}</th>${hasCredit ? '<th scope="col">学分</th>' : ''}
        <th scope="col" aria-sort="${order}">
            <button class="gw-sort" type="button" aria-label="${label}">成绩
                <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                    <path class="gw-sort-up" d="m4.5 6 3.5-3.5L11.5 6"/>
                    <path class="gw-sort-down" d="m4.5 10 3.5 3.5 3.5-3.5"/>
                </svg>
            </button>
        </th>
    </tr></thead><tbody>${rows}</tbody></table></div>`;
}

export function gradesFormatExamTime(value) {
    const s = String(value || '').trim();
    return s.length === 8 ? `${s.slice(0,4)}-${s.slice(4,6)}-${s.slice(6,8)}` : (s || '-');
}

export function gradesBuildFailedTable(list, resolved = false) {
    let html = '<table class="grades-table grades-failed-table"><thead><tr><th>课程名称</th><th>学分</th><th>成绩</th><th>考试时间</th></tr></thead><tbody>';
    list.forEach(g => {
        html += `<tr><td>${escapeHtml(g.course || '-')}</td><td>${escapeHtml(g.credit ?? '-')}</td><td class="${resolved ? 'score-medium' : 'score-low'}">${escapeHtml(g.score ?? '-')}</td><td>${escapeHtml(gradesFormatExamTime(g.exam_time))}</td></tr>`;
    });
    return html + '</tbody></table>';
}

export function gradesBuildLatestSummary(data = {}) {
    const passed = Array.isArray(data.passed) ? data.passed : [];
    return passed.length ? gradesBuildSimpleTable(passed, '已通过课程')
        : '<p class="grade-summary-empty">该学期暂无已通过课程，可按考试场次查看出分情况。</p>';
}

function buildFailedRecords(data) {
    const current = data.current || [];
    const past = data.past || [];
    let html = '';
    if (current.length) html += `<section class="failed-section"><h3 class="failed-section-title failed-current">尚未通过 ${current.length} 门</h3>${gradesBuildFailedTable(current)}</section>`;
    if (past.length) html += `<section class="failed-section"><h3 class="failed-section-title failed-past">曾不及格，现已通过 ${past.length} 门</h3>${gradesBuildFailedTable(past,true)}</section>`;
    return html || '<p class="grade-summary-empty">全部学期暂无不及格记录。</p>';
}

export function releaseGradeRecords() {
    resources.api.cancelRequest('grade-record');
    gradeView.record = null;
}

export function gradesCloseRecords() {
    closeUiModal(document.getElementById('grade-record-modal'));
}

function drawGradeRecords() {
    const record = gradeView.record;
    if (!record) return;
    const body = document.getElementById('grade-record-body');
    const failed = record.kind === 'failed';
    const data = gradeView[record.kind];
    const label = failed ? '未通过记录' : '补考成绩';
    document.getElementById('grade-record-title').textContent = label;
    const back = record.fromFailed
        ? '<button type="button" class="in-page-back" data-record-action="failed">← 返回未通过记录</button>' : '';
    let html = '';
    if (record.pending || !data) {
        html = '<p class="loading" role="status">正在查询' + label + '…</p>';
    } else if (!data.success || requiresEvaluation(data)) {
        html = gradeFailure(data, 'record');
    } else if (failed) {
        html = gradeHistoryNotice(data, label, 'record') + '<p class="page-section-desc">全部学期</p>'
            + buildFailedRecords(data)
            + '<button type="button" class="btn-secondary" data-record-action="makeup">查看补考成绩</button>';
    } else {
        if (hasEvaluationBlock(data)) html += gradesBuildEvaluationNotice({retryScope:'record'});
        html += gradesBuildMakeupSummary(data, 'record') +
            '<button type="button" class="btn-secondary" data-record-action="sessions">按考试场次查分</button>';
    }
    const reload = data?.success && !record.pending && !data.stale && !data.errors?.length
        ? '<button class="btn-secondary" type="button" data-record-action="reload">重新查询</button>' : '';
    body.innerHTML = back + html + reload;
}

function openGradeRecords(kind, fromFailed = false) {
    const modal = document.getElementById('grade-record-modal');
    const alreadyOpen = gradeView.record !== null;
    resources.api.cancelRequest('grade-record');
    gradeView.record = {kind, fromFailed, pending:false};
    drawGradeRecords();
    if (!alreadyOpen) openUiModal(modal);
    else focusUiElement(modal.querySelector('.in-page-back, .gw-record-head button'));
    document.getElementById('grade-record-body').scrollTop = 0;
    if (!gradeView[kind] && !gradeView.pending?.[kind]) return reloadGradeRecords();
}

async function reloadGradeRecords() {
    const record = gradeView.record;
    if (!record || record.pending || gradeView.pending?.[record.kind]) return;
    focusUiElement(document.querySelector?.('.gw-record-head button'));
    if (gradeView.pending && Object.hasOwn(gradeView.pending, record.kind)) {
        // 页内和弹窗同时展示的查询共用请求，重试只更新对应的数据块。
        const work = gradesRetrySection(record.kind);
        drawGradeRecords();
        return work;
    }
    const request = resources.api.beginRequest('grade-record');
    const generation = state.academicCacheGeneration;
    record.pending = true;
    drawGradeRecords();
    const failed = record.kind === 'failed';
    try {
        const data = await fetchGradeData(failed ? '/api/grades/failed' : '/api/grades/latest_makeup', request.signal, failed ? 35000 : 45000);
        if (!request.isCurrent() || generation !== state.academicCacheGeneration || gradeView.record !== record) return;
        const result = data.stale && gradeView.summaryGate
            ? gradeView.summaryGate === 'blocked' ? {success:false, code:'EVALUATION_REQUIRED'}
                : {success:false, message:'未能确认成绩状态，请重新查询。'}
            : data;
        gradeView[record.kind] = result;
        if (failed) updateFailedCount(result);
        else setMakeupLabel(result);
        record.pending = false;
        drawGradeRecords();
    } catch (error) {
        if (error.name !== 'AbortError') throw error;
    }
}

function handleRecordClick(event) {
    const action = event.target.closest('[data-record-action]')?.dataset.recordAction;
    if (action === 'reload') return reloadGradeRecords();
    if (action === 'failed' || action === 'makeup') return openGradeRecords(action, action === 'makeup');
    if (action === 'sessions') {
        gradesCloseRecords();
        focusUiElement(document.getElementById('grades-exam-tab'));
        return openExamView({search:'补考'});
    }
}

export function gradesBuildMakeupSummary(data = {}, retry = 'makeup') {
    // 评估限制在概览中统一说明，仅在确有已查到补考记录时保留列表。
    if (requiresEvaluation(data) || (hasEvaluationBlock(data) && !hasPublishedOrPendingMakeupRows(data))) return '';
    if (data === null) {
        return '<section class="makeup-summary"><h3>补考成绩</h3><p class="loading" role="status">正在查询补考场次与成绩…</p></section>';
    }
    if (!data?.success) {
        return `<section class="makeup-summary"><h3>补考成绩</h3>${gradeStatus(`补考成绩暂时无法查询。${data?.message || ''}`, retry, true)}</section>`;
    }
    const latest = data.latest_session;
    const published = data.latest_published;
    let html = '<section class="makeup-summary"><h3>补考成绩</h3>' + gradeHistoryNotice(data, '补考成绩', retry);
    if (!latest) {
        return html + '<p class="grade-summary-empty">暂未发现补考场次。</p></section>';
    }
    const label = escapeHtml(latest.label || '最新学期');
    const status = latest.status === 'error' ? `${label}补考查询失败，请稍后重试`
        : latest.status === 'partial' ? `${label}补考仅查询到部分场次`
        : latest.status === 'published'
        ? `${label}补考已查询到成绩`
        : latest.status === 'pending'
            ? `${label}补考成绩暂未发布`
            : `${label}补考暂无成绩`;
    html += `<p class="makeup-status">${status}</p>`;
    if (latest.pending_count) html += `<p class="grade-summary-empty">${Number(latest.pending_count) || 0} 条课程成绩暂未发布。</p>`;
    if (Array.isArray(latest.pending_results) && latest.pending_results.length) {
        html += gradesBuildMakeupTable(latest.pending_results);
    }
    if (data.errors?.length && !hasEvaluationBlock(data)) {
        html += gradeStatus('部分场次查询失败，结果可能不完整。', retry, true);
    }
    if (data.truncated) html += '<p class="grade-summary-empty">已查询最近部分补考学期，更早记录请按考试场次手动查询。</p>';
    if (!published || !Array.isArray(published.results) || !published.results.length) {
        return html + '<p class="grade-summary-empty">可按考试场次查询其他学期或校区。</p></section>';
    }
    html += '<div class="makeup-published-heading"><h4>最近一次已发布的补考成绩</h4>';
    html += `<span>${escapeHtml(published.label || '')}</span></div>`;
    return html + gradesBuildMakeupTable(published.results) + '</section>';
}

export function gradesBuildMakeupTable(results) {
    let html = '<div class="grades-table-wrap"><table class="grades-table makeup-results-table"><thead><tr><th>课程名称</th><th>学分</th><th>成绩</th><th>考试场次</th></tr></thead><tbody>';
    results.forEach(row => {
        const sessions = Array.isArray(row.sessions) ? row.sessions.join('、') : '';
        const score = row.score === '' || row.score == null ? '暂未发布' : row.score;
        html += `<tr><td>${escapeHtml(row.course || '-')}</td><td>${escapeHtml(row.credit ?? '-')}</td><td class="${gradesScoreClass(row.score)}">${escapeHtml(score)}</td><td>${escapeHtml(sessions || '-')}</td></tr>`;
    });
    return html + '</tbody></table></div>';
}

export async function gradesLoadLatestSummary() {
    return gradesLoadDashboard();
}

async function showGradeQuery(title, url, retry, buildResult, kind) {
    lastMainGradeRetry = retry;
    const operation = resources.capture();
    const request = resources.api.beginRequest('grades');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    gradesShowResult(title, kind);
    if (!isCurrent()) return;
    try {
        const data = await operation.wait(fetchGradeData(url, request.signal));
        if (!isCurrent()) return;
        const content = document.getElementById('grades-content');
        if (kind === 'gpa') gradeView.gpa = data;
        const session = kind === 'exam' ? examSessionButton() : '';
        if (!data.success) {
            if (kind === 'current' && /未打开|未开放/.test(data.message || '') && !hasEvaluationBlock(data)) {
                content.innerHTML = '<div class="grade-query-empty" role="status"><strong>本学期成绩查询未开放</strong><p>仍可查看学期成绩，也可按考试场次查询。</p><button type="button" class="btn-secondary" onclick="gradesShowExamPicker()">按考试场次查询</button></div>';
            } else {
                content.innerHTML = session + gradeFailure(data);
            }
            return;
        }
        content.innerHTML = session + gradeHistoryNotice(data, title) + buildResult(data);
    } catch (error) {
        if (error?.name === 'AbortError' || !isCurrent()) return;
        document.getElementById('grades-content').innerHTML = gradeFailure(error);
    } finally {
        if (isCurrent()) setGradeBusy(false);
    }
}

export function gradesShowCurrentSemester() {
    return showGradeQuery('本学期成绩', '/api/grades/current', gradesShowCurrentSemester,
        data => data.grades?.length ? buildGradeResult(data.grades) : '<p class="grade-summary-empty">暂无成绩数据</p>', 'current');
}

export async function gradesShowSemesterPicker(preferred = '') {
    lastPickerGradeRetry = () => gradesShowSemesterPicker(preferred);
    const operation = resources.capture();
    const request = resources.api.beginRequest('grades-picker');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    const modal = document.getElementById('semester-picker-modal');
    const list = document.getElementById('semester-picker-list');
    list.innerHTML = '<div class="loading">加载中...</div>';
    openUiModal(modal);
    if (!isCurrent()) return;
    try {
        const data = await operation.wait(fetchGradeData('/api/grades/semesters', request.signal));
        if (!isCurrent()) return;
        if (!data.success) {
            list.innerHTML = gradeFailure(data, 'picker');
            return;
        }
        const terms = [...(data.semesters || [])].sort((a, b) => {
            const [year, term] = gradeSemesterKey({ '学年学期': a });
            const [otherYear, otherTerm] = gradeSemesterKey({ '学年学期': b });
            return otherYear - year || otherTerm - term;
        });
        gradeView.terms = data.stale ? [] : terms;
        const matched = preferred && !data.stale && matchGradeSemester(preferred, terms);
        if (matched) return gradesPickSemester(matched);
        list.innerHTML = gradeHistoryNotice(data, '学期列表', 'picker') + (terms.length ? terms.map(s => `
            <button class="semester-option-btn" data-semester="${escapeHtml(s)}" aria-pressed="${gradeView.term === s}" onclick="gradesPickSemester(this.dataset.semester)">${escapeHtml(s)}</button>
        `).join('') : '<p class="grade-summary-empty">暂无学期数据</p>');
    } catch (error) {
        if (error?.name !== 'AbortError' && isCurrent()) list.innerHTML = gradeFailure(error, 'picker');
    }
}

export function cancelGradePicker() {
    resources.api.cancelRequest('grades-picker');
}

export function closeSemesterPicker() {
    cancelGradePicker();
    closeUiModal(document.getElementById('semester-picker-modal'));
}

export function gradesPickSemester(semester) {
    closeSemesterPicker();
    if (gradeView.examTerm && !matchGradeSemester(semester, [gradeView.examTerm.text])) {
        gradeView.exam = null;
        gradeView.examTerm = null;
    }
    focusUiElement(document.getElementById('grades-one-click'));
    return gradesLoadDashboard(semester, true);
}

export function gradesLoadFailed() {
    return showGradeQuery('不及格成绩', '/api/grades/failed', gradesLoadFailed, buildFailedRecords, 'failed');
}

export function gradesLoadGpa() {
    return showGradeQuery('学分绩点', '/api/grades/gpa', gradesLoadGpa, data => buildGpaResult(data.gpa || {}), 'gpa');
}

function buildGpaResult(gpa) {
    return buildGradeTrend(gpa, gradeView.trendTerm || gradeView.term);
}

function examOptionButton(exam, semester = '') {
    const selected = gradeView.exam?.jxzxjh === String(exam.jxzxjh) && gradeView.exam.ksbh === String(exam.ksbh);
    return `<button class="semester-option-btn" type="button" aria-pressed="${selected}" data-semester-id="${escapeHtml(exam.jxzxjh)}" data-exam-id="${escapeHtml(exam.ksbh)}" data-exam-name="${escapeHtml(exam.name)}" onclick="examPickExam(this.dataset.semesterId, this.dataset.examId, this.dataset.examName)">
        <span>${escapeHtml(exam.name)}</span>${semester ? `<small>${escapeHtml(semester)}</small>` : ''}
    </button>`;
}

function examTerms() {
    const terms = new Map((state._examSessions?.semesters || []).map(term => [term.value, term]));
    for (const exam of state._examSessions?.exams || []) {
        if (!terms.has(exam.jxzxjh)) terms.set(exam.jxzxjh, {value:exam.jxzxjh, text:exam.jxzxjh});
    }
    return Array.from(terms.values()).sort((a,b) => String(b.value).localeCompare(String(a.value)));
}

function matchExamTerm(label) {
    const semesters = examTerms();
    const matched = matchGradeSemester(label, semesters.map(t => t.text));
    const exact = semesters.filter(t => t.text === matched);
    if (exact.length === 1) return exact[0];
    const key = gradeTermKey(label);
    const byId = key ? semesters.filter(t => gradeTermKey(t.value) === key) : [];
    return byId.length === 1 ? byId[0] : null;
}

// 学期总表、指定学期的场次和页内首次选场共用搜索逻辑。输入关键词即跨学期搜索。
function renderExamOptions(container, selected, {inline = false, searchText = ''} = {}) {
    const terms = examTerms();
    const exams = state._examSessions?.exams || [];
    const scope = inline ? 'main' : 'picker';
    const notice = gradeHistoryNotice(state._examSessions, '考试场次', scope);
    const prefix = inline ? 'grades-session' : 'exam-picker';
    const back = selected && !inline
        ? `<button class="in-page-back" type="button" data-semester-id="${escapeHtml(selected.value)}" onclick="examBackToSemesters()">← 返回选择学期</button>` : '';
    if (!terms.length) {
        container.innerHTML = notice + '<p class="exam-picker-note">暂无学期数据</p>';
        return;
    }
    container.innerHTML = back + notice + `<div class="form-group">
        <label for="${prefix}-search">搜索学期、校区或考试场次</label>
        <input id="${prefix}-search" type="search" placeholder="例如 2025 仙林 补考" autocomplete="off">
    </div>
    <p id="${prefix}-count" class="exam-picker-note" role="status"></p>
    <div id="${prefix}-options" class="exam-picker-options"></div>`;
    const input = document.getElementById(prefix+'-search');
    const count = document.getElementById(prefix+'-count');
    const options = document.getElementById(prefix+'-options');
    const labels = new Map(terms.map(t => [t.value,t.text]));
    const counts = new Map();
    for (const exam of exams) counts.set(exam.jxzxjh, (counts.get(exam.jxzxjh) || 0) + 1);
    function updateOptions() {
        const query = input.value.trim().toLowerCase();
        if (!query && !selected) {
            count.textContent = terms.length + ' 个学期';
            options.innerHTML = terms.map(s =>
                `<button class="semester-option-btn exam-semester" type="button" data-semester-id="${escapeHtml(s.value)}" data-semester-label="${escapeHtml(s.text)}" onclick="examPickSemester(this.dataset.semesterId, this.dataset.semesterLabel)">
                    <span>${escapeHtml(s.text)}</span><small>${counts.get(s.value) || 0} 场</small>
                </button>`
            ).join('');
            return;
        }
        const tokens = query.split(/\s+/);
        const matches = exams.filter(exam => {
            if (!query) return exam.jxzxjh === selected.value;
            const text = `${labels.get(exam.jxzxjh) || ''} ${exam.jxzxjh} ${exam.name}`.toLowerCase();
            return tokens.every(term => text.includes(term));
        }).sort((a,b) => String(b.jxzxjh).localeCompare(String(a.jxzxjh)));
        count.textContent = query ? matches.length ? `找到 ${matches.length} 场考试` : '没有匹配的考试，请更换关键词'
            : matches.length ? `该学期共 ${matches.length} 场，请选择考试场次` : '该学期暂无考试记录，可切换学期查看。';
        options.innerHTML = matches.map(exam => examOptionButton(exam, query ? labels.get(exam.jxzxjh) : '')).join('');
    }
    input.value = searchText;
    input.addEventListener('input', updateOptions);
    updateOptions();
}

function renderExamSemesterList() {
    document.getElementById('exam-picker-title').textContent = '选择考试场次';
    renderExamOptions(document.getElementById('exam-picker-body'), null);
}

async function openExamView({reload = false, search = ''} = {}) {
    const previous = gradeView.exam;
    if (previous && !search) return examPickExam(previous.jxzxjh, previous.ksbh, previous.name);
    const target = gradeView.trendTerm || gradeView.term;
    lastMainGradeRetry = () => openExamView({reload:true, search});
    const request = resources.api.beginRequest('grades');
    const generation = state.academicCacheGeneration;
    gradesShowResult('考试场次', 'exam');
    const content = document.getElementById('grades-content');
    const picker = document.getElementById('grades-term-quick');
    picker.disabled = true;
    try {
        if (reload || !state._examSessions || state._examSessions.stale) {
            const data = await fetchGradeData('/api/grades/exam_sessions', request.signal);
            if (!request.isCurrent() || generation !== state.academicCacheGeneration) return;
            state._examSessions = data.success ? data : null;
            if (!data.success) {
                content.innerHTML = gradeFailure(data);
                return;
            }
        }
        const list = examTerms();
        const selected = list.find(t => t.value === gradeView.examTerm?.value)
            || matchExamTerm(target)
            || list.find(t => state._examSessions.exams?.some(e => e.jxzxjh === t.value)) || list[0];
        gradeView.examTerm = selected;
        gradeView.exam = null;
        setGradeTermCaption(selected?.text);
        content.innerHTML = '<div class="gw-session-picker"></div>';
        renderExamOptions(content.firstElementChild, selected, {inline:true,searchText:search});
    } catch (error) {
        if (error.name !== 'AbortError') throw error;
    } finally {
        if (request.isCurrent() && generation === state.academicCacheGeneration) {
            picker.disabled = false;
            setGradeBusy(false);
        }
    }
}

export function examBackToSemesters() {
    lastPickerGradeRetry = () => gradesShowExamPicker();
    const selected = document.querySelector('.exam-picker-body .in-page-back')?.dataset.semesterId;
    renderExamSemesterList();
    const buttons = document.querySelectorAll('.exam-picker-body .exam-semester');
    const target = Array.from(buttons).find(button => button.dataset.semesterId === selected);
    (target || buttons[0])?.focus();
}

export async function gradesShowExamPicker(termId = '') {
    lastPickerGradeRetry = () => gradesShowExamPicker(termId);
    const operation = resources.capture();
    const request = resources.api.beginRequest('grades-picker');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    const modal = document.getElementById('exam-picker-modal');
    document.getElementById('exam-picker-title').textContent = '选择考试场次';
    const body = document.getElementById('exam-picker-body');
    body.innerHTML = '<div class="loading">加载中...</div>';
    openUiModal(modal);
    if (!isCurrent()) return;

    if (!state._examSessions || state._examSessions.stale) {
        state._examSessions = null;
        try {
            const data = await operation.wait(fetchGradeData('/api/grades/exam_sessions', request.signal));
            if (!isCurrent()) return;
            if (!data.success) {
                body.innerHTML = gradeFailure(data, 'picker');
                return;
            }
            state._examSessions = data;
        } catch (error) {
            if (error?.name !== 'AbortError' && isCurrent()) body.innerHTML = gradeFailure(error, 'picker');
            return;
        }
    }

    const selected = state._examSessions?.semesters?.find(term => term.value === termId);
    if (selected) return examPickSemester(termId, selected.text);
    // 保留全部历史学期，按学年与学期排序，而非依赖服务器选项顺序。
    renderExamSemesterList();
}

export function examPickSemester(jxzxjh, semesterText) {
    document.getElementById('exam-picker-title').textContent = semesterText;
    const body = document.getElementById('exam-picker-body');
    lastPickerGradeRetry = () => gradesShowExamPicker(jxzxjh);
    renderExamOptions(body, { value: jxzxjh, text: semesterText });
    body.querySelector?.('.in-page-back')?.focus();
}

function examSessionButton() {
    const exam = gradeView.exam;
    if (!exam) return '';
    return `<button type="button" class="gw-session" data-term="${escapeHtml(exam.jxzxjh)}" aria-haspopup="dialog"><strong>${escapeHtml(exam.name)}</strong><small class="gw-arrow">换场次</small></button>`;
}

export function examPickExam(jxzxjh, ksbh, examName) {
    closeExamPicker();
    gradeView.examTerm = examTerms().find(term => String(term.value) === jxzxjh) || {value:jxzxjh, text:jxzxjh};
    gradeView.exam = { jxzxjh, ksbh, name:examName };
    focusUiElement(document.getElementById('grades-exam-tab'));
    const url = `/api/grades/exam_scores?jxzxjh=${encodeURIComponent(jxzxjh)}&ksbh=${encodeURIComponent(ksbh)}`;
    return showGradeQuery(examName, url, () => examPickExam(jxzxjh, ksbh, examName), data => {
        if (!data.grades || data.grades.length === 0) {
            return '<div class="grade-query-empty" role="status"><strong>该场次没有课程记录</strong><p>同一次考试可能按校区分开发布，请核对校区或换个场次。</p></div>';
        }
        const pending = data.grades.filter(row => !String(row.score ?? '').trim()).length;
        const label = pending === data.grades.length ? `${pending} 门课程均暂未发布成绩`
            : `已发布 ${data.grades.length - pending} 门${pending ? `，待发布 ${pending} 门` : ''}`;
        const alerts = document.getElementById('grades-alert-link');
        if (alerts) alerts.hidden = !pending;
        return `<div class="gw-meta"><b>本场成绩</b><span>${label}</span></div>` + gradesBuildSimpleTable(data.grades);
    }, 'exam');
}

export function closeExamPicker() {
    resources.api.cancelRequest('grades-picker');
    closeUiModal(document.getElementById('exam-picker-modal'));
}

export function loadGrades() {
    gradesBackToMenu({ restoreFocus: false });
}

export function displayGrades(grades) {
    document.getElementById('grades-content').innerHTML = buildGradeResult(grades);
}

function buildGradeResult(grades) {

    // 分离出学分绩点和学位绩点
    let creditGpa = null;
    let degreeGpa = null;
    const courseGrades = [];

    grades.forEach(grade => {
        const courseName = String(grade.course ?? '').trim();
        if (courseName === '学分绩点') {
            creditGpa = grade.score;
        } else if (courseName === '学位绩点') {
            degreeGpa = grade.score;
        } else {
            courseGrades.push(grade);
        }
    });

    let html = courseGrades.length ? gradesBuildSimpleTable(courseGrades) : '';

    // 添加绩点信息卡片
    if (creditGpa !== null || degreeGpa !== null) {
        html += '<div class="gpa-info-card">';
        html += '<h3 class="gpa-title">绩点信息</h3>';
        html += '<div class="gpa-items">';

        if (creditGpa !== null) {
            html += `
                <div class="gpa-item">
                    <span class="gpa-label">学分绩点</span>
                    <span class="gpa-value">${escapeHtml(creditGpa)}</span>
                </div>
            `;
        }

        if (degreeGpa !== null) {
            html += `
                <div class="gpa-item">
                    <span class="gpa-label">学位绩点</span>
                    <span class="gpa-value">${escapeHtml(degreeGpa)}</span>
                </div>
            `;
        }

        html += '</div></div>';
    }

    return html;
}
