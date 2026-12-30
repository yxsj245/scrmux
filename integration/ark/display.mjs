import assert from 'node:assert/strict';
import { mkdir, readFile } from 'node:fs/promises';
import { chromium } from 'playwright';

const output = 'output/playwright';
await mkdir(output, { recursive: true });

// 真实屏幕页握手时板端返回的能力：安卓设备、可输入/剪贴板/shell、scrcpy 协议。
const CAPABILITIES = { abilities: 0b1111111, platform: 0b0001, protocol: 0b11 };
// 默认应显示的核心入口（手机控制、状态信息、全屏/退出串流、插件商店显式启用入口）。
const CORE_BUTTON_IDS = [
    'pluginStoreToggleBtn', 'statisticsToggleBtn',
    'volumeUpButton', 'volumeDownButton', 'powerButton', 'backButton', 'homeButton', 'menuButton', 'rotateButton',
    'fullscreen-btn', 'exitStreamBtn',
];
// 默认应隐藏的 AI 与非核心入口。
const HIDDEN_BUTTON_IDS = [
    'mcpAgentToggleBtn', 'share-btn', 'OCRTranslateToggleBtn', 'websrToggleButton', 'terminalToggleBtn',
    'android-files-btn', 'gamestreamTrackpadToggleBtn', 'toolbarLayoutBtn', 'setClipboardButton',
];

const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
async function waitUntil(check, message, timeout = 6000) {
    const start = Date.now();
    while (!(await check())) {
        if (Date.now() - start > timeout) throw new Error(message);
        await wait(50);
    }
}

// 无头 Chromium 在全屏时不会把滚轮/触摸手势送到页面滚动，窗口态下用 CDP 触摸序列验证。
async function touchSwipe(page, x, y, distance) {
    const cdp = await page.context().newCDPSession(page);
    try {
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
        for (let i = 1; i <= 8; i++) {
            await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x, y: y + distance * i / 8 }] });
            await wait(20);
        }
        await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    } finally {
        await cdp.detach().catch(() => {});
    }
}

async function setupConsoleRoutes(page, origin) {
    await page.route('**/*', async route => {
        const url = new URL(route.request().url());
        if (['fonts.googleapis.com', 'fonts.gstatic.com'].includes(url.hostname)) return route.continue();
        if (url.hostname === 'cdn.jsdelivr.net') {
            // 默认禁用的终端插件会静态导入 xterm；给测试一个空模块，插件注册才能完成。
            return route.fulfill({ contentType: 'text/javascript', body: 'export class Terminal {}\nexport class FitAddon {}\n' });
        }
        if (url.origin !== origin) return route.abort();
        const path = url.pathname;
        if (path === '/api/console/bootstrap') return route.fulfill({ json: { role: 'admin', login_method: 'password' } });
        if (path === '/api/device/list') return route.fulfill({ json: { devices: [{
            ark_adaptive: true, device_id: 'test', device_uuid: 'test', device_type: 'android', device_availability: 'online',
        }] } });
        if (path === '/api/device/configDescription' && url.searchParams.get('device_type') === 'universal') {
            return route.fulfill({ json: [{ name: 'protocol_transport', type: 'select', default: 'webrtc', options: ['webrtc', 'websocket'] }] });
        }
        if (path === '/api/device/configDescription') return route.fulfill({ json: [
            { name: 'video_bit_rate', type: 'slider', default: 8, min: 1, max: 100 },
            { name: 'video_quality', type: 'select', options: ['1080p'] },
        ] });
        if (path.startsWith('/api/')) return route.fulfill({ json: {} });
        if (path === '/screen/test') {
            assert(!url.searchParams.has('video_quality'));
            assert.equal(url.searchParams.get('video_bit_rate'), '8');
            const html = await readFile('public/screen.html', 'utf8');
            // 与 Go 服务一致：只给方舟设备注入标记，其余使用真实 screen.html 和真实插件。
            return route.fulfill({
                contentType: 'text/html',
                body: html.replace('</head>', '<script>window.__SCRMUX_STRETCH__={"device_id":"test"}</script></head>'),
            });
        }
        const file = path === '/console' ? 'public/console/index.html' : path.startsWith('/static/') ? 'public' + path : 'public/console' + path;
        try { await route.fulfill({ path: file }); } catch { await route.abort(); }
    });
}

