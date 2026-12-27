import { state } from './store.js';
import { mountFinderResults } from './study-results.js';

const minutes = value => {
    const [h, m] = value.split(':').map(Number);
    return h * 60 + m;
};
const time = n => [Math.floor(n / 60), n % 60].map(x => String(x).padStart(2, '0')).join(':');
const shift = (day, n) => new Date(Date.parse(day) + n * 86400000).toISOString().slice(0, 10);

export function mountStudyFinder(page, scope, manage) {
    const form = page.querySelector('.finder');
    const $ = selector => form.querySelector(selector);
    const field = name => form.elements.namedItem(name);
    const error = $('.finder-error'), details = $('.finder-details');
    const showResults = mountFinderResults(page, scope, $('.finder-submit'));
    const key = JSON.stringify(['urp-finder-v1', state.currentUsername]);
    const checkboxes = name => Array.from(form.querySelectorAll('input[name="' + name + '"]'));
    const checked = name => checkboxes(name).filter(el => el.checked && !el.parentElement.hidden).map(el => el.value);
    const isXianlin = () => field('campus').value.includes('仙林') && !field('campus').value.includes('高淳');
    const showField = (name, visible) => { field(name).closest('label').hidden = !visible; };
    let config, windows, dates;

    function init(data) {
        config = data;
        form.reset();
        error.textContent = '';
        details.open = false;
        const monday = shift(data.today, -((new Date(data.today).getUTCDay() + 6) % 7));
        dates = {today:data.today, tomorrow:shift(data.today, 1), week:monday, nextWeek:shift(monday, 7)};
        for (const option of field('scope').options) {
            const day = dates[option.value];
            option.disabled = !!day && (day < data.first || day > data.last);
        }
        field('scope').value = data.date === data.today ? 'today' : data.date === dates.tomorrow ? 'tomorrow' : 'date';
        Object.assign(field('date'), {min:data.first, max:data.last, value:data.date});
        field('campus').replaceChildren(...data.campuses.map(c => new Option(c,c)));
        const preferred = data.campuses.find(c => c.includes(data.default_campus));
        if (preferred) field('campus').value = preferred;
        field('dorm').replaceChildren(new Option('暂不设置',''));
        for (const [area, count] of Object.entries({A:7, B:6, C:9, D:8})) {
            const group = document.createElement('optgroup');
            group.label = area + ' 区';
            group.append(new Option(area + ' 区附近', area));
            for (let i=1; i<=count; i++) group.append(new Option(area + i + ' 栋', area+i));
            field('dorm').append(group);
        }
        field('floor').replaceChildren(new Option('不限',''));
        for (let n=1; n<=10; n++) {
            field('floor').add(new Option('仅 ' + n + ' 楼',String(n)));
            if (n > 1) field('floor').add(new Option(n + ' 楼及以下','max'+n));
        }
        field('remember').parentElement.hidden = !!state.temporarySessionExpiresAt;
        let stored;
        if (!state.temporarySessionExpiresAt) {
            try { stored = JSON.parse(localStorage.getItem(key)); } catch { /* 存储不可用仍可查询 */ }
        }
        if (data.campuses.includes(stored?.campus)) field('campus').value = stored.campus;
        buildings();
        if (stored && stored.campus === field('campus').value && Array.isArray(stored.preferences) && Array.isArray(stored.buildings)) {
            restorePreferences(stored);
            field('remember').checked = true;
        }
        sync();
    }

    function buildings() {
        const current = field('period').value;
        const zone = Object.keys(config.campus_periods || {}).find(z => field('campus').value.includes(z));
        const periods = config.campus_periods?.[zone] || config.periods;
        windows = {all:[periods[0][0], periods[9][1]], am:[periods[0][0],periods[3][1]], pm:[periods[4][0],periods[7][1]], night:[periods[8][0],periods[9][1]]};
        for (const [key, label] of Object.entries({all:'全天', am:'上午', pm:'下午', night:'晚上'})) {
            const [a,b] = windows[key];
            field('period').querySelector('[value="' + key + '"]').textContent = label + '　' + time(a) + '–' + time(b);
        }
        field('period').querySelector('optgroup').replaceChildren(...periods.map(([a,b], i) => {
            windows['p' + i] = [a,b];
            return new Option('第 ' + (i+1) + ' 节 ' + time(a) + '–' + time(b), 'p' + i);
        }));
        field('period').value = current;
        updateTimes();
        const names = config.buildings[field('campus').value] || [];
        $('.finder-buildings').replaceChildren(...names.map(name => {
            const label = document.createElement('label');
            const box = document.createElement('input');
            Object.assign(box, {type:'checkbox', name:'buildings', value:name});
            label.append(box, name);
            return label;
        }));
    }

    function updateTimes() {
        const range = windows[field('period').value];
        if (range) {
            field('start').value = time(range[0]);
            field('end').value = time(range[1]);
        }
    }

    function sync() {
        const xianlin = isXianlin();
        form.querySelectorAll('[data-xianlin]').forEach(el => { el.hidden = !xianlin; });
        showField('date', field('scope').value === 'date');
        for (const name of ['start','end']) showField(name, field('period').value === 'custom');
        const count = checked('buildings').length + checked('preferences').length
            + Number(!!field('floor').value);
        $('.finder-count').textContent = count ? '已选 ' + count + ' 项' : '';
    }

    function restorePreferences(stored) {
        for (const name of ['origin','dorm']) {
            const input = field(name);
            if (Array.from(input.options).some(o => o.value === stored[name])) input.value = stored[name];
        }
        const level = stored.floor || stored.maxFloor;
        if (Number.isInteger(level) && level >= 1 && level <= 99) {
            const value = stored.floor ? String(level) : 'max' + level;
            const floor = field('floor');
            if (!Array.from(floor.options).some(o => o.value === value)) {
                floor.add(new Option(level + ' 楼' + (stored.maxFloor ? '及以下' : ''), value));
            }
            floor.value = value;
        }
        for (const name of ['preferences','buildings']) {
            for (const box of checkboxes(name)) box.checked = stored[name].includes(box.value);
        }
    }

    const selectedDate = () => dates[field('scope').value] || field('date').value;

    function submit(event) {
        event.preventDefault();
        const scopeName = field('scope').value, day = selectedDate();
        const start = minutes(field('start').value), end = minutes(field('end').value);
        const floor = field('floor').value;
        const xianlin = isXianlin();
        const prefs = {
            campus:field('campus').value, buildings:checked('buildings'), preferences:checked('preferences'),
            floor:Number(floor) || 0, maxFloor:floor.startsWith('max') ? Number(floor.slice(3)) : 0,
            origin:xianlin ? field('origin').value : 'auto', dorm:xianlin ? field('dorm').value : '',
        };
        error.textContent = '';
        if (!prefs.campus) error.textContent = '本学期暂无可查询的校区。';
        else if (!day || day < config.first || day > config.last) error.textContent = '请选择学期内的日期。';
        else if (!(start >= 360 && end <= 1380 && end > start)) error.textContent = '请在 06:00 至 23:00 之间选择起止时间。';
        else if (!prefs.dorm && (prefs.origin === 'dorm' || prefs.preferences.some(p => ['dorm','return'].includes(p)))) {
            error.textContent = '请选择宿舍区或宿舍楼。';
            field('dorm').focus();
        }
        if (error.textContent) return;
        if (!state.temporarySessionExpiresAt && field('remember').checked) {
            try { localStorage.setItem(key, JSON.stringify(prefs)); }
            catch { error.textContent = '浏览器未能保存偏好，本次仍可查找。'; }
        }
        showResults({...prefs, start, end, date:day, first:config.first,
            weekly:['week','nextWeek'].includes(scopeName)}, xianlin);
    }

    scope.listen(form,'submit',submit);
    scope.listen($('.finder-manage'),'click',() => manage(selectedDate() || config.date));
    scope.listen(form,'change',event => {
        error.textContent = '';
        const name = event.target.name;
        if (name === 'campus') buildings();
        if (name === 'period') updateTimes();
        if (name === 'remember' && !event.target.checked && !state.temporarySessionExpiresAt) {
            try { localStorage.removeItem(key); } catch { /* 当前设备不提供存储 */ }
        }
        sync();
    });
    return {init};
}
