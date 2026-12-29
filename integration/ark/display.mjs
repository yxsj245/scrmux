import assert from 'node:assert/strict';
import { mkdir, readFile } from 'node:fs/promises';
import { chromium } from 'playwright';

const output = 'output/playwright';
await mkdir(output, { recursive: true });
const browser = await chromium.launch();
try {
    for (const [width, height, dpr] of [[1200, 540, 2], [1440, 900, 1], [390, 844, 3]]) {
        const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: dpr, hasTouch: true, locale: 'zh-CN' });
        page.setDefaultTimeout(8000);
        page.on('pageerror', e => console.error(e.message));
        const origin = 'https://console.test';
        await page.route('**/*', async route => {
            const url = new URL(route.request().url());
            if (['fonts.googleapis.com', 'fonts.gstatic.com'].includes(url.hostname)) return route.continue();
            if (url.origin !== origin) return route.abort();
            const path = url.pathname;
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
                const fixture = html.replace(/import \{ StartSession \}[^;]+;\s*StartSession\(\);/, `
                    import { preparePhoneStretch, renderSize } from '/static/phone-stretch.js';
                    window.__SCRMUX_STRETCH__ = {device_id: 'test'};
                    window.config = Object.fromEntries(new URLSearchParams(location.search));
                    window.updates = [];
                    window.renderSize = renderSize;
                    window.control = await preparePhoneStretch(config, size => updates.push(size));
                    const canvas = document.querySelector('#canvas-2d');
                    const context = canvas.getContext('2d');
                    const frame = control.frame;
                    control.frame = (w, h) => {
                        canvas.width = w;
                        canvas.height = h;
                        context.fillStyle = '#23444a';
                        context.fillRect(0, 0, w, h);
                        context.strokeStyle = '#70c6bf';
                        context.lineWidth = 6;
                        context.strokeRect(3, 3, w-6, h-6);
                        frame(w, h);
                    };
                    control.permission(7);
                    control.frame(...config.new_display_resolution.split('x').map(Number));
                `);
                return route.fulfill({ contentType: 'text/html', body: fixture });
            }
            const file = path === '/console' ? 'public/console/index.html' : path.startsWith('/static/') ? 'public' + path : 'public/console' + path;
            try { await route.fulfill({ path: file }); } catch { await route.abort(); }
        });
        try {
            await page.goto(origin + '/console');
            await page.locator('.gear-btn').click();
            await page.locator('#param-video_bit_rate').waitFor();
            assert.equal(await page.locator('#param-video_quality').count(), 0);
            const protocol = page.getByLabel('传输协议', { exact: true });
            assert.equal(await protocol.inputValue(), 'websocket');
            await page.screenshot({ path: `${output}/settings-${width}.png`, animations: 'disabled' });
            if (width !== 1200) {
                await protocol.selectOption('webrtc');
                await page.locator('.btn-primary').filter({ hasText: '保存' }).click();
                await page.reload();
                await page.locator('.gear-btn').click();
                assert.equal(await protocol.inputValue(), 'webrtc');
                if (width === 390) {
                    await page.locator('.btn-ghost').click();
                    assert.equal(await protocol.inputValue(), 'websocket');
                }
            }
            await page.reload();
            await page.locator('.btn-start').tap();
            await page.waitForFunction(() => document.fullscreenElement?.classList.contains('ark-player'));
            const frame = page.frameLocator('.ark-player iframe');
            await frame.locator('#ark-display [role=status]').waitFor({state:'attached'});
            const child = page.frames().find(f => f.url().includes('/screen/test'));
            await child.waitForFunction(() => Boolean(window.control));
            assert.equal(await child.evaluate(() => config.protocol_transport), width === 1440 ? 'webrtc' : 'websocket');
            await frame.locator('#ark-display summary').tap();
            assert.equal(await child.evaluate(() => config.new_display_resolution), `${width*dpr}x${height*dpr}`);
            await child.evaluate(() => {
                const [w, h] = config.new_display_resolution.split('x').map(Number);
                control.frame(h, w);
                control.frame(w, h);
            });
            assert.equal(await child.evaluate(() => updates.length), 0);
            assert.equal(await child.evaluate(() => renderSize(2400,1080,80,0)), '2320x1080');
            await assert.rejects(child.evaluate(() => renderSize(3841,2160,0,0)), /3840/);
            const slider = frame.locator('input').first();
            const r = await slider.boundingBox();
            await page.mouse.move(r.x + 8, r.y + r.height / 2);
            await page.mouse.down();
            await page.mouse.move(r.x + r.width / 4, r.y + r.height / 2, {steps: 6});
            await page.mouse.up();
            await child.waitForFunction(() => updates.length === 1);
            const left = Number(await slider.inputValue());
            assert(left > 0);
            assert.equal(await child.evaluate(() => updates[0]), `${width*dpr-left}x${height*dpr}`);
            await child.evaluate(() => {
                const [w, h] = updates[0].split('x').map(Number);
                control.frame(h, w);
                if (document.querySelector('#screen-container').hasAttribute('data-switching')) throw Error('旋转后触控仍被禁用');
                control.frame(w, h);
            });
            const canvas = await frame.locator('#canvas-2d').boundingBox();
            assert.deepEqual(await child.evaluate(() => Array.from(document.querySelector('#canvas-2d')
                .getContext('2d').getImageData(24, 24, 1, 1).data)), [35,68,74,255]);
            assert(Math.abs(canvas.x - left / dpr) < 0.02);
            assert.deepEqual(await frame.locator('#input-surface').boundingBox(), canvas);
            await page.screenshot({ path: `${output}/display-${width}.png` });
            await frame.locator('#ark-display button').tap();
            await child.waitForFunction(() => updates.length === 2);
            await child.evaluate(() => {
                control.frame(...updates[1].split('x').map(Number));
                control.permission(6);
            });
            await frame.locator('input').last().press('ArrowRight');
            assert.equal(await slider.inputValue(), '0');
            await child.evaluate(() => new Promise(resolve => setTimeout(resolve, 300)));
            assert.equal(await child.evaluate(() => updates.length), 2);
            assert.equal(await frame.locator('input').last().inputValue(), '2');
            await page.locator('.leave').tap();
            await page.locator('.ark-player iframe').waitFor({state:'detached'});
        } catch (e) {
            await page.screenshot({ path: `${output}/failure-${width}.png` });
            throw e;
        } finally { await page.close(); }
    }
    // 非安全来源没有 WebCodecs。保留真实播放页和 WebRTC，只模拟板端的信令与测试图。
    const page = await browser.newPage({ viewport: { width: 960, height: 540 } });
    page.setDefaultTimeout(15000);
    page.on('pageerror', e => console.error(e.message));
    await page.route('**/*', async route => {
        const url = new URL(route.request().url());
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
            ws.send(JSON.stringify({ status: 'incomplete', session_id: 'test', sdp, capabilities: {}, permission: 7 }));
        });
    });
    try {
        await page.goto('http://board.test/screen/test?device_uuid=test&device_id=test&protocol_transport=websocket&video_codec=h264&audio_codec=opus');
        assert(await page.evaluate(() => !isSecureContext && typeof VideoDecoder === 'undefined'));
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
        await page.screenshot({ path: `${output}/http-webrtc.png` });
        await page.locator('#ark-display summary').click();
        await page.locator('#ark-display input').first().press('ArrowRight');
        await page.waitForFunction(() => document.querySelector('#screen-container').hasAttribute('data-switching'));
        assert.equal(await Promise.race([resize, new Promise(resolve => setTimeout(resolve, 2000))]), 'ark-size:958x540');
    } catch (e) {
        await page.screenshot({ path: `${output}/failure-http.png` });
        throw e;
    } finally { await page.close(); }
} finally { await browser.close(); }
