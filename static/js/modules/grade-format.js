// 已有的全局同步格式化接口在成绩页首次打开前也可调用。
export function gradesScoreClass(scoreValue) {
    if (String(scoreValue).trim() === '优秀') return 'score-high';
    const score = parseFloat(scoreValue);
    if (isNaN(score)) return 'score-medium';
    if (score >= 90) return 'score-high';
    if (score < 60) return 'score-low';
    return 'score-medium';
}

export function gradesTotalCredits(grades = []) {
    const total = grades.reduce((sum, grade) => {
        const credit = Number.parseFloat(grade?.credit);
        return Number.isFinite(credit) ? sum + credit : sum;
    }, 0);
    return Math.round(total * 100) / 100;
}

export function gradesFormatExamTime(value) {
    const s = String(value || '').trim();
    return s.length === 8 ? `${s.slice(0,4)}-${s.slice(4,6)}-${s.slice(6,8)}` : (s || '-');
}

function gradeTermText(label) {
    return String(label ?? '').normalize('NFKC').replace(/\s+/g, '').replace(/[—–~至]/g, '-');
}

// 跨接口统一到学年起始年。单写“2026 春”指 2025-2026 学年第二学期。
// “大一上”等相对年级单独比较，不能凭学期列表长度推算入学年份。
export function gradeTermKey(label) {
    const text = gradeTermText(label).replace(/\([两二三四234]学期\)/g, '');
    const digit = value => Number(value) || '一二三四五六'.indexOf(value) + 1;
    const noYear = text.match(/^第?([一二三四1-4])学期$/);
    if (noYear) return `学期:${digit(noYear[1])}`;
    const year = text.match(/((?:19|20)\d{2})(?:-((?:19|20)\d{2}))?/);
    const relative = text.match(/大([一二三四五六1-6])/) || text.match(/第([一二三四五六1-6])学年/);
    if (!year && !relative) return '';
    const explicit = text.match(/([一二三四1-4])学期/) || text.match(/\d{4}-\d{4}-([1-4])(?:-|$)/);
    const term = explicit ? digit(explicit[1]) : /秋|上/.test(text) ? 1 : /春|下/.test(text) ? 2 : 0;
    if (!term) return '';
    if (!year) return `大${digit(relative[1])}:${term}`;
    const spring = !year[2] && !text.includes('学年') && text.includes('春');
    return `${Number(year[1]) - Number(spring)}:${term}`;
}

// 返回教务接口认可的原始学期名称。不同选项指向同一学期时请用户手动选择。
export function matchGradeSemester(label, candidates = []) {
    if (!label) return '';
    if (candidates.includes(label)) return label;
    const key = gradeTermKey(label);
    const normalized = gradeTermText(label);
    const matches = candidates.filter(term => gradeTermText(term) === normalized
        || (key && gradeTermKey(term) === key));
    return matches.length === 1 ? matches[0] : '';
}

export function gradeTrendRows(gpa) {
    const source = gpa?.学期绩点明细 ?? gpa?.semester_details;
    if (!Array.isArray(source)) return [];
    const seen = new Set();
    return source.filter(row => row && typeof row === 'object' && Object.keys(row).length).map((row, index) => {
        const term = String(row.学期 ?? '').trim();
        const semester = String(row.学年学期 || [row.学年, /^[一二三四1-4]$/.test(term) ? `第${term}学期` : term]
            .filter(Boolean).join(' ')).trim();
        const id = semester && !seen.has(semester) ? semester : `#${index + 1}`;
        seen.add(id);
        const key = gradeTermKey(semester);
        const [year, season] = key.split(':');
        const caption = /^\d{4}$/.test(year) && ['1', '2'].includes(season)
            ? (season === '1' ? year + ' 秋' : (Number(year) + 1) + ' 春') : semester;
        const raw = String(row.学分绩点 ?? row.平均学分绩点 ?? '').trim();
        const score = /^\d+(?:\.\d+)?$/.test(raw) && Number.isFinite(Number(raw)) ? Number(raw) : null;
        return { row, id, semester, key, caption, raw, score };
    }).sort((a, b) => a.key.localeCompare(b.key));
}

