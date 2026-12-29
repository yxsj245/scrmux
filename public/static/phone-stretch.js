// 手机横屏全屏：部署环境在登录后的 /screen 页面注入
// window.__SCRMUX_STRETCH__ = { device_id: '<adb 序列号>', long_edge: <物理长边> }（单位 px）。
import { getRemoteCanvas } from './screen.js';

const STRETCH_CLASS = 'scrmux-phone-stretch';
const GAP_PX = '36px';

function readStretchConfig() {
    const config = window.__SCRMUX_STRETCH__;
    const longEdge = Number(config?.long_edge);
    if (!config || typeof config.device_id !== 'string' || !config.device_id || !Number.isInteger(longEdge) || longEdge < 2) {
        return null;
    }
    return { device_id: config.device_id, long_edge: longEdge };
}

export async function preparePhoneStretch(sessionConfig) {
    const config = readStretchConfig();
    if (!config || sessionConfig.device_id !== config.device_id || !matchMedia('(pointer:coarse)').matches) return;

    const box = document.getElementById('screen-container');
    if (!box) return;
    // 仅主会话启用避让样式，共享页面保持原样
    box.classList.add(STRETCH_CLASS);
    // 加入已有会话沿用其显示尺寸，只保留全屏避让
    if (sessionConfig.join === 'true') return;

    const panel = document.createElement('div');
    panel.id = 'safe-start';
    panel.innerHTML = `<label>挖孔位置 <select><option value="">自动</option><option value="l">左侧</option><option value="r">右侧</option></select></label><button type="button">横屏全屏连接</button><button type="button">普通连接</button><span>请先横放手机。若自动模式仍有遮挡，请指定挖孔位置。</span>`;
    box.append(panel);

    const [pick, go, normal, tip] = panel.children;
    let stopWatching = null;
    try {
        await new Promise((done) => {
            normal.onclick = () => done();
            go.onclick = async () => {
                if (innerWidth <= innerHeight) {
                    tip.textContent = '请先将手机转到横屏，再点全屏连接。';
                    return;
                }
                go.disabled = normal.disabled = true;
                try {
                    if (!document.fullscreenElement) await box.requestFullscreen();
                    await new Promise((resolve) => setTimeout(resolve, 350));
                    if (document.fullscreenElement !== box || innerWidth <= innerHeight) throw Error();

                    const angle = () => screen.orientation?.angle ?? window.orientation;
                    const initial = angle();
                    const side = pick.querySelector('select').value;
                    const update = () => {
                        const flip = Math.abs(angle() - initial) === 180;
                        for (const k of ['l', 'r']) {
                            box.style.setProperty('--gap-' + k, side && ((side === k) !== flip) ? GAP_PX : '0px');
                        }
                    };
                    update();
                    screen.orientation?.addEventListener?.('change', update);
                    stopWatching = () => screen.orientation?.removeEventListener?.('change', update);

                    const { width, height } = getRemoteCanvas().getBoundingClientRect();
                    if (!(width > height && height > 0)) throw Error();
                    const w = config.long_edge - (config.long_edge % 2);
                    const h = Math.max(2, Math.round(w * height / width / 2) * 2);
                    sessionConfig.new_display = 'true';
                    sessionConfig.new_display_resolution = w + 'x' + h;
                    done();
                } catch {
                    stopWatching?.();
                    stopWatching = null;
                    tip.textContent = '未能进入横屏全屏，请检查浏览器全屏权限后重试，或选普通连接。';
                    go.disabled = normal.disabled = false;
                }
            };
        });
    } finally {
        panel.remove();
    }
}
