<script lang="ts">
  import { fly } from 'svelte/transition';
  import { cubicOut } from 'svelte/easing';
  import type { Device, LocalAndroidPowerAction, StreamingStatus } from '../types/device';
  import { i18n } from '../stores/i18n.svelte';
  import { canStartLocalAndroid } from '../utils/localAndroidPower';

  let {
    device,
    status,
    configSummary,
    ignored = false,
    removing = false,
    onStream,
    onConfigure,
    onRemoteConfig,
    onRename,
    onToggleIgnore,
    onRemove,
    canManage = false,
    canAutoShutdown = false,
    powerBusy = false,
    autoShutdownBusy = false,
    onPower = (_device: Device, _action: LocalAndroidPowerAction) => {},
    onAutoShutdown = async (_device: Device, _enabled: boolean) => false,
  }: {
    device: Device;
    status?: StreamingStatus;
    configSummary?: string;
    ignored?: boolean;
    removing?: boolean;
    onStream: (device: Device) => void;
    onConfigure: (device: Device) => void;
    onRemoteConfig: (device: Device) => void;
    onRename: (device: Device) => void;
    onToggleIgnore: (device: Device) => void;
    onRemove: (device: Device) => void;
    canManage?: boolean;
    canAutoShutdown?: boolean;
    powerBusy?: boolean;
    autoShutdownBusy?: boolean;
    onPower?: (device: Device, action: LocalAndroidPowerAction) => void;
    onAutoShutdown?: (device: Device, enabled: boolean) => Promise<boolean>;
  } = $props();

  let menuOpen = $state(false);
  let menuWrap: HTMLDivElement | undefined = $state();

  const isStreaming = $derived(Boolean(status?.streaming));
  const isOnline = $derived(
    isStreaming || (device.device_availability || '').toLowerCase() === 'online'
  );
  const displayName = $derived(
    device.device_display_name || device.device_id || device.device_uuid
  );
  const isPoweredOn = $derived(device.local_android_state === 'running');
  const canStart = $derived(canStartLocalAndroid(device));
  const powerStateLabel = $derived.by(() => {
    switch (device.local_android_state) {
      case 'running':
        return i18n.t('devices.local_android_running');
      case 'exited':
        return i18n.t('devices.local_android_exited');
      case 'created':
        return i18n.t('devices.local_android_created');
      default:
        return device.local_android_state || '';
    }
  });

  const deviceIcon = $derived.by(() => {
    const t = (device.device_type || '').toLowerCase();
    if (t === 'gamestream') return 'sports_esports';
    if (['linux', 'xvfb', 'windows', 'desktop', 'vnc'].includes(t)) return 'desktop_windows';
    return 'smartphone';
  });

  const subLine = $derived.by(() => {
    const endpoints = [device.device_ip, device.device_ipv6]
      .filter((ip): ip is string => Boolean(ip && ip !== '0'))
      .map((ip) =>
        device.device_port ? `${ip.includes(':') ? `[${ip}]` : ip}:${device.device_port}` : ip
      );
    return [device.device_id, ...endpoints].filter(Boolean).join(' · ');
  });

  const metaLine = $derived.by(() => {
    const cfg = status?.config || {};
    const parts: string[] = [];
    if (cfg.protocol_transport || cfg.transport_protocol) {
      parts.push(String(cfg.protocol_transport || cfg.transport_protocol).toUpperCase());
    }
    if (cfg.video_codec) parts.push(String(cfg.video_codec).toUpperCase());
    if (cfg.audio_codec) parts.push(String(cfg.audio_codec).toUpperCase());
    if (cfg.video_bit_rate) parts.push(String(cfg.video_bit_rate));
    if (parts.length) return parts.join(' · ');
    return configSummary || i18n.t('devices.default_config');
  });

  function popover(_node: HTMLElement, { duration = 160 } = {}) {
    return {
      duration,
      easing: cubicOut,
      css: (t: number) =>
        `opacity: ${t}; transform: translateY(${(1 - t) * -6}px) scale(${0.95 + t * 0.05});`,
    };
  }

  function handleWindowClick(e: MouseEvent) {
    if (menuOpen && menuWrap && !menuWrap.contains(e.target as Node)) {
      menuOpen = false;
    }
  }

  async function handleAutoShutdown(e: Event) {
    const input = e.currentTarget as HTMLInputElement;
    const next = input.checked;
    if (!(await onAutoShutdown(device, next))) input.checked = !next;
  }
