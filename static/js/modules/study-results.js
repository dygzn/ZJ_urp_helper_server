import { findStudyRooms, fetchStudyPlan, addStudySessions, overlap, remainingSlots } from './study-plan.js';
import { state } from './store.js';
import { switchPage, focusCurrentPage } from './router.js';

const clock = n => [Math.floor(n / 60), n % 60].map(x => String(x).padStart(2,'0')).join(':');
const minute = value => {
    const [h,m] = value.split(':').map(Number);
    return h * 60 + m;
};
const span = s => clock(s.start) + '–' + clock(s.end);
function shortRoom(name, campus, building) {
    const local = campus && name.startsWith(campus + ' ') ? name.slice(campus.length + 1) : name;
    const block = building?.match(/^(?:仙林(?:校区)?)?(?:教学楼|教学|教)?[-(]?([ABC])\)?(?:教学楼|楼|栋|座)?$/)?.[1];
    if (block && local.startsWith(building + ' ')) {
        const number = local.slice(building.length + 1).replace(new RegExp('^(?:(?:教)?' + block + ')?-?(?=[0-9])'), '');
        return '教' + block + number;
    }
    return local.replace(/\s/g, '');
}
const weekday = n => '周' + '一二三四五六日'[n-1];
const dateLabel = (monday, day) => new Date(Date.parse(monday) + (day-1)*86400000).toISOString().slice(5,10).replace('-', '/');
function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
}

