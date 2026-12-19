import { pageResources } from './lifecycle.js';
import { closeUiModal, focusUiElement, openUiModal } from './ui.js';
import { state } from './store.js';
import { checkLoginStatus } from './auth.js';
import { openHomeShortcut } from './router.js';
const resources = pageResources('grades');
let lastMainGradeRetry = null;
let lastPickerGradeRetry = null;

export function mountGrades() {
    const options = document.getElementById('grades-query-options');
    resources.listen(document, 'pointerdown', event => {
        if (options?.open && !options.contains(event.target)) gradesCloseQueryMenu();
    });
    resources.listen(options, 'keydown', event => {
        if (event.key === 'Escape' && options.open) {
            event.preventDefault();
            event.stopPropagation();
            gradesCloseQueryMenu();
            focusUiElement(document.getElementById('grades-query-summary'));
        }
    });
    void gradesLoadDashboard().catch(error => {
        if (error?.name !== 'AbortError') console.error('成绩仪表盘加载失败:', error);
    });
}

export function unmountGrades() {
    gradesCloseQueryMenu();
    resources.dispose();
    resources.api.cancelRequest('grades');
    resources.api.cancelRequest('grades-picker');
    for (const id of ['semester-picker-modal', 'exam-picker-modal']) {
        closeUiModal(document.getElementById(id), { restoreFocus: false });
    }
    state.gradesReturnFocus = null;
    lastMainGradeRetry = null;
    lastPickerGradeRetry = null;
}

export function gradesBackToMenu({ restoreFocus = true } = {}) {
    resources.api.cancelRequest('grades');
    const pageTitle = document.getElementById('grades-page-title');
    if (pageTitle) pageTitle.hidden = false;
    const trigger = state.gradesReturnFocus;
    state.gradesReturnFocus = null;
    const loading = gradesLoadDashboard();
    if (restoreFocus) focusUiElement(trigger?.isConnected !== false ? trigger || pageTitle : pageTitle);
    return loading;
}

export function gradesCloseQueryMenu() {
    const options = document.getElementById('grades-query-options');
    if (options?.open) {
        if (options.querySelector?.('#grades-query-menu')?.contains(document.activeElement)) {
            focusUiElement(document.getElementById('grades-query-summary'));
        }
        options.open = false;
    }
}

export function gradesSelectQuery(query) {
    gradesCloseQueryMenu();
    document.querySelectorAll?.('[data-grade-query]').forEach(button => {
        const selected = button.dataset.gradeQuery === query;
        button.setAttribute('aria-pressed', String(selected));
    });
}

export function gradesShowResult(title, kind) {
    const query = kind || (title === '一键查本学期成绩' ? 'summary'
        : title === '学分绩点' ? 'gpa'
        : title === '本学期成绩' ? 'current'
        : title === '不及格成绩' ? 'failed'
        : title.startsWith('及格成绩（') ? 'semester' : 'exam');
    if (query !== 'summary') {
        const active = document.activeElement;
        const menu = document.getElementById('grades-query-menu');
        const resultPanel = document.getElementById('grades-result');
        state.gradesReturnFocus = menu?.contains?.(active)
            ? document.getElementById('grades-query-summary')
            : resultPanel?.contains?.(active) ? state.gradesReturnFocus : active;
    }
    gradesSelectQuery(query);
    const overview = document.getElementById('grades-overview');
    if (overview) overview.hidden = true;
    const heading = document.getElementById('grades-result-title');
    if (heading.parentElement) heading.parentElement.hidden = query === 'summary';
    const back = document.getElementById('grades-result-back');
    if (back) back.hidden = query === 'summary';
    const pageTitle = document.getElementById('grades-page-title');
    if (pageTitle) pageTitle.hidden = false;
    const result = document.getElementById('grades-result');
    result.style.display = '';
    heading.textContent = title;
    const descriptions = {
        summary: '',
        gpa: '总体绩点覆盖全部学期。单学期绩点请查看下方明细。',
        current: '教务系统单独开放的本学期查询，与成绩概览的发布时间可能不同。',
        failed: '覆盖全部学期。“曾不及格”表示后来已通过。',
        semester: '仅显示该学期已及格的课程。补考和待发布成绩可按考试场次查询。',
        exam: '仅显示所选场次。请确认学期和校区，空白成绩表示暂未发布。',
    };
    const description = document.getElementById('grades-result-description');
    if (description) description.textContent = descriptions[query];
    document.getElementById('grades-content').innerHTML = '<div class="loading">加载中</div>';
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
        const [year, term] = gradeSemesterKey({ '学年学期': semester }, 0);
        const matched = details.find(row => {
            const [rowYear, rowTerm] = gradeSemesterKey(row, 0);
            return year >= 0 && term > 0 && rowYear === year && rowTerm === term;
        });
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
    const scope = retryScope === 'picker' ? 'picker' : 'main';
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
    resources.api.cancelRequest('grades');
    resources.api.cancelRequest('grades-picker');
    for (const id of ['semester-picker-modal', 'exam-picker-modal']) {
        closeUiModal(document.getElementById(id), { restoreFocus: false });
    }
    if (typeof openHomeShortcut === 'function') {
        openHomeShortcut('evaluation');
        return;
    }
    globalThis.window?.openHomeShortcut?.('evaluation');
}

