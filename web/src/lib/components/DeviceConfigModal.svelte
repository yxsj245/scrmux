<script lang="ts">
  import Modal from './Modal.svelte';
  import SchemaForm from './SchemaForm.svelte';
  import { configStore, normalizeDriverValues } from '../stores/config.svelte';
  import { toast } from '../stores/toast.svelte';
  import type { Device } from '../types/device';
  import { i18n } from '../stores/i18n.svelte';
  import {
    fetchLocalAndroidAdbApi,
    updateLocalAndroidAdbApi,
    type LocalAndroidAdbSettings,
  } from '../api/devices';

  let {
    device,
    mode = 'edit',
    remoteConfig = {},
    canManageAdb = false,
    onClose,
  }: {
    device: Device | null;
    mode?: 'edit' | 'remote';
    remoteConfig?: Record<string, string>;
    canManageAdb?: boolean;
    onClose: () => void;
  } = $props();

  let loading = $state(false);
  let universalOverrides = $state<Record<string, unknown>>({});
  let driverValues = $state<Record<string, unknown>>({});
  let adbLoading = $state(false);
  let adbSaving = $state(false);
  let adbSettings = $state<LocalAndroidAdbSettings | null>(null);
  let adbEnabled = $state(false);
  let adbIps = $state('');
  let adbLoadError = $state('');
  let adbError = $state('');
  let adbRequest = 0;

  const uniSchema = $derived(configStore.schemas.get('universal') || []);
  const drvSchema = $derived.by(() => {
    if (!device) return [];
    const fields = configStore.schemas.get(device.device_type.toLowerCase()) || [];
    return device.ark_adaptive ? fields.filter((field) => field.name === 'video_bit_rate')
      .map(field => ({ ...field, label: '视频码率', unit: 'Mbps', description: '' })) : fields;
  });
  const globalFallbackValues = $derived(configStore.getUniversalDefaults());
  const adbTargetUuid = $derived(
    canManageAdb && device && device.device_type === 'android' && device.ark_adaptive
      ? device.device_uuid
      : null
  );

  // 远端配置只读视图的分组数据（对齐原 openRemoteConfigModal）
  const remoteUniSchema = $derived(
    uniSchema.filter((p) => p.name === 'video_codec' || p.name === 'audio_codec')
  );
  const remoteDriverValues = $derived(
    device ? normalizeDriverValues(device.device_type.toLowerCase(), drvSchema, remoteConfig) : {}
  );
  const remoteExtraEntries = $derived.by(() => {
    const known = new Set([...uniSchema.map((p) => p.name), ...drvSchema.map((p) => p.name)]);
    return Object.entries(remoteConfig || {}).filter(([k]) => !known.has(k));
  });

  $effect(() => {
    if (!device) return;
    let cancelled = false;
    loading = true;

    Promise.all([
      configStore.ensureSchema('universal'),
      configStore.ensureSchema(device.device_type),
    ]).then(() => {
      if (cancelled || !device) return;
      const entry = configStore.getDeviceEntry(device.device_uuid);
      // 通用区仅回填本设备的显式覆盖值，留空项自动继承全局设置
      universalOverrides = { ...entry.universal };
      if (device.ark_adaptive) universalOverrides.protocol_transport = configStore.arkProtocol(device.device_uuid);
      // 驱动区回填设备值或驱动默认值
      driverValues = { ...configStore.getDriverFormValues(device.device_uuid, device.device_type) };
      loading = false;
    });

    return () => {
      cancelled = true;
    };
  });

  $effect(() => {
    const uuid = adbTargetUuid;
    adbError = '';
    if (!uuid) {
      adbRequest += 1;
      adbSettings = null;
      adbLoading = false;
      adbLoadError = '';
      return;
    }
    void loadAdb(uuid);
  });

  function message(err: unknown): string {
    return err instanceof Error ? err.message : i18n.t('common.network_error');
  }

  async function loadAdb(uuid: string) {
    const request = ++adbRequest;
    adbLoading = true;
    adbLoadError = '';
    adbSettings = null;
    try {
      const next = await fetchLocalAndroidAdbApi(uuid);
      if (request !== adbRequest) return;
      adbSettings = next;
      adbEnabled = next.enabled;
      adbIps = next.ips.join('\n');
    } catch (err) {
      if (request !== adbRequest) return;
      adbLoadError = `${i18n.t('devices.adb_load_failed')}：${message(err)}`;
    } finally {
      if (request === adbRequest) adbLoading = false;
    }
  }

  async function handleSaveAdb() {
    if (!device || !canManageAdb || adbSaving) return;
    const uuid = device.device_uuid;
    const enabled = adbEnabled;
    const ips = adbIps
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
    adbSaving = true;
    adbError = '';
    try {
      const saved = await updateLocalAndroidAdbApi(uuid, { enabled, ips });
      if (device?.device_uuid === uuid) {
        adbSettings = saved;
        adbEnabled = saved.enabled;
        adbIps = saved.ips.join('\n');
      }
      toast.show(i18n.t('devices.adb_saved'), 'success');
    } catch (err) {
      adbError = `${i18n.t('devices.adb_save_failed')}：${message(err)}`;
    } finally {
      adbSaving = false;
    }
  }

  function handleSave() {
    if (!device) return;
    configStore.saveDeviceConfig(
      device.device_uuid,
      { ...universalOverrides },
      { ...driverValues }
    );
    toast.show(i18n.t('devices.config_saved'), 'success');
    onClose();
  }

  function handleReset() {
    if (!device) return;
    configStore.resetDeviceConfig(device.device_uuid);
    universalOverrides = device.ark_adaptive ? { protocol_transport: configStore.arkProtocol(device.device_uuid) } : {};
    driverValues = { ...configStore.getDriverFormValues(device.device_uuid, device.device_type) };
    toast.show(i18n.t('devices.config_reset'));
  }