// 模拟方舟板端：用真实 WebRTC 把测试画布送到 iframe 内的 <video>，并按客户端发来的 ark-size 调整画布尺寸。
async function fakeConsoleBoard(page, { capabilities = CAPABILITIES, permission = 7 } = {}) {
    const state = { sizes: [], protocols: [], display: '', permission, ws: null };
    await page.routeWebSocket('wss://console.test/screen/ws', ws => {
        state.ws = ws;
        let protocol = '';
        let offer = '';
        let display = '';
        let answered = false;
        const answer = async () => {
            if (answered || !protocol || !display) return;
            answered = true;
            const [width, height] = display.split('x').map(Number);
            const sdp = await page.evaluate(async ({ offer, width, height }) => {
                const pc = window.__sender = new RTCPeerConnection();
                const canvas = document.createElement('canvas');
                canvas.width = width;
                canvas.height = height;
                const ctx = canvas.getContext('2d');
                let tick = 0;
                setInterval(() => {
                    ctx.fillStyle = '#23444a';
                    ctx.fillRect(0, 0, canvas.width, canvas.height);
                    ctx.fillStyle = '#70c6bf';
                    ctx.fillRect((tick++ * 8) % canvas.width, 40, 60, 60);
                }, 80);
                const track = canvas.captureStream(12).getVideoTracks()[0];
                track.contentHint = 'detail';
                pc.addTrack(track);
                await pc.setRemoteDescription({ type: 'offer', sdp: offer });
                await pc.setLocalDescription(await pc.createAnswer());
                if (pc.iceGatheringState !== 'complete') await new Promise(resolve => {
                    pc.onicecandidate = e => { if (!e.candidate) resolve(); };
                });
                window.__resizeBoard = (w, h) => {
                    canvas.width = w;
                    canvas.height = h;
                };
                return pc.localDescription.sdp;
            }, { offer, width, height });
            ws.send(JSON.stringify({ status: 'incomplete', session_id: 'test', sdp, capabilities, permission }));
        };
        ws.onMessage(async raw => {
            if (typeof raw !== 'string') return;
            if (raw.startsWith('ark-size:')) {
                const size = raw.slice('ark-size:'.length);
                state.sizes.push(size);
                const [w, h] = size.split('x').map(Number);
                try { await page.evaluate(({ w, h }) => window.__resizeBoard?.(w, h), { w, h }); } catch { /* 页面已关闭 */ }
                return;
            }
            let message;
            try { message = JSON.parse(raw); } catch { return; }
            if (message.protocol_transport) {
                protocol = message.protocol_transport;
                state.protocols.push(protocol);
                offer = message.extra?.sdp || '';
            }
            if (message.new_display_resolution) {
                display = message.new_display_resolution;
                state.display = display;
            }
            if (protocol && display) await answer();
        });
    });
    return state;
}

