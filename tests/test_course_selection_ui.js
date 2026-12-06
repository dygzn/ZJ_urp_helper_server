const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const { installApi } = require('./helpers/browser-api');
const { readAppSource } = require('./helpers/app-source');

const rootDir = path.join(__dirname, '..');

test('ui-ux provides guest access copy for course-selection', () => {
    const uiUx = require(path.join(rootDir, 'static/js/ui-ux.js'));
    const copy = uiUx.getGuestAccessCopy('course-selection');
    assert.match(copy.title, /网上选课/);
    assert.equal(copy.button, '立即登录');
});

test('index.html exposes course-selection and selected/drop views cleanly', () => {
    const html = fs.readFileSync(path.join(rootDir, 'templates/index.html'), 'utf8');
    assert.match(html, /id="page-course-selection"/);
    assert.match(html, /data-page="course-selection" data-desktop-slot="primary"/);
    assert.match(html, /openHomeShortcut\('course-selection'\)/);
    assert.match(html, /css\/course-selection\.css/);
    assert.match(html, /id="cs-view-available"/);
    assert.match(html, /id="cs-view-selected"/);
    assert.match(html, /在线选课与退课/);
});

test('router selects the primary course-selection link and shows the guest lock', () => {
    const nodes = new Map();
    let document;
    function element(id, page) {
        const attributes = new Map(page ? [['data-page', page]] : []);
        const classes = new Set();
        const node = {
            id, textContent: '', innerHTML: '', hidden: false, isConnected: true,
            classList: {
                contains: name => classes.has(name),
                add: name => classes.add(name),
                remove: name => classes.delete(name),
                toggle(name, enabled) { if (enabled) classes.add(name); else classes.delete(name); },
            },
            setAttribute: (name, value) => attributes.set(name, String(value)),
            getAttribute: name => attributes.get(name) ?? null,
            removeAttribute: name => attributes.delete(name),
            querySelector: () => null,
            focus() { document.activeElement = this; },
        };
        return node;
    }

    const pages = ['home', 'schedule', 'grades', 'more', 'evaluation', 'lab', 'course-selection', 'feedback'];
    pages.forEach(p => {
        const el = element(`page-${p}`);
        const gate = element(`gate-${p}`);
        el.querySelector = sel => sel === '[data-page-access-gate]' ? gate : null;
        nodes.set(`page-${p}`, el);
        nodes.set(`gate-${p}`, gate);
    });
    const links = pages.map(p => element(`nav-${p}`, p));
    for (const id of ['page-title', 'sidebar', 'menu-trigger', 'desktop-nav-more', 'mobile-nav-more', 'overlay']) {
        nodes.set(id, element(id));
    }

    document = {
        readyState: 'complete',
        title: '',
        activeElement: null,
        body: element('body'),
        addEventListener() {},
        getElementById: id => nodes.get(id) || null,
        querySelector: () => null,
        querySelectorAll: sel => sel === '.nav-item' ? links
            : sel === '.page' ? pages.map(p => nodes.get(`page-${p}`)) : [],
    };

    const uiUx = require(path.join(rootDir, 'static/js/ui-ux.js'));
    const context = vm.createContext({
        document,
        console,
        TextEncoder,
        URPUI: uiUx,
        escapeHtml: s => String(s || ''),
        window: { matchMedia: query => ({ matches: query.includes('1100') }) },
        localStorage: { getItem: () => null, setItem() {} },
    });
    installApi(context);
    vm.runInContext(readAppSource(), context);
    vm.runInContext('isGuestMode = true;', context);

    context.switchPage('course-selection');
    assert.equal(nodes.get('page-title').textContent, '网上选课');
    assert.equal(document.title, '网上选课 - URP教务助手');
    const selectedLink = links.find(link => link.getAttribute('data-page') === 'course-selection');
    assert.equal(selectedLink.classList.contains('active'), true);
    assert.equal(selectedLink.getAttribute('aria-current'), 'page');
    assert.equal(nodes.get('desktop-nav-more').classList.contains('has-active-child'), false);
    assert.equal(nodes.get('mobile-nav-more').classList.contains('active'), true);
    assert.equal(nodes.get('page-course-selection').classList.contains('is-access-locked'), true);
    assert.equal(nodes.get('gate-course-selection').hidden, false);
    assert.match(nodes.get('gate-course-selection').innerHTML, /网上选课需要登录教务账号/);
});