export function mountFinderResults(page, scope, trigger) {
    const dialog = page.querySelector('.finder-dialog');
    const $ = selector => dialog.querySelector(selector);
    const body = $('.finder-body'), title = $('#finder-title'), tools = $('.finder-tools');
    const sort = $('.finder-sort'), results = $('.finder-results'), source = $('.finder-source');
    const change = $('.finder-change'), save = $('.finder-save'), message = $('.finder-message');
    const dismiss = $('.finder-close');
    const walkSort = sort.querySelector('[value="walk"]');
    let request, query, data, phase, prior, selected, saving = false;
    const account = state.currentUsername, generation = state.academicCacheGeneration;
    const sameAccount = () => state.currentUsername === account && state.academicCacheGeneration === generation;
    const roomName = ({name, building}) => shortRoom(name, query.campus, building);

    function close() {
        if (saving) return;
        request?.abort();
        dialog.close();
        trigger.focus({preventScroll:true});
    }

    function say(text, error=false) {
        message.textContent = text;
        message.classList.toggle('finder-warning',error);
    }

    function roomList(item) {
        const list = el('div',null,'finder-rooms');
        list.setAttribute('role','radiogroup');
        list.setAttribute('aria-label',weekday(item.day) + ' ' + span(item) + ' 可用教室');
        for (const [index, choice] of item.ordered.entries()) {
            const label = el('label');
            const radio = el('input');
            Object.assign(radio, {type:'radio', name:'room-' + item.id, value:index, checked:index === item.index});
            radio.dataset.choose = item.id;
            label.append(radio,el('span',roomName(choice.segments[0])));
            list.append(label);
        }
        return list;
    }

    function selectRoom(item, index) {
        item.index = index;
        item.chosen = {...item.ordered[index].segments[0]};
    }

    function renderDay(item) {
        const section = item.section;
        section.replaceChildren();
        const header = el('div',null,'finder-line');
        const heading = el('div');
        if (query.weekly) heading.append(el('strong',weekday(item.day) + '　' + dateLabel(data.monday,item.day)));
        if (item.adjusted) heading.append(el('div',span(item)));
        header.append(heading);
        if ((query.weekly || data.days.length > 1) && item.chosen) {
            const toggle = el('button',item.skip ? '恢复' : '跳过','btn-secondary');
            toggle.type = 'button';
            toggle.dataset.skip = item.id;
            header.append(toggle);
        }
        if (query.weekly || item.adjusted) section.append(header);
        if (item.skip) section.append(el('p',item.adjusted ? '已跳过这一段。' : '已跳过这一天。'));
        else if (!item.chosen) section.append(el('p', item.reason || '没有可选教室，请调整筛选条件。'));
        else if (!query.weekly) section.append(roomList(item));
        else if (item.ordered.length === 1) section.append(el('strong',roomName(item.chosen)));
        else {
            const details = el('details',null,'finder-expand');
            details.append(el('summary',roomName(item.chosen)),roomList(item));
            section.append(details);
        }
        save.hidden = !data.days.some(d => d.chosen && !d.skip);
    }

    function sortDays() {
        const rank = choice => choice[sort.value === 'low' ? 'floor' : 'walk'] ?? Infinity;
        for (const item of data.days) {
            item.ordered = [...item.choices];
            if (sort.value !== 'default') item.ordered.sort((a,b)=>rank(a)-rank(b));
            if (item.ordered.length) selectRoom(item,0);
            renderDay(item);
        }
        body.scrollTop = 0;
        say('');
    }

    function render() {
        phase = 'choices';
        change.textContent = '修改条件';
        save.textContent = query.weekly ? '预览自习安排' : '加入日程表';
        const ordered = data.days.some(d => d.adjusted) ? data.days : [...data.days].sort((a,b)=>Number(!!b.chosen)-Number(!!a.chosen));
        results.replaceChildren(...ordered.map(item => item.section));
        tools.hidden = false;
        sort.hidden = !data.days.some(item=>item.ordered.length > 1);
        $('.finder-summary').textContent = query.weekly ? '第 ' + data.week + ' 周 · ' +
            new Set(data.days.filter(d => d.choices.length).map(d => d.day)).size + ' 天可安排' : query.date.slice(5).replace('-', '/') + ' · ' + weekday(data.days[0].day);
        save.hidden = !data.days.some(d=>d.chosen && !d.skip);
        source.textContent = data.days.some(d => d.adjusted) ? '已避开课程和考试，按空档分别选教室。' : '';
        if (data.unchecked) say('未读取到个人课表，请核对上课时间。',true);
        body.scrollTop = 0;
    }

    function editTimes(item) {
        const edit = el('details',null,'finder-info');
        edit.append(el('summary','调整自习时间'));
        const row = el('div',null,'finder-grid');
        for (const [key,text] of [['start','开始'],['end','结束']]) {
            const label = el('label',text);
            const input = el('input');
            Object.assign(input,{type:'time',value:clock(item.chosen[key]),min:clock(item.start),max:clock(item.end)});
            Object.assign(input.dataset,{time:key,day:item.id});
            label.append(input);
            row.append(label);
        }
        edit.append(el('p','可在 ' + span(item) + ' 内调整。'),row);
        return edit;
    }

    function updateDraft() {
        selected = data.days.filter(d => d.chosen && !d.skip).map(({day,chosen}) => ({
            day, start:chosen.start, end:chosen.end, campus:query.campus, building:chosen.building, room:chosen.name,
        }));
        const keep = remainingSlots(prior.slots, selected);
        const conflicts = prior.slots.filter(slot=>selected.some(s=>overlap(slot,s)));
        const summary = $('.finder-review-summary');
        summary.replaceChildren(el('h4','第 ' + data.week + ' 周 · 共 ' + selected.length + ' 段'));
        if (keep.length) summary.append(el('p','保留其他 ' + keep.length + ' 段自习安排。'));
        if (conflicts.length) {
            summary.append(el('p','确认后仅替换以下自习与新安排重叠的部分。','finder-warning'));
            for (const slot of conflicts) {
                const location = slot.room ? shortRoom(slot.room, slot.campus, slot.building) : slot.building;
                summary.append(el('p',weekday(slot.day) + ' ' + span(slot) + ' ' + location));
            }
        }
        save.textContent = conflicts.length ? '确认替换' : '确认保存';
    }

    function reviewDay(item) {
        const section = el('section',null,'finder-review-day');
        const row = el('div',null,'finder-review');
        row.append(el('strong',dateLabel(data.monday,item.day) + ' ' + weekday(item.day) + '　' + span(item.chosen)),
            el('span',roomName(item.chosen)));
        section.append(row, editTimes(item));
        return section;
    }

    async function review() {
        const current = request;
        save.disabled = true;
        body.inert = true;
        say('正在核对已有计划…');
        try {
            const existing = await fetchStudyPlan(scope,query.first,data.week,current.signal);
            if (current.signal.aborted || !scope.isActive()) return;
            prior = existing;
            phase = 'confirm';
            title.textContent = '确认自习安排';
            tools.hidden = true;
            results.replaceChildren(el('div',null,'finder-review-summary'));
            for (const item of data.days) {
                if (item.chosen && !item.skip) results.append(reviewDay(item));
            }
            updateDraft();
            source.textContent = '确认后同步到日程表和首页。教室占用如有变化，将重新校验。';
            change.textContent = '返回推荐';
            say('');
            body.scrollTop = 0;
        } catch (err) {
            if (!current.signal.aborted && scope.isActive()) say(err.message,true);
        } finally {
            if (current === request) {
                save.disabled = body.inert = false;
                if (dialog.open) save.focus({preventScroll:true});
            }
        }
    }

    function offerSchedule() {
        phase = 'schedule';
        body.scrollTop = 0;
        change.hidden = true;
        save.textContent = query.weekly ? '查看周课表' : '查看当天安排';
    }

    function verifySave() {
        title.textContent = '保存结果待核对';
        results.replaceChildren(el('p','未收到完整的保存结果，请在日程表中核对这次自习。'));
        source.textContent = '';
        say('');
        offerSchedule();
    }

    function showSaved(saved) {
        // 保存结果还包含同周的旧自习，只回显这次选择后实际生效的教室和时间。
        const added = saved.entries.filter(entry => selected.some(slot =>
            slot.day === entry.day && entry.start >= slot.start && entry.end <= slot.end && slot.room === entry.name));
        if (!added.length) return verifySave();
        title.textContent = '已加入日程表';
        results.replaceChildren();
        for (const entry of added) {
            const line = el('div',null,'finder-review');
            line.append(el('strong',dateLabel(data.monday,entry.day) + ' ' + weekday(entry.day) + '　' + span(entry)),
                el('span',entry.name));
            results.append(line);
        }
        const partial = selected.some(slot => !added.some(e =>
            slot.day === e.day && slot.start === e.start && slot.end === e.end));
        source.textContent = '在日程表中点开自习，即可调整或取消。';
        say(partial ? '部分时段已被占用，仅加入了上面的安排。' : '');
        offerSchedule();
    }

    async function confirm() {
        if (saving) return;
        const current = request;
        saving = save.disabled = change.disabled = dismiss.disabled = body.inert = true;
        say('正在保存…');
        try {
            const saved = await addStudySessions(scope, prior, selected);
            if (current.signal.aborted || !scope.isActive()) return;
            if (saved.not_saved) {
                say('所选时段已不可用，原安排已保留。请返回推荐重新选择。',true);
                save.hidden = true;
                return;
            }
            showSaved(saved);
        } catch (err) {
            if (current.signal.aborted || !scope.isActive()) return;
            if (err.code === 'STUDY_WRITE_UNKNOWN') return verifySave();
            say(err.message,true);
            if (err.status === 409) save.hidden = true;
        } finally {
            saving = false;
            if (current === request) {
                save.disabled = change.disabled = dismiss.disabled = body.inert = false;
                if (dialog.open) (save.hidden ? change : save).focus({preventScroll:true});
            }
        }
    }

    scope.listen(results,'click',event=>{
        const id = event.target.closest('[data-skip]')?.dataset.skip;
        if (!id) return;
        const item = data.days.find(d=>d.id===id);
        item.skip = !item.skip;
        renderDay(item);
        item.section.querySelector('[data-skip]').focus({preventScroll:true});
    });
    scope.listen(results,'change',event=>{
        const input = event.target;
        const id = input.dataset.choose || input.dataset.day;
        const item = data.days.find(d=>d.id===id);
        if (!item) return;
        say('');
        if (input.dataset.choose) {
            selectRoom(item,Number(input.value));
            const summary = item.section.querySelector('.finder-expand > summary');
            if (summary) summary.textContent = roomName(item.chosen);
            return;
        }
        const section = input.closest('.finder-review-day');
        const range = {...item.chosen,[input.dataset.time]:minute(input.value)};
        if (!(range.start >= item.start && range.end <= item.end && range.end > range.start)) {
            input.value = clock(item.chosen[input.dataset.time]);
            say('请在本段空档内选择有效的起止时间。',true);
            return;
        }
        item.chosen = range;
        section.querySelector('.finder-review strong').textContent =
            dateLabel(data.monday,item.day) + ' ' + weekday(item.day) + '　' + span(range);
        updateDraft();
    });
    scope.listen(sort,'change',sortDays);
    scope.listen(change,'click',()=>{
        if (phase !== 'confirm') return close();
        title.textContent = query.weekly ? '一周自习推荐' : '推荐教室';
        say('');
        render();
    });
    scope.listen(save,'click',()=>{
        if (!sameAccount()) return say('账号已切换，请重新查找自习教室。',true);
        if (phase === 'choices') return review();
        if (phase === 'confirm') return confirm();
        if (phase === 'schedule') {
            close();
            switchPage('schedule',{scheduleWeek:data.week, scheduleDay:query.weekly ? null : selected[0].day});
            focusCurrentPage('schedule');
        }
    });
    scope.listen(dismiss,'click',close);
    scope.listen(dialog,'cancel',e=>{ e.preventDefault(); close(); });
    scope.listen(dialog,'click',e=>{ if (e.target === dialog) close(); });
    scope.addCleanup(()=>{ if (dialog.open) dialog.close(); });

    return async function open(options,xianlin) {
        if (dialog.open) return;
        query = options;
        const current = request = new AbortController();
        phase = 'loading';
        title.textContent = query.weekly ? '一周自习推荐' : '推荐教室';
        change.textContent = '修改条件';
        save.hidden = tools.hidden = true;
        body.inert = save.disabled = change.disabled = dismiss.disabled = change.hidden = false;
        sort.value = 'default';
        if (xianlin) sort.insertBefore(walkSort, sort.querySelector('[value="low"]'));
        else walkSort.remove();
        results.replaceChildren(el('p','正在匹配教室…'));
        source.textContent = '';
        say('');
        dialog.showModal();
        body.scrollTop = 0;
        try {
            const response = await findStudyRooms(scope,query,current.signal);
            if (current.signal.aborted || !scope.isActive()) return;
            data = response;
            for (const item of data.days) {
                item.start ??= query.start;
                item.end ??= query.end;
                item.adjusted = item.start !== query.start || item.end !== query.end;
                item.id = item.adjusted ? item.day + '-' + item.start : String(item.day);
                item.section = el('section',null,'finder-day');
            }
            sortDays();
            render();
        } catch (err) {
            if (current.signal.aborted || !scope.isActive()) return;
            results.replaceChildren(el('p',err.message || '查找失败，请重试。','finder-warning'));
        }
    };
}
