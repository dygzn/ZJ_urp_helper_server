/* 页面模板只改变外观。浏览器 Web 版液态玻璃是视觉近似，并非 Apple 原生材质。 */
(function () {
    'use strict';

    const storageKey = 'urp_ui_template';
    const colorStorageKey = 'urp_ui_color_mode';
    const themeMeta = document.querySelector('meta[name="theme-color"]');
    const siteIcon = document.querySelector('link[rel="icon"][data-classic-href]');
    const defaultIcon = siteIcon?.getAttribute('href');
    const canvasColor = themeMeta?.content || '#ffffff';
    const templates = [
        { id: 'workspace', name: '清晰工作台', description: '黑白与暖灰，突出日程和数据', canvas: canvasColor },
        { id: 'classic', name: '经典蓝', description: '原版蓝白配色与卡片布局', canvas: '#fafafa' },
        { id: 'glass', name: '液态玻璃', description: '通透材质，流动高光', canvas: '#e9e7e2' },
        { id: 'paper', name: '纸间书桌', description: '暖纸白与棕墨，像翻开一本笔记', canvas: '#f2eee4' },
        { id: 'garden', name: '苔庭', description: '灰绿与松色，柔和安静', canvas: '#edf1e8' },
        { id: 'clay', name: '陶土', description: '暖沙与赭红，轻轻叠起的纸板', canvas: '#f3e9df' },
    ];
    const choices = templates.map(template => template.id);
    const colorModes = ['light', 'dark', 'system'];
    const root = document.documentElement;
    const systemDark = window.matchMedia('(prefers-color-scheme: dark)');

    function syncMoreAppearance() {
        const label = document.getElementById('more-appearance-name');
        if (!label) return;
        const template = templates.find(item => item.id === root.dataset.uiTemplate) || templates[0];
        const modes = { light: '明', dark: '暗', system: '跟随系统' };
        label.textContent = template.name;
        document.getElementById('more-appearance-trigger')?.setAttribute(
            'aria-label', `外观，${template.name}，${modes[root.dataset.uiColorMode] || modes.system}`
        );
    }

    function syncThemeColor(choice) {
        const dark = root.dataset.colorScheme ? root.dataset.colorScheme === 'dark' : systemDark.matches;
        if (themeMeta) themeMeta.content = dark ? '#000000'
            : templates.find(template => template.id === choice)?.canvas || canvasColor;
    }

    function readColorMode() {
        try {
            const value = localStorage.getItem(colorStorageKey);
            return colorModes.includes(value) ? value : 'system';
        } catch (_) {
            return 'system';
        }
    }

    function syncResolvedScheme() {
        const mode = root.dataset.uiColorMode || 'system';
        root.dataset.colorScheme = mode === 'dark' || (mode === 'system' && systemDark.matches) ? 'dark' : 'light';
        syncThemeColor(root.dataset.uiTemplate);
    }

    function applyColorMode(value, persist) {
        const mode = colorModes.includes(value) ? value : 'system';
        root.dataset.uiColorMode = mode;
        syncResolvedScheme();
        syncMoreAppearance();
        if (persist) {
            try { localStorage.setItem(colorStorageKey, mode); } catch (_) { /* 存储不可用时仍即时生效。 */ }
        }
        document.querySelectorAll('input[name="ui-color-mode"]').forEach(input => {
            input.checked = input.value === mode;
        });
    }

    function readChoice() {
        try {
            const value = localStorage.getItem(storageKey);
            return choices.includes(value) ? value : 'workspace';
        } catch (_) {
            return 'workspace';
        }
    }

    function applyChoice(value, persist) {
        const choice = choices.includes(value) ? value : 'workspace';
        root.dataset.uiTemplate = choice;
        if (siteIcon) {
            const href = choice === 'classic' ? siteIcon.dataset.classicHref : defaultIcon;
            if (siteIcon.getAttribute('href') !== href) siteIcon.setAttribute('href', href);
        }
        syncThemeColor(choice);
        syncMoreAppearance();
        if (persist) {
            try { localStorage.setItem(storageKey, choice); } catch (_) { /* 浏览器禁止存储时仍可临时切换 */ }
        }
        document.querySelectorAll('input[name="ui-template"]').forEach(input => {
            input.checked = input.value === choice;
        });
    }

    applyChoice(readChoice(), false);
    applyColorMode(readColorMode(), false);
    systemDark.addEventListener('change', syncResolvedScheme);

    function createTrigger(container, className) {
        if (!container) return null;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = `appearance-trigger ${className}`;
        button.textContent = '外观';
        if (className === 'appearance-trigger-header') {
            const icon = document.querySelector('#more-appearance-trigger svg');
            if (icon) button.prepend(icon.cloneNode(true));
        }
        button.setAttribute('aria-haspopup', 'dialog');
        button.setAttribute('aria-controls', 'appearance-dialog');
        container.prepend(button);
        return button;
    }

    function initSnowPreference(dialog) {
        const key = 'urp_ui_snow';
        const toggle = dialog.querySelector('input[name="ui-snow"]');
        const reset = dialog.querySelector('.appearance-snow-reset');
        const description = dialog.querySelector('#appearance-snow-description');
        const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce), (forced-colors: active)');
        const source = document.body.dataset.snowSrc;
        const day = 24 * 60 * 60 * 1000;
        let preference = null;
        let midnight, stopSnow, loading;

        function shouldAnimate() {
            return root.dataset.uiSnow === 'on' && !reducedMotion.matches;
        }

        function syncEffect() {
            if (!shouldAnimate()) {
                stopSnow?.();
                stopSnow = null;
                return;
            }
            if (!source || document.hidden || stopSnow || loading) return;
            // 仅启用时加载。等待下载期间可能已经关闭开关或切换了系统偏好。
            loading = import(source).then(({ mountSnowfall }) => {
                if (shouldAnimate() && !document.hidden) stopSnow = mountSnowfall();
            }).catch(() => {
                if (shouldAnimate()) description.textContent = '暂时无法显示飘雪，请稍后重试';
            }).finally(() => { loading = null; });
        }

        function syncSnow() {
            const beijing = Date.now() + 8 * 60 * 60 * 1000;
            const month = new Date(beijing).getUTCMonth() + 1;
            const enabled = preference === 'on' || (preference === null && (month === 12 || month <= 2));
            window.clearTimeout(midnight);
            if (preference === null && !document.hidden) {
                midnight = window.setTimeout(syncSnow, day - beijing % day);
            }
            const value = enabled ? 'on' : 'off';
            if (root.dataset.uiSnow !== value) root.dataset.uiSnow = value;
            toggle.checked = enabled;
            if (preference === null && document.activeElement === reset) toggle.focus();
            reset.hidden = preference === null;
            description.textContent = reducedMotion.matches
                ? '根据系统设置，飘雪暂停'
                : enabled ? '按住横扫积雪，拖动两颗雪球堆雪人' : '12 月至次年 2 月默认开启';
            syncEffect();
        }

        function restorePreference(event) {
            try {
                if (event && event.storageArea !== localStorage) return;
                const value = localStorage.getItem(key);
                preference = value === 'on' || value === 'off' ? value : null;
            } catch (_) { /* 存储不可用时保留本页选择。 */ }
            syncSnow();
        }

        toggle.addEventListener('change', () => {
            preference = toggle.checked ? 'on' : 'off';
            try { localStorage.setItem(key, preference); } catch (_) { /* 本页即时生效。 */ }
            syncSnow();
        });
        reset.addEventListener('click', () => {
            preference = null;
            try { localStorage.removeItem(key); } catch (_) { /* 本页恢复季节默认。 */ }
            syncSnow();
        });
        window.addEventListener('storage', event => {
            if (event.key === key || event.key === null) restorePreference(event);
        });
        window.addEventListener('pageshow', syncSnow);
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) window.clearTimeout(midnight);
            else syncSnow();
        });
        reducedMotion.addEventListener('change', syncSnow);
        restorePreference();
        return syncSnow;
    }

    function initPicker() {
        const app = document.body.classList.contains('urp-app');
        const admin = document.body.classList.contains('urp-admin');
        if (!app && !admin) return;
        syncMoreAppearance();

        const triggers = app
            ? [createTrigger(document.querySelector('.header'), 'appearance-trigger-header'),
               createTrigger(document.querySelector('.sidebar-footer'), 'appearance-trigger-sidebar'),
               document.getElementById('more-appearance-trigger')]
            : [createTrigger(document.querySelector('.admin-header-actions'), 'appearance-trigger-admin')];

        const dialog = document.createElement('dialog');
        dialog.id = 'appearance-dialog';
        dialog.className = 'appearance-dialog';
        dialog.setAttribute('aria-labelledby', 'appearance-title');
        dialog.setAttribute('aria-describedby', 'appearance-description');
        dialog.innerHTML = `
            <div class="appearance-dialog-head">
                <div><h2 id="appearance-title">页面外观</h2><p id="appearance-description">即时切换，选择保存在当前浏览器</p></div>
                <button class="appearance-close" type="button" aria-label="关闭页面外观">关闭</button>
            </div>
            <fieldset class="appearance-color-fieldset">
                <legend>明暗模式</legend>
                <div class="appearance-color-options">
                    <label class="appearance-color-mode"><input type="radio" name="ui-color-mode" value="light"><span>明</span></label>
                    <label class="appearance-color-mode"><input type="radio" name="ui-color-mode" value="dark"><span>暗</span></label>
                    <label class="appearance-color-mode"><input type="radio" name="ui-color-mode" value="system"><span>跟随系统</span></label>
                </div>
            </fieldset>
            ${app ? `
                <div class="appearance-snow">
                    <label class="appearance-snow-option">
                        <span class="appearance-snow-toggle">
                            <input type="checkbox" role="switch" name="ui-snow" aria-labelledby="appearance-snow-label" aria-describedby="appearance-snow-description">
                            <span aria-hidden="true"></span>
                        </span>
                        <span class="appearance-snow-copy">
                            <strong id="appearance-snow-label">飘雪</strong>
                            <small id="appearance-snow-description"></small>
                        </span>
                    </label>
                    <button class="appearance-snow-reset" type="button" hidden>恢复自动</button>
                </div>` : ''}
            <h3 class="appearance-section-title">页面模板</h3>
            <div class="appearance-options" role="radiogroup" aria-label="页面模板">
                ${templates.map(template => `
                    <label class="appearance-option">
                        <input type="radio" name="ui-template" value="${template.id}">
                        <span class="appearance-preview appearance-preview-${template.id}" aria-hidden="true"><i></i><b></b><b></b></span>
                        <span class="appearance-option-copy"><strong>${template.name}</strong><small>${template.description}</small></span>
                    </label>`).join('')}
            </div>`;
        document.body.append(dialog);
        const syncSnow = app ? initSnowPreference(dialog) : null;

        let returnFocus = null;
        function closePicker() {
            dialog.close();
        }
        triggers.filter(Boolean).forEach(button => button.addEventListener('click', () => {
            returnFocus = button;
            dialog.classList.toggle('appearance-from-more', button.id === 'more-appearance-trigger');
            applyChoice(root.dataset.uiTemplate, false);
            applyColorMode(root.dataset.uiColorMode, false);
            syncSnow?.();
            dialog.showModal();
            document.body.classList.add('appearance-open');
            dialog.querySelector('input:checked')?.focus();
        }));
        dialog.querySelector('.appearance-close').addEventListener('click', closePicker);
        dialog.addEventListener('click', event => {
            if (event.target !== dialog) return;
            const bounds = dialog.getBoundingClientRect();
            if (event.clientX < bounds.left || event.clientX > bounds.right
                || event.clientY < bounds.top || event.clientY > bounds.bottom) closePicker();
        });
        dialog.addEventListener('change', event => {
            if (event.target?.name === 'ui-template') applyChoice(event.target.value, true);
            else if (event.target?.name === 'ui-color-mode') applyColorMode(event.target.value, true);
        });
        // 原生 dialog 隔离背景；补上 Tab 循环，并避免下层导航收到同一次按键。
        dialog.addEventListener('keydown', event => {
            event.stopPropagation();
            if (event.key !== 'Tab') return;
            const focusable = Array.from(dialog.querySelectorAll(
                'button:not([hidden]), input[type="radio"]:checked, input[name="ui-snow"]'
            ));
            const first = focusable[0];
            const last = focusable[focusable.length - 1];
            if (event.shiftKey && document.activeElement === first) {
                event.preventDefault();
                last.focus();
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault();
                first.focus();
            }
        });
        dialog.addEventListener('close', () => {
            document.body.classList.remove('appearance-open');
            if (returnFocus?.isConnected) returnFocus.focus({ preventScroll: true });
            returnFocus = null;
        });
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initPicker);
    else initPicker();
    window.addEventListener('storage', event => {
        if (event.key === storageKey || event.key === null) applyChoice(readChoice(), false);
        if (event.key === colorStorageKey || event.key === null) applyColorMode(readColorMode(), false);
    });
})();
