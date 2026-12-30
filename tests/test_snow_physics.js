const assert = require('node:assert/strict');
const test = require('node:test');

const bounds = { left: 20, right: 500, top: 10, floorAt: () => 400 };

async function scene() {
    const { createSnowPlay } = await import('../static/js/modules/snow-physics.js');
    const play = createSnowPlay();
    play.step(0, bounds);
    return play;
}

function place(play, x) {
    const ball = play.roll(null, x, 150);
    play.release();
    return ball;
}

test('扫开的面积让同一雪球长大并沿雪面转动，停手后原地静止', async () => {
    const play = await scene();
    const ball = play.roll(null, 80, 150);
    const start = ball.r;
    assert.ok(start >= 10 && start <= 12);
    assert.equal(play.roll(ball, 130, 450), ball);
    assert.ok(ball.angle > 0 && ball.r > start);
    play.roll(ball, 200, 10000);
    assert.equal(ball.r, 22);
    play.release();
    play.step(.1, bounds);
    assert.equal(ball.x, 200);
    assert.equal(ball.y + ball.r, 400);
    assert.equal(play.balls.length, 1);
});

test('日程卡上滚出的雪球只在松手后离开卡边', async () => {
    const play = await scene();
    const ball = play.roll(null, 300, 300, 160);
    play.step(.1, bounds);
    assert.equal(ball.y + ball.r, 160);
    play.release();
    play.step(.1, bounds);
    assert.ok(ball.y + ball.r > 160 && ball.vy > 0);
    for (let i = 0; i < 20; i++) play.step(.1, bounds);
    assert.equal(ball.x, 300);
    assert.equal(ball.y + ball.r, 400);
});

test('拖动保持抓取偏移，甩出后受重力、墙壁、反弹与滚动阻尼影响', async () => {
    const play = await scene();
    const ball = place(play, 320);
    play.grab(ball, ball.x + 5, ball.y - 3);
    play.drag(445, 207, .2);
    assert.equal(ball.x, 440);
    assert.equal(ball.y, 210);
    play.release();
    play.step(.05, bounds);
    assert.ok(ball.x > 440 && ball.y < 210);
    let wall = false, bounce = false;
    for (let i = 0; i < 80; i++) {
        const vy = ball.vy;
        play.step(.1, bounds);
        wall ||= ball.vx < 0;
        bounce ||= vy > 0 && ball.vy < 0;
        assert.ok(ball.x >= bounds.left + ball.r && ball.x <= bounds.right - ball.r);
        assert.ok(ball.y >= bounds.top + ball.r && ball.y <= 400 - ball.r);
    }
    assert.ok(wall && bounce);
    assert.equal(ball.y + ball.r, 400);
    assert.equal(ball.vx, 0);
    assert.equal(ball.vy, 0);
});

test('取消拖动或停手再松开都不会把雪球甩出', async () => {
    for (const cancelled of [true, false]) {
        const play = await scene();
        const ball = place(play, 130);
        play.grab(ball, ball.x, ball.y);
        play.drag(230, 180, .03);
        if (!cancelled) {
            play.step(.1, bounds);
            play.step(.1, bounds);
            assert.equal(ball.y, 180);
        }
        play.release(cancelled);
        play.step(.05, bounds);
        assert.equal(ball.x, 230);
        assert.ok(ball.y > 180);
    }
});

test('经过另一个球时不合成，拖到球心或球顶松手才合成', async () => {
    for (const overlap of [true, false]) {
        const play = await scene();
        const ball = place(play, 60), base = place(play, 160);
        play.grab(ball, ball.x, ball.y);
        play.drag(base.x, base.y, .04);
        play.step(.1, bounds);
        assert.equal(play.balls.length, 2);
        play.drag(base.x, overlap ? base.y : base.y - base.r - ball.r, .05);
        play.release();
        assert.equal(play.balls.length, 0);
        assert.equal(play.men.length, 1);
        const man = play.men[0];
        assert.ok(man.r >= 14 && man.r <= 22);
        assert.equal(man.x, base.x);
        assert.equal(man.y, 400);
    }
});

test('高速侧撞传递动量，互相分开而不合成', async () => {
    const play = await scene();
    const ball = place(play, 80), other = place(play, 180);
    play.grab(ball, ball.x, ball.y);
    play.drag(130, ball.y, .03);
    play.release();
    play.step(.1, bounds);
    assert.ok(other.vx > ball.vx && other.x > 180);
    assert.ok(other.x - ball.x >= ball.r + other.r - .01);
    assert.equal(play.men.length, 0);
});

test('同一位置滚出的多个雪球能分开，窄屏留得下刚滚好的大球', async () => {
    const play = await scene();
    const narrow = { ...bounds, right: 260 };
    play.step(0, narrow);
    for (let i = 0; i < 8; i++) place(play, narrow.right);
    for (let i = 0; i < 60; i++) play.step(.1, narrow);
    const ordered = [...play.balls].sort((a, b) => a.x - b.x);
    assert.equal(ordered.length, 8);
    assert.ok(ordered[0].x >= narrow.left + ordered[0].r);
    assert.ok(ordered.at(-1).x <= narrow.right - ordered.at(-1).r);
    for (let i = 1; i < ordered.length; i++) {
        const a = ordered[i - 1], b = ordered[i];
        assert.ok(b.x - a.x >= a.r + b.r - .1);
    }
    for (let i = 0; i < 8; i++) {
        play.roll(null, 210, 10000);
        play.release();
    }
    assert.equal(play.balls.length, 5);
    assert.ok(play.balls.every(ball => ball.r === 22));
});

test('正上方松手，自然下落并稳定堆叠后合成', async () => {
    const play = await scene();
    const ball = place(play, 90), base = place(play, 200);
    play.grab(ball, ball.x, ball.y);
    play.drag(base.x, 140, .1);
    play.step(.1, bounds);
    play.step(.1, bounds);
    play.release();
    assert.equal(play.men.length, 0);
    for (let i = 0; i < 20; i++) play.step(.1, bounds);
    assert.equal(play.men.length, 1);
    assert.equal(play.balls.length, 0);
});

test('限制数量、适配视口变化并在清空时保留数组引用', async () => {
    const play = await scene();
    const { balls, men } = play;
    for (let i = 0; i < 6; i++) {
        const a = place(play, 80), b = place(play, 220 + 40 * i);
        play.grab(a, a.x, a.y);
        play.drag(b.x, b.y, .1);
        play.release();
    }
    assert.equal(men.length, 4);
    for (let i = 0; i < 12; i++) place(play, 40 + i * 35);
    assert.equal(balls.length, 8);
    const next = { left: 40, right: 300, top: 30, floorAt: x => 310 - x / 10 };
    play.step(0, next);
    for (const item of [...balls, ...men]) {
        assert.ok(item.x >= next.left + item.r && item.x <= next.right - item.r);
        assert.ok(item.y <= next.floorAt(item.x));
    }
    play.grab(balls[0], 80, 280);
    play.clear();
    play.release();
    assert.equal(balls.length + men.length, 0);
    assert.equal(play.balls, balls);
    assert.equal(play.men, men);
    assert.equal(place(play, 100).x, 100);
});
