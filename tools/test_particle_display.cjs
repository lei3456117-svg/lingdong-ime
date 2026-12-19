// Run: node --test tools/test_particle_display.cjs
// Set LINGDONG_VISUAL_SOURCE to run the same tests against the frozen source.
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const test = require('node:test');

const source = process.env.LINGDONG_VISUAL_SOURCE || join(__dirname, '..', 'source-python', 'app_native_d.py');
const html = readFileSync(source, 'utf8').split('HTML_CONTENT =', 2)[1];
assert.ok(html, 'embedded floating-ball HTML is missing');
const script = html.match(/<script>\s*([\s\S]*?)<\/script>/);
assert.ok(script, 'embedded floating-ball JavaScript is missing');

function loadSkin(skin) {
    let nextFrame, centerGlow, points;
    const noOp = () => {};
    const canvas = {
        clearRect() { centerGlow = undefined; points = []; },
        createRadialGradient(_x, _y, _inner, _repeatX, _repeatY, radius) {
            const glow = { radius };
            centerGlow ??= glow;
            return { addColorStop(offset, color) {
                if (offset === 0) glow.hue = Number(color.match(/hsla\(([^,]+)/)[1]);
            }};
        },
        arc(x, y, radius) { points.push({ x, y, radius }); },
        beginPath: noOp, clip: noOp, fill: noOp, lineTo: noOp,
        moveTo: noOp, restore: noOp, save: noOp, stroke: noOp,
    };
    const window = {};
    vm.runInNewContext(script[1].replace('__INITIAL_SKIN__', skin), {
        window, document: { getElementById: () => ({ getContext: () => canvas }) },
        requestAnimationFrame: fn => { nextFrame = fn; },
    });
    return {
        energy: window.updateAudioEnergy,
        recording: window.setRecordingState,
        draw() {
            for (let i = 0; i < 120; i++) nextFrame();
            assert.ok(Number.isFinite(centerGlow?.hue) && Number.isFinite(centerGlow.radius));
            const extent = Math.max(...points.slice(1).map(({x, y, radius}) => Math.hypot(x - 148, y - 148) + radius), 0);
            return { hue: centerGlow.hue, radius: centerGlow.radius, extent };
        },
    };
}

function assertIdle(resting, observed, message) {
    assert.ok(Math.abs(observed.hue - resting.hue) < 0.01, `${message}: color did not return to idle`);
    assert.ok(Math.abs(observed.radius - resting.radius) < 0.01, `${message}: glow radius ${observed.radius} vs idle ${resting.radius}`);
    assert.ok(Math.abs(observed.extent - resting.extent) < 7, `${message}: rendered extent remained enlarged`);
}

for (const skin of ['particle', 'wave']) {
    test(`${skin}: unconfirmed short tap must not enlarge the idle display`, () => {
        const view = loadSkin(skin);
        const resting = view.draw();
        view.energy(0.62);
        assertIdle(resting, view.draw(), 'before a long press or double tap is confirmed');
    });

    test(`${skin}: an energy update after stop must not re-enlarge the display`, () => {
        const view = loadSkin(skin);
        const resting = view.draw();
        view.recording(true);
        view.energy(0.62);
        view.draw();
        view.recording(false);
        view.energy(0.62);
        assertIdle(resting, view.draw(), 'after stop and a trailing energy update');
    });

    test(`${skin}: confirmed recording still responds to fresh audio, including after a restart`, () => {
        const view = loadSkin(skin);
        const resting = view.draw();
        for (let cycle = 0; cycle < 2; cycle++) {
            view.recording(true);
            const quiet = view.draw();
            view.energy(0.62);
            const speaking = view.draw();
            assert.ok(speaking.hue > resting.hue + 25, 'confirmed recording must change color');
            assert.ok(speaking.radius > quiet.radius + 5, 'fresh active audio must enlarge the visualization');
            view.recording(false);
            assertIdle(resting, view.draw(), 'normal stop');
        }
    });
}