export function gradesRetryEvaluationBlockedQuery(scope = 'main') {
    if (scope === 'picker' && typeof lastPickerGradeRetry === 'function') {
        return lastPickerGradeRetry();
    }
    const retry = typeof lastMainGradeRetry === 'function' ? lastMainGradeRetry : gradesLoadDashboard;
    return retry();
}

export function renderGradesDashboard(summaryData, gpaData, makeupData) {
    const grades = Array.isArray(summaryData?.passed) ? summaryData.passed : [];
    const failed = summaryData?.failed || {};
    const currentFailed = Array.isArray(failed.current) ? failed.current : [];
    const gpa = summaryData?.semester ? gradesCurrentSemesterGpa(gpaData?.gpa || {}, summaryData.semester) : null;
    const hasAllCredits = grades.length > 0 && grades.every(grade => grade.credit !== ''
        && grade.credit != null && Number.isFinite(Number(grade.credit)));
    const credits = hasAllCredits ? gradesTotalCredits(grades) : null;
    const gpaNode = document.getElementById('grades-kpi-gpa');
    const creditsNode = document.getElementById('grades-kpi-credits');
    const failedNode = document.getElementById('grades-kpi-failed');
    const semesterNode = document.getElementById('grades-kpi-semester');
    const overview = document.getElementById('grades-overview');
    if (overview) overview.hidden = false;
    if (semesterNode) semesterNode.textContent = summaryData?.semester || '暂无成绩学期';
    const note = document.getElementById('grades-gpa-note');
    if (note) note.textContent = gpaData?.success === false ? '未能获取'
        : gpaData?.success !== true ? '查询中' : gpa == null || gpa === '' ? '暂无明细' : '该学期';
    if (gpaNode) gpaNode.textContent = gpa === null || gpa === '' ? '-' : String(gpa);
    if (creditsNode) creditsNode.textContent = credits !== null ? String(credits) : '-';
    if (failedNode) failedNode.textContent = String(currentFailed.length);
    failedNode?.parentElement?.classList?.toggle('has-failures', currentFailed.length > 0);
    const blocked = [];
    if (hasEvaluationBlock(gpaData)) blocked.push('学分绩点');
    if (hasEvaluationBlock(makeupData)) blocked.push('补考成绩');
    const notice = blocked.length
        ? gradesBuildEvaluationNotice({ blocked, retryScope: 'main', spacing: true })
        : '';
    document.getElementById('grades-content').innerHTML = notice + gradesBuildLatestSummary(summaryData)
        + gradesBuildMakeupSummary(makeupData);
}

