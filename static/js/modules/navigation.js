import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { focusUiElement, syncUiOverlay, toggleUiClass } from './ui.js';
import { focusCurrentPage, switchPage } from './router.js';
const resources = pageResources('navigation');

export function isDesktopWorkspace() {
    return Boolean(window.matchMedia?.('(min-width: 1100px)').matches);
}

export function isMobileWorkspace() {
    return Boolean(window.matchMedia?.('(max-width: 768px)').matches);
}

export function getSidebarTrigger() {
    return document.getElementById(isMobileWorkspace() ? 'mobile-nav-more' : 'menu-trigger');
}

export function initMobileWorkspaceLayout() {
    const query = window.matchMedia?.('(max-width: 768px)');
    const announcement = document.getElementById('announcement-trigger');
    const announcementSlot = document.getElementById('mobile-announcement-slot');
    const moreUsername = document.getElementById('more-account-name');
    const header = announcement?.parentElement;
    if (!query || !header) return;
    const sync = () => {
        closeSidebar({ restoreFocus: false });
        if (query.matches) {
            if (announcement && announcementSlot) announcementSlot.append(announcement);
        } else if (announcement) {
            const adSlot = document.getElementById('header-ad-slot');
            if (adSlot && adSlot.parentElement === header) header.insertBefore(announcement, adSlot);
            else header.append(announcement);
        }
    };
    query.addEventListener?.('change', sync);
    sync();
    const syncAccount = () => {
        const loggedIn = Boolean(state.currentUsername && !state.isGuestMode);
        const isTemp = Boolean(loggedIn && state.temporarySessionExpiresAt);
        for (const link of document.querySelectorAll('[data-admin-entry]')) {
            link.hidden = !loggedIn || state.adminEntryAccount !== state.currentUsername;
        }
        const displayName = loggedIn
            ? `${state.currentUsername}${isTemp ? ' · 临时' : ''}`
            : '访客';
        if (moreUsername) moreUsername.textContent = displayName;
        const headerAccountLabel = document.getElementById('header-account-label');
        const headerAccountTemp = document.getElementById('header-account-temp');
        const desktopAccount = document.querySelector?.('.desktop-account');
        if (headerAccountLabel) {
            headerAccountLabel.textContent = loggedIn ? state.currentUsername : '登录账号';
            if (headerAccountTemp) headerAccountTemp.hidden = !isTemp;
            desktopAccount?.setAttribute('title', loggedIn ? `当前账号：${displayName}` : '点击登录教务账号');
            desktopAccount?.setAttribute('aria-label', loggedIn ? `当前账号 ${displayName}，打开账号菜单` : '登录教务账号');
        } else if (desktopAccount) {
            desktopAccount.textContent = loggedIn ? displayName : '登录账号';
            desktopAccount.setAttribute('title', loggedIn ? `当前账号：${displayName}（点击换绑）` : '点击登录教务账号');
        }
        const popoverName = document.getElementById('header-account-popover-name');
        const popoverSession = document.getElementById('header-account-popover-session');
        const popoverMember = document.getElementById('header-account-popover-member');
        const popoverRebind = document.getElementById('header-account-rebind-btn');
        if (popoverName) popoverName.textContent = loggedIn ? state.currentUsername : '未登录';
        if (popoverSession) {
            popoverSession.textContent = !loggedIn
                ? '请先登录教务账号'
                : isTemp
                    ? '临时登录（最多 10 分钟，不保存密码）'
                    : '已长期绑定当前设备';
        }
        if (popoverRebind) {
            popoverRebind.textContent = loggedIn ? '切换 / 重新绑定账号' : '登录教务账号';
        }
        if (!loggedIn && popoverMember) {
            popoverMember.hidden = true;
            popoverMember.textContent = '';
        }
        const rebindBtn = document.querySelector?.('.sidebar-footer .rebind-btn');
        if (rebindBtn) {
            rebindBtn.textContent = loggedIn ? '换绑账号' : '登录账号';
        }
        const moreRebindBtn = document.getElementById('more-account-rebind');
        if (moreRebindBtn) {
            moreRebindBtn.textContent = loggedIn ? '换绑' : '登录';
            moreRebindBtn.setAttribute('aria-label', loggedIn ? '换绑教务账号' : '登录教务账号');
        }
        if (!loggedIn) {
            const moreMember = document.getElementById('more-account-member');
            if (moreMember) {
                moreMember.hidden = true;
                moreMember.textContent = '';
            }
        }
    };
    syncAccount();
    resources.addCleanup(store.subscribe((value, key) => {
        if (['currentUsername', 'adminEntryAccount', 'temporarySessionExpiresAt', 'isGuestMode'].includes(key)) syncAccount();
    }));
}

