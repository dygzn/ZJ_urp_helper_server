import { pageResources } from './lifecycle.js';
import { state } from './store.js';
import { switchPage, focusCurrentPage } from './router.js';
import { requestUiConfirmation } from './ui.js';

const resources = pageResources('course-selection');

const viewState = {
    mode: 'available',
    busy: false,
    needsVerification: false,
    owner: null,
    overview: null,
    overviewDirty: false,
    selectedData: null,
    selectedKcIds: new Set(),
    lastFeedback: null,
    localSearch: '',
    onlyRemaining: false,
    onlySelectable: false,
    serverFilterValues: {},
    appliedFilter: null,
};

const el = id => document.getElementById(id);

function resetViewState() {
    viewState.mode = 'available';
    viewState.busy = false;
    viewState.needsVerification = false;
    viewState.owner = null;
    viewState.overview = null;
    viewState.overviewDirty = false;
    viewState.selectedData = null;
    viewState.selectedKcIds = new Set();
    viewState.lastFeedback = null;
    viewState.localSearch = '';
    viewState.onlyRemaining = false;
    viewState.onlySelectable = false;
    viewState.serverFilterValues = {};
    viewState.appliedFilter = null;
}

function makeRequestId() {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
        return crypto.randomUUID();
    }
    return `cs-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}

// API 客户端负责从发起请求到读完正文的超时，页面作用域负责离页取消。
async function selectionRequest(url, options, receipt) {
    const owner = viewState.owner || state.currentUsername;
    const generation = state.academicCacheGeneration;
    if (!owner || owner !== state.currentUsername || state.isGuestMode) throw new DOMException('', 'AbortError');
    const response = await resources.api.request(url, {
        ...options, headers: { 'X-Academic-Account': encodeURIComponent(owner) },
    });
    const data = await response.json();
    if (owner !== state.currentUsername || generation !== state.academicCacheGeneration || state.isGuestMode) {
        throw new DOMException('', 'AbortError');
    }
    // 代理或服务端错误、丢失业务回执都不能证明学校未收到写入。
    if (receipt && (response.status >= 500 || typeof data?.success !== 'boolean'
        || (data.success && (!response.ok || typeof data[receipt] !== 'boolean')))) {
        return {needs_verification: true};
    }
    return data;
}

function verificationFeedback(result) {
    const selected = viewState.mode === 'selected';
    return {
        tone: 'warning',
        message: result?.message || '操作结果尚未确认，请先刷新已选课程核对，避免重复提交。',
        messages: result?.messages,
        showCheckSelected: !selected,
        showRetry: selected,
        retryLabel: '刷新已选课程',
    };
}

function requireVerification(result) {
    viewState.needsVerification = true;
    viewState.overviewDirty = true;
    renderFeedback(verificationFeedback(result));
    el('cs-feedback')?.scrollIntoView?.({ block: 'nearest' });
}

function syncBusyUI() {
    const busy = viewState.busy;
    ['cs-refresh-btn', 'cs-view-available', 'cs-view-selected', 'cs-scheme-select', 'cs-submit-btn', 'cs-clear-btn']
        .forEach(id => {
            const node = el(id);
            if (node) node.disabled = busy || (id === 'cs-submit-btn' && viewState.needsVerification);
        });
    const tabs = el('cs-tabs');
    if (tabs) {
        tabs.querySelectorAll('button').forEach(btn => { btn.disabled = busy; });
    }
    const filterForm = el('cs-server-filter-form');
    if (filterForm) {
        filterForm.querySelectorAll('button, select, input').forEach(ctrl => { ctrl.disabled = busy; });
    }
    const pagination = el('cs-pagination');
    if (pagination) {
        pagination.querySelectorAll('button').forEach(btn => { btn.disabled = busy || btn.dataset.edgeDisabled === 'true'; });
    }
    const selectedContent = el('cs-selected-content');
    if (selectedContent) {
        selectedContent.querySelectorAll('button.cs-drop-btn').forEach(btn => { btn.disabled = busy || viewState.needsVerification; });
    }
}

function setBusy(flag) {
    viewState.busy = Boolean(flag);
    syncBusyUI();
}

function renderFeedback(feedback) {
    const box = el('cs-feedback');
    if (!box) return;
    if (!feedback && viewState.needsVerification) feedback = verificationFeedback();
    viewState.lastFeedback = feedback || null;
    box.className = 'cs-feedback';
    box.replaceChildren();
    if (!feedback) {
        box.hidden = true;
        return;
    }
    box.hidden = false;
    if (feedback.tone) box.classList.add(`is-${feedback.tone}`);

    if (feedback.loading) {
        const loading = document.createElement('div');
        loading.className = 'loading';
        loading.textContent = feedback.message || '加载中...';
        box.append(loading);
        return;
    }

    const messages = Array.isArray(feedback.messages) && feedback.messages.length
        ? feedback.messages
        : (feedback.message ? [feedback.message] : []);

    if (messages.length === 1) {
        const p = document.createElement('div');
        p.textContent = messages[0];
        box.append(p);
    } else if (messages.length > 1) {
        const list = document.createElement('ul');
        list.className = 'cs-feedback-list';
        messages.forEach(text => {
            const li = document.createElement('li');
            li.textContent = text;
            list.append(li);
        });
        box.append(list);
    }

    const actions = [];
    if (feedback.requireMember) {
        const memberBtn = document.createElement('button');
        memberBtn.type = 'button';
        memberBtn.className = 'btn-primary';
        memberBtn.textContent = '前往会员购买';
        memberBtn.addEventListener('click', () => {
            switchPage('member');
            focusCurrentPage('member');
        });
        actions.push(memberBtn);
    }
    if (feedback.showRetry) {
        const retryBtn = document.createElement('button');
        retryBtn.type = 'button';
        retryBtn.className = 'btn-secondary';
        retryBtn.textContent = feedback.retryLabel || '重新查询';
        retryBtn.addEventListener('click', () => {
            if (viewState.mode === 'selected') loadSelectedCourses();
            else loadCourseSelectionOverview(currentQueryContext());
        });
        actions.push(retryBtn);
    }
    if (feedback.showCheckSelected) {
        const checkBtn = document.createElement('button');
        checkBtn.type = 'button';
        checkBtn.className = 'btn-secondary';
        checkBtn.textContent = '查看已选课程';
        checkBtn.addEventListener('click', () => switchCourseSelectionView('selected'));
        actions.push(checkBtn);
    }

    if (actions.length) {
        const row = document.createElement('div');
        row.className = 'cs-feedback-actions';
        actions.forEach(btn => row.append(btn));
        box.append(row);
    }
}

function currentQueryContext() {
    const overview = viewState.overview || {};
    const scheme = overview.active_scheme || {};
    return {
        fajhh: scheme.fajhh || '',
        xdlxdm: scheme.xdlxdm || '',
        tab_href: overview.active_tab_href || '',
    };
}

function formatScheduleSlot(slot) {
    const parts = [];
    if (slot.weeks) parts.push(`${slot.weeks}周`);
    if (slot.weekday) parts.push(`周${slot.weekday}`);
    if (slot.period) {
        const dur = slot.duration ? `（${slot.duration}节）` : '';
        parts.push(`第${slot.period}节${dur}`);
    }
    const place = [slot.campus, slot.building, slot.room].filter(Boolean).join(' ');
    if (place) parts.push(place);
    return parts.join(' ');
}

function filteredCourses() {
    const list = Array.isArray(viewState.overview?.courses) ? viewState.overview.courses : [];
    const keyword = viewState.localSearch.trim().toLowerCase();
    return list.filter(course => {
        if (viewState.onlySelectable && (!course.selectable || course.disabled)) return false;
        if (viewState.onlyRemaining && course.remaining_num !== null && course.remaining_num <= 0) return false;
        if (!keyword) return true;
        const haystack = [
            course.course_name,
            course.course_id,
            course.course_seq,
            course.teacher,
            course.course_attr,
            course.department,
            course.plan_term,
        ].filter(Boolean).join(' ').toLowerCase();
        return haystack.includes(keyword);
    });
}

function renderSubmitBar() {
    const bar = el('cs-submit-bar');
    if (!bar) return;
    const count = viewState.selectedKcIds.size;
    if (viewState.mode !== 'available' || count === 0) {
        bar.hidden = true;
        return;
    }
    const allCourses = Array.isArray(viewState.overview?.courses) ? viewState.overview.courses : [];
    let totalCredits = 0;
    let hasCredits = false;
    allCourses.forEach(course => {
        if (!viewState.selectedKcIds.has(course.kc_id)) return;
        const parsed = Number.parseFloat(course.credits);
        if (!Number.isNaN(parsed)) {
            totalCredits += parsed;
            hasCredits = true;
        }
    });

    bar.hidden = false;
    const title = el('cs-submit-count');
    if (title) {
        title.textContent = hasCredits
            ? `已勾选 ${count} 门课程，合计 ${totalCredits.toFixed(1)} 学分`
            : `已勾选 ${count} 门课程`;
    }
    const submitBtn = el('cs-submit-btn');
    if (submitBtn) {
        submitBtn.textContent = viewState.busy ? '提交中...' : `提交选课（${count} 门）`;
    }
}

function renderContextAndTabs(overview) {
    const contextCard = el('cs-context-card');
    if (!contextCard) return;
    const schemes = Array.isArray(overview?.schemes) ? overview.schemes : [];
    const tabs = Array.isArray(overview?.tabs) ? overview.tabs : [];
    const hasHeading = Boolean(overview?.term_title || overview?.scheme_title || overview?.page_title);
    contextCard.hidden = !overview?.available || (!hasHeading && schemes.length <= 1 && tabs.length <= 1);
    if (contextCard.hidden) return;

    const titleNode = el('cs-context-title');
    const descNode = el('cs-context-desc');
    if (titleNode) {
        titleNode.textContent = overview.term_title || overview.page_title || '当前开放选课';
    }
    if (descNode) {
        descNode.textContent = overview.scheme_title || (overview.term_title && overview.page_title ? overview.page_title : '');
        descNode.hidden = !descNode.textContent;
    }

    const schemeWrap = el('cs-scheme-wrap');
    const schemeSelect = el('cs-scheme-select');
    if (schemeWrap && schemeSelect) {
        schemeWrap.hidden = schemes.length <= 1;
        if (schemes.length > 1) {
            schemeSelect.replaceChildren();
            schemes.forEach(scheme => {
                const opt = document.createElement('option');
                opt.value = `${scheme.fajhh}|${scheme.xdlxdm || ''}`;
                opt.textContent = scheme.name || scheme.fajhh;
                schemeSelect.append(opt);
            });
            const active = overview.active_scheme || schemes[0];
            schemeSelect.value = `${active.fajhh}|${active.xdlxdm || ''}`;
        }
    }

    const tabsEl = el('cs-tabs');
    if (tabsEl) {
        tabsEl.replaceChildren();
        tabsEl.hidden = tabs.length <= 1;
        if (tabs.length > 1) {
            tabs.forEach(tab => {
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.role = 'tab';
                btn.className = 'cs-tab-btn';
                const selected = tab.href === overview.active_tab_href || (!overview.active_tab_href && tab.is_default);
                btn.setAttribute('aria-selected', String(selected));
                btn.textContent = tab.label;
                btn.disabled = viewState.busy;
                btn.addEventListener('click', () => {
                    if (viewState.busy || tab.href === overview.active_tab_href) return;
                    viewState.serverFilterValues = {};
                    loadCourseSelectionOverview({
                        fajhh: overview.active_scheme?.fajhh || '',
                        xdlxdm: overview.active_scheme?.xdlxdm || '',
                        tab_href: tab.href,
                    });
                });
                tabsEl.append(btn);
            });
        }
    }
}

function renderServerFilterForm(overview) {
    const details = el('cs-server-filter');
    const grid = el('cs-server-filter-grid');
    if (!details || !grid) return;
    const filterForm = overview?.filter_form;
    if (!overview?.available || !filterForm || !Array.isArray(filterForm.fields) || !filterForm.fields.length) {
        details.hidden = true;
        grid.replaceChildren();
        return;
    }
    details.hidden = false;
    grid.replaceChildren();

    filterForm.fields.forEach(field => {
        const wrap = document.createElement('div');
        wrap.className = 'cs-filter-field';
        const inputId = `cs-ff-${field.name}`;
        const label = document.createElement('label');
        label.htmlFor = inputId;
        label.textContent = field.label || field.name;
        wrap.append(label);

        const currentVal = Object.prototype.hasOwnProperty.call(viewState.serverFilterValues, field.name)
            ? viewState.serverFilterValues[field.name]
            : (field.value || '');

        if (field.type === 'select') {
            const select = document.createElement('select');
            select.id = inputId;
            select.name = field.name;
            (field.options || []).forEach(optData => {
                const opt = document.createElement('option');
                opt.value = optData.value ?? '';
                opt.textContent = optData.label || '全部';
                select.append(opt);
            });
            select.value = currentVal;
            wrap.append(select);
        } else {
            const input = document.createElement('input');
            input.type = 'text';
            input.id = inputId;
            input.name = field.name;
            input.value = currentVal;
            wrap.append(input);
        }
        grid.append(wrap);
    });
}

function buildRemainingBadge(course) {
    if (course.remaining === '' || course.remaining === null || course.remaining === undefined) return null;
    const badge = document.createElement('span');
    if (course.remaining_num !== null && course.remaining_num <= 0) {
        badge.className = 'cs-badge cs-badge-danger';
        badge.textContent = '余量 0';
    } else if (course.remaining_num !== null && course.remaining_num <= 10) {
        badge.className = 'cs-badge cs-badge-warn';
        badge.textContent = `余量 ${course.remaining}`;
    } else {
        badge.className = 'cs-badge cs-badge-ok';
        badge.textContent = `余量 ${course.remaining}`;
    }
    return badge;
}

function renderAvailableCourses() {
    const overview = viewState.overview;
    const workspace = el('cs-available-panel');
    const listCard = el('cs-list-card');
    if (!workspace || !listCard) return;

    const showAvailable = viewState.mode === 'available' && Boolean(overview?.available);
    workspace.hidden = !showAvailable;
    if (!showAvailable) {
        renderSubmitBar();
        return;
    }

    renderContextAndTabs(overview);
    renderServerFilterForm(overview);

    const allCourses = Array.isArray(overview.courses) ? overview.courses : [];
    const selectableIds = new Set(
        allCourses.filter(c => c.selectable && !c.disabled && c.kc_id).map(c => c.kc_id),
    );
    Array.from(viewState.selectedKcIds).forEach(id => {
        if (!selectableIds.has(id)) viewState.selectedKcIds.delete(id);
    });

    const visibleCourses = filteredCourses();
    const listTitle = el('cs-list-title');
    if (listTitle) {
        listTitle.textContent = overview.page_title || '可选课程列表';
    }
    const summary = el('cs-list-summary');
    if (summary) {
        const selectableCount = visibleCourses.filter(c => c.selectable && !c.disabled).length;
        summary.textContent = visibleCourses.length === allCourses.length
            ? `共 ${allCourses.length} 门课程，其中 ${selectableCount} 门当前可选`
            : `已筛出 ${visibleCourses.length} / ${allCourses.length} 门课程，其中 ${selectableCount} 门当前可选`;
    }

    const container = el('cs-course-list');
    container.replaceChildren();
    if (!visibleCourses.length) {
        const empty = document.createElement('div');
        empty.className = 'cs-empty';
        empty.textContent = allCourses.length
            ? '当前页内没有匹配筛选条件的课程，可清空页内查找条件查看全部。'
            : '当前分类下暂未查询到可选课程。';
        container.append(empty);
    } else {
        visibleCourses.forEach(course => {
            const row = document.createElement('article');
            row.className = 'cs-course-item';
            const checked = Boolean(course.kc_id && viewState.selectedKcIds.has(course.kc_id));
            if (checked) row.classList.add('is-selected');

            if (course.selectable && !course.disabled && course.kc_id) {
                const label = document.createElement('label');
                label.className = 'cs-course-check-wrap';
                const checkbox = document.createElement('input');
                checkbox.type = 'checkbox';
                checkbox.checked = checked;
                checkbox.value = course.kc_id;
                checkbox.setAttribute('aria-label', `选择 ${course.course_name || course.course_id} 课序号 ${course.course_seq || ''}`.trim());
                checkbox.addEventListener('change', () => {
                    if (checkbox.checked) viewState.selectedKcIds.add(course.kc_id);
                    else viewState.selectedKcIds.delete(course.kc_id);
                    row.classList.toggle('is-selected', checkbox.checked);
                    renderSubmitBar();
                });
                label.append(checkbox);
                row.append(label);
            } else {
                const slot = document.createElement('div');
                slot.className = 'cs-course-status-slot';
                const disabledCheck = document.createElement('input');
                disabledCheck.type = 'checkbox';
                disabledCheck.disabled = true;
                disabledCheck.setAttribute('aria-label', `${course.course_name || course.course_id} 当前不可选`);
                slot.append(disabledCheck);
                row.append(slot);
            }

            const body = document.createElement('div');
            body.className = 'cs-course-body';

            const titleRow = document.createElement('div');
            titleRow.className = 'cs-course-title-row';
            const nameEl = document.createElement('strong');
            nameEl.className = 'cs-course-name';
            nameEl.textContent = course.course_name || '未命名课程';
            titleRow.append(nameEl);

            if (course.course_id || course.course_seq) {
                const codeEl = document.createElement('span');
                codeEl.className = 'cs-course-code';
                codeEl.textContent = course.course_seq
                    ? `${course.course_id} 课序号 ${course.course_seq}`
                    : course.course_id;
                titleRow.append(codeEl);
            }

            const badges = document.createElement('div');
            badges.className = 'cs-badges';
            if (course.credits) {
                const b = document.createElement('span');
                b.className = 'cs-badge';
                b.textContent = `${course.credits} 学分`;
                badges.append(b);
            }
            if (course.course_attr) {
                const b = document.createElement('span');
                b.className = 'cs-badge';
                b.textContent = course.course_attr;
                badges.append(b);
            }
            const remBadge = buildRemainingBadge(course);
            if (remBadge) badges.append(remBadge);
            if (!course.selectable && course.remaining_num !== 0) {
                const b = document.createElement('span');
                b.className = 'cs-badge cs-badge-accent';
                b.textContent = '已选或暂不可选';
                badges.append(b);
            }
            titleRow.append(badges);
            body.append(titleRow);

            const metaParts = [];
            if (course.teacher) metaParts.push(`教师：${course.teacher}`);
            if (course.exam_type) metaParts.push(`考试：${course.exam_type}`);
            if (course.mode) metaParts.push(`模式：${course.mode}`);
            if (course.control) metaParts.push(`控制：${course.control}`);
            if (course.department) metaParts.push(`开课系所：${course.department}`);
            if (course.plan_term) metaParts.push(`计划学期：${course.plan_term}`);
            if (course.extra && typeof course.extra === 'object') {
                Object.entries(course.extra).forEach(([k, v]) => {
                    if (v) metaParts.push(`${k}：${v}`);
                });
            }
            if (metaParts.length) {
                const metaEl = document.createElement('div');
                metaEl.className = 'cs-course-meta';
                metaParts.forEach(part => {
                    const span = document.createElement('span');
                    span.textContent = part;
                    metaEl.append(span);
                });
                body.append(metaEl);
            }

            if (Array.isArray(course.schedules) && course.schedules.length) {
                const schedEl = document.createElement('div');
                schedEl.className = 'cs-course-schedules';
                course.schedules.forEach(slot => {
                    const text = formatScheduleSlot(slot);
                    if (!text) return;
                    const line = document.createElement('span');
                    line.textContent = `上课时间地点：${text}`;
                    schedEl.append(line);
                });
                if (schedEl.childElementCount) body.append(schedEl);
            }

            if (course.restriction) {
                const restrEl = document.createElement('p');
                restrEl.className = 'cs-course-restriction';
                restrEl.textContent = `选课限制：${course.restriction}`;
                body.append(restrEl);
            }

            row.append(body);
            container.append(row);
        });
    }

    renderPagination(overview.pagination);
    renderSubmitBar();
}

function renderPagination(pagination) {
    const bar = el('cs-pagination');
    if (!bar) return;
    bar.replaceChildren();
    const total = pagination?.total_pages || 1;
    const current = pagination?.current_page || 1;
    bar.hidden = total <= 1;
    if (total <= 1) return;

    const prevBtn = document.createElement('button');
    prevBtn.type = 'button';
    prevBtn.className = 'btn-secondary';
    prevBtn.textContent = '上一页';
    prevBtn.dataset.edgeDisabled = String(current <= 1);
    prevBtn.disabled = viewState.busy || current <= 1;
    prevBtn.addEventListener('click', () => runServerFilter({ page: current - 1 }));

    const indicator = document.createElement('span');
    indicator.className = 'cs-page-indicator';
    indicator.textContent = `第 ${current} / ${total} 页`;

    const nextBtn = document.createElement('button');
    nextBtn.type = 'button';
    nextBtn.className = 'btn-secondary';
    nextBtn.textContent = '下一页';
    nextBtn.dataset.edgeDisabled = String(current >= total);
    nextBtn.disabled = viewState.busy || current >= total;
    nextBtn.addEventListener('click', () => runServerFilter({ page: current + 1 }));

    bar.append(prevBtn, indicator, nextBtn);
}

function renderSelectedCoursesPanel() {
    const panel = el('cs-selected-panel');
    if (!panel) return;
    panel.hidden = viewState.mode !== 'selected';
    if (panel.hidden) return;

    const body = el('cs-selected-content');
    const creditsEl = el('cs-selected-credits');
    if (!body) return;
    body.replaceChildren();

    const data = viewState.selectedData;
    if (!data) {
        if (creditsEl) creditsEl.textContent = '';
        return;
    }

    if (creditsEl) {
        creditsEl.textContent = data.total_credits
            ? `已选 ${data.total_count} 门，共 ${data.total_credits} 学分`
            : `已选 ${data.total_count} 门`;
    }

    const sections = (Array.isArray(data.sections) ? data.sections : []).filter(s => s.courses && s.courses.length);
    if (!sections.length) {
        const empty = document.createElement('div');
        empty.className = 'cs-empty';
        empty.textContent = '当前暂无已选课程记录。';
        body.append(empty);
        return;
    }

    sections.forEach(section => {
        const block = document.createElement('section');
        block.className = 'cs-selected-section';
        const head = document.createElement('div');
        head.className = 'cs-selected-section-head';
        const h3 = document.createElement('h3');
        h3.textContent = section.title || '已选课程';
        const countBadge = document.createElement('span');
        countBadge.className = 'cs-badge';
        countBadge.textContent = `${section.courses.length} 门`;
        head.append(h3, countBadge);
        block.append(head);

        section.courses.forEach(course => {
            const item = document.createElement('article');
            item.className = 'cs-selected-item';

            const main = document.createElement('div');
            main.className = 'cs-selected-item-main';

            const titleRow = document.createElement('div');
            titleRow.className = 'cs-course-title-row';
            const nameEl = document.createElement('strong');
            nameEl.className = 'cs-course-name';
            nameEl.textContent = course.course_name || '未命名课程';
            titleRow.append(nameEl);

            if (course.course_id || course.course_seq) {
                const codeEl = document.createElement('span');
                codeEl.className = 'cs-course-code';
                codeEl.textContent = course.course_seq
                    ? `${course.course_id} 课序号 ${course.course_seq}`
                    : course.course_id;
                titleRow.append(codeEl);
            }

            const badges = document.createElement('div');
            badges.className = 'cs-badges';
            if (course.credits) {
                const b = document.createElement('span');
                b.className = 'cs-badge';
                b.textContent = `${course.credits} 学分`;
                badges.append(b);
            }
            if (course.selection_status) {
                const b = document.createElement('span');
                b.className = 'cs-badge cs-badge-ok';
                b.textContent = course.selection_status;
                badges.append(b);
            }
            titleRow.append(badges);
            main.append(titleRow);

            const metaParts = [];
            if (course.course_attr) metaParts.push(`属性：${course.course_attr}`);
            if (course.exam_type) metaParts.push(`考试：${course.exam_type}`);
            if (course.teacher) metaParts.push(`教师：${course.teacher}`);
            if (course.study_mode) metaParts.push(`修读：${course.study_mode}`);
            if (course.scheme_name) metaParts.push(`培养方案：${course.scheme_name}`);
            if (metaParts.length) {
                const meta = document.createElement('div');
                meta.className = 'cs-course-meta';
                metaParts.forEach(text => {
                    const span = document.createElement('span');
                    span.textContent = text;
                    meta.append(span);
                });
                main.append(meta);
            }

            if (Array.isArray(course.schedules) && course.schedules.length) {
                const sched = document.createElement('div');
                sched.className = 'cs-course-schedules';
                course.schedules.forEach(slot => {
                    const text = formatScheduleSlot(slot);
                    if (!text) return;
                    const line = document.createElement('span');
                    line.textContent = `上课时间地点：${text}`;
                    sched.append(line);
                });
                if (sched.childElementCount) main.append(sched);
            }

            const actions = document.createElement('div');
            actions.className = 'cs-selected-item-actions';
            if (course.droppable && course.drop_href) {
                const dropBtn = document.createElement('button');
                dropBtn.type = 'button';
                dropBtn.className = 'cs-drop-btn';
                dropBtn.textContent = '退课';
                dropBtn.disabled = viewState.busy || viewState.needsVerification;
                dropBtn.setAttribute(
                    'aria-label',
                    `退选 ${course.course_name || course.course_id}${course.course_seq ? ` 课序号 ${course.course_seq}` : ''}`,
                );
                dropBtn.addEventListener('click', () => dropSelectedCourse(course));
                actions.append(dropBtn);
            } else {
                const tag = document.createElement('span');
                tag.className = 'cs-badge';
                tag.textContent = '不可退';
                actions.append(tag);
            }

            item.append(main, actions);
            block.append(item);
        });

        body.append(block);
    });
}

function syncViewButtons() {
    const availBtn = el('cs-view-available');
    const selBtn = el('cs-view-selected');
    if (availBtn) availBtn.setAttribute('aria-selected', String(viewState.mode === 'available'));
    if (selBtn) selBtn.setAttribute('aria-selected', String(viewState.mode === 'selected'));
}

export async function switchCourseSelectionView(mode) {
    if (viewState.busy) return;
    viewState.mode = mode === 'selected' ? 'selected' : 'available';
    syncViewButtons();
    renderAvailableCourses();
    renderSelectedCoursesPanel();
    if (viewState.mode === 'selected') {
        await loadSelectedCourses();
    } else if (!viewState.overview || viewState.overviewDirty) {
        viewState.overviewDirty = false;
        await loadCourseSelectionOverview(currentQueryContext());
    } else {
        renderFeedback(viewState.overview.available ? null : {
            tone: 'warning',
            message: viewState.overview.message || '当前暂未开放选课，请以学校教务通知为准。',
            showRetry: true,
        });
    }
}

export async function loadCourseSelectionOverview(params = {}) {
    const operation = resources.capture();
    const scope = resources.capture();
    setBusy(true);
    renderFeedback({ loading: true, message: '正在从教务系统读取当前开放的可选课程...' });

    const query = new URLSearchParams();
    if (params.fajhh) query.set('fajhh', params.fajhh);
    if (params.xdlxdm) query.set('xdlxdm', params.xdlxdm);
    if (params.tab_href) query.set('tab_href', params.tab_href);
    if (params.page) query.set('page', String(params.page));
    const qs = query.toString();
    const url = qs ? `/api/course_selection/overview?${qs}` : '/api/course_selection/overview';

    try {
        const result = await operation.wait(selectionRequest(url, {
            timeout: 25000,
        }));
        if (!scope.isActive()) return;

        if (!result.success) {
            viewState.overview = null;
            renderAvailableCourses();
            renderFeedback({
                tone: 'error',
                message: result.message || '获取可选课程失败，请稍后重试。',
                requireMember: Boolean(result.require_member),
                showRetry: !result.require_member,
            });
            return;
        }

        viewState.overview = result.data || null;
        viewState.appliedFilter = null;
        viewState.overviewDirty = false;
        viewState.selectedKcIds.clear();
        renderAvailableCourses();

        if (!viewState.overview?.available) {
            renderFeedback({
                tone: 'warning',
                message: viewState.overview?.message || '当前暂未开放选课，请以学校教务通知为准。',
                showRetry: true,
                showCheckSelected: true,
            });
        } else if (Array.isArray(viewState.overview.messages) && viewState.overview.messages.length) {
            renderFeedback({ tone: 'warning', messages: viewState.overview.messages });
        } else {
            renderFeedback(null);
        }
    } catch (error) {
        if (error?.name === 'AbortError' || !scope.isActive()) return;
        renderFeedback({
            tone: 'error',
            message: error?.message || '网络异常，请稍后重试。',
            showRetry: true,
        });
    } finally {
        if (scope.isActive()) setBusy(false);
    }
}

export async function runServerFilter({ page = null, reset = false } = {}) {
    if (viewState.busy || !viewState.overview?.available) return;
    const operation = resources.capture();
    const scope = resources.capture();
    const ctx = currentQueryContext();

    if (reset) {
        viewState.serverFilterValues = {};
    } else {
        const form = el('cs-server-filter-form');
        const values = {};
        if (form) {
            form.querySelectorAll('select[name], input[name]').forEach(ctrl => {
                values[ctrl.name] = ctrl.value;
            });
        }
        viewState.serverFilterValues = values;
    }

    const filter = { form_values: viewState.serverFilterValues, page };
    setBusy(true);
    renderFeedback({ loading: true, message: page ? `正在跳转到第 ${page} 页...` : '正在按条件查询可选课程...' });

    try {
        const result = await operation.wait(selectionRequest('/api/course_selection/filter', {
            method: 'POST',
            body: JSON.stringify({ ...ctx, ...filter }),
            timeout: 25000,
        }));
        if (!scope.isActive()) return;

        if (!result.success) {
            renderFeedback({
                tone: 'error',
                message: result.message || '筛选课程失败，请稍后重试。',
                requireMember: Boolean(result.require_member),
                showRetry: !result.require_member,
            });
            return;
        }

        viewState.overview = result.data || viewState.overview;
        viewState.appliedFilter = filter;
        viewState.selectedKcIds.clear();
        renderAvailableCourses();

        if (!viewState.overview?.available) {
            renderFeedback({
                tone: 'warning',
                message: viewState.overview?.message || '当前暂未开放选课。',
                showRetry: true,
            });
        } else if (Array.isArray(viewState.overview.messages) && viewState.overview.messages.length) {
            renderFeedback({ tone: 'warning', messages: viewState.overview.messages });
        } else {
            renderFeedback(null);
        }
    } catch (error) {
        if (error?.name === 'AbortError' || !scope.isActive()) return;
        renderFeedback({
            tone: 'error',
            message: error?.message || '筛选请求失败，请稍后重试。',
            showRetry: true,
        });
    } finally {
        if (scope.isActive()) setBusy(false);
    }
}

export async function submitSelectedCourses() {
    if (viewState.busy || viewState.needsVerification || !viewState.overview?.available) return;
    const kcIds = Array.from(viewState.selectedKcIds);
    if (!kcIds.length) return;

    const operation = resources.capture();
    const scope = resources.capture();
    const allCourses = Array.isArray(viewState.overview.courses) ? viewState.overview.courses : [];
    const courseNames = kcIds.map(id => {
        const found = allCourses.find(c => c.kc_id === id);
        return found ? `${found.course_name || found.course_id}（课序号 ${found.course_seq || '-'}）` : id;
    });

    const confirmed = await operation.wait(requestUiConfirmation({
        title: '确认提交选课',
        message: `即将向教务系统提交以下 ${kcIds.length} 门课程：\n${courseNames.join('、')}\n\n是否确认提交选课？`,
        confirmText: '确认选课',
        cancelText: '取消',
    }));
    if (!confirmed || !scope.isActive() || viewState.busy || viewState.needsVerification) return;

    const ctx = currentQueryContext();
    const submitMeta = viewState.overview.submit || {};
    const requestId = makeRequestId();

    setBusy(true);
    renderSubmitBar();
    renderFeedback({ loading: true, message: `正在提交 ${kcIds.length} 门课程...` });

    try {
        const result = await operation.wait(selectionRequest('/api/course_selection/submit', {
            method: 'POST',
            body: JSON.stringify({
                ...ctx,
                ...viewState.appliedFilter,
                kc_ids: kcIds,
                pre_action_type: submitMeta.pre_action_type || '',
                submit_action_type: submitMeta.action_type || '9',
                request_id: requestId,
            }),
            timeout: 30000,
        }, 'selected_ok'));
        if (!scope.isActive()) return;

        if (result.needs_verification) return requireVerification(result);
        if (!result.success) {
            renderFeedback({
                tone: 'error',
                message: result.message || '选课提交失败，请稍后重试。',
                requireMember: Boolean(result.require_member),
                showCheckSelected: !result.require_member,
            });
            return;
        }

        if (result.data) {
            viewState.overview = result.data;
        }
        viewState.selectedKcIds.clear();
        renderAvailableCourses();

        const messages = Array.isArray(result.messages) && result.messages.length
            ? result.messages
            : [result.selected_ok ? '选课成功！' : '已收到教务系统响应，请前往已选课程核对。'];
        renderFeedback({
            tone: result.selected_ok ? 'success' : 'warning',
            messages,
            showCheckSelected: true,
        });
        el('cs-feedback')?.scrollIntoView?.({ block: 'nearest' });
    } catch (error) {
        if (error?.name === 'AbortError' || !scope.isActive()) return;
        requireVerification();
    } finally {
        if (scope.isActive()) {
            setBusy(false);
            renderSubmitBar();
        }
    }
}

export async function loadSelectedCourses() {
    const operation = resources.capture();
    const scope = resources.capture();
    setBusy(true);
    renderFeedback({ loading: true, message: '正在查询当前已选课程...' });

    try {
        const result = await operation.wait(selectionRequest('/api/course_selection/selected', {
            timeout: 25000,
        }));
        if (!scope.isActive()) return;

        if (!result.success) {
            viewState.selectedData = null;
            renderSelectedCoursesPanel();
            renderFeedback({
                tone: 'error',
                message: result.message || '获取已选课程失败，请稍后重试。',
                requireMember: Boolean(result.require_member),
                showRetry: !result.require_member,
            });
            return;
        }

        if (!Array.isArray(result.data?.sections) || result.data.verified === false) {
            throw new Error('无法确认已选课程列表，请稍后刷新核对。');
        }
        viewState.needsVerification = false;
        viewState.selectedData = result.data;
        renderSelectedCoursesPanel();
        if (Array.isArray(viewState.selectedData.messages) && viewState.selectedData.messages.length) {
            renderFeedback({ tone: 'warning', messages: viewState.selectedData.messages });
        } else {
            renderFeedback(null);
        }
    } catch (error) {
        if (error?.name === 'AbortError' || !scope.isActive()) return;
        renderFeedback({
            tone: 'error',
            message: error?.message || '获取已选课程失败，请检查网络后重试。',
            showRetry: true,
        });
    } finally {
        if (scope.isActive()) setBusy(false);
    }
}

export async function dropSelectedCourse(course) {
    if (viewState.busy || viewState.needsVerification || !course?.droppable || !course?.drop_href) return;
    const operation = resources.capture();
    const scope = resources.capture();
    const label = course.course_seq
        ? `${course.course_name || course.course_id}（课序号 ${course.course_seq}）`
        : (course.course_name || course.course_id || '该课程');

    const confirmed = await operation.wait(requestUiConfirmation({
        title: '确认退课',
        message: `确定要退选「${label}」吗？\n\n退课后名额将立即释放，可能无法重新选回。是否继续？`,
        confirmText: '确认退课',
        cancelText: '取消',
        danger: true,
    }));
    if (!confirmed || !scope.isActive() || viewState.busy || viewState.needsVerification) return;

    const requestId = makeRequestId();
    setBusy(true);
    renderFeedback({ loading: true, message: `正在退选「${course.course_name || course.course_id}」...` });

    try {
        const result = await operation.wait(selectionRequest('/api/course_selection/drop', {
            method: 'POST',
            body: JSON.stringify({
                drop_href: course.drop_href,
                course_id: course.course_id || '',
                course_seq: course.course_seq || '',
                request_id: requestId,
            }),
            timeout: 30000,
        }, 'dropped_ok'));
        if (!scope.isActive()) return;

        if (result.needs_verification) return requireVerification(result);
        if (!result.success) {
            renderFeedback({
                tone: 'error',
                message: result.message || '退课失败，请刷新已选课程核对后重试。',
                requireMember: Boolean(result.require_member),
                showRetry: !result.require_member,
                retryLabel: '刷新已选课程',
            });
            return;
        }

        if (result.data) {
            viewState.selectedData = result.data;
        }
        viewState.overviewDirty = true;
        renderSelectedCoursesPanel();

        const messages = Array.isArray(result.messages) && result.messages.length
            ? result.messages
            : [result.dropped_ok ? `已成功退选「${course.course_name || course.course_id}」。` : '未能确认退课结果，请刷新核对。'];
        renderFeedback({
            tone: result.dropped_ok ? 'success' : 'warning',
            messages,
        });
        el('cs-feedback')?.scrollIntoView?.({ block: 'nearest' });
    } catch (error) {
        if (error?.name === 'AbortError' || !scope.isActive()) return;
        requireVerification();
    } finally {
        if (scope.isActive()) setBusy(false);
    }
}

function bindEvents() {
    resources.listen(el('cs-view-available'), 'click', () => switchCourseSelectionView('available'));
    resources.listen(el('cs-view-selected'), 'click', () => switchCourseSelectionView('selected'));
    resources.listen(el('cs-refresh-btn'), 'click', () => {
        if (viewState.busy) return;
        if (viewState.mode === 'selected') loadSelectedCourses();
        else loadCourseSelectionOverview(currentQueryContext());
    });
    resources.listen(el('cs-scheme-select'), 'change', event => {
        if (viewState.busy) return;
        const [fajhh = '', xdlxdm = ''] = String(event.target.value || '').split('|');
        viewState.serverFilterValues = {};
        loadCourseSelectionOverview({ fajhh, xdlxdm });
    });
    resources.listen(el('cs-local-search'), 'input', event => {
        viewState.localSearch = event.target.value || '';
        renderAvailableCourses();
    });
    resources.listen(el('cs-only-remaining'), 'change', event => {
        viewState.onlyRemaining = Boolean(event.target.checked);
        renderAvailableCourses();
    });
    resources.listen(el('cs-only-selectable'), 'change', event => {
        viewState.onlySelectable = Boolean(event.target.checked);
        renderAvailableCourses();
    });
    resources.listen(el('cs-server-filter-form'), 'submit', event => {
        event.preventDefault();
        runServerFilter({ page: null, reset: false });
    });
    resources.listen(el('cs-filter-reset-btn'), 'click', () => {
        const form = el('cs-server-filter-form');
        if (form) form.reset();
        runServerFilter({ page: null, reset: true });
    });
    resources.listen(el('cs-clear-btn'), 'click', () => {
        viewState.selectedKcIds.clear();
        renderAvailableCourses();
    });
    resources.listen(el('cs-submit-btn'), 'click', () => submitSelectedCourses());
}

export function mountCourseSelection() {
    resetViewState();
    viewState.owner = state.currentUsername;
    const search = el('cs-local-search');
    if (search) search.value = '';
    const onlyRem = el('cs-only-remaining');
    if (onlyRem) onlyRem.checked = false;
    const onlySel = el('cs-only-selectable');
    if (onlySel) onlySel.checked = false;
    syncViewButtons();
    renderAvailableCourses();
    renderSelectedCoursesPanel();
    bindEvents();
    return loadCourseSelectionOverview();
}

export function unmountCourseSelection() {
    resources.dispose();
    resetViewState();
}
