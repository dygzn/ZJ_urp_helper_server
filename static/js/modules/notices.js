import { state } from './store.js';

// 仅用于匹配本机提示版本，避免在关闭记录中保留学号和公告原文。
export function noticeFingerprint(text) {
    let first = 2166136261;
    let second = 1618033989;
    for (let i = 0; i < text.length; i++) {
        const code = text.charCodeAt(i);
        first = Math.imul(first ^ code, 16777619) >>> 0;
        second = Math.imul(second ^ code, 16777619) >>> 0;
    }
    return first.toString(36) + '-' + second.toString(36);
}

// 临时登录的账号偏好不落盘，也不覆盖同一账号长期登录时的选择。
const localDismissals = new Map();

export function getNoticeDismissal(key) {
    if (state.temporarySessionExpiresAt) return localDismissals.get(state.temporarySessionExpiresAt + ':' + key);
    if (localDismissals.has(key)) return localDismissals.get(key);
    try {
        return localStorage.getItem(key);
    } catch {
        return null;
    }
}

export function setNoticeDismissal(key, version) {
    if (state.temporarySessionExpiresAt) {
        localDismissals.set(state.temporarySessionExpiresAt + ':' + key, version);
        return;
    }
    try {
        if (version === null) localStorage.removeItem(key);
        else localStorage.setItem(key, version);
        localDismissals.delete(key);
    } catch {
        // 浏览器拒绝存储时，切换站内页面仍保留本次操作。
        localDismissals.set(key, version);
    }
}