export function createDesktopWorkspaceLayout(scope = resources) {
    if (typeof document.querySelector !== 'function') return () => {};
    const sidebar = document.getElementById('sidebar');
    const nav = sidebar?.querySelector('.sidebar-nav');
    const host = document.getElementById('desktop-navigation');
    const navMore = document.getElementById('desktop-nav-more');
    const accountMenu = document.getElementById('header-account-menu');
    const memberSlot = document.getElementById('desktop-member-slot');
    const actions = document.querySelector('.schedule-data-actions');
    const more = document.getElementById('schedule-more');
    if (!nav || !host || !navMore || !actions || !more) return () => {};
    const navNodes = Array.from(nav.children);
    const links = Array.from(nav.querySelectorAll('.nav-item'));
    const buttons = Array.from(actions.querySelectorAll(':scope > button'));
    const menus = [navMore, accountMenu, more].filter(Boolean);
    menus.forEach(menu => {
        scope.listen(menu, 'click', event => {
            if (event.target.closest('button, a')) menu.querySelector('summary').focus();
        }, true);
        scope.listen(menu, 'click', event => {
            if (event.target.closest('button, a')) menu.open = false;
        });
        scope.listen(menu, 'keydown', event => {
            if (event.key === 'Escape' && menu.open) {
                menu.open = false;
                menu.querySelector('summary').focus();
                event.stopPropagation();
            }
        });
    });
    scope.listen(document, 'click', event => {
        menus.forEach(menu => { if (!menu.contains(event.target)) menu.open = false; });
    });
    return desktop => {
        menus.forEach(menu => { menu.open = false; });
        if (desktop) {
            host.append(nav);
            const menuItems = navMore.querySelector('.desktop-menu-items');
            links.forEach(link => {
                const slot = link.dataset?.desktopSlot || 'primary';
                if (slot === 'more') {
                    if (link.dataset?.page === 'chat') menuItems.prepend(link);
                    else menuItems.append(link);
                } else if (slot === 'member' && memberSlot) {
                    memberSlot.append(link);
                }
            });
            buttons.forEach(button => more.querySelector('.desktop-menu-items').append(button));
        } else {
            navNodes.forEach(node => nav.append(node));
            sidebar.insertBefore(nav, sidebar.querySelector('.sidebar-footer'));
            buttons.forEach(button => actions.insertBefore(button, more));
        }
    };
}

export function openSidebar() {
    if (isMobileWorkspace()) {
        switchPage('more');
        focusCurrentPage('more');
        return;
    }
    if (isDesktopWorkspace()) return;
    const sidebar = document.getElementById('sidebar');
    const trigger = getSidebarTrigger();
    toggleUiClass(sidebar, 'active', true);
    sidebar?.setAttribute('aria-hidden', 'false');
    if (trigger) trigger.setAttribute('aria-expanded', 'true');
    syncUiOverlay();
    const closeButton = sidebar && sidebar.querySelector
        ? sidebar.querySelector('.close-btn')
        : null;
    focusUiElement(closeButton);
}

export function closeSidebar({ restoreFocus = true } = {}) {
    const sidebar = document.getElementById('sidebar');
    const trigger = getSidebarTrigger();
    if (sidebar?.contains?.(document.activeElement)) document.activeElement?.blur?.();
    toggleUiClass(sidebar, 'active', false);
    sidebar?.setAttribute('aria-hidden', 'true');
    ['menu-trigger'].forEach(id => {
        document.getElementById(id)?.setAttribute('aria-expanded', 'false');
    });
    syncUiOverlay();
    if (restoreFocus && !isDesktopWorkspace()) focusUiElement(trigger);
}

export function initializeNavigation() {
    initMobileWorkspaceLayout();
    const desktopQuery = window.matchMedia?.('(min-width: 1100px)');
    const sync = () => syncDesktopWorkspaceLayout(Boolean(desktopQuery?.matches));
    resources.listen(desktopQuery, 'change', sync);
    sync();
    resources.listen(document.getElementById('chat-back'), 'click', () => {
        switchPage('more');
        const entry = document.getElementById('more-chat-entry');
        if (entry && !entry.hidden && entry.getClientRects().length) focusUiElement(entry);
        else focusCurrentPage('more');
    });
    document.querySelectorAll('.nav-item').forEach(item => {
        // 后台是独立页面，保留普通链接的跳转和新标签页行为。
        if (!item.getAttribute('data-page')) return;
        item.addEventListener('click', function(event) {
            event.preventDefault();
            const pageName = this.getAttribute('data-page');
            if (isMobileWorkspace() && pageName === 'schedule' && state.currentPage === 'schedule'
                && typeof window !== 'undefined' && window.ScheduleActionsMenu?.isEnabled?.()) {
                window.ScheduleActionsMenu.toggle();
                return;
            }
            switchPage(pageName, { returnToMore: this.id === 'more-chat-entry' });
            closeSidebar({ restoreFocus: false });
            focusCurrentPage(pageName);
        });
    });
}

let desktopLayoutSync = null;
export function syncDesktopWorkspaceLayout(desktop) {
    if (!desktopLayoutSync) desktopLayoutSync = createDesktopWorkspaceLayout();
    desktopLayoutSync(desktop);
}
