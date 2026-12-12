import { pageResources } from './lifecycle.js';
import { resetScheduleActionGesture, hideScheduleActions } from './schedule-gestures.js';
const resources = pageResources('schedule');

export function mountScheduleMenu() {
    const page = document.getElementById('page-schedule');
    const trigger = document.getElementById('schedule-mobile-more');
    const mobileNavTrigger = document.getElementById('mobile-nav-schedule');
    if (!page || !trigger) return;
    const root = document.documentElement;
    const narrow = window.matchMedia('(max-width: 1099px)');
    const mobile = window.matchMedia('(max-width: 768px)');
    const activeTrigger = () => (mobile.matches && mobileNavTrigger ? mobileNavTrigger : trigger);
    const sources = Array.from(document.querySelectorAll('[data-schedule-action]'));
    const originalControls = trigger.getAttribute('aria-controls');
    const originalPopup = trigger.getAttribute('aria-haspopup');
    const menu = document.createElement('dialog');
    menu.id = 'schedule-action-menu';
    menu.className = 'schedule-action-menu';
    menu.setAttribute('aria-labelledby', 'schedule-action-menu-title');
    menu.innerHTML = `<div class="schedule-action-menu-heading"><div class="schedule-action-menu-title-group"><h2 id="schedule-action-menu-title">日程表操作</h2><p id="schedule-action-menu-meta" class="schedule-action-menu-meta"></p></div><button type="button" class="schedule-action-menu-close">关闭</button></div><div class="schedule-action-menu-list" role="group" aria-label="日程表操作"></div>`;
    document.body.append(menu);
    const list = menu.querySelector('.schedule-action-menu-list');
    const meta = menu.querySelector('#schedule-action-menu-meta');
    const copies = new Map();
    let enabled = false;
    let restoreOnClose = true;
    let opener = null;

    function isEnabled() {
        return enabled;
    }

    function isExclusive() {
        return enabled && (mobile.matches || (root.dataset.uiTemplate === 'glass' && narrow.matches));
    }

    function restoreFocus() {
        if (!page.classList.contains('active') || document.querySelector('dialog[open], .modal.active')) return;
        const desktopTrigger = document.getElementById('schedule-more')?.querySelector('summary');
        const target = [opener, activeTrigger(), trigger, desktopTrigger].find(element => element?.getClientRects().length);
        target?.focus({ preventScroll: true });
    }

    function close({ restoreFocus: shouldRestore = true } = {}) {
        if (!menu.open) return;
        restoreOnClose = shouldRestore;
        menu.close();
        trigger.setAttribute('aria-expanded', 'false');
        mobileNavTrigger?.setAttribute('aria-expanded', 'false');
        document.body.classList.remove('schedule-action-menu-open');
    }

    function syncMenuMeta() {
        if (!meta) return;
        const weekValue = document.getElementById('week-select')?.value;
        const rangeText = (document.getElementById('schedule-mobile-range')?.textContent
            || document.getElementById('schedule-desktop-range')?.textContent || '').trim();
        const parts = [];
        if (weekValue) parts.push(`第 ${weekValue} 周`);
        if (rangeText && rangeText !== '学期日期待确认') parts.push(rangeText);
        meta.textContent = parts.join(' · ');
        meta.hidden = parts.length === 0;
    }

    function renderActions() {
        list.replaceChildren();
        copies.clear();
        syncMenuMeta();
        const thisWeekSource = mobile.matches ? document.getElementById('schedule-this-week') : null;
        const orderedSources = thisWeekSource ? [thisWeekSource, ...sources] : sources;
        orderedSources.forEach(source => {
            const action = document.createElement('button');
            action.type = 'button';
            action.className = 'schedule-action-menu-item';
            action.dataset.scheduleCommand = source.dataset.scheduleAction || 'this-week';
            action.textContent = source.textContent.trim();
            action.disabled = source.disabled;
            copies.set(source, action);
            resources.listen(action, 'click', () => {
                if (source.disabled) return;
                close({ restoreFocus: false });
                activeTrigger().focus({ preventScroll: true });
                source.click();
            });
            list.append(action);
        });
    }

    function positionMenu() {
        if (mobile.matches) {
            menu.style.removeProperty('left');
            menu.style.removeProperty('top');
            menu.dataset.placement = 'bottom';
            return;
        }
        const anchor = trigger.getBoundingClientRect();
        const bounds = menu.getBoundingClientRect();
        const inset = 12;
        const left = Math.max(inset, Math.min(anchor.right - bounds.width, innerWidth - bounds.width - inset));
        const below = anchor.bottom + 8;
        const above = anchor.top - bounds.height - 8;
        const top = below + bounds.height <= innerHeight - inset ? below
            : above >= inset ? above : Math.max(inset, innerHeight - bounds.height - inset);
        menu.style.left = `${left}px`;
        menu.style.top = `${top}px`;
        menu.dataset.placement = top < anchor.top ? 'above' : 'below';
    }

    function open() {
        if (!isEnabled() || !page.classList.contains('active') || menu.open) return;
        if (!isExclusive()) hideScheduleActions(false);
        renderActions();
        restoreOnClose = true;
        opener = document.activeElement;
        menu.showModal();
        positionMenu();
        trigger.setAttribute('aria-expanded', 'true');
        mobileNavTrigger?.setAttribute('aria-expanded', 'true');
        document.body.classList.add('schedule-action-menu-open');
        (list.querySelector('button:not(:disabled)') || menu.querySelector('.schedule-action-menu-close')).focus();
    }

    window.ScheduleActionsMenu = {
        isEnabled,
        isExclusive,
        isOpen: () => menu.open,
        open,
        close,
        toggle() { if (menu.open) close(); else open(); },
    };

    const sourceObserver = resources.observe(new MutationObserver(() => {
        copies.forEach((action, source) => {
            action.textContent = source.textContent.trim();
            action.disabled = source.disabled;
        });
    }));
    sources.forEach(source => sourceObserver.observe(source, { attributes: true, attributeFilter: ['disabled'], childList: true, characterData: true, subtree: true }));

    function syncMode() {
        close();
        const next = mobile.matches || (root.dataset.uiTemplate === 'glass' && narrow.matches);
        // Collapse the old panel through its normal path before enabling the new presentation.
        enabled = false;
        resetScheduleActionGesture();
        if (root.dataset.uiTemplate === 'glass' && narrow.matches) hideScheduleActions(false);
        enabled = next;
        page.classList.toggle('has-schedule-action-menu', enabled);
        page.classList.toggle('has-glass-action-menu', enabled && root.dataset.uiTemplate === 'glass');
        trigger.setAttribute('aria-controls', enabled ? menu.id : originalControls);
        if (enabled) trigger.setAttribute('aria-haspopup', 'dialog');
        else if (originalPopup) trigger.setAttribute('aria-haspopup', originalPopup);
        else trigger.removeAttribute('aria-haspopup');
        if (mobileNavTrigger) {
            if (enabled && mobile.matches) {
                mobileNavTrigger.setAttribute('aria-controls', menu.id);
                mobileNavTrigger.setAttribute('aria-haspopup', 'dialog');
                mobileNavTrigger.setAttribute('aria-expanded', String(menu.open));
            } else {
                mobileNavTrigger.removeAttribute('aria-controls');
                mobileNavTrigger.removeAttribute('aria-haspopup');
                mobileNavTrigger.removeAttribute('aria-expanded');
            }
        }
    }

    resources.listen(menu.querySelector('.schedule-action-menu-close'), 'click', () => close());
    resources.listen(menu, 'click', event => {
        if (event.target !== menu) return;
        const bounds = menu.getBoundingClientRect();
        if (event.clientX < bounds.left || event.clientX > bounds.right
            || event.clientY < bounds.top || event.clientY > bounds.bottom) close();
    });
    resources.listen(menu, 'close', () => {
        if (menu.open) return;
        trigger.setAttribute('aria-expanded', 'false');
        mobileNavTrigger?.setAttribute('aria-expanded', 'false');
        document.body.classList.remove('schedule-action-menu-open');
        if (restoreOnClose) restoreFocus();
    });
    resources.listen(menu, 'keydown', event => {
        event.stopPropagation();
        const buttons = Array.from(menu.querySelectorAll('button:not(:disabled)'));
        if (event.key === 'Tab') {
            if (event.shiftKey && document.activeElement === buttons[0]) {
                event.preventDefault();
                buttons[buttons.length - 1].focus();
            } else if (!event.shiftKey && document.activeElement === buttons[buttons.length - 1]) {
                event.preventDefault();
                buttons[0].focus();
            }
        } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            const index = buttons.indexOf(document.activeElement);
            buttons[(index + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length]?.focus();
        }
    });
    resources.observe(new MutationObserver(syncMode)).observe(root, { attributes: true, attributeFilter: ['data-ui-template'] });
    resources.listen(narrow, 'change', syncMode);
    resources.listen(mobile, 'change', syncMode);
    resources.listen(window, 'resize', () => close());
    resources.listen(window.visualViewport, 'resize', () => close());
    resources.addCleanup(() => {
        close({ restoreFocus: false });
        copies.clear();
        menu.remove();
        page.classList.remove('has-schedule-action-menu');
        page.classList.remove('has-glass-action-menu');
        trigger.setAttribute('aria-controls', originalControls);
        if (originalPopup) trigger.setAttribute('aria-haspopup', originalPopup);
        else trigger.removeAttribute('aria-haspopup');
        if (mobileNavTrigger) {
            mobileNavTrigger.removeAttribute('aria-controls');
            mobileNavTrigger.removeAttribute('aria-haspopup');
            mobileNavTrigger.removeAttribute('aria-expanded');
        }
        delete window.ScheduleActionsMenu;
    });
    syncMode();
}