export async function gradesLoadDashboard() {
    lastMainGradeRetry = () => gradesLoadDashboard();
    const operation = resources.capture();
    const request = resources.api.beginRequest('grades');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    gradesShowResult('一键查本学期成绩');
    await operation.wait(checkLoginStatus());
    if (!isCurrent()) return;
    const semesterNode = document.getElementById('grades-kpi-semester');
    if (semesterNode) semesterNode.textContent = '最新成绩学期';
    document.getElementById('grades-kpi-failed')?.parentElement?.classList?.remove('has-failures');
    for (const id of ['grades-kpi-gpa', 'grades-kpi-credits', 'grades-kpi-failed']) {
        const node = document.getElementById(id);
        if (node) node.textContent = '-';
    }
    try {
        const load = async (url, timeout = 10000) => {
            try {
                const response = await resources.api.request(url, { signal: request.signal, timeout });
                return await response.json();
            } catch (error) {
                if (error?.name === 'AbortError') throw error;
                return { success: false, message: error?.message || '加载失败' };
            }
        };
        let summaryData = null;
        let gpaData = {};
        let makeupData = null;
        const render = () => {
            if (!isCurrent()) return;
            if (summaryData?.success) {
                renderGradesDashboard(summaryData, gpaData, makeupData);
            } else if (summaryData && hasEvaluationBlock(summaryData)) {
                const makeupSection = makeupData?.success && hasPublishedOrPendingMakeupRows(makeupData)
                    ? gradesBuildMakeupSummary(makeupData)
                    : '';
                document.getElementById('grades-content').innerHTML = gradesBuildEvaluationNotice({
                    retryScope: 'main',
                }) + makeupSection;
            } else {
                document.getElementById('grades-content').innerHTML = (summaryData
                    ? `<p class="grade-summary-empty result-error" role="status">${escapeHtml(summaryData.message || '成绩查询失败')}</p>`
                    : '<div class="loading">正在查询最新学期成绩…</div>') + gradesBuildMakeupSummary(makeupData);
            }
        };
        render();
        await operation.wait(Promise.all([
            load('/api/grades/latest_summary').then(data => { summaryData = data; render(); }),
            load('/api/grades/gpa').then(data => { gpaData = data; render(); }),
            load('/api/grades/latest_makeup', 30000).then(data => { makeupData = data; render(); }),
        ]));
    } catch (error) {
        if (error?.name === 'AbortError' || !isCurrent()) return;
        document.getElementById('grades-content').innerHTML = `<p class="grade-summary-empty result-error">${escapeHtml(error.message || '加载失败')}</p>`;
    }
}

export function gradesChangeView(value) {
    if (value === 'failed') return gradesLoadFailed();
    return gradesLoadDashboard();
}

export function gradesScoreClass(scoreValue) {
    const score = parseFloat(scoreValue);
    if (isNaN(score)) return 'score-medium';
    if (score >= 90) return 'score-high';
    if (score < 60) return 'score-low';
    return 'score-medium';
}

export function gradesBuildSimpleTable(grades) {
    const hasCredit = grades.some(grade => grade.credit !== null
        && grade.credit !== undefined && String(grade.credit).trim() !== '');
    let html = `<div class="grades-table-wrap"><table class="grades-table grades-course-table"><thead><tr><th>课程名称</th>${hasCredit ? '<th>学分</th>' : ''}<th>成绩</th></tr></thead><tbody>`;
    grades.forEach(grade => {
        const scoreClass = gradesScoreClass(grade.score);
        html += `<tr><td>${escapeHtml(grade.course || '-')}</td>${hasCredit ? `<td>${escapeHtml(grade.credit ?? '-')}</td>` : ''}<td class="${scoreClass}">${escapeHtml(String(grade.score ?? '').trim() || '暂未发布')}</td></tr>`;
    });
    return html + '</tbody></table></div>';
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
    const failed = data.failed || {};
    const currentFailed = Array.isArray(failed.current) ? failed.current : [];
    const pastFailed = Array.isArray(failed.past) ? failed.past : [];
    let html = `<section class="failed-section" aria-label="${escapeHtml(data.semester || '最新学期')}及格课程">
        <h4 class="grade-block-title">该学期及格课程 <small>${passed.length} 门</small></h4>
        ${passed.length ? gradesBuildSimpleTable(passed) : '<p class="grade-summary-empty">暂无已及格课程，可按考试场次查看出分情况。</p>'}
    </section>`;
    if (currentFailed.length || pastFailed.length) {
        html += '<section class="grade-history"><h4 class="grade-block-title">不及格记录 <small>全部学期</small></h4>';
        if (currentFailed.length) html += `<div class="failed-section"><div class="failed-section-title failed-current">尚未通过 ${currentFailed.length} 门</div>${gradesBuildFailedTable(currentFailed)}</div>`;
        if (pastFailed.length) html += `<div class="failed-section"><div class="failed-section-title failed-past">曾不及格，现已通过 ${pastFailed.length} 门</div>${gradesBuildFailedTable(pastFailed, true)}</div>`;
        html += '</section>';
    } else {
        html += '<p class="grade-summary-empty">全部学期暂无不及格记录</p>';
    }
    return html;
}