</script>

<svelte:window onclick={handleWindowClick} />

<article
  class={['card', { ignored, streaming: isStreaming, 'menu-open': menuOpen }]}
  in:fly={{ y: 10, duration: 240, easing: cubicOut }}
>
  <div class="card-top">
    <div class="identity">
      <div class="avatar">
        <span class="icon">{deviceIcon}</span>
        <span
          class={['status-dot', { live: isStreaming, online: !isStreaming && isOnline }]}
          title={isStreaming ? i18n.t('devices.status_streaming') : device.device_availability || 'unknown'}
        ></span>
      </div>

      <div class="titles">
        <h3 title={displayName}>{displayName}</h3>
        <div class="tags">
          <span class="type-tag">{device.device_type || 'unknown'}</span>
          {#if isStreaming}
            <span class="live-tag">{i18n.t('devices.status_streaming')}</span>
          {:else if device.device_availability}
            <span class="state-text">{device.device_availability}</span>
          {/if}
          {#if device.device_adb_state === 'unauthorized'}
            <span class="warn-tag">{i18n.t('devices.adb_unauthorized')}</span>
          {/if}
        </div>
        {#if subLine}
          <p class="subline" title={subLine}>{subLine}</p>
        {/if}
      </div>
    </div>

    {#if canManage}
      <div class="card-actions" bind:this={menuWrap}>
        <button
          type="button"
          class="action-btn gear-btn"
          title={i18n.t('devices.configure')}
          onclick={() => onConfigure(device)}
        >
          <span class="icon">settings</span>
        </button>

        <button
          type="button"
          class={['action-btn', { open: menuOpen }]}
          title={i18n.t('devices.more_actions')}
          aria-expanded={menuOpen}
          onclick={() => (menuOpen = !menuOpen)}
        >
          <span class="icon">more_vert</span>
        </button>

        {#if menuOpen}
          <div class="dropdown" role="menu" transition:popover>
            <button
              type="button"
              role="menuitem"
              onclick={() => { menuOpen = false; onRename(device); }}
            >
              <span class="icon">edit</span>
              <span>{i18n.t('devices.rename')}</span>
            </button>
            <button
              type="button"
              role="menuitem"
              onclick={() => { menuOpen = false; onToggleIgnore(device); }}
            >
              <span class="icon">{ignored ? 'visibility' : 'visibility_off'}</span>
              <span>{ignored ? i18n.t('devices.unignored') : i18n.t('devices.ignore')}</span>
            </button>
            <div class="divider"></div>
            <button
              type="button"
              role="menuitem"
              class="danger"
              disabled={removing}
              onclick={() => { menuOpen = false; onRemove(device); }}
            >
              <span class="icon">delete</span>
              <span>{i18n.t('devices.remove')}</span>
            </button>
          </div>
        {/if}
      </div>
    {/if}
  </div>

  <div class="meta-bar" title={device.device_pairing === 'credentials_present' ? i18n.t('wizard.gamestream_credentials_saved') : ''}>
    <span class="meta-text">{metaLine}</span>
    {#if device.device_pairing === 'credentials_present'}
      <span class="icon cred-icon" title={i18n.t('wizard.gamestream_credentials_present')}>verified_user</span>
    {/if}
  </div>

  {#if device.local_android_state}
    <div class="power-bar">
      <div class="power-status">
        <span class={['power-dot', { running: isPoweredOn }]}></span>
        <span>{powerStateLabel}</span>
      </div>
      <div class="power-actions">
        {#if canAutoShutdown && typeof device.auto_shutdown === 'boolean'}
          <label class="auto-shutdown">
            <span>{i18n.t('devices.auto_shutdown')}</span>
            <input
              type="checkbox"
              class="switch"
              checked={device.auto_shutdown}
              disabled={autoShutdownBusy}
              aria-label={`${i18n.t('devices.auto_shutdown')} ${displayName}`}
              onchange={handleAutoShutdown}
            />
          </label>
        {/if}
        {#if isPoweredOn || canStart}
          <button
            type="button"
            class="power-btn"
            disabled={powerBusy}
            onclick={() => onPower(device, isPoweredOn ? 'stop' : 'start')}
          >
            <span class={['icon', { spin: powerBusy }]}>
              {powerBusy ? 'progress_activity' : 'power_settings_new'}
            </span>
            <span>
              {powerBusy
                ? i18n.t(isPoweredOn ? 'devices.power_stopping' : 'devices.power_starting')
                : i18n.t(isPoweredOn ? 'devices.power_stop' : 'devices.power_start')}
            </span>
          </button>
        {/if}
      </div>
    </div>
  {/if}

  <div class="card-footer">
    {#if isStreaming}
      <button type="button" class="btn-live" onclick={() => onStream(device)}>
        <span class="icon">cast_connected</span>
        <span>{i18n.t('devices.join_stream')}</span>
      </button>
      {#if canManage}
        <button type="button" class="btn-sub" onclick={() => onRemoteConfig(device)}>
          <span class="icon">tune</span>
          <span>{i18n.t('devices.remote_config')}</span>
        </button>
      {/if}
    {:else}
      <button type="button" class="btn-start" onclick={() => onStream(device)}>
        <span class="icon">play_arrow</span>
        <span>{i18n.t('devices.start_stream')}</span>
      </button>
    {/if}
  </div>
</article>

<style>
  .card {
    position: relative;
    background: var(--bg-surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 16px;
    display: flex;
    flex-direction: column;
    gap: 14px;
    transition:
      transform 0.24s cubic-bezier(0.22, 1, 0.36, 1),
      box-shadow 0.24s cubic-bezier(0.22, 1, 0.36, 1),
      border-color 0.2s ease,
      opacity 0.25s ease,
      filter 0.25s ease;

    &:hover {
      transform: translateY(-2px);
      border-color: var(--border-strong);
      box-shadow:
        0 10px 24px -12px rgba(0, 0, 0, 0.14),
        0 2px 6px -2px rgba(0, 0, 0, 0.06);
      z-index: 2;

      .avatar {
        transform: scale(1.06);
      }

      .meta-bar {
        border-color: var(--border-strong);
      }
    }

    &.menu-open {
      z-index: 30;
    }

    &.streaming {
      border-color: rgba(52, 211, 153, 0.38);
      box-shadow: 0 0 0 1px rgba(52, 211, 153, 0.1);

      &:hover {
        border-color: rgba(52, 211, 153, 0.62);
        box-shadow:
          0 12px 26px -12px rgba(16, 185, 129, 0.24),
          0 0 0 1px rgba(52, 211, 153, 0.22);
      }
    }

    &.ignored {
      opacity: 0.48;
      filter: grayscale(0.6);

      &:hover {
        opacity: 0.78;
        filter: grayscale(0.2);
      }
    }
  }

  .card-top {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 8px;
  }

  .identity {
    display: flex;
    align-items: flex-start;
    gap: 12px;
    min-width: 0;
    flex: 1;
  }

  .avatar {
    position: relative;
    width: 38px;
    height: 38px;
    border-radius: 10px;
    background: var(--accent-soft);
    color: var(--accent);
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    transition: transform 0.26s cubic-bezier(0.22, 1, 0.36, 1);
  }

  .status-dot {
    position: absolute;
    right: -2px;
    bottom: -2px;
    width: 10px;
    height: 10px;
    border-radius: 50%;
    background: var(--text-muted);
    border: 2px solid var(--bg-surface);
    transition: background-color 0.25s ease, box-shadow 0.25s ease;

    &.online {
      background: var(--success);
    }

    &.live {
      background: var(--success);
      box-shadow: 0 0 0 2px var(--success-soft);

      &::after {
        content: '';
        position: absolute;
        inset: -2px;
        border-radius: 50%;
        border: 2px solid var(--success);
        opacity: 0;
        pointer-events: none;
        animation: live-ping 2s cubic-bezier(0.22, 1, 0.36, 1) infinite;
      }
    }
  }

  @keyframes live-ping {
    0% {
      transform: scale(0.95);
      opacity: 0.72;
    }
    75%,
    100% {
      transform: scale(2.15);
      opacity: 0;
    }
  }

  .titles {
    min-width: 0;
    flex: 1;

    h3 {
      margin: 0;
      font-size: 15px;
      font-weight: 600;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
  }

  .tags {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    margin-top: 4px;
  }

  .type-tag {
    font-size: 10px;
    font-family: ui-monospace, SFMono-Regular, monospace;
    text-transform: uppercase;
    padding: 1px 6px;
    border-radius: 5px;
    background: var(--bg-hover);
    color: var(--text-secondary);
  }

  .live-tag {
    font-size: 11px;
    font-weight: 500;
    color: var(--success);
  }

  .state-text {
    font-size: 11px;
    color: var(--text-muted);
    text-transform: capitalize;
  }

  .warn-tag {
    font-size: 11px;
    padding: 1px 6px;
    border-radius: 5px;
    background: var(--warning-soft);
    color: var(--warning);
  }

  .subline {
    margin: 5px 0 0;
    font-size: 11px;
    font-family: ui-monospace, SFMono-Regular, monospace;
    color: var(--text-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .card-actions {
    position: relative;
    display: flex;
    align-items: center;
    gap: 2px;
    flex-shrink: 0;
  }

  .action-btn {
    width: 30px;
    height: 30px;
    border-radius: 8px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    color: var(--text-secondary);
    transition: background-color 0.16s ease, color 0.16s ease, transform 0.14s ease;

    .icon {
      font-size: 18px;
      transition: transform 0.28s cubic-bezier(0.22, 1, 0.36, 1);
    }

    &:hover,
    &.open {
      background: var(--bg-hover);
      color: var(--text-primary);
    }

    &:active {
      transform: scale(0.9);
    }

    &.gear-btn:hover .icon {
      transform: rotate(45deg);
    }
  }

  .dropdown {
    position: absolute;
    top: 34px;
    right: 0;
    min-width: 156px;
    padding: 4px;
    border-radius: 10px;
    background: var(--bg-elevated);
    border: 1px solid var(--border-strong);
    box-shadow: var(--shadow-lg);
    z-index: 20;
    transform-origin: top right;
    display: flex;
    flex-direction: column;
    gap: 2px;

    button {
      display: flex;
      align-items: center;
      gap: 8px;
      width: 100%;
      padding: 7px 10px;
      border-radius: 7px;
      font-size: 13px;
      color: var(--text-primary);
      text-align: left;
      transition: background-color 0.14s ease, color 0.14s ease, transform 0.12s ease;

      .icon {
        font-size: 17px;
        color: var(--text-secondary);
        transition: transform 0.16s ease;
      }

      &:hover {
        background: var(--bg-hover);

        .icon {
          transform: scale(1.08);
        }
      }

      &:active {
        transform: scale(0.97);
      }

      &.danger {
        color: var(--danger);
        .icon { color: var(--danger); }
        &:hover { background: var(--danger-soft); }
      }

      &:disabled {
        opacity: 0.5;
        cursor: not-allowed;
      }
    }
  }

  .divider {
    height: 1px;
    background: var(--border);
    margin: 3px 4px;
  }

  .meta-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 7px 10px;
    border-radius: 8px;
    background: var(--bg-canvas);
    border: 1px solid var(--border);
    transition: border-color 0.2s ease, background-color 0.2s ease;
  }

  .meta-text {
    font-size: 11px;
    font-family: ui-monospace, SFMono-Regular, monospace;
    color: var(--text-secondary);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .cred-icon {
    font-size: 15px;
    color: var(--text-muted);
    flex-shrink: 0;
  }

  .power-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 10px;
    padding: 9px 12px;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--bg-canvas);
  }

  .power-status {
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: 12px;
    color: var(--text-secondary);
  }

  .power-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--text-muted);
    flex-shrink: 0;

    &.running {
      background: var(--success);
    }
  }

  .power-actions {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px;
  }

  .auto-shutdown {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    font-size: 12px;
    color: var(--text-secondary);
    cursor: pointer;
  }

  .switch {
    appearance: none;
    width: 38px;
    height: 22px;
    border-radius: 999px;
    background: var(--border-strong);
    position: relative;
    cursor: pointer;
    flex-shrink: 0;
    transition: background-color 0.15s;

    &::after {
      content: '';
      position: absolute;
      top: 3px;
      left: 3px;
      width: 16px;
      height: 16px;
      border-radius: 50%;
      background: #fff;
      transition: transform 0.15s;
    }

    &:checked {
      background: var(--accent);
      &::after { transform: translateX(16px); }
    }
    &:disabled { opacity: 0.45; cursor: not-allowed; }
  }

  .power-btn {
    height: 30px;
    padding: 0 10px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--bg-hover);
    color: var(--text-primary);
    font-size: 12px;
    font-weight: 500;
    display: inline-flex;
    align-items: center;
    gap: 4px;
    transition: border-color 0.15s, background-color 0.15s;

    .icon {
      font-size: 16px;
    }

    &:hover:not(:disabled) {
      border-color: var(--border-strong);
      background: var(--accent-soft);
    }
    &:disabled {
      opacity: 0.55;
      cursor: not-allowed;
    }
  }

  .spin {
    animation: spin 1s linear infinite;
  }
  @keyframes spin {
    to { transform: rotate(360deg); }
  }

  .card-footer {
    margin-top: auto;
    display: flex;
    gap: 8px;
  }

  .btn-start,
  .btn-live,
  .btn-sub {
    height: 38px;
    border-radius: 10px;
    font-size: 13px;
    font-weight: 500;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    transition:
      background-color 0.18s ease,
      color 0.18s ease,
      border-color 0.18s ease,
      box-shadow 0.2s ease,
      transform 0.14s cubic-bezier(0.22, 1, 0.36, 1);

    .icon {
      font-size: 18px;
      transition: transform 0.2s cubic-bezier(0.22, 1, 0.36, 1);
    }

    &:active {
      transform: scale(0.975);
    }
  }

  .btn-start {
    width: 100%;
    background: var(--bg-hover);
    color: var(--accent);
    border: 1px solid transparent;

    &:hover {
      background: var(--accent);
      color: var(--accent-fg);
      box-shadow: 0 6px 14px -8px color-mix(in srgb, var(--accent) 55%, transparent);

      .icon {
        transform: translateX(1px) scale(1.12);
      }
    }
  }

  .btn-live {
    flex: 1;
    background: var(--success-soft);
    color: var(--success);
    border: 1px solid rgba(52, 211, 153, 0.35);

    &:hover {
      background: var(--success);
      color: #052e16;
      box-shadow: 0 6px 14px -8px color-mix(in srgb, var(--success) 55%, transparent);

      .icon {
        transform: scale(1.1);
      }
    }
  }

  .btn-sub {
    padding: 0 12px;
    background: var(--bg-canvas);
    color: var(--text-secondary);
    border: 1px solid var(--border);

    &:hover {
      border-color: var(--border-strong);
      color: var(--text-primary);

      .icon {
        transform: scale(1.08);
      }
    }
  }

  @media (prefers-reduced-motion: reduce) {
    .card,
    .avatar,
    .status-dot,
    .action-btn,
    .action-btn .icon,
    .dropdown button,
    .dropdown button .icon,
    .meta-bar,
    .btn-start,
    .btn-live,
    .btn-sub,
    .power-btn,
    .switch,
    .btn-start .icon,
    .btn-live .icon,
    .btn-sub .icon,
    .power-btn .icon {
      transition-duration: 0.01ms !important;
    }

    .status-dot.live::after {
      animation: none;
    }
    .spin {
      animation: none;
    }
  }
</style>