async function expectToolbarBasics(frame, child) {
    for (const id of CORE_BUTTON_IDS) await frame.locator('#' + id).waitFor();
    for (const id of HIDDEN_BUTTON_IDS) {
        assert.equal(await frame.locator('#' + id).count(), 0, `默认应隐藏 ${id}`);
    }
    const buttons = await child.evaluate(() => Array.from(document.querySelectorAll('#toolbar-container .scrmux-tb-btn')).map(b => ({
        id: b.id, text: b.textContent.trim(), title: b.title, aria: b.getAttribute('aria-label'),
    })));
    assert(buttons.length >= CORE_BUTTON_IDS.length, `工具栏按钮数量不足：${buttons.length}`);
    for (const button of buttons) {
        assert.equal(button.text, '', `按钮 ${button.id} 不应使用可见文字`);
        assert(button.title && button.aria, `按钮 ${button.id} 应有 title 与 aria-label`);
    }
    const summary = await child.evaluate(() => {
        const el = document.querySelector('#ark-display summary');
        return { text: el.textContent.trim(), title: el.title, aria: el.getAttribute('aria-label') };
    });
    assert.equal(summary.text, '', '显示调整入口应为图标而不是文字');
    assert(summary.title && summary.aria, '显示调整入口应有 title 与 aria-label');
    const toolbar = await child.locator('.toolbar-container').boundingBox();
    assert(toolbar, '侧栏应可见');
    assert(toolbar.width <= 64, `初始侧栏只应有一条图标宽，实际 ${toolbar.width}`);
    assert(toolbar.x >= 0 && toolbar.x + toolbar.width <= (await child.evaluate(() => innerWidth)) + 0.5, '侧栏应在视口内');
    if (await child.evaluate(() => innerHeight) >= 500) {
        const metrics = await child.evaluate(() => {
            const bar = document.querySelector('#toolbar-container');
            const entry = document.querySelector('#ark-display summary').getBoundingClientRect();
            const rect = bar.getBoundingClientRect();
            return { fits: bar.scrollHeight <= bar.clientHeight + 1, inside: entry.top >= rect.top - 0.5 && entry.bottom <= rect.bottom + 0.5 };
        });
        assert(metrics.fits, '常规视口下核心入口应一屏可见');
        assert(metrics.inside, '显示调整入口应在侧栏可视范围内');
    }
    const panel = await child.locator('#ark-display').boundingBox();
    assert(panel && panel.width <= 40, '折叠的显示调整入口不应撑宽侧栏');
    return toolbar;
}

async function openDisplayPanel(frame, child) {
    await frame.locator('#ark-display summary').tap();
    await frame.locator('#ark-display[open]').waitFor();
    // 滑杆面板是顶层浮层：整块在视口内，且不覆盖侧栏（入口保持可点，能收起）。
    await child.waitForFunction(() => {
        const panel = document.querySelector('#ark-display');
        const bar = document.querySelector('#toolbar-container').getBoundingClientRect();
        const rect = panel.querySelector('section').getBoundingClientRect();
        return panel.open &&
            rect.width > 0 && rect.height > 0 &&
            rect.top >= -0.5 && rect.bottom <= innerHeight + 0.5 && rect.left >= -0.5 && rect.right <= innerWidth + 0.5 &&
            (rect.right <= bar.left + 0.5 || rect.left >= bar.right - 0.5 || rect.bottom <= bar.top + 0.5 || rect.top >= bar.bottom - 0.5);
    });
    const sizes = await child.evaluate(() => ({ width: innerWidth, height: innerHeight }));
    const bar = await child.locator('.toolbar-container').boundingBox();
    assert(bar.width <= 64, `展开显示调整不应撑宽侧栏，实际 ${bar.width}`);
    const panel = await frame.locator('#ark-display section').boundingBox();
    assert(panel && panel.x >= -0.5 && panel.x + panel.width <= sizes.width + 0.5, '显示调整面板应在视口宽度内');
    assert(panel.y >= -0.5 && panel.y + panel.height <= sizes.height + 0.5, '显示调整面板应在视口高度内');
    assert(panel.width >= 220, `显示调整面板不应被挤窄，实际 ${panel.width}`);
    for (let i = 0; i < 2; i++) {
        const slider = await frame.locator('#ark-display input').nth(i).boundingBox();
        assert(slider, '滑杆应可见');
        assert(slider.width >= 180, `滑杆不应被挤窄，实际宽度 ${slider.width}`);
        assert(slider.x >= 0 && slider.x + slider.width <= sizes.width + 0.5, '滑杆应完整落在视口宽度内');
        assert(slider.y >= 0 && slider.y + slider.height <= sizes.height + 0.5, '滑杆应完整落在视口高度内');
    }
    const overflow = await child.evaluate(() => {
        const bar = document.querySelector('#toolbar-container');
        const section = document.querySelector('#ark-display section');
        return { barScroll: bar.scrollWidth, barClient: bar.clientWidth, sectionScroll: section.scrollWidth, sectionClient: section.clientWidth };
    });
    assert(overflow.barScroll <= overflow.barClient + 1, `侧栏内容被横向截断：${overflow.barScroll} > ${overflow.barClient}`);
    assert(overflow.sectionScroll <= overflow.sectionClient + 1, `滑杆区域被横向截断：${overflow.sectionScroll} > ${overflow.sectionClient}`);
}