export function gradesBuildMakeupSummary(data = {}) {
    // 评估限制在概览中统一说明，仅在确有已查到补考记录时保留列表。
    if (requiresEvaluation(data) || (hasEvaluationBlock(data) && !hasPublishedOrPendingMakeupRows(data))) return '';
    if (data === null) {
        return '<section class="makeup-summary"><h3>补考成绩</h3><p class="loading" role="status">正在查询补考场次与成绩…</p></section>';
    }
    if (!data?.success) {
        return '<section class="makeup-summary"><h3>补考成绩</h3><p class="grade-summary-empty">补考成绩暂时无法查询，其他成绩仍可查看。</p></section>';
    }
    const latest = data.latest_session;
    const published = data.latest_published;
    let html = '<section class="makeup-summary"><h3>补考成绩</h3>';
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
    if (data.errors?.length) html += '<p class="grade-summary-empty">部分场次查询失败，以下结果可能不完整。</p>';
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

export async function gradesShowCurrentSemester() {
    lastMainGradeRetry = () => gradesShowCurrentSemester();
    const operation = resources.capture();
    const request = resources.api.beginRequest('grades');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    gradesShowResult('本学期成绩');
    await operation.wait(checkLoginStatus());
    if (!isCurrent()) return;
    try {
        const resp = await operation.wait(resources.api.request('/api/grades/current', { signal: request.signal }));
        const data = await operation.wait(resp.json());
        if (!isCurrent()) return;
        if (data.success && data.grades && data.grades.length > 0) {
            displayGrades(data.grades);
        } else if (!data.success && /未打开|未开放/.test(data.message || '') && !hasEvaluationBlock(data)) {
            document.getElementById('grades-content').innerHTML = '<div class="grade-query-empty" role="status"><strong>本学期成绩查询未开放</strong><p>这个入口暂未开放。成绩概览仍可查询最新学期已及格的课程。</p><button type="button" class="btn-secondary" onclick="gradesShowExamPicker()">按考试场次查询</button></div>';
        } else if (!data.success) {
            document.getElementById('grades-content').innerHTML = hasEvaluationBlock(data)
                ? gradesBuildEvaluationNotice({ retryScope: 'main' })
                : `<p style="text-align:center;color:var(--error);">${escapeHtml(data.message || '查询失败')}</p>`;
        } else {
            document.getElementById('grades-content').innerHTML = '<p style="text-align:center;color:var(--text-tertiary);">暂无成绩数据</p>';
        }
    } catch (e) {
        if (e?.name === 'AbortError') return;
        if (!isCurrent() || e.name === 'AbortError') return;
        document.getElementById('grades-content').innerHTML = `<p style="text-align:center;color:var(--error);">${escapeHtml(e.message || '加载失败')}</p>`;
    }
}

export async function gradesShowSemesterPicker() {
    lastPickerGradeRetry = () => gradesShowSemesterPicker();
    gradesCloseQueryMenu();
    const operation = resources.capture();
    const request = resources.api.beginRequest('grades-picker');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    const modal = document.getElementById('semester-picker-modal');
    const list = document.getElementById('semester-picker-list');
    list.innerHTML = '<div class="loading">加载中...</div>';
    openUiModal(modal);
    await operation.wait(checkLoginStatus());
    if (!isCurrent()) return;
    try {
        const resp = await operation.wait(resources.api.request('/api/grades/semesters', { signal: request.signal }));
        const data = await operation.wait(resp.json());
        if (!isCurrent()) return;
        if (!data.success) {
            list.innerHTML = hasEvaluationBlock(data)
                ? gradesBuildEvaluationNotice({ retryScope: 'picker' })
                : `<p style="color:var(--error);text-align:center;">${escapeHtml(data.message || '查询失败')}</p>`;
            return;
        }
        if (!Array.isArray(data.semesters) || data.semesters.length === 0) {
            list.innerHTML = '<p style="color:var(--text-tertiary);text-align:center;">暂无学期数据</p>';
            return;
        }
        const terms = [...data.semesters].sort((a, b) => {
            const [year, term] = gradeSemesterKey({ '学年学期': a });
            const [otherYear, otherTerm] = gradeSemesterKey({ '学年学期': b });
            return otherYear - year || otherTerm - term;
        });
        list.innerHTML = terms.map(s => `
            <button class="semester-option-btn" data-semester="${escapeHtml(s)}" onclick="gradesPickSemester(this.dataset.semester)">${escapeHtml(s)}</button>
        `).join('');
    } catch (e) {
        if (e?.name === 'AbortError') return;
        if (!isCurrent() || e.name === 'AbortError') return;
        list.innerHTML = `<p style="color:var(--error);text-align:center;">${escapeHtml(e.message || '加载失败')}</p>`;
    }
}

export function closeSemesterPicker() {
    resources.api.cancelRequest('grades-picker');
    closeUiModal(document.getElementById('semester-picker-modal'));
}

export async function gradesPickSemester(semester) {
    lastMainGradeRetry = () => gradesPickSemester(semester);
    const operation = resources.capture();
    closeSemesterPicker();
    const request = resources.api.beginRequest('grades');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    gradesShowResult(`及格成绩（${semester}）`);
    try {
        const resp = await operation.wait(resources.api.request(`/api/grades/by_semester?semester=${encodeURIComponent(semester)}`, { signal: request.signal }));
        const data = await operation.wait(resp.json());
        if (!isCurrent()) return;
        if (!data.success) {
            document.getElementById('grades-content').innerHTML = hasEvaluationBlock(data)
                ? gradesBuildEvaluationNotice({ retryScope: 'main' })
                : `<p style="text-align:center;color:var(--error);">${escapeHtml(data.message || '查询失败')}</p>`;
        } else if (Array.isArray(data.grades) && data.grades.length > 0) {
            displayGrades(data.grades);
        } else {
            document.getElementById('grades-content').innerHTML = '<p style="text-align:center;color:var(--text-tertiary);">该学期暂无成绩数据</p>';
        }
    } catch (e) {
        if (e?.name === 'AbortError') return;
        if (!isCurrent() || e.name === 'AbortError') return;
        document.getElementById('grades-content').innerHTML = `<p style="text-align:center;color:var(--error);">${escapeHtml(e.message || '加载失败')}</p>`;
    }
}

export async function gradesLoadFailed() {
    lastMainGradeRetry = () => gradesLoadFailed();
    const operation = resources.capture();
    const request = resources.api.beginRequest('grades');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    gradesShowResult('不及格成绩');
    await operation.wait(checkLoginStatus());
    if (!isCurrent()) return;
    try {
        const resp = await operation.wait(resources.api.request('/api/grades/failed', { signal: request.signal }));
        const data = await operation.wait(resp.json());
        if (!isCurrent()) return;
        if (!data.success) {
            document.getElementById('grades-content').innerHTML = hasEvaluationBlock(data)
                ? gradesBuildEvaluationNotice({ retryScope: 'main' })
                : `<p style="text-align:center;color:var(--error);">${escapeHtml(data.message || '查询失败')}</p>`;
            return;
        }
        const current = data.current || [];
        const past = data.past || [];
        if (current.length === 0 && past.length === 0) {
            document.getElementById('grades-content').innerHTML = '<p style="text-align:center;color:var(--text-tertiary);">全部学期暂无不及格记录。</p>';
            return;
        }
        let html = '';
        if (current.length > 0) {
            html += `<div class="failed-section"><div class="failed-section-title failed-current">尚不及格</div>${gradesBuildFailedTable(current)}</div>`;
        }
        if (past.length > 0) {
            html += `<div class="failed-section"><div class="failed-section-title failed-past">曾不及格</div>${gradesBuildFailedTable(past, true)}</div>`;
        }
        document.getElementById('grades-content').innerHTML = html;
    } catch (e) {
        if (e?.name === 'AbortError') return;
        if (!isCurrent() || e.name === 'AbortError') return;
        document.getElementById('grades-content').innerHTML = `<p style="text-align:center;color:var(--error);">${escapeHtml(e.message || '加载失败')}</p>`;
    }
}

export function buildGpaDetailTable(details) {
    if (!Array.isArray(details) || details.length === 0) {
        return '';
    }

    const rows = details.filter(row => row && typeof row === 'object' && Object.keys(row).length > 0);
    if (rows.length === 0) {
        return '';
    }

    const preferredColumns = ['学年学期', '学分绩点', '学位绩点', '加权学分学位绩点', '学年', '学期', '平均学分绩点', '平均学位绩点', '总学分', '获得学分', '学分'];
    const allColumns = Array.from(new Set(rows.flatMap(row => Object.keys(row))));
    const columns = [
        ...preferredColumns.filter(column => allColumns.includes(column)),
        ...allColumns.filter(column => !preferredColumns.includes(column))
    ];

    let html = '<div class="gpa-detail-card">';
    html += '<h3 class="gpa-title">学期绩点明细</h3>';
    html += '<div class="grades-table-wrap"><table class="grades-table gpa-detail-table"><thead><tr>';
    columns.forEach(column => {
        html += `<th>${escapeHtml(column)}</th>`;
    });
    html += '</tr></thead><tbody>';
    rows.forEach(row => {
        html += '<tr>';
        columns.forEach(column => {
            html += `<td data-label="${escapeHtml(column)}"><span class="gpa-cell-value">${escapeHtml(row[column])}</span></td>`;
        });
        html += '</tr>';
    });
    html += '</tbody></table></div></div>';
    return html;
}

export async function gradesLoadGpa() {
    lastMainGradeRetry = () => gradesLoadGpa();
    const operation = resources.capture();
    const request = resources.api.beginRequest('grades');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    gradesShowResult('学分绩点');
    await operation.wait(checkLoginStatus());
    if (!isCurrent()) return;
    try {
        const resp = await operation.wait(resources.api.request('/api/grades/gpa', { signal: request.signal }));
        const data = await operation.wait(resp.json());
        if (!isCurrent()) return;
        if (!data.success) {
            document.getElementById('grades-content').innerHTML = hasEvaluationBlock(data)
                ? gradesBuildEvaluationNotice({ retryScope: 'main' })
                : `<p style="text-align:center;color:var(--error);">${escapeHtml(data.message || '查询失败')}</p>`;
            return;
        }
        const gpa = data.gpa || {};
        const creditGpa = gpa['学分绩点'];
        const degreeGpa = gpa['学位绩点'];
        const weightedGpa = gpa['加权学分学位绩点'];
        const semesterDetails = gpa['学期绩点明细'] || gpa.semester_details || [];
        let html = '<div class="gpa-info-card"><h3 class="gpa-title">总体绩点</h3><div class="gpa-items">';
        if (creditGpa !== null && creditGpa !== undefined) {
            html += `<div class="gpa-item"><span class="gpa-label">学分绩点</span><span class="gpa-value">${escapeHtml(creditGpa)}</span></div>`;
        }
        if (degreeGpa !== null && degreeGpa !== undefined) {
            html += `<div class="gpa-item"><span class="gpa-label">学位绩点</span><span class="gpa-value">${escapeHtml(degreeGpa)}</span></div>`;
        }
        if (weightedGpa !== null && weightedGpa !== undefined) {
            html += `<div class="gpa-item"><span class="gpa-label">加权学分学位绩点</span><span class="gpa-value">${escapeHtml(weightedGpa)}</span></div>`;
        }
        if ((creditGpa === null || creditGpa === undefined) && (degreeGpa === null || degreeGpa === undefined) && (weightedGpa === null || weightedGpa === undefined)) {
            html += '<p class="gpa-empty">暂未查询到总体绩点</p>';
        }
        html += '</div></div>';
        html += buildGpaDetailTable(semesterDetails);
        document.getElementById('grades-content').innerHTML = html;
    } catch (e) {
        if (e?.name === 'AbortError') return;
        if (!isCurrent() || e.name === 'AbortError') return;
        document.getElementById('grades-content').innerHTML = `<p style="text-align:center;color:var(--error);">${escapeHtml(e.message || '加载失败')}</p>`;
    }
}

function examOptionButton(exam, semester = '') {
    return `<button class="semester-option-btn" type="button" data-semester-id="${escapeHtml(exam.jxzxjh)}" data-exam-id="${escapeHtml(exam.ksbh)}" data-exam-name="${escapeHtml(exam.name)}" onclick="examPickExam(this.dataset.semesterId, this.dataset.examId, this.dataset.examName)">
        ${escapeHtml(exam.name)}${semester ? `<small>${escapeHtml(semester)}</small>` : ''}
    </button>`;
}

function renderExamSemesterList() {
    document.getElementById('exam-picker-title').textContent = '选择考试场次';
    const body = document.getElementById('exam-picker-body');
    const semesters = [...(state._examSessions?.semesters || [])].sort((a, b) => b.value.localeCompare(a.value));
    const exams = state._examSessions?.exams || [];
    if (!semesters.length && !exams.length) {
        body.innerHTML = '<p class="exam-picker-note">暂无学期数据</p>';
        return;
    }
    const labels = new Map(semesters.map(s => [s.value, s.text]));
    const counts = new Map();
    for (const exam of exams) counts.set(exam.jxzxjh, (counts.get(exam.jxzxjh) || 0) + 1);
    body.innerHTML = `<div class="form-group">
        <label for="exam-picker-search">搜索学期或考试场次</label>
        <input id="exam-picker-search" type="search" placeholder="例如 2025、补考、校区" autocomplete="off">
    </div>
    <p id="exam-picker-count" class="exam-picker-note" role="status"></p>
    <div id="exam-picker-options" class="exam-picker-options"></div>`;
    const search = document.getElementById('exam-picker-search');
    const count = document.getElementById('exam-picker-count');
    const options = document.getElementById('exam-picker-options');
    function updateOptions() {
        const query = search.value.trim().toLowerCase();
        if (!query && semesters.length) {
            count.textContent = `${semesters.length} 个学期`;
            options.innerHTML = semesters.map(s =>
                `<button class="semester-option-btn exam-semester" type="button" data-semester-id="${escapeHtml(s.value)}" data-semester-label="${escapeHtml(s.text)}" onclick="examPickSemester(this.dataset.semesterId, this.dataset.semesterLabel)">
                    <span>${escapeHtml(s.text)}</span><small>${counts.get(s.value) || 0} 场</small>
                </button>`
            ).join('');
            return;
        }
        const terms = query.split(/\s+/);
        const matches = exams.filter(exam => {
            const text = `${labels.get(exam.jxzxjh) || ''} ${exam.jxzxjh} ${exam.name}`.toLowerCase();
            return terms.every(term => text.includes(term));
        }).sort((a, b) => b.jxzxjh.localeCompare(a.jxzxjh));
        count.textContent = matches.length ? `找到 ${matches.length} 场考试` : '没有匹配的考试，请更换关键词';
        options.innerHTML = matches.map(exam => examOptionButton(exam, labels.get(exam.jxzxjh) || exam.jxzxjh)).join('');
    }
    search.addEventListener('input', updateOptions);
    updateOptions();
}

export function examBackToSemesters() {
    const selected = document.querySelector('.exam-picker-body .in-page-back')?.dataset.semesterId;
    renderExamSemesterList();
    const buttons = document.querySelectorAll('.exam-picker-body .exam-semester');
    const target = Array.from(buttons).find(button => button.dataset.semesterId === selected);
    (target || buttons[0])?.focus();
}

export async function gradesShowExamPicker(termId = '') {
    lastPickerGradeRetry = () => gradesShowExamPicker();
    gradesCloseQueryMenu();
    const operation = resources.capture();
    const request = resources.api.beginRequest('grades-picker');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    const modal = document.getElementById('exam-picker-modal');
    document.getElementById('exam-picker-title').textContent = '选择考试场次';
    const body = document.getElementById('exam-picker-body');
    body.innerHTML = '<div class="loading">加载中...</div>';
    openUiModal(modal);
    await operation.wait(checkLoginStatus());
    if (!isCurrent()) return;

    if (!state._examSessions) {
        try {
            const resp = await operation.wait(resources.api.request('/api/grades/exam_sessions', { signal: request.signal }));
            const data = await operation.wait(resp.json());
            if (!isCurrent()) return;
            if (!data.success) {
                body.innerHTML = hasEvaluationBlock(data)
                    ? gradesBuildEvaluationNotice({ retryScope: 'picker' })
                    : `<p style="color:var(--error);text-align:center;">${escapeHtml(data.message || '加载失败')}</p>`;
                return;
            }
            state._examSessions = data;
        } catch (e) {
            if (e?.name === 'AbortError') return;
            if (!isCurrent() || e.name === 'AbortError') return;
            body.innerHTML = `<p style="color:var(--error);text-align:center;">${escapeHtml(e.message || '加载失败')}</p>`;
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
    const exams = (state._examSessions.exams || []).filter(e => e.jxzxjh === jxzxjh);
    const body = document.getElementById('exam-picker-body');
    const backBtn = `<button class="in-page-back" type="button" data-semester-id="${escapeHtml(jxzxjh)}" onclick="examBackToSemesters()">← 返回选择学期</button>`;
    body.innerHTML = backBtn + (exams.length
        ? exams.map(exam => examOptionButton(exam)).join('')
        : '<p class="exam-picker-note">该学期暂无考试记录</p>');
    body.querySelector?.('.in-page-back')?.focus();
}

export async function examPickExam(jxzxjh, ksbh, examName) {
    lastMainGradeRetry = () => examPickExam(jxzxjh, ksbh, examName);
    const operation = resources.capture();
    closeExamPicker();
    const request = resources.api.beginRequest('grades');
    const generation = state.academicCacheGeneration;
    const isCurrent = () => request.isCurrent() && generation === state.academicCacheGeneration;
    gradesShowResult(examName, 'exam');
    try {
        const resp = await operation.wait(resources.api.request(`/api/grades/exam_scores?jxzxjh=${encodeURIComponent(jxzxjh)}&ksbh=${encodeURIComponent(ksbh)}`, {
            signal: request.signal
        }));
        const data = await operation.wait(resp.json());
        if (!isCurrent()) return;
        if (!data.success) {
            document.getElementById('grades-content').innerHTML = hasEvaluationBlock(data)
                ? gradesBuildEvaluationNotice({ retryScope: 'main' })
                : `<p style="text-align:center;color:var(--error);">${escapeHtml(data.message || '查询失败')}</p>`;
            return;
        }
        if (!data.grades || data.grades.length === 0) {
            document.getElementById('grades-content').innerHTML = `<div class="grade-query-empty" role="status"><strong>该场次没有课程记录</strong><p>同一次考试可能按校区分开发布，请核对场次和校区。</p><button type="button" class="btn-secondary" data-term="${escapeHtml(jxzxjh)}" onclick="gradesShowExamPicker(this.dataset.term)">换个场次</button></div>`;
            return;
        }
        const pending = data.grades.filter(row => !String(row.score ?? '').trim()).length;
        const label = pending === data.grades.length ? `${pending} 门课程均暂未发布成绩`
            : `已发布 ${data.grades.length - pending} 门${pending ? `，待发布 ${pending} 门` : ''}`;
        document.getElementById('grades-content').innerHTML = `<div class="grade-exam-status"><strong>${label}</strong>
            <button type="button" class="btn-secondary" data-term="${escapeHtml(jxzxjh)}" onclick="gradesShowExamPicker(this.dataset.term)">换个场次</button></div>`
            + gradesBuildSimpleTable(data.grades);
    } catch (e) {
        if (e?.name === 'AbortError') return;
        if (!isCurrent() || e.name === 'AbortError') return;
        document.getElementById('grades-content').innerHTML = `<p style="text-align:center;color:var(--error);">${escapeHtml(e.message || '加载失败')}</p>`;
    }
}

export function closeExamPicker() {
    resources.api.cancelRequest('grades-picker');
    closeUiModal(document.getElementById('exam-picker-modal'));
}

export function loadGrades() {
    gradesBackToMenu({ restoreFocus: false });
}

export function displayGrades(grades) {
    const contentDiv = document.getElementById('grades-content');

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

    contentDiv.innerHTML = html;
}
