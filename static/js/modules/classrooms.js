import { pageResources } from './lifecycle.js';
import { state } from './store.js';
import { switchPage, focusCurrentPage } from './router.js';
import { mountStudyRange } from './study-range.js';
import { mountStudyFinder } from './study-finder.js';
import { requestClassrooms, fetchStudyPlan, saveStudyPlan, previewStudyPlan, legacyStudySlots, remainingSlots, overlap } from './study-plan.js';

const weekdays = '一二三四五六日';
const clock = n => [Math.floor(n / 60), n % 60].map(x => String(x).padStart(2, '0')).join(':');
const interval = item => clock(item.start) + ' – ' + clock(item.end);
const normalize = text => text.normalize('NFKC').toLowerCase().replace(/\s/g, '');
function element(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
}

export function mountClassrooms(page, { editStudy = null, findStudy = false } = {}) {
    const scope = pageResources('classrooms').capture();
    const $ = selector => page.querySelector(selector);
    const all = selector => Array.from(page.querySelectorAll(selector));
    const date = $('#study-date'), campus = $('#study-campus'), building = $('#study-building');
    const status = $('.study-status'), description = $('.study-description');
    const dialog = $('.study-close').closest('dialog'), trigger = $('.study-query'), caution = $('.study-caution');
    const period = $('#study-period'), search = $('#study-room'), options = $('#study-room-options');
    const list = $('.study-alternatives'), more = $('.study-more'), error = $('.study-error');
    const submit = $('.study-submit'), saved = $('.study-saved'), feedback = $('.study-feedback');
    const range = mountStudyRange($('.study-time'), scope, changed);
    const account = state.currentUsername;
    let weekly = false, config, request, matches = [], limit;
    const cancel = $('.study-cancel'), refresh = $('.study-refresh');
    const week = $('.study-week-select'), generate = $('.study-generate'), apply = $('.study-apply');
    const discard = $('.study-discard'), view = $('.study-view'), notice = $('.study-plan-note');
    let original, plan, editing, pending = false, dirty = false;
    let verificationError = null;
    const finder = mountStudyFinder(page, scope, () => {
        setMode('plan');
        $('.study-plan-back').focus();
    });

    function syncControls() {
        const locked = pending || !!editing;
        week.disabled = locked || dirty;
        refresh.disabled = locked || dirty;
        all('[data-mode]').forEach(b => { b.disabled = locked || dirty || !config; });
        saved.querySelectorAll('button').forEach(b => { b.disabled = locked; });
        generate.hidden = !!editing || dirty;
        generate.disabled = pending || !plan;
        $('.study-import').hidden = locked || dirty || !plan || plan.confirmed || !legacyStudySlots(config.first).length;
        for (const control of [$('.study-time'), $('.study-controls > .study-place')]) {
            control.toggleAttribute('inert', dirty && !editing);
        }
        $('.study-plan-back').disabled = locked || dirty;
        generate.textContent = original?.confirmed ? '重新规划并预览' : '按整周空档生成计划';
        cancel.hidden = apply.hidden = !editing;
        discard.hidden = !dirty || !!editing;
        submit.disabled = locked || !dirty;
        submit.hidden = !dirty || !!editing;
        view.hidden = dirty || !!editing || !original?.confirmed;
        view.disabled = pending;
        $('.study-controls').toggleAttribute('inert', pending);
        $('.study-edit-label').textContent = editing ? '调整周' + weekdays[editing.slot.day - 1] + '的自习时间' : '每天的自习范围';
        $('.study-plan-heading h3').textContent = dirty ? '计划预览 · 未保存' : original?.confirmed ? '已确认的计划' : '自习计划预览';
        if (verificationError === 'SCHEDULE_UNVERIFIED' || plan?.schedule_verified === false) {
            notice.textContent = '无法核对本学期课程，已暂停安排自习。原计划仍保留，请到日程表更新课表。';
            return;
        }
        if (verificationError === 'EXAMS_UNVERIFIED' || plan?.exams_verified === false) {
            notice.textContent = '尚未核对最新考试安排，无法保证避开考试。' +
                (dirty || editing ? '当前修改尚未保存，请稍后重试。' :
                    plan?.confirmed ? '已保存的安排仍保留，请稍后刷新计划。' : '生成时将尝试更新考试安排。');
            return;
        }
        notice.textContent = dirty ? '确认保存后，本周安排才会同步到日程表和首页提醒。' :
            original?.confirmed ? '已同步到教务账号。重新规划只生成预览，确认后才会替换本周安排。' :
            '上课和考试时间会自动留出，其余空档安排自习，跳过短课间。';
    }

    function setMode(mode) {
        if (pending || editing || dirty) return;
        weekly = mode === 'plan';
        $('.finder').hidden = mode !== 'weekly';
        $('.study-layout').hidden = mode === 'weekly';
        $('.study-plan-back').hidden = !weekly;
        $('.classroom-panel').classList.toggle('study-once', !weekly);
        all('[data-mode]').forEach(el => el.setAttribute('aria-pressed', String(el.dataset.mode === (weekly ? 'weekly' : mode))));
        all('[data-weekly]').forEach(el => { el.hidden = !weekly; });
        all('[data-once]').forEach(el => { el.hidden = weekly; });
        feedback.textContent = error.textContent = '';
        if (weekly) {
            week.value = String(editStudy?.week || Math.min(25, Math.max(1, 1 + Math.floor(
                (Date.parse(date.value || config.date) - Date.parse(config.first)) / 604800000))));
            refreshPlan();
        } else if (config && mode === 'once') updateOptions();
    }

    function renderPlans() {
        saved.replaceChildren();
        if (!plan) return;
        if (!plan.slots.length) saved.append(element('li', dirty ? '本周没有保留的自习时段。' :
            plan.confirmed ? '本周已确认不安排自习。' : '选择计划周和时间范围，生成本周安排。'));
        plan.slots.forEach((slot, index) => {
            const row = element('li', '');
            const title = element('div', '');
            const label = '周' + weekdays[slot.day - 1] + '　' + interval(slot);
            title.append(element('strong', label));
            const skipped = plan.skipped?.find(item => item.day === slot.day && item.start === slot.start);
            const stops = plan.entries.filter(item => item.day === slot.day && item.start >= slot.start && item.end <= slot.end);
            if (skipped) title.append(element('small', '跳过，' + skipped.reason));
            for (const stop of stops) title.append(element('small', (stops.length > 1 ? interval(stop) + '　' : '') + stop.name));
            const actions = element('div', '');
            actions.className = 'study-plan-actions';
            for (const [action, name] of [['edit', '调整'], ['remove', '取消这次']]) {
                const button = element('button', name);
                button.type = 'button';
                button.className = 'btn-secondary';
                button.dataset[action] = index;
                button.setAttribute('aria-label', name + label);
                actions.append(button);
            }
            row.append(title, actions);
            saved.append(row);
        });
    }

    const selection = () => ({...range.get(), campus: campus.value, building: building.value});
    function setSelection(item) {
        range.set(item.start, item.end);
        campus.value = item.campus;
        buildings();
        building.value = item.building;
        for (const [control, name] of [[campus, item.campus], [building, item.building]]) {
            if (name && control.value !== name) control.add(new Option(name, name, true, true));
        }
    }

    function beginEdit(slot) {
        editing = {slot, previous: selection()};
        setSelection(slot);
        feedback.textContent = error.textContent = '';
        syncControls();
        $('.study-range-fields input').focus();
        $('.study-controls').scrollIntoView({block:'nearest'});
    }

    function endEdit() {
        if (editing) setSelection(editing.previous);
        editing = null;
    }

    function removeSlot(slot) {
        const keep = item => item.day !== slot.day || item.start < slot.start || item.end > slot.end;
        plan = {...plan, slots:plan.slots.filter(s => s !== slot), entries:plan.entries.filter(keep),
            skipped:(plan.skipped || []).filter(keep)};
        dirty = true;
        feedback.textContent = '已从预览移除，确认保存后生效。';
        renderPlans();
        syncControls();
    }

    async function perform(action) {
        if (pending || !weekly || account !== state.currentUsername) return;
        pending = true;
        error.textContent = '';
        feedback.textContent = '正在处理…';
        syncControls();
        try {
            const next = await action();
            if (!scope.isActive()) return;
            verificationError = null;
            plan = next.data;
            dirty = next.dirty;
            if (!dirty) original = plan;
            endEdit();
            feedback.textContent = next.message;
            if (!dirty && next.message) feedback.scrollIntoView({block: 'center'});
            renderPlans();
        } catch (err) {
            if (!scope.isActive()) return;
            feedback.textContent = '';
            if (['SCHEDULE_UNVERIFIED', 'EXAMS_UNVERIFIED'].includes(err.code)) verificationError = err.code;
            else if (err.status === 409) {
                endEdit();
                original = plan = null;
                dirty = false;
                renderPlans();
            }
            error.textContent = err.message || '操作失败，请稍后重试。';
            error.scrollIntoView({block:'nearest'});
        } finally {
            pending = false;
            if (scope.isActive()) syncControls();
        }
    }

    async function refreshPlan() {
        if (!weekly || pending || dirty || editing) return;
        original = plan = null;
        renderPlans();
        await perform(async () => ({
            data: await fetchStudyPlan(scope, config.first, Number(week.value)), dirty:false, message:'',
        }));
        if (!scope.isActive() || !plan || !editStudy) return;
        if (editStudy.revision !== plan.revision || editStudy.first !== plan.first) {
            editStudy = null;
            feedback.textContent = '计划已在其他设备或页面变更，请核对最新安排后再操作。';
            return;
        }
        const slot = plan.slots.find(s => s.day === editStudy.day && s.start <= editStudy.start && s.end >= editStudy.end);
        const remove = editStudy.remove;
        editStudy = null;
        if (!slot) feedback.textContent = '该时段已变更，请查看最新计划。';
        else if (remove) { removeSlot(slot); submit.scrollIntoView({block:'center'}); }
        else beginEdit(slot);
    }

    async function preview() {
        if (!plan || $('.study-range-error').textContent) return;
        let options = {...selection(), replace:!!original.confirmed};
        let additions;
        if (editing) {
            const slot = editing.slot;
            const next = {...slot, ...selection()};
            if (slot.campus !== next.campus || slot.building !== next.building) delete next.room;
            const other = plan.slots.filter(s => s !== slot);
            additions = remainingSlots([next], other);
            if (!additions.length) {
                error.textContent = '这个时间已有自习安排，原时段已保留。';
                return;
            }
            options = {slots:[...other, ...additions]};
        }
        await perform(async () => {
            const data = await previewStudyPlan(scope, original, options);
            if (!data.slots.length || (additions && !data.entries.some(e => additions.some(s => overlap(e,s))))) {
                throw new Error('这段时间没有可安排的空档，原计划已保留。');
            }
            const note = data.adjusted ? '已留出被占用的时间。' : '';
            return {data,dirty:true,message:note + '共 ' + data.slots.length + ' 段自习，可逐条调整或取消。'};
        });
        if (dirty && !editing) $('.study-plan-heading').scrollIntoView({block:'start'});
    }

    function buildings() {
        const names = campus.value ? config.buildings[campus.value] || [] :
            [...new Set(Object.values(config.buildings).flat())].sort();
        building.replaceChildren(new Option('全部教学楼', ''), ...names.map(name => new Option(name, name)));
    }

    function init(data) {
        config = data;
        finder.init(data);
        const dayLabel = n => new Date(Date.parse(data.first) + n * 86400000).toISOString().slice(5,10).replace('-', '/');
        week.replaceChildren(...Array.from({length:25}, (_, i) =>
            new Option('第 ' + (i+1) + ' 周　' + dayLabel(i*7) + ' 至 ' + dayLabel(i*7+6), i+1)));
        date.min = data.first;
        date.max = data.last;
        date.value = data.date;
        range.setPeriods(data.periods);
        const index = data.period - 1;
        const pairEnd = Math.min(index + 1 - index % 2, data.periods.length - 1);
        range.set(data.periods[index][0], data.periods[pairEnd][1]);
        period.replaceChildren(...data.periods.map(([a, b], i) =>
            new Option('第 ' + (i + 1) + ' 节　' + clock(a) + ' – ' + clock(b), i + 1)));
        period.value = String(data.period);
        search.value = '';
        campus.replaceChildren(new Option('全部校区', ''), ...data.campuses.map(name => new Option(name, name)));
        buildings();
        updateOptions();
        showWeek();
        all('[data-offset]').forEach(b => {
            const day = new Date(Date.parse(data.today) + Number(b.dataset.offset) * 86400000).toISOString().slice(0, 10);
            b.dataset.date = day;
            b.disabled = day < data.first || day > data.last;
        });
        all('[data-mode]').forEach(b => { b.disabled = false; });
    }

    function roomLabel(room) {
        if (room.exam) return room.course ? '有考试、有课' : '有考试';
        if (room.course) return '有课';
        return room.covered ? '未查到安排' : '暂无数据';
    }

    function showWeek() {
        if (!config) return;
        const offset = (Date.parse(date.value) - Date.parse(config.first)) / 86400000;
        $('.study-week').textContent = date.checkValidity()
            ? '第 ' + (Math.floor(offset / 7) + 1) + ' 周 · 周' + weekdays[offset % 7] : '';
    }

    function atLocation(room) {
        return (!campus.value || room.campus === campus.value) && (!building.value || room.building === building.value);
    }

    function updateOptions() {
        if (weekly || !config) return;
        options.replaceChildren(...config.rooms.filter(atLocation).map(room => new Option(room.name, room.name)));
    }

    function labelFor(room, tag) {
        const label = element(tag, roomLabel(room));
        if (room.exam || room.course) label.className = room.exam ? 'study-exam' : 'study-course';
        return label;
    }

    function showMore() {
        const batch = matches.slice(limit, limit + 12);
        for (const room of batch) {
            const row = element('li', '');
            row.append(element('strong', room.name), labelFor(room, 'small'));
            list.append(row);
        }
        limit += batch.length;
        more.hidden = matches.length <= limit;
    }

    function renderRooms(data) {
        const key = normalize(search.value);
        const rooms = data.rooms.filter(atLocation);
        const exact = rooms.find(room => normalize(room.name) === key);
        matches = exact ? [exact] : rooms.filter(room => normalize(room.name).includes(key));
        if (!matches.length) {
            status.textContent = data.total ? '没有匹配的教室，请检查楼名或房号。' : '本学期暂无教室数据';
            return;
        }
        caution.hidden = false;
        if (matches.length === 1) {
            const room = matches[0];
            status.replaceChildren(room.name, labelFor(room, 'span'));
            if (!room.covered && !room.exam && !room.course) {
                caution.textContent = '缺少本周排课记录，无法判断是否空闲。';
            }
        } else {
            status.textContent = '共 ' + matches.length + ' 间教室';
            limit = 0;
            showMore();
        }
    }

    function closeResults() {
        request?.abort();
        dialog.close();
        trigger.focus({preventScroll:true});
    }

    async function query() {
        if (!config) return loadOptions();
        if (weekly || dialog.open || !date.reportValidity()) return;
        const controller = new AbortController();
        request = controller;
        error.textContent = '';
        status.textContent = '正在查询教室…';
        description.textContent = date.value + ' · ' + period.selectedOptions[0].text;
        list.replaceChildren();
        more.hidden = caution.hidden = true;
        caution.textContent = '仅按已收录的课程和考试判断，请以现场为准。';
        dialog.showModal();
        dialog.querySelector('.study-results').scrollTop = 0;
        try {
            const data = await requestClassrooms(scope, {date:date.value, period:period.value}, controller.signal);
            if (!scope.isActive() || controller.signal.aborted) return;
            showMeta(data);
            renderRooms(data);
        } catch (err) {
            if (!scope.isActive() || controller.signal.aborted) return;
            status.textContent = err.message || '未能查询教室，请稍后重试。';
        }
    }

    function showMeta(data) {
        $('.study-meta').textContent = '已收录 ' + data.total + ' 间教室 · 汇总于 ' + data.updated_at;
    }

    function setFinderLoading(loading) {
        $('.finder').inert = loading;
        $('.finder-submit').textContent = loading ? '正在加载教室…' : '一键找自习教室';
    }

    async function loadOptions() {
        $('.study-controls').setAttribute('inert', '');
        trigger.textContent = '正在加载教室…';
        if (findStudy) {
            setMode('weekly');
            setFinderLoading(true);
        }
        error.textContent = '';
        try {
            const data = await requestClassrooms(scope, {});
            if (!scope.isActive()) return;
            init(data);
            showMeta(data);
            trigger.textContent = '查询教室';
            if (editStudy) setMode('plan');
        } catch (err) {
            if (!scope.isActive()) return;
            if (findStudy) setMode('once');
            trigger.textContent = '重新加载教室';
            error.textContent = err.message || '加载失败，请稍后重试。';
        } finally {
            if (scope.isActive() && findStudy) setFinderLoading(false);
            if (scope.isActive() && !pending) $('.study-controls').removeAttribute('inert');
        }
    }

    function changed() {
        feedback.textContent = error.textContent = '';
        if (!weekly) showWeek();
    }

    all('[data-mode]').forEach(b => {
        b.disabled = true;
        scope.listen(b, 'click', () => setMode(b.dataset.mode));
    });
    scope.listen($('.study-plan-back'), 'click', () => {
        setMode('weekly');
        $('.finder-manage').focus();
    });
    all('[data-offset]').forEach(b => scope.listen(b, 'click', () => { date.value = b.dataset.date; changed(); }));
    scope.listen(week, 'change', refreshPlan);
    scope.listen($('.study-import'), 'click', () => perform(async () => ({
        data:await previewStudyPlan(scope, original, {slots:legacyStudySlots(config.first)}),
        dirty:true, message:'本机旧计划已载入，请核对后确认保存。',
    })));
    scope.listen(generate, 'click', preview);
    scope.listen(apply, 'click', preview);
    scope.listen(discard, 'click', () => {
        plan = original;
        dirty = false;
        feedback.textContent = error.textContent = '';
        renderPlans();
        syncControls();
    });
    scope.listen(saved, 'click', event => {
        const target = event.target.closest('button');
        if (!target || !plan || pending || editing) return;
        if (target.dataset.edit !== undefined) beginEdit(plan.slots[Number(target.dataset.edit)]);
        else if (target.dataset.remove !== undefined) removeSlot(plan.slots[Number(target.dataset.remove)]);
    });
    scope.listen(cancel, 'click', () => {
        endEdit();
        error.textContent = '';
        syncControls();
        (saved.querySelector('button') || generate).focus();
    });
    scope.listen(refresh, 'click', refreshPlan);
    scope.listen(document, 'visibilitychange', () => {
        if (document.visibilityState === 'visible') refreshPlan();
    });
    scope.listen($('.study-view'), 'click', () => { switchPage('schedule', {scheduleWeek:Number(week.value)}); focusCurrentPage('schedule'); });
    scope.listen(date, 'change', changed);
    scope.listen(period, 'change', changed);
    scope.listen(campus, 'change', () => { buildings(); search.value = ''; updateOptions(); });
    scope.listen(building, 'change', () => { search.value = ''; updateOptions(); });
    scope.listen(search, 'keydown', event => {
        if (event.key !== 'Enter' || event.isComposing) return;
        event.preventDefault();
        query();
    });
    scope.listen(more, 'click', showMore);
    scope.listen(submit, 'click', () => {
        if (!dirty || editing) return;
        perform(async () => {
            const data = await saveStudyPlan(scope, original, plan.slots);
            if (data.not_saved) throw new Error('有时段已无空档，原计划已保留，请重新核对。');
            const message = data.adjusted ? '已避开被占用的时间，保存剩余自习安排。' : '已保存到当前教务账号。';
            return {data, dirty:false, message};
        });
    });
    scope.listen(trigger, 'click', query);
    scope.listen($('.study-close'), 'click', closeResults);
    scope.listen(dialog, 'cancel', event => { event.preventDefault(); closeResults(); });
    scope.listen(dialog, 'click', event => { if (event.target === dialog) closeResults(); });
    scope.addCleanup(() => { if (dialog.open) dialog.close(); });
    if (findStudy) scope.addCleanup(() => setFinderLoading(false));
    $('.study-controls > .study-place').removeAttribute('inert');
    $('.study-time').removeAttribute('inert');
    $('.study-meta').textContent = '';
    saved.replaceChildren();
    cancel.hidden = true;
    submit.hidden = true;
    setMode('once');
    return loadOptions();
}
