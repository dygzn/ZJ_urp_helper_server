import { createSnowPlay } from './snow-physics.js';

// 画布始终可穿透，雪球各自持有一个可聚焦的触控目标。
export function createSnowballs(options = {}) {
    const world = createSnowPlay(options);
    const buttons = new Map();
    let grip = null;

    function grab(ball, id, x, y) {
        const button = buttons.get(ball);
        world.grab(ball, x, y);
        grip = { ball, button, id, x, y, time: performance.now() };
        button.setAttribute('aria-pressed', 'true');
    }

    function release(cancelled = false) {
        if (!grip) return;
        const { button, id } = grip;
        if (id === 'keyboard') grip.ball.vx = grip.ball.vy = 0;
        grip = null;
        world.release(cancelled);
        button.setAttribute('aria-pressed', 'false');
        if (id !== 'keyboard' && button.hasPointerCapture(id)) button.releasePointerCapture(id);
    }

    function move(x, y) {
        if (x === grip.x && y === grip.y) return;
        const time = performance.now();
        options.onDrag?.(Math.hypot(x - grip.x, y - grip.y));
        world.drag(x, y, (time - grip.time) / 1000);
        Object.assign(grip, { x, y, time });
        position(grip.button, grip.ball);
    }

    function createButton(ball) {
        const button = document.createElement('button');
        button.className = 'snowball';
        button.type = 'button';
        button.setAttribute('aria-label', '雪球');
        button.setAttribute('aria-description', '拖到另一颗雪球上堆雪人，高处松手可摔碎。可用方向键移动，按回车放下。');
        button.setAttribute('aria-pressed', 'false');
        button.addEventListener('pointerdown', event => {
            if (!event.isPrimary || event.button !== 0) return;
            release(true);
            button.setPointerCapture(event.pointerId);
            grab(ball, event.pointerId, event.clientX, event.clientY);
        });
        button.addEventListener('pointermove', event => {
            if (grip?.id === event.pointerId) move(event.clientX, event.clientY);
        });
        button.addEventListener('pointerup', event => {
            if (grip?.id !== event.pointerId) return;
            move(event.clientX, event.clientY);
            release();
        });
        button.addEventListener('lostpointercapture', event => {
            if (grip?.id === event.pointerId) release(true);
        });
        button.addEventListener('keydown', event => {
            if (grip && grip.id !== 'keyboard') return;
            if (event.key === 'Escape') return release(true);
            const direction = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
            if (!direction) return;
            event.preventDefault();
            if (!grip) grab(ball, 'keyboard', ball.x, ball.y);
            move(ball.x + 10 * direction[0], ball.y + 10 * direction[1]);
        });
        button.addEventListener('click', event => {
            if (event.detail !== 0) return;
            if (grip) release();
            else grab(ball, 'keyboard', ball.x, ball.y);
        });
        button.addEventListener('blur', () => {
            // WebKit 在按下已聚焦的按钮时也会 blur；指针拖动由 capture 的生命周期结束。
            if (grip?.ball === ball && grip.id === 'keyboard') release(true);
        });
        document.body.append(button);
        buttons.set(ball, button);
        return button;
    }

    function position(button, ball) {
        button.style.transform = `translate3d(${ball.x - 22}px, ${ball.y - 22}px, 0)`;
        button.style.setProperty('--ball-size', ball.r * 2 + 'px');
        button.style.setProperty('--ball-angle', ball.angle + 'rad');
    }

    function render(rolling) {
        for (const [ball, button] of buttons) {
            if (world.balls.includes(ball)) continue;
            button.remove();
            buttons.delete(ball);
        }
        for (const ball of world.balls) {
            const button = buttons.get(ball) || createButton(ball);
            // 只让已经滚好的球响应抓取，页面滚过球下方时不改变球的位置或外观。
            button.style.pointerEvents = rolling === ball ? 'none' : '';
            position(button, ball);
        }
    }

    function clear() {
        release(true);
        world.clear();
        for (const button of buttons.values()) button.remove();
        buttons.clear();
    }

    return { world, render, clear, cancel: () => release(true), get dragging() { return !!grip; } };
}