</script>

<Modal
  open={Boolean(device)}
  title={mode === 'remote'
    ? `Remote · ${device?.device_display_name || device?.device_id || ''}`
    : `${device?.ark_adaptive ? '串流设置' : 'Configure'} · ${device?.device_display_name || device?.device_id || ''}`}
  width="560px"
  {onClose}
>
  {#if loading}
    <p class="empty">Loading...</p>
  {:else if mode === 'remote'}
    <div class="sections">
      {#if remoteUniSchema.length > 0}
        <section>
          <h3>{i18n.t('devices.config_universal_readonly')}</h3>
          <SchemaForm schema={remoteUniSchema} values={remoteConfig} readonly />
        </section>
      {/if}

      {#if drvSchema.length > 0}
        <section>
          <h3>{device?.device_type?.toUpperCase()} {i18n.t('devices.config_driver_readonly')}</h3>
          <SchemaForm schema={drvSchema} values={remoteDriverValues} readonly />
        </section>
      {/if}

      {#if remoteExtraEntries.length > 0}
        <section>
          <h3>{i18n.t('devices.config_runtime_title')}</h3>
          <div class="remote-list">
            {#each remoteExtraEntries as [k, v] (k)}
              <div class="kv">
                <span class="k">{k}</span>
                <span class="v">{v}</span>
              </div>
            {/each}
          </div>
        </section>
      {/if}
    </div>
  {:else}
    <div class="sections">
      {#if device?.ark_adaptive}
        <SchemaForm schema={[{
          name: 'protocol_transport', type: 'select', label: '传输协议',
          options: [{ value: 'websocket', label: 'WebSocket' }, { value: 'webrtc', label: 'WebRTC' }],
        }]} bind:values={universalOverrides} />
      {:else}
      <section>
        <h3>{i18n.t('devices.config_universal_title')}</h3>
        <SchemaForm
          schema={uniSchema}
          bind:values={universalOverrides}
          allowEmptyInherit={true}
          {globalFallbackValues}
        />
      </section>
      {/if}

      {#if drvSchema.length > 0}
        <section>
          {#if !device?.ark_adaptive}<h3>{device?.device_type?.toUpperCase()} {i18n.t('devices.config_driver_title')}</h3>{/if}
          <SchemaForm schema={drvSchema} bind:values={driverValues} />
        </section>
      {/if}

      {#if adbTargetUuid}
        <section class="adb-section">
          <div class="adb-head">
            <div>
              <h3>{i18n.t('devices.adb_title')}</h3>
              <p class="adb-desc">{i18n.t('devices.adb_desc')}</p>
            </div>
            {#if adbSettings}
              <span class={['adb-state', { on: adbSettings.enabled }]}>
                {adbSettings.enabled ? i18n.t('devices.adb_enabled') : i18n.t('devices.adb_disabled')}
              </span>
            {/if}
          </div>

          {#if adbLoading}
            <p class="adb-status" role="status">
              <span class="icon spin">progress_activity</span>
              <span>{i18n.t('devices.adb_loading')}</span>
            </p>
          {:else if adbLoadError}
            <div class="adb-error-row">
              <p class="adb-error" role="alert">{adbLoadError}</p>
              <button
                type="button"
                class="btn-secondary btn-small"
                onclick={() => device && loadAdb(device.device_uuid)}
              >
                {i18n.t('common.retry')}
              </button>
            </div>
          {:else if adbSettings}
            <label class="adb-switch-row">
              <span>
                <span class="adb-switch-title">{i18n.t('devices.adb_toggle')}</span>
                <span class="adb-switch-hint">{i18n.t('devices.adb_toggle_hint')}</span>
              </span>
              <input
                type="checkbox"
                class="switch"
                bind:checked={adbEnabled}
                disabled={adbSaving}
              />
            </label>

            <label class="adb-field">
              <span>{i18n.t('devices.adb_whitelist_label')}</span>
              <textarea
                bind:value={adbIps}
                rows="4"
                spellcheck="false"
                autocomplete="off"
                placeholder={i18n.t('devices.adb_whitelist_placeholder')}
                disabled={adbSaving}
              ></textarea>
            </label>

            <p class="adb-note">
              {i18n.t('devices.adb_port_label')}
              <span class="mono">{adbSettings.port}</span>{i18n.t('devices.adb_port_note')}
            </p>

            {#if adbError}
              <p class="adb-error" role="alert">{adbError}</p>
            {/if}

            <div class="adb-actions">
              <button
                type="button"
                class="btn-primary"
                disabled={adbSaving}
                onclick={handleSaveAdb}
              >
                {adbSaving ? i18n.t('devices.adb_saving') : i18n.t('devices.adb_save_btn')}
              </button>
            </div>
          {/if}
        </section>
      {/if}
    </div>
  {/if}

  {#snippet footer()}
    {#if mode === 'edit'}
      <button type="button" class="btn-ghost" onclick={handleReset}>{i18n.t('common.reset_defaults')}</button>
      <div class="spacer"></div>
      <button type="button" class="btn-secondary" onclick={onClose}>{i18n.t('common.cancel')}</button>
      <button type="button" class="btn-primary" onclick={handleSave}>{i18n.t('common.save')}</button>
    {:else}
      <button type="button" class="btn-secondary" onclick={onClose}>{i18n.t('common.close')}</button>
    {/if}
  {/snippet}
</Modal>

<style>
  .sections { display: flex; flex-direction: column; gap: 20px; }
  h3 {
    margin: 0 0 10px;
    font-size: 12px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--text-muted);
  }

  .remote-list { display: flex; flex-direction: column; gap: 8px; }
  .kv {
    display: flex;
    justify-content: space-between;
    padding: 9px 12px;
    border-radius: 8px;
    background: var(--bg-canvas);
    border: 1px solid var(--border);
    font-size: 13px;
  }
  .k { color: var(--text-secondary); }
  .v { font-family: ui-monospace, SFMono-Regular, monospace; color: var(--text-primary); }
  .empty { margin: 0; font-size: 13px; color: var(--text-muted); }

  .adb-section {
    display: flex;
    flex-direction: column;
    gap: 12px;
    padding-top: 18px;
    border-top: 1px solid var(--border);
  }
  .adb-head {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }
  .adb-head h3 { margin-bottom: 4px; }
  .adb-desc, .adb-note, .adb-switch-hint {
    margin: 0;
    font-size: 12px;
    line-height: 1.5;
    color: var(--text-secondary);
  }
  .adb-note { overflow-wrap: anywhere; }
  .adb-state {
    flex: none;
    font-size: 11px;
    font-weight: 500;
    padding: 3px 9px;
    border-radius: 999px;
    background: var(--bg-hover);
    color: var(--text-secondary);
  }
  .adb-state.on {
    background: var(--success-soft);
    color: var(--success);
  }
  .adb-status {
    display: flex;
    align-items: center;
    gap: 6px;
    margin: 0;
    font-size: 12px;
    color: var(--text-secondary);
  }
  .adb-error-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
  }
  .adb-error {
    margin: 0;
    font-size: 12px;
    line-height: 1.5;
    color: var(--danger);
    overflow-wrap: anywhere;
  }
  .adb-switch-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 10px 12px;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--bg-canvas);
    cursor: pointer;
  }
  .adb-switch-title {
    display: block;
    font-size: 13px;
    font-weight: 500;
    color: var(--text-primary);
  }
  .adb-switch-hint { display: block; margin-top: 2px; }
  .adb-field {
    display: flex;
    flex-direction: column;
    gap: 6px;
    font-size: 12px;
    color: var(--text-secondary);
  }
  .adb-field textarea {
    min-height: 96px;
    padding: 9px 11px;
    resize: vertical;
    border: 1px solid var(--border-strong);
    border-radius: 9px;
    background: var(--bg-canvas);
    color: var(--text-primary);
    font: 12px/1.6 ui-monospace, SFMono-Regular, monospace;
    outline: none;
  }
  .adb-field textarea:focus { border-color: var(--accent); }
  .adb-field textarea:disabled { opacity: 0.6; }
  .adb-actions { display: flex; justify-content: flex-end; }

  .switch {
    appearance: none;
    flex: none;
    width: 38px;
    height: 22px;
    border-radius: 999px;
    background: var(--border-strong);
    position: relative;
    cursor: pointer;
    transition: background-color 0.15s;
  }
  .switch::after {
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
  .switch:checked { background: var(--accent); }
  .switch:checked::after { transform: translateX(16px); }
  .switch:disabled { opacity: 0.45; cursor: not-allowed; }

  .spin { animation: spin 1s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }

  @media (prefers-reduced-motion: reduce) {
    .switch, .switch::after { transition-duration: 0.01ms !important; }
    .spin { animation: none; }
  }

  .spacer { flex: 1; }

  .btn-primary,
  .btn-secondary,
  .btn-ghost {
    height: 36px;
    padding: 0 14px;
    border-radius: 9px;
    font-size: 13px;
    font-weight: 500;
  }
  .btn-primary { background: var(--accent); color: var(--accent-fg); }
  .btn-secondary { background: var(--bg-canvas); border: 1px solid var(--border); color: var(--text-primary); }
  .btn-ghost { color: var(--text-secondary); &:hover { color: var(--text-primary); } }
  .btn-small { height: 32px; padding: 0 12px; font-size: 12px; }
  .mono { font-family: ui-monospace, SFMono-Regular, monospace; }
</style>