export function selectedGradeTerm(rows, semester) {
    const id = matchGradeSemester(semester, rows.map(item => item.id));
    return rows.find(item => item.id === id);
}

export function gradeTrendDetail(gpa, semester) {
    const rows = gradeTrendRows(gpa);
    const selected = selectedGradeTerm(rows, semester);
    if (!selected || rows.some(item => item !== selected && item.semester === selected.semester)) return null;
    return selected.row;
}

export function gradeSemesterKey(row, index = 0) {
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

export function requiresEvaluation(result) {
    return result?.code === 'EVALUATION_REQUIRED';
}

export function hasEvaluationBlock(result) {
    return requiresEvaluation(result) || Boolean(result?.errors?.some?.(requiresEvaluation));
}

export function hasPublishedOrPendingMakeupRows(data) {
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

const RETRY_LABELS = {
    summary: '重新查询成绩概览',
    failed: '重新查询未通过记录',
    gpa: '重新查询学分绩点',
    makeup: '重新查询补考成绩',
};

export function gradeStatus(message, scope, failed = false) {
    const action = ['main','picker','record'].includes(scope)
        ? `gradesRetryEvaluationBlockedQuery('${scope}')` : `gradesRetrySection('${scope}')`;
    const label = RETRY_LABELS[scope] || '重新查询';
    return `<div class="grade-query-status${failed ? ' is-error' : ''}" role="status">
        <span>${escapeHtml(message)}</span>
        <button type="button" class="btn-secondary" data-retry-scope="${escapeHtml(scope)}" aria-label="${escapeHtml(label)}" onclick="${action}">重新查询</button>
    </div>`;
}

export function gradeHistoryNotice(data, label, scope = 'main') {
    if (!data?.success || !data.stale || hasEvaluationBlock(data)) return '';
    const time = String(data.cached_at || '').match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/);
    const saved = time ? `，保存于 ${time[1]} ${time[2]}（北京时间）` : '，保存时间未知';
    return gradeStatus(`${label}暂时无法获取，显示历史数据${saved}。`, scope);
}

// 数字按分数比较，文字评价与待发布分别保持原序。点击第三次恢复教务顺序。
export function gradeOrder(a, b, direction) {
    if (!direction) return a.index - b.index;
    const category = value => !value ? 2 : Number.isFinite(Number(value)) ? 0 : 1;
    const kind = category(a.score);
    return kind - category(b.score) || (kind ? 0 : (Number(a.score) - Number(b.score)) * direction)
        || a.index - b.index;
}

export function sortAttributes(direction) {
    if (direction < 0) return ['descending', '按分数从低到高排序'];
    if (direction > 0) return ['ascending', '恢复教务顺序'];
    return ['none', '按分数从高到低排序'];
}

export function gradesBuildSimpleTable(grades, heading = '课程名称', sort = 0) {
    const hasCredit = grades.some(grade => String(grade.credit ?? '').trim());
    const [order, label] = sortAttributes(sort);
    const items = grades.map((grade, index) => ({grade, index, score:String(grade.score ?? '').trim()}));
    if (sort) items.sort((a, b) => gradeOrder(a, b, sort));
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

export function gradesBuildFailedTable(list, resolved = false) {
    let html = '<table class="grades-table grades-failed-table"><thead><tr><th>课程名称</th><th>学分</th><th>成绩</th><th>考试时间</th></tr></thead><tbody>';
    list.forEach(g => {
        html += `<tr><td>${escapeHtml(g.course || '-')}</td><td>${escapeHtml(g.credit ?? '-')}</td><td class="${resolved ? 'score-medium' : 'score-low'}">${escapeHtml(g.score ?? '-')}</td><td>${escapeHtml(gradesFormatExamTime(g.exam_time))}</td></tr>`;
    });
    return html + '</tbody></table>';
}

export function gradesBuildLatestSummary(data = {}, sort = 0) {
    const passed = Array.isArray(data.passed) ? data.passed : [];
    return passed.length ? gradesBuildSimpleTable(passed, '已通过课程', sort)
        : '<p class="grade-summary-empty">该学期暂无已通过课程，可按考试场次查看出分情况。</p>';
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