const browser = await chromium.launch();
try {
    for (const [width, height, dpr] of [[1200, 540, 2], [1440, 900, 1], [390, 844, 3], [844, 390, 3]]) {
        const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: dpr, hasTouch: true, locale: 'zh-CN' });
        page.setDefaultTimeout(10000);
        page.on('pageerror', e => console.error(e.message));
        const origin = 'https://console.test';
        await setupConsoleRoutes(page, origin);
        const board = await fakeConsoleBoard(page);
        const tag = `${width}x${height}`;
        try {
            await page.goto(origin + '/console');
            await page.locator('.gear-btn').click();
            await page.locator('#param-video_bit_rate').waitFor();
            assert.equal(await page.locator('#param-video_quality').count(), 0);
            const protocol = page.getByLabel('传输协议', { exact: true });
            assert.equal(await protocol.inputValue(), 'websocket');
            await page.screenshot({ path: `${output}/settings-${tag}.png`, animations: 'disabled' });
            await protocol.selectOption('webrtc');
            await page.locator('.btn-primary').filter({ hasText: '保存' }).click();
            await page.reload();
            await page.locator('.gear-btn').click();
            assert.equal(await protocol.inputValue(), 'webrtc');
            if (width === 390) {
                await page.locator('.btn-ghost').click();
                assert.equal(await protocol.inputValue(), 'websocket');
                await protocol.selectOption('webrtc');
                await page.locator('.btn-primary').filter({ hasText: '保存' }).click();
            }
            await page.reload();
            await page.locator('.btn-start').tap();
            await page.waitForFunction(() => document.fullscreenElement?.classList.contains('ark-player'));

            const frame = page.frameLocator('.ark-player iframe');
            await page.waitForFunction(() => Boolean(document.querySelector('.ark-player iframe')?.contentWindow?.document?.querySelector('#ark-display')));
            const child = page.frames().find(f => f.url().includes('/screen/test'));
            assert(child, '应加载真实串流页');
            await child.waitForFunction(() => Boolean(window.__SCRMUX_STRETCH__));

            // 真实插件挂载并收到画面后才算就绪；不是测试专用的模拟页面。
            await expectToolbarBasics(frame, child);
            await child.waitForFunction(() => document.querySelector('#ark-video')?.videoWidth > 0);
            await child.waitForFunction(expected => document.querySelector('#ark-display [role=status]')?.textContent === expected,
                `${width * dpr} × ${height * dpr}`);
            assert.deepEqual(board.protocols, ['webrtc']);
            assert.equal(board.display, `${width * dpr}x${height * dpr}`);
            assert.equal(await child.evaluate(() => document.querySelector('#screen-container').hasAttribute('data-switching')), false);
            await page.screenshot({ path: `${output}/toolbar-${tag}.png`, animations: 'disabled' });

            // 展开“显示调整”：只有图标入口、滑杆不挤不截断、整块面板在视口内。
            await openDisplayPanel(frame, child);
            assert.equal(await frame.locator('#ark-display section').isVisible(), true);
            // 点入口可收起浮层，再点可重新展开。
            await frame.locator('#ark-display summary').tap();
            await child.waitForFunction(() => !document.querySelector('#ark-display').open);
            assert.equal(await frame.locator('#ark-display section').isVisible(), false);
            await openDisplayPanel(frame, child);

            // 滑杆拖动 → 真实信令发送 ark-size → 板端改变画面 → 状态清掉“切换中”。
            const slider = frame.locator('#ark-display input').first();
            await slider.scrollIntoViewIfNeeded();
            const rect = await slider.boundingBox();
            await page.mouse.move(rect.x + 8, rect.y + rect.height / 2);
            await page.mouse.down();
            await page.mouse.move(rect.x + rect.width / 4, rect.y + rect.height / 2, { steps: 6 });
            await page.mouse.up();
            await waitUntil(() => board.sizes.length === 1, '拖动留白后应向板端发送新的显示尺寸');
            const left = Number(await slider.inputValue());
            assert(left > 0);
            const resized = `${width * dpr - left}x${height * dpr}`;
            assert.equal(board.sizes[0], resized);
            const resizedLabel = `${width * dpr - left} × ${height * dpr}`;
            await child.waitForFunction(expected => {
                return document.querySelector('#ark-display [role=status]')?.textContent === expected &&
                    !document.querySelector('#screen-container').hasAttribute('data-switching');
            }, resizedLabel);
            const video = await frame.locator('#ark-video').boundingBox();
            assert(Math.abs(video.x - left / dpr) < 0.05, `画面应避开左侧留白：${video.x} vs ${left / dpr}`);
            assert.deepEqual(await frame.locator('#input-surface').boundingBox(), video);
            await page.screenshot({ path: `${output}/display-${tag}.png`, animations: 'disabled' });

            // 应用旋转：画面交换长短边，客户端不应重新协商尺寸，也不能留下“切换中”禁用触控。
            const [currentWidth, currentHeight] = resized.split('x').map(Number);
            await page.evaluate(({ w, h }) => window.__resizeBoard?.(w, h), { w: currentHeight, h: currentWidth });
            await child.waitForFunction(expected => document.querySelector('#ark-display [role=status]')?.textContent === expected,
                `${currentHeight} × ${currentWidth}`);
            assert.equal(await child.evaluate(() => document.querySelector('#screen-container').hasAttribute('data-switching')), false,
                '旋转后触控仍被禁用');
            await page.evaluate(({ w, h }) => window.__resizeBoard?.(w, h), { w: currentWidth, h: currentHeight });
            await child.waitForFunction(expected => document.querySelector('#ark-display [role=status]')?.textContent === expected,
                `${currentWidth} × ${currentHeight}`);
            assert.equal(board.sizes.length, 1, '旋转不应触发重新协商');
            assert.equal(await child.evaluate(async () => {
                const { renderSize } = await import('/static/phone-stretch.js');
                return renderSize(2400, 1080, 80, 0);
            }), '2320x1080');
            await assert.rejects(child.evaluate(async () => {
                const { renderSize } = await import('/static/phone-stretch.js');
                return renderSize(3841, 2160, 0, 0);
            }), /3840/);

            // 恢复默认：留白归零并把原始尺寸发回板端。
            await frame.locator('#ark-display button').tap();
            await waitUntil(() => board.sizes.length === 2, '恢复默认应发送原始显示尺寸');
            assert.equal(board.sizes[1], `${width * dpr}x${height * dpr}`);
            await child.waitForFunction(expected => {
                return document.querySelector('#ark-display [role=status]')?.textContent === expected &&
                    !document.querySelector('#screen-container').hasAttribute('data-switching');
            }, `${width * dpr} × ${height * dpr}`);

            // 失去主控权限后：滑杆仍能移动，但不再向板端申请改尺寸。
            board.permission = 6;
            board.ws.send(JSON.stringify({ status: 'incomplete', session_id: 'test', capabilities: CAPABILITIES, permission: 6 }));
            await wait(200);
            const right = frame.locator('#ark-display input').last();
            await right.press('ArrowRight');
            await wait(400);
            assert.equal(board.sizes.length, 2, '失去主控权限后不应再改尺寸');
            assert.equal(await right.inputValue(), '2');
            // 恢复主控权限，后面的插件商店启用测试需要完整权限。
            board.permission = 7;
            board.ws.send(JSON.stringify({ status: 'incomplete', session_id: 'test', capabilities: CAPABILITIES, permission: 7 }));

            // 全屏/退出全屏由子页通知父页切换，按钮文案随父页全屏状态变化；重试复用同一按钮。
            await child.waitForFunction(() => document.querySelector('#fullscreen-btn').getAttribute('aria-label') === '退出全屏');
            await frame.locator('#fullscreen-btn').tap();
            await page.waitForFunction(() => !document.fullscreenElement);
            await child.waitForFunction(() => document.querySelector('#fullscreen-btn').getAttribute('aria-label') === '全屏');
            await frame.locator('#fullscreen-btn').tap();
            await page.waitForFunction(() => document.fullscreenElement?.classList.contains('ark-player'));
            await child.waitForFunction(() => document.querySelector('#fullscreen-btn').getAttribute('aria-label') === '退出全屏');
            // 再退出一次全屏进入窗口态：无头 Chromium 全屏时不会把触摸手势送到页面滚动。
            await frame.locator('#fullscreen-btn').tap();
            await page.waitForFunction(() => !document.fullscreenElement);
            await child.waitForFunction(() => document.querySelector('#fullscreen-btn').getAttribute('aria-label') === '全屏');

            // 默认禁用策略的实际 ID；通过插件商店显式启用后入口恢复，持久化里不再包含它。
            const disabled = await child.evaluate(() => JSON.parse(localStorage.getItem('scrmux:plugins:disabled') || '[]'));
            assert.equal(await child.evaluate(() => localStorage.getItem('scrmux:plugins:core-controls') !== null), true);
            assert.equal(disabled.includes('scrmux.builtin.mcp-agent'), true);
            assert.equal(disabled.includes('scrmux.builtin.ocr-translate'), true);
            assert.equal(disabled.includes('scrmux.builtin.trackpad'), false, 'trackpad 不应被全局默认禁用');
            await frame.locator('#pluginStoreToggleBtn').tap();
            await child.locator('#scrmux-store-backdrop').waitFor({ state: 'visible' });
            await child.locator('.scrmux-store-tab[data-tab="installed"]').tap();
            const exitCard = child.locator('.scrmux-store-grid > *').filter({ hasText: 'scrmux.builtin.session-controls' });
            assert.equal(await exitCard.locator('[data-toggle]').isDisabled(), true, '退出串流入口不可被禁用');
            const card = child.locator('.scrmux-store-grid > *').filter({ hasText: 'scrmux.builtin.mcp-agent' });
            await card.locator('.scrmux-store-switch').tap();
            await frame.locator('#mcpAgentToggleBtn').waitFor();
            const afterEnable = await child.evaluate(() => JSON.parse(localStorage.getItem('scrmux:plugins:disabled') || '[]'));
            assert.equal(afterEnable.includes('scrmux.builtin.mcp-agent'), false, '显式启用应写入持久化');
            await child.locator('#scrmux-store-backdrop [data-close]').tap();
            await child.locator('#scrmux-store-backdrop').waitFor({ state: 'hidden' });

            // 横屏：窗口态下侧栏内容超过视口，触摸上滑应能滚动（放在最后，避免合成触摸影响后续点击）。
            if (width === 844) {
                const box = await child.locator('.toolbar-container').boundingBox();
                assert(await child.evaluate(() => {
                    const bar = document.querySelector('#toolbar-container');
                    return bar.scrollHeight > bar.clientHeight + 1;
                }), '横屏下侧栏应可滚动');
                await child.evaluate(() => { document.querySelector('#toolbar-container').scrollTop = 0; });
                await touchSwipe(page, Math.round(box.x + box.width / 2), Math.round(box.y + box.height - 20), -160);
                await child.waitForFunction(() => document.querySelector('#toolbar-container').scrollTop > 0);
            }

            // 退出串流（子页 postMessage → 父页移除 iframe）。
            if (width === 844) await frame.locator('#exitStreamBtn').click();
            else await frame.locator('#exitStreamBtn').tap();
            await page.locator('.ark-player iframe').waitFor({ state: 'detached' });
        } catch (e) {
            await page.screenshot({ path: `${output}/failure-${tag}.png` });
            throw e;
        } finally { await page.close(); }
    }

    // 独立页保持原生全屏：画面与工具栏一起进入全屏，按钮可再退出。
    {
        const page = await browser.newPage({ viewport: { width: 960, height: 540 }, hasTouch: true, locale: 'zh-CN' });
        page.setDefaultTimeout(15000);
        page.on('pageerror', e => console.error(e.message));
        await setupConsoleRoutes(page, 'https://console.test');
        await page.routeWebSocket('wss://console.test/screen/ws', () => { /* 保持未完成，验证连接前的状态 */ });
        try {
            await page.goto('https://console.test/screen/test?device_uuid=test&device_id=test&device_type=android&protocol_transport=webrtc&video_codec=h264&audio_codec=opus&video_bit_rate=8');
            await page.locator('#exitStreamBtn').waitFor();
            await page.locator('#fullscreen-btn').tap();
            await page.waitForFunction(() => document.fullscreenElement?.id === 'main-container');
            await page.locator('#fullscreen-btn').tap();
            await page.waitForFunction(() => !document.fullscreenElement);
        } catch (e) {
            await page.screenshot({ path: `${output}/failure-standalone.png` });
            throw e;
        } finally { await page.close(); }
    }

    // 非安全来源没有 WebCodecs。保留真实播放页和 WebRTC，只模拟板端的信令与测试图。
    {
        const page = await browser.newPage({ viewport: { width: 960, height: 480 }, hasTouch: true, locale: 'zh-CN' });
        page.setDefaultTimeout(15000);
        page.on('pageerror', e => console.error(e.message));
        await page.route('**/*', async route => {
            const url = new URL(route.request().url());
            if (url.hostname === 'cdn.jsdelivr.net') {
                return route.fulfill({ contentType: 'text/javascript', body: 'export class Terminal {}\nexport class FitAddon {}\n' });
            }
            if (url.origin !== 'http://board.test') return route.abort();
            if (url.pathname === '/screen/test') {
                const html = await readFile('public/screen.html', 'utf8');
                return route.fulfill({ contentType: 'text/html', body: html.replace('</head>',
                    '<script>window.__SCRMUX_STRETCH__={device_id:"test"}</script></head>') });
            }
            if (!url.pathname.startsWith('/static/')) return route.abort();
            try { await route.fulfill({ path: 'public' + url.pathname }); } catch { await route.abort(); }
        });
        let notifyResize;
        const resize = new Promise(resolve => { notifyResize = resolve; });
        await page.routeWebSocket('ws://board.test/screen/ws', ws => {
            ws.onMessage(async raw => {
                if (typeof raw !== 'string') return;
                if (raw.startsWith('ark-size:')) { notifyResize(raw); return; }
                const config = JSON.parse(raw);
                if (!config.protocol_transport) return;
                assert.equal(config.protocol_transport, 'webrtc');
                const sdp = await page.evaluate(async offer => {
                    const pc = window.sender = new RTCPeerConnection();
                    const canvas = document.createElement('canvas');
                    canvas.width = 960;
                    canvas.height = 540;
                    const ctx = canvas.getContext('2d');
                    let tick = 0;
                    setInterval(() => {
                        ctx.fillStyle = '#23444a';
                        ctx.fillRect(0, 0, 960, 540);
                        ctx.fillStyle = '#70c6bf';
                        ctx.fillRect((tick++ * 8) % 900, 40, 60, 60);
                    }, 80);
                    const track = canvas.captureStream(12).getVideoTracks()[0];
                    track.contentHint = 'detail';
                    pc.addTrack(track);
                    await pc.setRemoteDescription({ type: 'offer', sdp: offer });
                    await pc.setLocalDescription(await pc.createAnswer());
                    if (pc.iceGatheringState !== 'complete') await new Promise(resolve => {
                        pc.onicecandidate = e => { if (!e.candidate) resolve(); };
                    });
                    return pc.localDescription.sdp;
                }, config.extra.sdp);
                ws.send(JSON.stringify({ status: 'incomplete', session_id: 'test', sdp, capabilities: CAPABILITIES, permission: 7 }));
            });
        });
        try {
            await page.goto('http://board.test/screen/test?device_uuid=test&device_id=test&device_type=windows&protocol_transport=websocket&video_codec=h264&audio_codec=opus');
            assert(await page.evaluate(() => !isSecureContext && typeof VideoDecoder === 'undefined'));
            await page.locator('#exitStreamBtn').waitFor();
            // 非安卓桌面设备保留触控板控制，不被默认隐藏策略禁用。
            await page.locator('#gamestreamTrackpadToggleBtn').waitFor();
            await page.waitForFunction(() => {
                const video = document.querySelector('#ark-video');
                return video?.readyState >= 2 && video.videoWidth > 0 && video.videoHeight > 0 &&
                    document.querySelector('#ark-display [role=status]').textContent === `${video.videoWidth} × ${video.videoHeight}`;
            });
            const frame = await page.locator('#ark-video').evaluate(async video => {
                await new Promise(resolve => video.requestVideoFrameCallback(resolve));
                const canvas = document.createElement('canvas');
                const ctx = canvas.getContext('2d');
                ctx.drawImage(video, 0, 0, 100, 100);
                return { width: video.videoWidth, height: video.videoHeight, rgb: [...ctx.getImageData(50, 50, 1, 1).data].slice(0, 3) };
            });
            console.log('实际解码画面', frame);
            assert(Math.abs(frame.width / frame.height - 16 / 9) < 0.02);
            assert(frame.rgb.every((value, i) => Math.abs(value - [35, 68, 74][i]) < 12));
            assert.deepEqual(await page.locator('#input-surface').boundingBox(), await page.locator('#ark-video').boundingBox());
            await page.screenshot({ path: `${output}/http-webrtc.png`, animations: 'disabled' });
            // 独立页不进入全屏：鼠标滚轮应能滚动侧栏。
            const bar = await page.locator('.toolbar-container').boundingBox();
            await page.locator('.toolbar-container').evaluate(el => { el.scrollTop = 0; });
            await page.mouse.move(bar.x + 3, bar.y + bar.height / 2);
            await page.mouse.wheel(0, 160);
            await page.waitForFunction(() => document.querySelector('#toolbar-container').scrollTop > 0);
            await page.locator('#ark-display summary').tap();
            const firstSlider = page.locator('#ark-display input').first();
            await firstSlider.scrollIntoViewIfNeeded();
            await firstSlider.press('ArrowRight');
            await page.waitForFunction(() => document.querySelector('#screen-container').hasAttribute('data-switching'));
            assert.equal(await Promise.race([resize, new Promise(resolve => setTimeout(resolve, 2000))]), 'ark-size:958x480');
        } catch (e) {
            await page.screenshot({ path: `${output}/failure-http.png` });
            throw e;
        } finally { await page.close(); }
    }

    // 连接未完成 / 握手报错时，侧栏的退出入口仍可用。
    for (const mode of ['loading', 'error']) {
        const page = await browser.newPage({ viewport: { width: 960, height: 540 }, hasTouch: true, locale: 'zh-CN' });
        page.setDefaultTimeout(10000);
        page.on('pageerror', e => console.error(e.message));
        await setupConsoleRoutes(page, 'https://console.test');
        await page.routeWebSocket('wss://console.test/screen/ws', ws => {
            if (mode !== 'error') return;
            ws.onMessage(raw => {
                if (typeof raw !== 'string') return;
                try {
                    const message = JSON.parse(raw);
                    if (message.protocol_transport) ws.send(JSON.stringify({ status: 'error', message: '测试握手错误' }));
                } catch { /* 非 JSON 信令 */ }
            });
        });
        try {
            await page.goto('https://console.test/console');
            await page.locator('.btn-start').tap();
            await page.locator('.ark-player iframe').waitFor();
            const frame = page.frameLocator('.ark-player iframe');
            await frame.locator('#exitStreamBtn').waitFor();
            const child = page.frames().find(f => f.url().includes('/screen/test'));
            assert(child, '应加载真实串流页');
            if (mode === 'error') {
                await child.waitForFunction(() => {
                    const overlay = document.querySelector('.scrmux-theme-default-overlay');
                    return overlay && overlay.dataset.state === 'no-signal' && !overlay.classList.contains('is-hidden');
                });
            }
            await frame.locator('#exitStreamBtn').tap();
            await page.locator('.ark-player iframe').waitFor({ state: 'detached' });
        } catch (e) {
            await page.screenshot({ path: `${output}/failure-${mode}.png` });
            throw e;
        } finally { await page.close(); }
    }
} finally { await browser.close(); }
