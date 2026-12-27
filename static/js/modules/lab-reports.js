// 实验站列表按课程或项目返回行。每行的两种报告各自有入口、原站状态和后台任务。
export const reportKinds = ['pre', 'report'];
export const kindLabel = kind => kind === 'pre' ? '预习报告' : kind === 'report' ? '实验报告' : '实验任务';

export function byCourse(data) {
    return optionLabel(data.modes, data.mode) === '按课程';
}

export function optionLabel(options, value) {
    return options?.find(option => option.value === value)?.label || value || '';
}

function itemFields(data, item) {
    const headers = data.headers || [];
    const cells = item.cells || [];
    const preferred = byCourse(data) ? /课程名称|^课程$/ : /项目名称|实验项目|实验名称|^项目$/;
    const index = headers.findIndex((header, i) => preferred.test(header) && cells[i]);
    const other = headers.findIndex((header, i) => /课程|项目|实验名称/.test(header) && cells[i]);
    const title = cells[index] || cells[other] || cells.find(text => text && !/^\d+$/.test(text)) || '实验任务';
    const fields = cells.map((value, i) => [headers[i] || '第 ' + (i + 1) + ' 列', value]);
    const course = data.courses?.length && data.course ? optionLabel(data.courses, data.course) : '';
    const semester = optionLabel(data.semesters, data.semester);
    const summary = [course !== title && course, semester].filter(Boolean).join(' · ');
    return { title, fields, summary };
}

export function isTaskActive(task) {
    return task?.status === 'queued' || task?.status === 'uploading';
}

function reportState(report, task, local, available) {
    if (isTaskActive(task) || local === 'uploading') return 'sending';
    if (local === 'unverified' || task?.status === 'unverified') return 'verify';
    if (task?.status === 'failed') return 'failed';
    if (report?.status === 'submitted') return 'submitted';
    if (!available) return 'readonly';
    return report?.status || 'unknown';
}

const presentation = {
    sending: ['后台提交中', 'blue'],
    verify: ['提交结果待核实', 'warn'],
    failed: ['后台提交失败', 'err'],
    submitted: ['已提交', 'ok'],
    returned: ['已退回', 'err'],
    not_submitted: ['未提交', 'blue'],
    unknown: ['尚未查询', 'warn'],
    readonly: ['实验站未提供提交入口', ''],
};

export function buildLabRows(data, keyFor, tasks, localStates) {
    return data.items.flatMap(item => {
        const base = { item, ...itemFields(data, item) };
        const rows = [];
        for (const kind of reportKinds) {
            const key = keyFor(data, item, kind);
            const report = item.reports?.[kind];
            const latest = tasks.get(key);
            // 成功快照只代表当时的文件。旧记录留在历史里，不与新退回的报告混排。
            const stale = latest?.status === 'succeeded' && (report?.status !== 'submitted'
                || (report.file_name && report.file_name !== latest.report_status?.file_name));
            const task = stale ? null : latest;
            const available = Boolean(item[kind]);
            // 原站缺少入口时也会返回一个 unknown 占位对象，不能凭此多算一份报告。
            const hasRecord = report?.file_name || report?.attachment_name || report?.site_status ||
                report?.status_read || (report?.status && report.status !== 'unknown');
            if (!available && !hasRecord && !task && !localStates.has(key)) continue;
            const status = reportState(report, task, localStates.get(key), available);
            const [fallback, tone] = presentation[status] || presentation.unknown;
            const label = ['sending', 'verify', 'failed'].includes(status)
                ? fallback : report?.label || report?.site_status || fallback;
            const resubmit = ['submitted', 'returned'].includes(report?.status) || status === 'failed';
            rows.push({ ...base, kind, key, available, report, task, status, tone, label, resubmit });
        }
        if (!rows.length) {
            rows.push({ ...base, key: keyFor(data, item, ''), kind: '', status: 'readonly',
                label: presentation.readonly[0], tone: '', available: false });
        }
        return rows;
    });
}

export function labNode(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = String(text);
    return node;
}

export function labButton(name, className, action) {
    const button = labNode('button', className, name);
    button.type = 'button';
    button.onclick = action;
    return button;
}

const paths = {
    right: 'm9 5 7 7-7 7',
    pre: 'M4 5a3 3 0 0 1 3-3h12v20H7a3 3 0 0 1-3-3Zm0 14a3 3 0 0 1 3-3h12M9 7h6',
    report: 'M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8ZM14 2v6h6M8 13h8M8 17h5',
    clip: 'm20 12-8.3 8.3a6 6 0 0 1-8.5-8.5l9.7-9.1a4 4 0 1 1 5.7 5.7L9 17.5a2 2 0 0 1-2.8-2.8l8.5-8.1',
    info: 'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M12 7v6m0 4h.01',
};

function icon(name) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    for (const [attr, value] of Object.entries({ class: 'lx-i', viewBox: '0 0 24 24', fill: 'none',
        stroke: 'currentColor', 'stroke-width': '1.8', 'stroke-linecap': 'round',
        'stroke-linejoin': 'round', 'aria-hidden': 'true' })) svg.setAttribute(attr, value);
    const path = document.createElementNS(ns, 'path');
    path.setAttribute('d', paths[name]);
    svg.append(path);
    return svg;
}

export function labFieldList(fields) {
    const dl = labNode('dl', 'lx-details');
    for (const [name, value] of fields) {
        const pair = labNode('div');
        pair.append(labNode('dt', '', name), labNode('dd', '', value || '—'));
        dl.append(pair);
    }
    return dl;
}

export function labRowElement(row, showDetail, primary, verify, taskMeta) {
    const { title, kind, label, tone, report, task, status } = row;
    const article = labNode('article', 'lx-row lab-item');
    article.dataset.kind = kind;
    const name = labButton('', 'lx-name', showDetail);
    name.dataset.labDetail = kind;
    name.setAttribute('aria-haspopup', 'dialog');
    const heading = labNode('strong', '', title);
    heading.append(icon('right'));
    const meta = labNode('span', 'lx-meta');
    const type = labNode('span');
    type.append(icon(kind || 'report'), labNode('span', '', kindLabel(kind)));
    meta.append(type, labNode('i'), labNode('span', tone && 'lx-' + tone, label));
    name.append(heading, meta);
    article.append(name, primary);
    function caption(text, symbol = 'clip', css = '') {
        const line = labNode('p', 'lx-caption ' + css);
        line.append(icon(symbol), labNode('span', '', text));
        article.append(line);
        return line;
    }
    if (report?.file_name) caption((task && status !== 'submitted' ? '原站文件：' : '') + report.file_name);
    if (report?.attachment_name) caption('附件：' + report.attachment_name);
    if (task) {
        const distinct = task.report_filename && task.report_filename !== report?.file_name;
        const file = distinct ? '本次文件：' + task.report_filename : '';
        const attachment = task.attachment_filename && task.attachment_filename !== report?.attachment_name
            ? '附件：' + task.attachment_filename : '';
        const info = status === 'sending' ? '正在后台提交至教务，现在可以离开页面'
            : status === 'submitted' ? taskMeta.badge : taskMeta.text;
        caption([info, file, attachment].filter(Boolean).join('  '), 'info', 'lab-bg-status ' + taskMeta.tone);
    } else if (status === 'verify') {
        caption('文件已发送，请先核实结果，避免重复提交。', 'info', 'lx-warn lab-report-unverified');
    }
    if (!row.available && status !== 'readonly') caption('实验站未提供提交入口', 'info');
    if (verify) article.append(verify);
    return { article, name };
}
