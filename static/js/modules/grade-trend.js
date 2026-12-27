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

function gradeTrendRows(gpa) {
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

function selectedGradeTerm(rows, semester) {
    const id = matchGradeSemester(semester, rows.map(item => item.id));
    return rows.find(item => item.id === id);
}

export function gradeTrendDetail(gpa, semester) {
    const rows = gradeTrendRows(gpa);
    const selected = selectedGradeTerm(rows, semester);
    if (!selected || rows.some(item => item !== selected && item.semester === selected.semester)) return null;
    return selected.row;
}

function gradeTrendPlot(rows, selected) {
    const scores = rows.map(item => item.score).filter(Number.isFinite);
    if (scores.length < 2) {
        const choices = rows.map(term =>
            `<button type="button" class="grade-trend-term" data-gpa-term="${escapeHtml(term.id)}" aria-pressed="${term === selected}">
                ${escapeHtml(term.semester || '学期未注明')}<span>${escapeHtml(term.raw || '暂无明细')}</span></button>`
        ).join('');
        return `<div class="grade-trend-choices" role="group" aria-label="选择学期查看绩点明细">${choices}</div>`;
    }
    const low = Math.min(...scores), high = Math.max(...scores);
    const range = Math.max(high - low, 0.5);
    // 手机每行最多四学期，较宽时八学期。均分行数，避免末行只剩一个学期。
    const count = limit => Math.ceil(rows.length / Math.ceil(rows.length / limit));
    const narrow = count(4), wide = count(8);
    // 缺少明细时断线，文字成绩保留在学期明细中。相同分数落在同一高度。
    const tops = rows.map(({ score }) => score === null ? null
        : Math.round(65 + ((high - score) - (high - low) / 2) / range * 66));
    const columns = rows.map((term, index) => {
        const top = tops[index], next = tops[index + 1];
        const title = term.semester || `明细 ${index + 1}`;
        const label = term.caption && term.caption.length <= 7 ? term.caption : `明细 ${index + 1}`;
        const value = term.score === null ? (term.raw.length <= 4 && term.raw) || '-'
            : term.raw.length <= 5 ? term.raw : term.score.toFixed(2);
        const line = top != null && next != null
            ? `<svg class="${(index + 1) % narrow ? 'join-narrow' : ''} ${(index + 1) % wide ? 'join-wide' : ''}"
                viewBox="0 0 100 112" preserveAspectRatio="none" aria-hidden="true">
                <line x1="0" y1="${top}" x2="100" y2="${next}" vector-effect="non-scaling-stroke"/></svg>` : '';
        return `<div class="grade-trend-column">${line}
            <button type="button" class="grade-trend-term" data-gpa-term="${escapeHtml(term.id)}" aria-pressed="${term === selected}"
                aria-label="${escapeHtml(title)}，学期绩点 ${escapeHtml(term.raw || '暂无')}" style="--term-position:${top ?? 88}px">
                <b>${escapeHtml(value)}</b>${top !== null ? '<i aria-hidden="true"></i>' : ''}
                <span>${escapeHtml(label)}</span></button></div>`;
    }).join('');
    return `<div class="grade-trend-heading"><h3>学期 GPA 趋势</h3><small>点选学期看明细</small></div>
        <div class="grade-trend-plot" role="group" aria-label="选择学期查看绩点明细" style="--term-narrow:${narrow};--term-wide:${wide}">${columns}</div>`;
}

function gradeTrendValue(value) {
    return escapeHtml(String(value ?? '').trim() || '-');
}

export function buildGradeTrend(gpa, selectedSemester = '') {
    const summary = ['学分绩点', '学位绩点', '加权学分学位绩点'].map((key, index) =>
        `<div><dt>${index === 0 ? '累计' : ''}${key}</dt><dd class="gpa-value">${gradeTrendValue(gpa?.[key])}</dd></div>`
    ).join('');
    let html = `<section class="grade-trend"><dl class="grade-trend-total" aria-label="总体绩点">${summary}</dl>`;
    const rows = gradeTrendRows(gpa);
    if (!rows.length) return html + '<p class="grade-summary-empty">暂无学期绩点明细</p></section>';
    const selected = selectedGradeTerm(rows, selectedSemester) || rows.at(-1);
    if (rows.length > 1) html += gradeTrendPlot(rows, selected);
    const details = Object.entries(selected.row).filter(([key]) => key !== '学年学期')
        .map(([key, value]) => {
            const wide = key.length > 6 || String(value ?? '').length > 9;
            return `<div${wide ? ' class="grade-trend-wide"' : ''}><dt>${escapeHtml(key)}</dt><dd>${gradeTrendValue(value)}</dd></div>`;
        }).join('');
    const courses = selected.semester
        ? `<button type="button" class="grade-trend-courses gw-arrow" data-gpa-courses="${escapeHtml(selected.semester)}">查看该学期课程</button>`
        : '';
    return html + `<div class="grade-trend-detail">
        <div class="grade-trend-heading"><h3>${escapeHtml(selected.semester || '学期未注明')}</h3><small>学期绩点明细</small></div>
        <dl>${details}</dl>${courses}</div></section>`;
}
