(function () {
  'use strict';

  const TOKEN_KEY = 'service_admin_token';
  const $ = (id) => document.getElementById(id);
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  const preference = window.matchMedia('(prefers-color-scheme: dark)');
  const themeKey = 'service-admin-theme';
  function setTheme(theme) {
    document.documentElement.dataset.theme = theme;
    $('theme-btn').textContent = theme === 'dark' ? '浅色模式' : '深色模式';
  }
  setTheme(localStorage.getItem(themeKey) || (preference.matches ? 'dark' : 'light'));
  preference.addEventListener('change', event => {
    if (!localStorage.getItem(themeKey)) setTheme(event.matches ? 'dark' : 'light');
  });
  $('theme-btn').addEventListener('click', () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    localStorage.setItem(themeKey, next);
    setTheme(next);
  });

  const state = {
    status: null,
    form: null,
    saved: null,
    defaults: null,
    devices: [],
    dirty: false,
    invalid: null,
    saving: false,
    restarting: false,
    firstLoaded: false,
    adminToken: sessionStorage.getItem(TOKEN_KEY) || '',
    lastBootId: null,
    lastSavedError: null,
    pollBusy: false,
    pollFailures: 0,
  };

  function esc(value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function clone(value) {
    return JSON.parse(JSON.stringify(value));
  }

  function workerCount(config) {
    if (config.pools) return Object.values(config.pools).reduce((n, p) => n + p.workers, 0);
    return (config.workers || []).filter(w => w.enabled).length;
  }

  function clonePool(pool) {
    if (pool && pool.pools) return clone(pool);
    const workers = (pool && Array.isArray(pool.workers) ? pool.workers : []).map((worker) => ({
      id: String(worker.id == null ? '' : worker.id),
      device: String(worker.device == null ? 'cuda:0' : worker.device),
      enabled: worker.enabled !== false,
    }));
    return {
      workers,
      max_queue_size: Number(pool && pool.max_queue_size),
      request_timeout_s: Number(pool && pool.request_timeout_s),
    };
  }

  function poolKey(pool) {
    return JSON.stringify(pool?.pools || clonePool(pool));
  }

  function formatError(data, status) {
    if (data && typeof data.detail === 'string') return data.detail;
    if (data && Array.isArray(data.detail)) {
      return data.detail.map((item) => {
        const where = Array.isArray(item.loc) && item.loc.length ? item.loc[item.loc.length - 1] + ': ' : '';
        return where + (item.msg || JSON.stringify(item));
      }).join('；');
    }
    if (data && data.msg) return data.msg;
    return 'HTTP ' + status;
  }

  async function api(path, options) {
    const opts = options || {};
    const method = opts.method || 'GET';
    const timeout = opts.timeout || 15000;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    try {
      const headers = {};
      if (state.adminToken) headers['X-Admin-Token'] = state.adminToken;
      if (opts.body !== undefined) headers['Content-Type'] = 'application/json';
      const response = await fetch(path, {
        method,
        headers,
        body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
        signal: controller.signal,
        cache: 'no-store',
      });
      const text = await response.text();
      let data = null;
      try { data = text ? JSON.parse(text) : null; } catch (e) { data = { detail: text }; }
      if (!response.ok) {
        const error = new Error(formatError(data, response.status));
        error.status = response.status;
        throw error;
      }
      return data;
    } catch (err) {
      if (err && err.name === 'AbortError') {
        const error = new Error('请求超时');
        error.status = 0;
        throw error;
      }
      if (err instanceof TypeError) {
        const error = new Error('无法连接服务');
        error.status = 0;
        throw error;
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  function showTokenBox(show) {
    const box = $('token-box');
    box.hidden = !show;
    if (show && $('admin-token').value !== state.adminToken) $('admin-token').value = state.adminToken;
  }

  function toast(message, type, timeout) {
    const region = $('toast-region');
    const item = document.createElement('div');
    item.className = 'toast toast-' + (type || 'info');
    item.textContent = message;
    region.appendChild(item);
    const ttl = timeout || (type === 'error' ? 6000 : 4200);
    setTimeout(() => {
      item.style.opacity = '0';
      item.style.transform = 'translateY(4px)';
      setTimeout(() => item.remove(), 200);
    }, ttl);
  }

  // ------------------------------------------------------------------ 表单
  function syncFormFromDom() {
    if (!state.form) return;
    const rows = Array.from($('worker-rows').querySelectorAll('tr'));
    if (state.form.pools) {
      rows.forEach(row => {
        const config = state.form.pools[row.dataset.pool];
        row.querySelectorAll('input').forEach(el => { config[el.dataset.field] = el.valueAsNumber; });
      });
      return;
    }
    state.form.workers = rows.map((row) => ({
      id: row.querySelector('[data-field="id"]').value.trim(),
      device: row.querySelector('[data-field="device"]').value.trim(),
      enabled: row.querySelector('[data-field="enabled"]').checked,
    }));
    const queue = Number($('cfg-queue').value);
    const timeout = Number($('cfg-timeout').value);
    state.form.max_queue_size = Number.isFinite(queue) ? queue : NaN;
    state.form.request_timeout_s = Number.isFinite(timeout) ? timeout : NaN;
  }

  function validateForm() {
    const form = state.form;
    if (!form) return '配置尚未加载';
    if (form.pools) {
      for (const p of Object.values(form.pools)) {
        if (!Number.isInteger(p.workers) || p.workers < 1) return '副本数必须为正整数';
        if (!Number.isInteger(p.max_queue) || p.max_queue < 0) return '队列上限必须为非负整数';
        if (!(p.queue_timeout > 0)) return '排队超时必须大于零';
      }
      return '';
    }
    if (!Array.isArray(form.workers) || form.workers.length < 1) return '至少需要一个 Worker';
    if (form.workers.length > 16) return 'Worker 数量不能超过 16';
    const ids = new Set();
    for (let i = 0; i < form.workers.length; i += 1) {
      const worker = form.workers[i];
      if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$/.test(worker.id)) {
        return 'Worker 名称「' + (worker.id || '空') + '」不合法：需以字母或数字开头，可含 _ . -，最长 32 位';
      }
      if (ids.has(worker.id)) return 'Worker 名称重复：' + worker.id;
      ids.add(worker.id);
      if (!/^(cpu|cuda(:\d+)?)$/.test(worker.device)) {
        return 'Worker ' + worker.id + ' 的设备「' + (worker.device || '空') + '」不合法：应为 cpu、cuda 或 cuda:0';
      }
    }
    if (!form.workers.some((worker) => worker.enabled)) return '至少启用一个 Worker';
    if (!Number.isInteger(form.max_queue_size) || form.max_queue_size < 1 || form.max_queue_size > 100000) {
      return '队列上限需为 1~100000 的整数';
    }
    if (!(form.request_timeout_s > 0 && form.request_timeout_s <= 3600)) {
      return '请求超时需大于 0 且不超过 3600 秒';
    }
    return '';
  }

  function afterFormChange(sync) {
    if (sync) syncFormFromDom();
    const error = validateForm();
    state.invalid = error || null;
    state.dirty = !!(state.form && state.saved && poolKey(state.form) !== poolKey(state.saved));
    const errorBox = $('form-error');
    errorBox.hidden = !state.invalid;
    errorBox.textContent = state.invalid || '';
    updateControls();
  }

  function updateControls() {
    const busy = state.saving || state.restarting;
    const status = state.status;
    const restartSupported = !status || !status.service || status.service.restart_supported !== false;
    const saveBtn = $('save-btn');
    saveBtn.disabled = busy || !state.dirty || !!state.invalid;
    saveBtn.innerHTML = state.saving ? '<span class="busy-spinner"></span> 保存中…' : '保存配置';
    $('defaults-btn').hidden = !state.defaults?.pools;
    $('defaults-btn').disabled = busy || !state.form?.pools;
    $('reset-btn').disabled = busy || !state.dirty;
    const restartBtn = $('restart-btn');
    restartBtn.disabled = busy || !restartSupported;
    restartBtn.innerHTML = state.restarting ? '<span class="busy-spinner"></span> 重启中…' : '重启服务';
    $('banner-restart-btn').disabled = busy || !restartSupported;
    $('add-worker-btn').disabled = busy || !state.form || !!state.form.pools || state.form.workers.length >= 16;
    $('cfg-queue').disabled = busy;
    $('cfg-timeout').disabled = busy;
    Array.from($('worker-rows').querySelectorAll('input,button')).forEach((input) => {
      if (input.dataset.action === 'remove') {
        input.disabled = busy || !state.form || state.form.workers.length <= 1;
      } else {
        input.disabled = busy;
      }
    });

    restartBtn.hidden = !restartSupported;
    const hint = $('pool-hint');
    hint.className = 'pool-actions-hint';
    if (state.saving) {
      hint.textContent = '正在保存配置…';

    } else if (state.invalid) {
      hint.textContent = '请先修正上方配置错误';
      hint.classList.add('warn');
    } else if (state.dirty) {
      hint.textContent = '有未保存的更改';
      hint.classList.add('warn');
    } else if (status && status.pool_config && status.pool_config.restart_required) {
      hint.textContent = restartSupported ? '配置已保存，重启服务后生效' : '配置已保存，请手动重启服务生效';
      hint.classList.add('warn');
    } else if (state.form) {
      hint.textContent = '当前配置已生效';
      hint.classList.add('ok');
    } else {
      hint.textContent = '';
    }
  }

  function renderDevices(devices) {
    $('device-options').innerHTML = (devices || []).map((device) =>
      '<option value="' + esc(device.value) + '">' + esc(device.label) + '</option>').join('');
  }

  function renderForm() {
    const form = state.form;
    if (!form) return;
    if (form.pools) {
      $('add-worker-btn').hidden = true;
      document.querySelector('#pool-card > .section-label').textContent = '配置参数';
      document.querySelector('.advanced').hidden = true;
      document.querySelector('.worker-table thead tr').innerHTML =
        ['池 / 工厂','推理操作','副本数','队列上限','排队超时（秒）'].map(label => '<th scope="col">' + label + '</th>').join('');
      $('worker-rows').innerHTML = Object.entries(form.pools).map(([name, p]) => {
        const field = (key, label, min, step) =>
          '<td><input class="cell-input" type="number" data-field="' + key + '" aria-label="' +
          esc(name + ' ' + label) + '" min="' + min + '" step="' + step + '" value="' + esc(p[key]) + '"></td>';
        return '<tr data-pool="' + esc(name) + '"><td><strong>' + esc(name) + '</strong><br>' +
          (p.model === name ? '' : esc(p.model)) + '</td><td>' + esc(p.operations.join(', ')) + '</td>' +
          field('workers','副本数',1,1) + field('max_queue','队列上限',0,1) +
          field('queue_timeout','排队超时',0,'any') + '</tr>';
      }).join('');
      afterFormChange(false);
      return;
    }
    $('worker-rows').innerHTML = form.workers.map((worker, index) => `
      <tr data-index="${index}">
        <td><input class="cell-input" data-field="id" type="text" value="${esc(worker.id)}"
              maxlength="32" spellcheck="false" autocomplete="off" aria-label="Worker 名称"></td>
        <td><input class="cell-input" data-field="device" type="text" list="device-options" value="${esc(worker.device)}"
              spellcheck="false" autocomplete="off" aria-label="Worker 设备"></td>
        <td><span class="slot-pill">1</span><span class="slot-hint muted">串行</span></td>
        <td><label class="switch" title="启用 / 停用该 Worker">
          <input type="checkbox" data-field="enabled" ${worker.enabled ? 'checked' : ''} aria-label="启用 ${esc(worker.id)}">
          <span class="switch-track"></span>
        </label></td>
        <td><button class="icon-btn" data-action="remove" type="button" title="删除 Worker" aria-label="删除 Worker ${esc(worker.id)}">×</button></td>
      </tr>`).join('');
    $('cfg-queue').value = form.max_queue_size;
    $('cfg-timeout').value = form.request_timeout_s;
    afterFormChange(false);
  }

  function addWorker() {
    if (!state.form || state.restarting || state.saving) return;
    afterFormChange(true);
    if (state.form.workers.length >= 16) {
      toast('Worker 数量不能超过 16', 'error');
      return;
    }
    const ids = new Set(state.form.workers.map((worker) => worker.id));
    let n = 1;
    while (ids.has('worker-' + n)) n += 1;
    const enabled = state.form.workers.find((worker) => worker.enabled);
    const device = (enabled && enabled.device) || (state.devices[0] && state.devices[0].value) || 'cuda:0';
    state.form.workers.push({ id: 'worker-' + n, device, enabled: true });
    renderForm();
  }

  function removeWorker(index) {
    if (!state.form || state.restarting || state.saving) return;
    afterFormChange(true);
    if (state.form.workers.length <= 1) {
      toast('至少保留一个 Worker', 'error');
      return;
    }
    state.form.workers.splice(index, 1);
    renderForm();
  }

  function resetForm() {
    if (!state.saved || state.restarting) return;
    state.form = clone(state.saved);
    state.dirty = false;
    renderForm();
    toast('已还原为已保存的配置', 'info');
  }

  async function saveConfig() {
    if (state.saving || state.restarting) return;
    afterFormChange(true);
    if (state.invalid) {
      toast(state.invalid, 'error');
      return;
    }
    if (!state.dirty) {
      toast('没有需要保存的更改', 'info');
      return;
    }
    state.saving = true;
    updateControls();
    try {
      let body = state.form;
      if (body.pools) {
        const pools = Object.fromEntries(Object.entries(body.pools).map(([name, p]) =>
          [name, {workers:p.workers, max_queue:p.max_queue, queue_timeout:p.queue_timeout}]));
        body = {revision:body.revision, pools};
      }
      const saved = await api('/admin/api/pool', { method: 'PUT', body, timeout: 15000 });
      state.saving = false;
      state.saved = clonePool(saved.saved);
      state.form = clonePool(saved.saved);
      state.dirty = false;
      renderForm();
      toast(saved.restart_required ? '配置已保存，重启服务后生效' : '配置已保存并已生效', 'ok');
      try {
        const status = await api('/admin/api/status', { timeout: 12000 });
        applyStatus(status);
      } catch (statusErr) {
        updateControls();
      }
    } catch (err) {
      state.saving = false;
      if (err.status === 401) {
        showTokenBox(true);
        $('admin-token').focus();
        toast('需要管理员令牌', 'error');
      } else {
        toast('保存失败：' + err.message, 'error');
      }
      updateControls();
    }
  }

  // ------------------------------------------------------------------ 状态渲染
  function fmt(value, digits) {
    const number = Number(value);
    if (value === null || value === undefined || !Number.isFinite(number)) return '–';
    return number.toFixed(digits === undefined ? 1 : digits);
  }

  function fmtGb(mb) {
    const number = Number(mb);
    return Number.isFinite(number) ? (number / 1024).toFixed(1) : '–';
  }

  function fmtUptime(seconds) {
    const total = Math.max(0, Math.floor(Number(seconds) || 0));
    const days = Math.floor(total / 86400);
    const hours = Math.floor((total % 86400) / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    if (days) return days + ' 天 ' + hours + ' 小时';
    if (hours) return hours + ' 小时 ' + minutes + ' 分';
    if (minutes) return minutes + ' 分 ' + secs + ' 秒';
    return secs + ' 秒';
  }

  function renderSpark(id, values, maxValue) {
    const element = $(id);
    const list = (values || []).map(Number).filter((value) => Number.isFinite(value));
    if (!list.length) {
      element.innerHTML = '<div class="spark-empty">暂无数据</div>';
      return;
    }
    if (list.length < 2) {
      element.innerHTML = '<div class="spark-empty">采样中…</div>';
      return;
    }
    const max = maxValue || Math.max.apply(null, list.concat([1]));
    const width = 100;
    const height = 30;
    const pad = 2;
    const points = list.map((value, index) => {
      const x = (index / (list.length - 1)) * width;
      const clamped = Math.max(0, Math.min(max, value));
      const y = height - pad - (clamped / max) * (height - pad * 2);
      return x.toFixed(2) + ' ' + y.toFixed(2);
    });
    const line = points.map((point, index) => (index === 0 ? 'M' : 'L') + point).join(' ');
    const area = line + ' L ' + width + ' ' + height + ' L 0 ' + height + ' Z';
    element.innerHTML = '<svg viewBox="0 0 ' + width + ' ' + height + '" preserveAspectRatio="none" aria-hidden="true">' +
      '<path class="spark-area" d="' + area + '"></path><path class="spark-line" d="' + line + '"></path></svg>';
  }

  function renderPerformance(status) {
    const system = status.system || {};
    const metrics = status.metrics || {};
    const gpus = system.gpus || [];
    const gpu = gpus[0] || null;
    const history = status.history || [];
    const host = system.host || {};
    const memory = system.memory || {};
    const latency = metrics.latency_ms || {};

    $('m-cpu').textContent = fmt(system.cpu_percent, 1);
    $('m-cpu-sub').textContent = (host.cpu_count || '–') + ' 核';
    renderSpark('spark-cpu', history.map((point) => point.cpu_percent), 100);

    $('m-mem').textContent = fmt(memory.percent, 1);
    $('m-mem-sub').textContent = fmtGb(memory.used_mb) + ' / ' + fmtGb(memory.total_mb) + ' GB';
    renderSpark('spark-mem', history.map((point) => point.memory_percent), 100);

    if (gpu) {
      $('m-gpu').textContent = fmt(gpu.utilization, 0);
      $('m-gpu-sub').textContent = fmt(gpu.temperature_c, 0) + '°C · ' + fmt(gpu.power_w, 0) + 'W';
      $('m-vram').textContent = fmt(gpu.memory_percent, 1);
      $('m-vram-sub').textContent = fmtGb(gpu.memory_used_mb) + ' / ' + fmtGb(gpu.memory_total_mb) + ' GB';
    } else {
      $('m-gpu').textContent = '–';
      $('m-gpu-sub').textContent = '未检测到 GPU';
      $('m-vram').textContent = '–';
      $('m-vram-sub').textContent = '未检测到 GPU';
    }
    renderSpark('spark-gpu', history.map((point) => point.gpu_percent), 100);
    renderSpark('spark-vram', history.map((point) => point.vram_percent), 100);

    const rpsValues = history.map((point) => point.rps);
    const rpsMax = Math.max.apply(null, [1].concat(rpsValues.filter((value) => Number.isFinite(value))));
    $('m-rps').textContent = fmt(metrics.rps, 2);
    $('m-rps-sub').textContent = '近 ' + (metrics.window_s || 30) + 's · 共 ' + (metrics.total || 0) + ' 次';
    renderSpark('spark-rps', rpsValues, rpsMax);

    const strip = $('gpu-strip');
    if (gpus.length) {
      strip.hidden = false;
      strip.innerHTML = gpus.map((item) => {
        const util = Math.max(0, Math.min(100, Number(item.utilization) || 0));
        return '<div class="gpu-chip"><strong>GPU ' + esc(item.index) + ' · ' + esc(item.name) + '</strong>' +
          '<span>利用率 <span class="mono">' + fmt(item.utilization, 0) + '%</span></span>' +
          '<span class="mini-bar" aria-hidden="true"><span style="width:' + util + '%"></span></span>' +
          '<span>显存 <span class="mono">' + fmt(item.memory_percent, 0) + '%</span> · ' +
          fmtGb(item.memory_used_mb) + '/' + fmtGb(item.memory_total_mb) + ' GB</span>' +
          '<span>' + fmt(item.temperature_c, 0) + '°C · ' + fmt(item.power_w, 0) + 'W</span></div>';
      }).join('');
    } else {
      strip.hidden = true;
      strip.innerHTML = '';
    }

    $('host-meta').textContent = (host.hostname || '–') + (host.platform ? ' · ' + host.platform : '');
    $('fact-p50').textContent = latency.p50 == null ? '–' : latency.p50 + ' ms';
    $('fact-p95').textContent = latency.p95 == null ? '–' : latency.p95 + ' ms';
    const stats = (status.pool || {}).stats || {};
    $('fact-inflight').textContent = (metrics.in_flight || 0) + ' / ' + (stats.queued || 0);
    const enabledWorkers = workerCount(status.pool_config.running);
    $('fact-workers').textContent = ((status.pool || {}).ready_count || 0) + ' / ' + enabledWorkers;
    $('fact-total').textContent = (metrics.total || 0) + ' / ' + (metrics.errors || 0);
    $('fact-uptime').textContent = fmtUptime(status.service.uptime_s);

    const cgroup = status.cgroup_memory || system.cgroup_memory || {};
    const memLimitCell = $('fact-memlimit');
    const memUsageCell = $('fact-memusage');
    memLimitCell.className = 'mono';
    memLimitCell.title = '';
    memUsageCell.className = '';
    memUsageCell.title = '';
    if (cgroup.available) {
      const unlimited = cgroup.unlimited || cgroup.limit_bytes == null;
      memLimitCell.textContent = unlimited ? '不限' : fmtGb(cgroup.limit_mb) + ' GiB';
      memLimitCell.title = 'systemd MemoryMax / cgroup 内存上限' +
        (cgroup.path ? ' · ' + cgroup.path : '') + (cgroup.version ? ' · cgroup ' + cgroup.version : '');
      let usageText = cgroup.usage_mb == null ? '–' : fmtGb(cgroup.usage_mb) + ' GiB';
      if (cgroup.usage_percent != null) usageText += ' (' + fmt(cgroup.usage_percent, 1) + '%)';
      memUsageCell.textContent = usageText;
      const details = ['当前 cgroup 内存占用'];
      if (cgroup.peak_mb != null) details.push('峰值 ' + fmtGb(cgroup.peak_mb) + ' GiB');
      if (cgroup.oom_kills != null) details.push('OOM kill ' + cgroup.oom_kills + ' 次');
      if (cgroup.max_events != null) details.push('触及上限 ' + cgroup.max_events + ' 次');
      memUsageCell.title = details.join(' · ');
      if ((cgroup.oom_kills || 0) > 0 || (cgroup.max_events || 0) > 0) {
        memUsageCell.classList.add('danger');
      } else if (cgroup.usage_percent != null && cgroup.usage_percent >= 90) {
        memUsageCell.classList.add('danger');
      } else if (cgroup.usage_percent != null && cgroup.usage_percent >= 75) {
        memUsageCell.classList.add('warn');
      }
    } else {
      memLimitCell.textContent = '–';
      memUsageCell.textContent = '不可用';
      memLimitCell.title = cgroup.reason || '未检测到 cgroup 内存信息';
      memUsageCell.title = cgroup.reason || '未检测到 cgroup 内存信息';
    }

    const dependency = status.dependency || {};
    const dependencyCell = $('fact-prior');
    dependencyCell.className = '';
    dependencyCell.title = '';
    if (!dependency.enabled) {
      dependencyCell.textContent = dependency.detail || '未接入';
    } else if (dependency.ok === true) {
      dependencyCell.textContent = dependency.detail || '正常';
      dependencyCell.classList.add('ok');
    } else {
      dependencyCell.textContent = dependency.detail || '异常';
      dependencyCell.classList.add(dependency.critical ? 'danger' : 'warn');
    }
    if (dependency.url || dependency.error) {
      dependencyCell.title = [dependency.url, dependency.error].filter(Boolean).join('\n');
    }

    const poolInfo = status.pool || {};
    const modelInfo = poolInfo.model;
    const modelCell = $('fact-model');
    modelCell.classList.add('mono');
    if (poolInfo.active === false) {
      modelCell.textContent = '未接入';
      modelCell.title = '';
    } else {
      modelCell.textContent = modelInfo ? (modelInfo.run || '–') : '加载中…';
      modelCell.title = modelInfo ? [modelInfo.model, modelInfo.checkpoint].filter(Boolean).join(' · ') : '';
    }
  }

  function renderPool(status) {
    const pool = status.pool || {};
    const poolConfig = status.pool_config || {};
    $('config-path').textContent = poolConfig.config_path || 'data/worker_pool.json';
    if (pool.pools) {
      const pending = poolConfig.restart_required;
      $('pool-state').innerHTML = pending ? '<span class="pill pill-warn">配置待重启生效</span>' : '<span class="pill pill-ok">配置已生效</span>';
      $('worker-status-list').classList.add('model-pools');
      $('worker-status-list').innerHTML = Object.entries(pool.pools).map(([name, p]) => {
        const live = poolConfig.running.pools[name];
        return '<div class="pool-summary"><strong>' + esc(name) + '</strong> 就绪 ' +
          p.ready + '/' + p.workers + ' · 忙碌 ' + p.busy + ' · 排队 ' + p.waiting + '/' +
          live.max_queue + ' · 超时 ' + live.queue_timeout + ' 秒</div>';
      }).join('');
      return;
    }
    const savedWorkers = (poolConfig.saved && poolConfig.saved.workers) || [];
    const runningConfig = poolConfig.running || { workers: [] };
    const savedEnabled = savedWorkers.filter((worker) => worker.enabled).length;
    const stats = pool.stats || {};

    $('pool-state').innerHTML =
      '<span class="pill ' + (poolConfig.restart_required ? 'pill-warn' : 'pill-ok') + '">' +
      (poolConfig.restart_required ? '配置待重启生效' : '配置已生效') + '</span>' +
      '<span class="pill">已保存 ' + savedWorkers.length + ' · 启用 ' + savedEnabled + '</span>' +
      '<span class="pill pill-info">排队 ' + (stats.queued || 0) + ' / 上限 ' + (runningConfig.max_queue_size || '–') + '</span>';

    const poolActive = pool.active !== false;
    const modelInfo = pool.model;
    if (!poolActive) {
      $('pool-runtime-summary').textContent = '未接入工作池';
      $('worker-status-list').innerHTML = '<div class="worker-empty">未接入 Worker 池状态；配置保存与重启仍可使用。</div>';
      return;
    }
    $('pool-runtime-summary').textContent = modelInfo
      ? '实例 ' + (modelInfo.run || '') + ' · 就绪 ' + (pool.ready_count || 0) + ' 个'
      : '就绪 ' + (pool.ready_count || 0) + ' 个';

    const workers = pool.workers || [];
    if (!workers.length) {
      $('worker-status-list').innerHTML = '<div class="worker-empty">正在启动 Worker…</div>';
    } else {
      $('worker-status-list').innerHTML = workers.map((worker) => {
        const labels = { idle: '空闲', busy: '处理中', starting: '启动中', failed: '异常', stopped: '已停止', disabled: '未启用' };
        const label = labels[worker.status] || worker.status || '未知';
        const pillClass = worker.status === 'idle' ? 'pill-ok'
          : worker.status === 'busy' ? 'pill-info'
            : worker.status === 'starting' ? 'pill-warn'
              : worker.status === 'failed' ? 'pill-danger' : '';
        const meta = [];
        if (worker.pid != null) meta.push('pid ' + worker.pid);
        meta.push('已处理 ' + (worker.processed || 0) + ' 次 / ' + (worker.served_items || 0) + ' 条');
        if (worker.last_latency_ms != null) meta.push('最近 ' + fmt(worker.last_latency_ms, 1) + ' ms');
        if (worker.restarts) meta.push('重启 ' + worker.restarts);
        if (worker.errors) meta.push('错误 ' + worker.errors);
        const deviceText = worker.device + (worker.device_name ? ' · ' + worker.device_name : '');
        return '<article class="worker-chip">' +
          '<div class="worker-chip-top"><span class="status-dot ' + esc(worker.status) + '"></span>' +
          '<strong title="' + esc(worker.id) + '">' + esc(worker.id) + '</strong>' +
          '<span class="pill ' + pillClass + '">' + esc(label) + '</span></div>' +
          '<div class="worker-chip-meta"><span>' + esc(deviceText) + '</span>' +
          meta.map((entry) => '<span>' + esc(entry) + '</span>').join('') + '</div>' +
          (worker.last_error ? '<div class="worker-chip-error" title="' + esc(worker.last_error) + '">' +
            esc(worker.last_error) + '</div>' : '') +
          '</article>';
      }).join('');
    }
  }

  function renderStatusBadge(status) {
    const badge = $('status-badge');
    if (!status) {
      badge.className = 'badge badge-neutral';
      badge.textContent = '连接中…';
      return;
    }
    if (state.restarting) {
      badge.className = 'badge badge-info';
      badge.textContent = '重启中…';
      return;
    }
    const poolActive = !!(status.pool && status.pool.active !== false);
    if (!poolActive) {
      const serviceStatus = (status.service && status.service.status) || 'ok';
      if (serviceStatus === 'degraded') {
        badge.className = 'badge badge-danger';
        badge.textContent = '服务降级';
      } else {
        badge.className = 'badge badge-ok';
        badge.textContent = '运行中';
      }
      return;
    }
    const ready = (status.pool && status.pool.ready_count) || 0;
    const workers = (status.pool && status.pool.workers) || [];
    const starting = workers.some((worker) => worker.enabled && worker.status === 'starting');
    const failed = workers.some((worker) => worker.enabled && worker.status === 'failed');
    if (ready > 0 && failed) {
      badge.className = 'badge badge-warn';
      badge.textContent = '运行中 · 有 Worker 异常';
    } else if (ready > 0) {
      badge.className = 'badge badge-ok';
      badge.textContent = '运行中 · ' + ready + ' Worker';
    } else if (starting) {
      badge.className = 'badge badge-warn';
      badge.textContent = 'Worker 启动中…';
    } else {
      badge.className = 'badge badge-danger';
      badge.textContent = 'Worker 未就绪';
    }
  }

  function renderBanner() {
    const banner = $('restart-banner');
    const button = $('banner-restart-btn');
    if (state.restarting) {
      banner.hidden = false;
      banner.className = 'banner banner-info';
      $('banner-title').textContent = '正在重启服务';
      $('restart-banner-text').textContent = '正在停止旧进程并重新加载 Worker，请稍候…';
      button.hidden = true;
      return;
    }
    const status = state.status;
    button.hidden = status?.service?.restart_supported === false;
    if (!status || !status.pool_config || !status.pool_config.restart_required) {
      banner.hidden = true;
      return;
    }
    const running = workerCount(status.pool_config.running);
    const saved = workerCount(status.pool_config.saved);
    banner.hidden = false;
    banner.className = 'banner banner-warn';
    $('banner-title').textContent = '配置待生效';
    const changes = [];
    const fields = {workers:'副本数', max_queue:'队列上限', queue_timeout:'排队超时（秒）'};
    for (const [name, target] of Object.entries(status.pool_config.saved.pools || {})) {
      const current = status.pool_config.running.pools[name];
      if (!current) continue;
      for (const [key, label] of Object.entries(fields)) {
        if (target[key] !== current[key]) changes.push(name + ' ' + label + ' ' + current[key] + ' → ' + target[key]);
      }
    }
    const summary = changes.join('；') || (running === saved ? '调度配置已更新' : 'Worker 数量 ' + running + ' → ' + saved);
    $('restart-banner-text').textContent = summary + '，重启服务后生效。';
  }

  function applyStatus(status) {
    state.status = status;
    state.devices = status.devices || [];
    const serviceInfo = status.service || {};
    const labels = serviceInfo.labels || {};
    if (labels.title) {
      document.title = labels.title;
      $('page-title').textContent = labels.title;
    }
    if (labels.subtitle) $('page-subtitle').textContent = labels.subtitle;
    if (labels.pool_title) $('pool-title').textContent = labels.pool_title;
    if (labels.pool_description) $('pool-description').textContent = labels.pool_description;
    if (labels.dependency) $('label-dependency').textContent = labels.dependency;
    if (labels.model) $('label-model').textContent = labels.model;
    if (labels.brand) document.querySelector('.brand-mark').textContent = labels.brand;
    if (labels.eyebrow) document.querySelector('.brand .eyebrow').textContent = labels.eyebrow;
    const poolConfig = status.pool_config || {};
    const newSaved = clonePool(poolConfig.saved);
    const bootChanged = !!(state.lastBootId && state.lastBootId !== serviceInfo.boot_id);
    state.lastBootId = status.service.boot_id;
    showTokenBox(status.admin_auth_required || !!state.adminToken);

    if (!state.firstLoaded) {
      state.firstLoaded = true;
      state.saved = newSaved;
      state.form = clone(newSaved);
      state.defaults = clonePool(poolConfig.defaults);
      renderDevices(state.devices);
      renderForm();
    } else {
      state.saved = newSaved;
      state.defaults = clonePool(poolConfig.defaults);
      if (bootChanged) {
        state.form = clone(newSaved);
        state.dirty = false;
        renderDevices(state.devices);
        renderForm();
        toast('服务已重启，新配置已生效', 'ok');
      } else if (!state.dirty && state.form && (poolKey(state.form) !== poolKey(newSaved) || state.form.revision !== newSaved.revision)) {
        state.form = clone(newSaved);
        renderDevices(state.devices);
        renderForm();
      } else {
        renderDevices(state.devices);
        afterFormChange(false);
      }
    }

    if (poolConfig.saved_error && state.lastSavedError !== poolConfig.saved_error) {
      toast('已保存配置有误，当前显示运行配置：' + poolConfig.saved_error, 'error');
    }
    state.lastSavedError = poolConfig.saved_error || null;

    renderStatusBadge(status);
    renderBanner();
    renderPerformance(status);
    renderPool(status);
    updateControls();
  }

  function setDisconnected() {
    const badge = $('status-badge');
    badge.className = 'badge badge-danger';
    badge.textContent = '连接中断';
  }

  // ------------------------------------------------------------------ 刷新 / 重启
  async function refreshAll(resetForm) {
    if (resetForm && state.dirty) {
      const dialog = $('confirm-dialog');
      dialog.dataset.action = 'refresh';
      dialog.returnValue = '';
      $('confirm-title').textContent = '放弃未保存的修改？';
      $('confirm-message').textContent = '刷新后将显示最新保存的配置。';
      $('confirm-ok').textContent = '放弃并刷新';
      dialog.showModal();
      return;
    }
    try {
      const status = await api('/admin/api/status', { timeout: 12000 });
      if (resetForm) {
        state.form = clonePool(status.pool_config.saved);
        state.dirty = false;
        renderDevices(status.devices || []);
        renderForm();
      }
      state.pollFailures = 0;
      applyStatus(status);
    } catch (err) {
      state.pollFailures += 1;
      setDisconnected();
      if (err.status === 401 || state.pollFailures === 1) toast(err.message, 'error');
    }
  }

  async function poll() {
    if (state.pollBusy || state.restarting || state.saving || document.hidden) return;
    state.pollBusy = true;
    try {
      const status = await api('/admin/api/status', { timeout: 10000 });
      state.pollFailures = 0;
      applyStatus(status);
    } catch (err) {
      state.pollFailures += 1;
      if (state.pollFailures >= 2) setDisconnected();
    } finally {
      state.pollBusy = false;
    }
  }

  function askRestart() {
    if (state.restarting || state.saving) return;
    const status = state.status;
    if (status && status.service && status.service.restart_supported === false) {
      toast('当前启动方式不支持服务内重启，请手动重启服务', 'error');
      return;
    }
    if (status && status.admin_auth_required && !state.adminToken) {
      showTokenBox(true);
      $('admin-token').focus();
      toast('请输入管理员令牌后再重启', 'error');
      return;
    }
    const lines = [];
    if (state.dirty) lines.push('有未保存的更改，本次重启只会使用已保存的配置。');
    if (status && status.pool_config && status.pool_config.restart_required) {
      lines.push('将按已保存的 Worker 池配置重新加载全部 Worker。');
    } else {
      lines.push('当前运行配置与已保存配置一致，重启会重新加载全部 Worker。');
    }
    lines.push('服务会短暂中断，恢复时间取决于模型加载速度。');
    const message = lines.join('\n');
    const dialog = $('confirm-dialog');
    $('confirm-message').textContent = message;
    dialog.dataset.action = 'restart';
    $('confirm-title').textContent = '重启服务？';
    $('confirm-ok').textContent = '确认重启';
    dialog.returnValue = '';
    dialog.showModal();
  }

  async function doRestart() {
    if (state.restarting) return;
    if (state.status && state.status.admin_auth_required && !state.adminToken) {
      showTokenBox(true);
      $('admin-token').focus();
      toast('请输入管理员令牌后再重启', 'error');
      return;
    }
    const oldBoot = (state.status && state.status.service && state.status.service.boot_id) || '';
    state.restarting = true;
    state.pollFailures = 0;
    updateControls();
    renderBanner();
    renderStatusBadge(state.status);
    try {
      await api('/admin/api/restart', { method: 'POST', timeout: 15000 });
    } catch (err) {
      state.restarting = false;
      if (err.status === 401) {
        showTokenBox(true);
        $('admin-token').focus();
        toast('需要管理员令牌', 'error');
      } else {
        toast('重启请求失败：' + err.message, 'error');
      }
      updateControls();
      renderBanner();
      renderStatusBadge(state.status);
      return;
    }

    const deadline = Date.now() + 300000;
    await sleep(1800);
    let bootChanged = false;
    while (Date.now() < deadline) {
      await sleep(700);
      let status = null;
      try {
        status = await api('/admin/api/status', { timeout: 2500 });
      } catch (err) {
        continue;
      }
      const service = (status && status.service) || {};
      if (!service.boot_id || service.boot_id === oldBoot) continue;
      bootChanged = true;
      const poolData = status.pool || {};
      const active = poolData.active !== false;
      let allReady = true;
      let partialReady = false;
      let noneReady = false;
      let readyCount = 0;
      let enabledCount = 0;
      if (active) {
        const workers = poolData.workers || [];
        const runningWorkers = (status.pool_config && status.pool_config.running && status.pool_config.running.workers) || [];
        const enabledWorkers = workers.filter((worker) => worker.enabled);
        readyCount = poolData.pools ? poolData.ready_count : enabledWorkers.filter((worker) => worker.ready).length;
        const starting = enabledWorkers.some((worker) => worker.status === 'starting');
        const failedCount = enabledWorkers.filter((worker) => worker.status === 'failed').length;
        enabledCount = poolData.pools ? workerCount(status.pool_config.running) : runningWorkers.filter((worker) => worker.enabled).length || enabledWorkers.length;
        allReady = service.status === 'ok' && enabledCount > 0 && readyCount >= enabledCount;
        partialReady = service.status === 'ok' && readyCount > 0 && !starting && failedCount > 0;
        noneReady = !starting && readyCount === 0 && failedCount >= enabledCount && enabledCount > 0;
        if (!allReady && !partialReady && !noneReady) {
          $('restart-banner-text').textContent = '服务已重启，正在加载 Worker…（就绪 ' +
            readyCount + ' / ' + enabledCount + '）';
          continue;
        }
      }
      state.restarting = false;
      state.lastBootId = service.boot_id;
      state.form = clonePool(status.pool_config.saved);
      state.saved = clonePool(status.pool_config.saved);
      state.defaults = clonePool(status.pool_config.defaults);
      state.dirty = false;
      state.devices = status.devices || [];
      renderDevices(state.devices);
      renderForm();
      applyStatus(status);
      if (allReady) {
        toast('服务已重启，新配置已生效', 'ok');
      } else if (partialReady) {
        toast('服务已重启，' + readyCount + ' / ' + enabledCount + ' 个 Worker 就绪，其余请查看 Worker 日志', 'error');
      } else {
        toast('服务已重启，但 Worker 均未就绪，请查看日志', 'error');
      }
      return;
    }
    state.restarting = false;
    toast(bootChanged ? '服务已重启，但服务在 300 秒内未就绪，请查看 Worker 日志'
      : '重启超时，请检查服务日志或手动重启', 'error');
    updateControls();
    renderBanner();
    if (state.status) renderStatusBadge(state.status);
    poll();
  }

  // ------------------------------------------------------------------ 事件
  function bindEvents() {
    $('refresh-btn').addEventListener('click', () => refreshAll(true));
    $('add-worker-btn').addEventListener('click', addWorker);
    $('defaults-btn').addEventListener('click', () => {
      const dialog = $('confirm-dialog');
      dialog.dataset.action = 'defaults';
      dialog.returnValue = '';
      $('confirm-title').textContent = '恢复全部模型池的默认配置？';
      $('confirm-message').textContent = '将丢弃未保存的修改，并用 YAML 默认值填入表单。请核对后保存，重启服务后生效。';
      $('confirm-ok').textContent = '填入默认值';
      dialog.showModal();
    });
    $('reset-btn').addEventListener('click', resetForm);
    $('save-btn').addEventListener('click', saveConfig);
    $('restart-btn').addEventListener('click', askRestart);
    $('banner-restart-btn').addEventListener('click', askRestart);

    $('worker-rows').addEventListener('input', (event) => {
      const target = event.target;
      if (target && target.dataset && target.dataset.field === 'enabled') return;
      afterFormChange(true);
    });
    $('worker-rows').addEventListener('change', (event) => {
      const target = event.target;
      if (target && target.dataset && target.dataset.field === 'enabled') {
        if (!target.checked) {
          const others = Array.from($('worker-rows').querySelectorAll('[data-field="enabled"]'))
            .some((input) => input !== target && input.checked);
          if (!others) {
            target.checked = true;
            toast('至少启用一个 Worker', 'error');
            return;
          }
        }
        afterFormChange(true);
      }
    });
    $('worker-rows').addEventListener('click', (event) => {
      const button = event.target.closest && event.target.closest('[data-action="remove"]');
      if (!button) return;
      const row = button.closest('tr');
      const index = row ? Number(row.dataset.index) : -1;
      if (index >= 0) removeWorker(index);
    });
    $('cfg-queue').addEventListener('input', () => afterFormChange(true));
    $('cfg-timeout').addEventListener('input', () => afterFormChange(true));

    $('admin-token').addEventListener('input', (event) => {
      state.adminToken = event.target.value.trim();
      if (state.adminToken) sessionStorage.setItem(TOKEN_KEY, state.adminToken);
      else sessionStorage.removeItem(TOKEN_KEY);
    });

    $('confirm-dialog').addEventListener('close', () => {
      const dialog = $('confirm-dialog');
      if (dialog.returnValue !== 'confirm') return;
      if (dialog.dataset.action === 'refresh') {
        state.dirty = false;
        refreshAll(true);
      } else if (dialog.dataset.action === 'defaults') {
        state.form = {pools: clone(state.defaults.pools), revision: state.saved.revision};
        renderForm();
        toast(state.dirty ? '已填入默认值，请核对后保存' : '当前已是默认配置', 'info');
      } else doRestart();
    });

    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && !state.restarting) poll();
    });
  }

  async function init() {
    bindEvents();
    $('admin-token').value = state.adminToken;
    await refreshAll(false);
    setInterval(poll, 2000);
  }

  init();
})();
