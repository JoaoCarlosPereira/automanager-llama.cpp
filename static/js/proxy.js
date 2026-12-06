// Modo Proxy Inteligente — controles de configuração (task 07) e painel de
// monitoramento (task 08). Consome /proxy/config, /models/proxy,
// /proxy/status e /proxy/sessions.
import { apiFetch, showToast, showConfirm } from './auth.js?v=4.2.59';

// Quota helpers vivem em models.js; import dinâmico evita ciclo proxy ↔ models.
const QUOTA_PROVIDERS = new Set(['codex', 'claude', 'antigravity']);
let quotaHelpersPromise = null;

function loadQuotaHelpers() {
    if (!quotaHelpersPromise) {
        quotaHelpersPromise = import('./models.js?v=4.2.59').catch((err) => {
            console.debug('quota helpers:', err);
            quotaHelpersPromise = null;
            return null;
        });
    }
    return quotaHelpersPromise;
}

// updateStatus roda a cada 1s; o painel consulta o proxy a cada 3 ticks.
const POLL_EVERY_TICKS = 3;
let tick = 0;
let updating = false;
let priorityDragActive = false;
let prioritySavePending = false;
/** Ultimo mapa provider→quota vindo de /proxy/status (cache em memoria). */
let lastProxyQuotas = {};
/** Assinatura da lista de backends para evitar recriar o DOM a cada poll. */
let lastBackendsSignature = '';

function esc(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

function jsonHeaders() {
    return { 'Content-Type': 'application/json' };
}

export function proxyModeEnabled() {
    const toggle = document.getElementById('proxy-enabled-toggle');
    return !!(toggle && toggle.checked);
}

function syncPrimaryHint(smartProxy) {
    const hint = document.getElementById('proxy-primary-hint');
    if (!hint) return;
    const hasPrimary = smartProxy && (
        smartProxy.primary_model_path || smartProxy.primary_backend_id
    );
    const needsPrimary = proxyModeEnabled() && !hasPrimary;
    hint.classList.toggle('hidden', !needsPrimary);
}

function updateBackendConfigCache(path, backendId, values) {
    if (backendId) {
        window.platformConfigs = window.platformConfigs || {};
        window.platformConfigs[backendId] = {
            ...(window.platformConfigs[backendId] || {}),
            ...values,
        };
        return;
    }
    if (path && window.modelConfigs[path]) {
        window.modelConfigs[path] = {
            ...window.modelConfigs[path],
            ...values,
        };
    }
}

// ---------------------------------------------------------------------------
// Controles de configuração (task 07)
// ---------------------------------------------------------------------------

export async function proxyToggleEnabled(checkbox) {
    try {
        const res = await apiFetch('/proxy/config', {
            method: 'POST',
            headers: jsonHeaders(),
            body: JSON.stringify({ enabled: checkbox.checked }),
        });
        if (!res.ok) throw new Error('config');
        const data = await res.json();
        showToast(
            checkbox.checked
                ? 'Modo Proxy Inteligente ativado'
                : 'Modo Proxy Inteligente desativado',
            'success',
        );
        syncPrimaryHint(data.smart_proxy);
        tick = 0;
        updateProxyPanel(true);
    } catch (err) {
        checkbox.checked = !checkbox.checked;
        showToast('Falha ao salvar configuração do proxy', 'error');
    }
}

export async function setProxyPrimary(checkbox, path, backendId = null) {
    const payload = backendId
        ? { primary_backend_id: checkbox.checked ? backendId : null }
        : { primary_model_path: checkbox.checked ? path : null };
    try {
        const res = await apiFetch('/proxy/config', {
            method: 'POST',
            headers: jsonHeaders(),
            body: JSON.stringify(payload),
        });
        if (!res.ok) throw new Error('primary');
        const data = await res.json();
        // Exclusividade: apenas um "Principal" por vez (PRD F2)
        document.querySelectorAll('.proxy-primary-checkbox').forEach((cb) => {
            if (cb !== checkbox) cb.checked = false;
        });
        showToast(
            checkbox.checked
                ? 'Backend definido como principal do proxy'
                : 'Backend principal removido',
            'success',
        );
        syncPrimaryHint(data.smart_proxy);
        updateProxyPanel(true);
    } catch (err) {
        checkbox.checked = !checkbox.checked;
        showToast('Falha ao definir modelo principal', 'error');
    }
}

export async function setProxyEligible(checkbox, path, backendId = null, cardId = null) {
    const payload = backendId
        ? { backend_id: backendId, proxy_eligible: checkbox.checked }
        : { model_path: path, card_id: cardId, proxy_eligible: checkbox.checked };
    try {
        const res = await apiFetch('/models/proxy', {
            method: 'POST',
            headers: jsonHeaders(),
            body: JSON.stringify(payload),
        });
        if (!res.ok) throw new Error('eligible');
        updateBackendConfigCache(path, backendId, { proxy_eligible: checkbox.checked });
        showToast('Participação no proxy atualizada', 'success');
        updateProxyPanel(true);
    } catch (err) {
        checkbox.checked = !checkbox.checked;
        showToast('Falha ao atualizar participação no proxy', 'error');
    }
}

export async function setProxyMaxParallel(input, path, backendId = null, cardId = null) {
    const value = parseInt(input.value, 10);
    if (!Number.isFinite(value) || value < 1) {
        input.value = 1;
        return;
    }
    try {
        const payload = backendId
            ? { backend_id: backendId, max_parallel_requests: value }
            : { model_path: path, card_id: cardId, max_parallel_requests: value };
        const res = await apiFetch('/models/proxy', {
            method: 'POST',
            headers: jsonHeaders(),
            body: JSON.stringify(payload),
        });
        if (!res.ok) throw new Error('parallel');
        updateBackendConfigCache(path, backendId, { max_parallel_requests: value });
        showToast('Capacidade inicial de paralelismo salva', 'success');
    } catch (err) {
        showToast('Falha ao salvar limite de paralelismo', 'error');
    }
}

// ---------------------------------------------------------------------------
// Painel de monitoramento (task 08)
// ---------------------------------------------------------------------------

const STATE_STYLES = {
    online: 'text-emerald-400 border-emerald-500/40 bg-emerald-500/10',
    starting: 'text-amber-400 border-amber-500/40 bg-amber-500/10',
    busy: 'text-amber-400 border-amber-500/40 bg-amber-500/10',
    cooldown: 'text-orange-400 border-orange-500/40 bg-orange-500/10',
    disabled: 'text-rose-400 border-rose-500/40 bg-rose-500/10',
    not_eligible: 'text-slate-500 border-slate-700/50 bg-slate-800/40',
    offline: 'text-slate-500 border-slate-700/50 bg-slate-800/40',
    rate_limited: 'text-red-400 border-red-500/40 bg-red-500/10',
};

// Rótulos exibidos em PT-BR; os valores da API permanecem em inglês (contrato)
const STATE_LABELS = {
    online: 'ONLINE',
    starting: 'SUBINDO...',
    busy: 'OCUPADO',
    cooldown: 'EM RECUPERAÇÃO',
    disabled: 'DESATIVADO',
    not_eligible: 'FORA DO PROXY',
    offline: 'OFFLINE',
    rate_limited: 'ESGOTADO',
};

function renderModeBadge(enabled) {
    const badge = document.getElementById('proxy-mode-badge');
    if (!badge) return;
    if (enabled) {
        badge.innerText = 'ATIVO';
        badge.className = 'px-3 py-1 rounded-full text-ui-label font-black tracking-widest uppercase glass border-violet-500/40 text-violet-300 bg-violet-500/10';
    } else {
        badge.innerText = 'INATIVO';
        badge.className = 'px-3 py-1 rounded-full text-ui-label font-black tracking-widest uppercase glass border-slate-700/50 text-slate-500';
    }
}

function renderOff() {
    renderModeBadge(false);
    const body = document.getElementById('proxy-panel-body');
    if (body) body.classList.add('hidden');
}

function providerIcon(provider, isPlatform) {
    const key = String(provider || '').toLowerCase();
    if (!isPlatform) return 'fa-server';
    if (key === 'claude') return 'fa-brain';
    if (key === 'codex') return 'fa-code';
    if (key === 'antigravity') return 'fa-star';
    if (key === 'cursor') return 'fa-i-cursor';
    return 'fa-cloud';
}

function formatLatencyShort(ms) {
    const latency = Number(ms);
    if (!Number.isFinite(latency) || latency <= 0) return '—';
    if (latency >= 1000) return `${(latency / 1000).toFixed(2)} s`;
    return `${Math.round(latency)} ms`;
}

function localMetricTone(pct) {
    if (pct == null || Number.isNaN(Number(pct))) return 'slate';
    const value = Number(pct);
    if (value < 10) return 'rose';
    if (value < 30) return 'amber';
    return 'emerald';
}

function localMetricColor(kind, pct) {
    const tone = localMetricTone(pct);
    if (kind === 'capacity') {
        if (tone === 'rose') return '#ef4444';
        if (tone === 'amber') return '#f59e0b';
        return '#34d399';
    }
    // Startup / prontidão — ciano/teal no acento local
    if (tone === 'rose') return '#f43f5e';
    if (tone === 'amber') return '#22d3ee';
    return '#2dd4bf';
}

function localGpuUtilColor(pct) {
    if (pct == null) return '#475569';
    if (pct < 70) return '#34d399';
    if (pct < 90) return '#f59e0b';
    return '#ef4444';
}

function localGpuTempColor(tempC) {
    if (tempC == null) return '#475569';
    if (tempC < 60) return '#2dd4bf';
    if (tempC < 75) return '#f59e0b';
    return '#f43f5e';
}

function shortGpuLabel(gpu) {
    const text = String(gpu || 'CPU').trim();
    if (!text) return 'CPU';
    // "TESLA P100-PCIE-16GB #0" → "P100 #0"; "CUDA0" permanece.
    const hash = text.match(/#\d+/)?.[0] || '';
    const compact = text
        .replace(/NVIDIA\s*/i, '')
        .replace(/TESLA\s*/i, '')
        .replace(/GEFORCE\s*/i, '')
        .replace(/-PCIE-\d+GB/i, '')
        .replace(/\s+/g, ' ')
        .trim();
    const token = compact.split(/\s+/)[0] || compact;
    return hash ? `${token} ${hash}` : token;
}

function shortModelLabel(model) {
    const text = String(model || '').trim();
    if (!text) return 'Modelo';
    return text.replace(/\.gguf$/i, '');
}

/** Uso da GPU e Temperatura da GPU — substitutos de Capacidade e Prontidão para modelos locais. */
function localGaugesHtml(backend) {
    const isCpu = !backend.gpu || String(backend.gpu).trim().toUpperCase() === 'CPU';

    // 1. Uso da GPU (ou CPU)
    const utilVal = backend.gpu_util != null ? Number(backend.gpu_util) : null;
    const hasUtil = utilVal != null && Number.isFinite(utilVal);
    const utilPct = hasUtil ? Math.max(0, Math.min(100, Math.round(utilVal))) : null;
    const utilColor = utilPct == null ? '#475569' : localGpuUtilColor(utilPct);
    const utilCenter = utilPct == null ? '—' : `${utilPct}%`;
    const utilSub = isCpu ? 'cpu' : 'gpu';
    let utilHint = 'aguardando';
    if (backend.state === 'offline' || backend.state === 'disabled') {
        utilHint = 'indisponível';
    } else if (hasUtil) {
        if (utilPct === 0) utilHint = 'ociosa';
        else if (utilPct < 70) utilHint = `${utilPct}% em uso`;
        else if (utilPct < 90) utilHint = 'carga alta';
        else utilHint = 'carga máxima';
    }

    // 2. Temperatura da GPU (ou CPU)
    const tempVal = backend.gpu_temp != null ? Number(backend.gpu_temp) : null;
    const hasTemp = tempVal != null && Number.isFinite(tempVal);
    const tempColor = !hasTemp ? '#475569' : localGpuTempColor(tempVal);
    const tempCenter = hasTemp ? `${Math.round(tempVal)}°C` : '—';
    const tempPct = hasTemp ? Math.max(0, Math.min(100, Math.round(tempVal))) : 0;
    let tempHint = 'aguardando';
    if (backend.state === 'offline' || backend.state === 'disabled') {
        tempHint = 'indisponível';
    } else if (hasTemp) {
        if (tempVal < 55) tempHint = 'fria · estável';
        else if (tempVal < 70) tempHint = 'normal';
        else if (tempVal < 82) tempHint = 'aquecida';
        else tempHint = 'alta';
    }

    const gpuShort = shortGpuLabel(backend.gpu);
    const utilName = isCpu ? 'Uso da CPU' : 'Uso da GPU';
    const tempName = isCpu ? 'Temp. CPU' : 'Temperatura da GPU';

    return `
        <div class="quota-accounts-host local-meta-host">
            <div class="quota-account-single">
                <span class="quota-account-name" title="${esc(backend.gpu || 'CPU')}">${esc(gpuShort)} · porta ${esc(backend.port)}</span>
            </div>
        </div>
        <div class="quota-gauges-host">
            <div class="quota-gauges" aria-label="Uso da GPU e Temperatura local">
                <div class="quota-gauge" data-kind="gpu-util" title="${esc(utilName)}: ${esc(utilCenter)} (${esc(utilHint)})">
                    <div class="quota-gauge-ring" style="--quota-pct:${utilPct ?? 0};--quota-color:${utilColor}">
                        <div class="quota-gauge-center">
                            <span class="quota-gauge-pct">${esc(utilCenter)}</span>
                            <span class="quota-gauge-sub">${esc(utilSub)}</span>
                        </div>
                    </div>
                    <p class="quota-gauge-name">${esc(utilName)}</p>
                    <p class="quota-gauge-reset"><i class="fas fa-microchip" aria-hidden="true"></i> <span>${esc(utilHint)}</span></p>
                </div>
                <div class="quota-gauge" data-kind="gpu-temp" title="${esc(tempName)}: ${esc(tempCenter)} (${esc(tempHint)})">
                    <div class="quota-gauge-ring" style="--quota-pct:${tempPct};--quota-color:${tempColor}">
                        <div class="quota-gauge-center">
                            <span class="quota-gauge-pct ${hasTemp ? 'quota-gauge-pct-sm' : 'quota-gauge-pct-pending'}">${esc(tempCenter)}</span>
                            <span class="quota-gauge-sub">temp</span>
                        </div>
                    </div>
                    <p class="quota-gauge-name">${esc(tempName)}</p>
                    <p class="quota-gauge-reset"><i class="fas fa-thermometer-half" aria-hidden="true"></i> <span>${esc(tempHint)}</span></p>
                </div>
            </div>
        </div>`;
}

function clampPct(value) {
    if (value == null || Number.isNaN(Number(value))) return null;
    return Math.max(0, Math.min(100, Number(value)));
}

function friendlyQuotaError(err, hasValues) {
    const text = String(err || '').trim();
    const low = text.toLowerCase();
    const waiting = low.includes('429') || low.includes('em espera') || low.includes('rate limit') || low.includes('monitoramento em espera');
    if (waiting && hasValues) return 'Monitoramento em espera · exibindo ultima cota';
    if (waiting) return 'Monitoramento em espera — tente mais tarde';
    if (hasValues) return text ? `${text}` : 'Exibindo ultima cota conhecida';
    return text || 'Falha ao atualizar cota';
}

function platformQuotaTone(remainingPct) {
    if (remainingPct == null || Number.isNaN(Number(remainingPct))) return 'slate';
    const value = Number(remainingPct);
    if (value < 10) return 'rose';
    if (value < 30) return 'amber';
    return 'emerald';
}

function platformQuotaColor(kind, remainingPct) {
    const tone = platformQuotaTone(remainingPct);
    if (kind === 'weekly') {
        if (tone === 'rose') return '#ef4444';
        if (tone === 'amber') return '#f97316';
        return '#f59e0b';
    }
    if (tone === 'rose') return '#e11d48';
    if (tone === 'amber') return '#d946ef';
    return '#8b5cf6';
}

function formatResetShort(iso) {
    if (!iso) return '—';
    const stamp = new Date(iso).getTime();
    if (Number.isNaN(stamp)) return '—';
    const ms = stamp - Date.now();
    if (ms <= 0) return 'reset agora';
    const mins = Math.round(ms / 60000);
    if (mins < 60) return `reset em ${mins} min`;
    const hours = Math.floor(mins / 60);
    const remMins = mins % 60;
    if (hours < 48) {
        return remMins ? `reset em ${hours}h ${remMins}min` : `reset em ${hours}h`;
    }
    const days = Math.floor(hours / 24);
    const remHours = hours % 24;
    return remHours ? `reset em ${days}d ${remHours}h` : `reset em ${days}d`;
}

function isQuotaExhausted(remainingPct, resetAt) {
    const value = clampPct(remainingPct);
    const hasReset = !!(resetAt && !Number.isNaN(new Date(resetAt).getTime()) && new Date(resetAt).getTime() > Date.now());
    if (value != null && value <= 0 && hasReset) return true;
    if (value == null && hasReset) return true;
    return false;
}

function formatQuotaCountdown(resetAt) {
    if (!resetAt) return '—';
    const stamp = new Date(resetAt).getTime();
    if (Number.isNaN(stamp)) return '—';
    const ms = stamp - Date.now();
    if (ms <= 0) return '00m 00s';
    const totalSecs = Math.floor(ms / 1000);
    const totalMins = Math.floor(totalSecs / 60);
    const totalHours = Math.floor(totalMins / 60);
    const days = Math.floor(totalHours / 24);

    if (days >= 2) {
        const remHours = totalHours % 24;
        return `${days}d ${String(remHours).padStart(2, '0')}h`;
    }
    if (totalHours >= 1) {
        const remMins = totalMins % 60;
        return `${totalHours}h ${String(remMins).padStart(2, '0')}m`;
    }
    const remSecs = totalSecs % 60;
    return `${String(totalMins).padStart(2, '0')}m ${String(remSecs).padStart(2, '0')}s`;
}

let proxyQuotaCountdownInterval = null;
function ensureProxyQuotaCountdownTicker() {
    if (proxyQuotaCountdownInterval != null || typeof window === 'undefined') return;
    proxyQuotaCountdownInterval = window.setInterval(() => {
        const exhaustedGauges = document.querySelectorAll('.quota-gauge.is-exhausted[data-reset-at]');
        if (!exhaustedGauges.length) return;
        exhaustedGauges.forEach((gauge) => {
            const resetAt = gauge.dataset.resetAt;
            if (!resetAt) return;
            const pctEl = gauge.querySelector('.quota-gauge-pct');
            if (pctEl) {
                pctEl.textContent = formatQuotaCountdown(resetAt);
            }
        });
    }, 1000);
}

function platformQuotaGaugeHtml(kind, remainingPct, resetAt) {
    const value = clampPct(remainingPct);
    const exhausted = isQuotaExhausted(value, resetAt);
    const pct = exhausted ? 0 : (value == null ? 0 : value);
    const color = exhausted ? '#ef4444' : (value == null ? '#475569' : platformQuotaColor(kind, value));
    const label = kind === 'weekly' ? 'Semanal' : kind === 'monthly' ? 'Mensal' : 'Sessão';
    const centerText = exhausted ? formatQuotaCountdown(resetAt) : (value == null ? '—' : `${Math.round(value)}%`);
    const subText = exhausted ? 'para reset' : 'restante';
    const pctClass = exhausted ? 'quota-gauge-pct quota-gauge-pct-countdown' : 'quota-gauge-pct';
    const subClass = exhausted ? 'quota-gauge-sub quota-gauge-sub-exhausted' : 'quota-gauge-sub';
    const exhaustedClass = exhausted ? ' is-exhausted' : '';
    const resetAttr = resetAt ? ` data-reset-at="${esc(resetAt)}"` : '';
    const resetHint = exhausted
        ? `esgotado · ${formatResetShort(resetAt)}`
        : formatResetShort(resetAt);
    const iconClass = exhausted ? 'fa-hourglass-half' : 'fa-clock';

    return `
        <div class="quota-gauge${exhaustedClass}" data-kind="${kind}"${resetAttr} title="${esc(label)}: ${exhausted ? 'Esgotado (reset em ' + centerText + ')' : (value == null ? '—' : `${Math.round(value)}%`) + ' restante'}">
            <div class="quota-gauge-ring" style="--quota-pct:${pct};--quota-color:${color}">
                <div class="quota-gauge-center">
                    <span class="${pctClass}">${esc(centerText)}</span>
                    <span class="${subClass}">${esc(subText)}</span>
                </div>
            </div>
            <p class="quota-gauge-name">${label}</p>
            <p class="quota-gauge-reset"><i class="fas ${iconClass}" aria-hidden="true"></i> <span class="quota-gauge-reset-text">${esc(resetHint)}</span></p>
        </div>`;
}

function focusedQuotaFromMap(quota, preferredAuthIndex = null) {
    if (!quota || typeof quota !== 'object') return null;
    const rows = Array.isArray(quota.account_details) ? quota.account_details : [];
    if (rows.length) {
        const wanted = preferredAuthIndex || quota.focused_auth_index;
        const match = wanted
            ? rows.find((row) => String(row.auth_index) === String(wanted))
            : null;
        return match || rows.find((row) => row.available) || rows[0];
    }
    if (quota.weekly_remaining_pct == null && quota.session_remaining_pct == null && quota.monthly_remaining_pct == null) return null;
    return quota;
}

function platformQuotaGaugesHtml(provider, quota = null, preferredAuthIndex = null) {
    ensureProxyQuotaCountdownTicker();
    const focused = focusedQuotaFromMap(quota, preferredAuthIndex);
    const hasFocused = !!focused;
    const pickField = (field) => (hasFocused && Object.prototype.hasOwnProperty.call(focused, field))
        ? (focused[field] ?? null)
        : (quota?.[field] ?? null);
    const weekly = clampPct(pickField('weekly_remaining_pct'));
    const session = clampPct(pickField('session_remaining_pct'));
    const monthly = clampPct(pickField('monthly_remaining_pct'));
    const monthlyReset = pickField('monthly_reset_at');
    const weeklyReset = pickField('weekly_reset_at');
    const sessionReset = pickField('session_reset_at');
    const label = focused?.label || focused?.email || provider || 'Conta';
    const rows = Array.isArray(quota?.account_details) ? quota.account_details : [];
    const hasValues = weekly != null || session != null || monthly != null;
    const err = focused?.error
        ? `<p class="quota-account-error ${hasValues ? 'is-stale' : ''}" title="${esc(focused.error)}">${esc(friendlyQuotaError(focused.error, hasValues))}</p>`
        : '';
    const accountHost = rows.length > 1
        ? `<div class="quota-account-chips">${rows.map((row) => {
            const authIndex = String(row.auth_index || '');
            const active = String(focused?.auth_index || '') === authIndex;
            return `<button type="button" class="quota-chip ${active ? 'is-focused' : ''}" data-auth-index="${esc(authIndex)}">${esc(row.label || row.email || authIndex)}</button>`;
        }).join('')}</div>${err}`
        : `<div class="quota-account-single"><span class="quota-account-name">${esc(label)}</span></div>${err}`;

    return `
        <div class="quota-accounts-host">${accountHost}</div>
        <div class="quota-gauges-host">
            <div class="quota-gauges" aria-label="Cota semanal e de sessao">
                ${platformQuotaGaugeHtml('weekly', weekly, weeklyReset)}
                ${platformQuotaGaugeHtml('session', session, sessionReset)}
                ${String(provider).startsWith('platform:generic-openai:') ? platformQuotaGaugeHtml('monthly', monthly, monthlyReset) : ''}
            </div>
        </div>`;
}

function backendCard(backend, index) {
    // Rate-limited platform backends: show "ESGOTADO" regardless of state
    let state = backend.state;
    if (backend.backend_type === 'platform' && backend.is_rate_limited) {
        state = 'rate_limited';
    }
    const style = STATE_STYLES[state] || STATE_STYLES.offline;
    const stateColor = style.split(' ')[0];
    const isPlatform = backend.backend_type === 'platform';
    const provider = String(backend.provider || '').toLowerCase();
    const kind = isPlatform ? `Plataforma · ${esc(backend.provider || 'cloud')}` : 'Local';
    const detail = isPlatform ? kind : `Local · ${esc(backend.gpu)}`;
    const role = backend.role === 'primary' ? 'Principal' : 'Secundário';
    const latency = Number(backend.startup_latency_ms);
    const measured = Number.isFinite(latency) && latency > 0;
    const latencyLabel = formatLatencyShort(latency);
    const priorityRank = index + 1;
    const priorityIcon = priorityRank === 1 ? 'fa-crown' : 'fa-signal';
    const dataBackendIds = backend.grouped_ids ? ` data-backend-ids="${esc(backend.grouped_ids.join(','))}"` : '';
    const dataModelPath = backend.model_path ? ` data-model-path="${esc(backend.model_path)}"` : '';
    const dataCardId = backend.card_id ? ` data-card-id="${esc(backend.card_id)}"` : '';
    const navigationBackendId = backend.config_backend_id || backend.backend_id || '';
    const quotaKey = backend.quota_key || provider;
    const showQuota = isPlatform && (QUOTA_PROVIDERS.has(provider) || !!backend.quota_key);
    const showLocalGauges = !isPlatform;
    const accent = showQuota ? provider : (isPlatform ? 'platform' : 'local');
    const activeLabel = `${esc(backend.in_flight)}/${esc(backend.effective_parallel ?? backend.max_parallel)}`;
    const workerCount = Array.isArray(backend.grouped_ids) ? backend.grouped_ids.length : 1;
    const gaugesBlock = showQuota
        ? platformQuotaGaugesHtml(quotaKey, lastProxyQuotas[quotaKey] || null)
        : (showLocalGauges ? localGaugesHtml(backend) : '');

    // Rodapé curto e uniforme — GPU longa fica no meta/subtitle, nao no footer.
    let footerHtml;
    if (showLocalGauges) {
        footerHtml = `
        <div class="proxy-card-footer">
            <div class="proxy-card-stat">
                <i class="fas fa-server" aria-hidden="true"></i>
                <div class="min-w-0">
                    <p class="proxy-card-stat-value">${esc(workerCount)}</p>
                    <p class="proxy-card-stat-label">Workers</p>
                </div>
            </div>
            <div class="proxy-card-stat">
                <i class="fas fa-memory" aria-hidden="true"></i>
                <div class="min-w-0">
                    <p class="proxy-card-stat-value">${esc(backend.ctx_per_slot || '—')}</p>
                    <p class="proxy-card-stat-label">Ctx/slot</p>
                </div>
            </div>
            <div class="proxy-card-stat">
                <i class="fas fa-plug" aria-hidden="true"></i>
                <div class="min-w-0">
                    <p class="proxy-card-stat-value">${esc(backend.port)}</p>
                    <p class="proxy-card-stat-label">Porta</p>
                </div>
            </div>
        </div>`;
    } else {
        footerHtml = `
        <div class="proxy-card-footer">
            <div class="proxy-card-stat">
                <i class="fas fa-bolt" aria-hidden="true"></i>
                <div class="min-w-0">
                    <p class="proxy-card-stat-value">${esc(measured ? latencyLabel : '—')}</p>
                    <p class="proxy-card-stat-label">${measured ? 'Latência' : 'Startup'}</p>
                </div>
            </div>
            <div class="proxy-card-stat">
                <i class="fas fa-gauge-high" aria-hidden="true"></i>
                <div class="min-w-0">
                    <p class="proxy-card-stat-value">${activeLabel}</p>
                    <p class="proxy-card-stat-label">Req. ativas</p>
                </div>
            </div>
            <div class="proxy-card-stat">
                <i class="fas fa-microchip" aria-hidden="true"></i>
                <div class="min-w-0">
                    <p class="proxy-card-stat-value truncate">ctx ${esc(backend.ctx_per_slot)}</p>
                    <p class="proxy-card-stat-label">Infra</p>
                </div>
            </div>
        </div>`;
    }

    const displayName = showLocalGauges ? shortModelLabel(backend.model) : backend.model;
    const localDetail = showLocalGauges
        ? `Local · ${esc(shortGpuLabel(backend.gpu))}`
        : detail;
    const cardHtml = `
    <div draggable="true" class="proxy-backend-card proxy-card-v2 accent-${esc(accent)} cursor-pointer active:cursor-grabbing select-none" data-proxy-backend="${esc(backend.port)}" data-backend-id="${esc(backend.backend_id || '')}" data-navigation-backend-id="${esc(navigationBackendId)}" data-backend-type="${esc(backend.backend_type || 'local')}" data-provider="${esc(backend.provider || '')}"${dataBackendIds}${dataModelPath}${dataCardId} title="Clique para abrir a aba · Arraste para alterar a prioridade">
        <div class="proxy-card-head">
            <div class="proxy-card-title-row">
                <span class="proxy-card-icon" aria-hidden="true"><i class="fas ${providerIcon(provider, isPlatform)}"></i></span>
                <div class="proxy-card-title-text min-w-0">
                    <div class="proxy-card-name-row">
                        <span class="proxy-card-name truncate" title="${esc(backend.model)}">${esc(displayName)}</span>
                        <span class="proxy-card-status ${stateColor}"><span class="proxy-card-status-dot" aria-hidden="true"></span>${esc(STATE_LABELS[state] || backend.state)}</span>
                    </div>
                    <p class="proxy-card-subtitle truncate" title="${esc(isPlatform ? `${role} · ${kind}` : `${role} · Local · ${backend.gpu || 'CPU'}`)}">${role} · ${localDetail}</p>
                </div>
                <i class="fas fa-grip-vertical proxy-card-grip" aria-hidden="true"></i>
            </div>
        </div>
        <div class="proxy-priority-bar">
            <i class="fas ${priorityIcon}" aria-hidden="true"></i>
            <span class="proxy-priority-label">Prioridade de roteamento: ${priorityRank}º</span>
            <span class="proxy-priority-rank" hidden>${priorityRank}º</span>
        </div>
        ${gaugesBlock}
        ${footerHtml}
    </div>`;
    if (!showQuota) return cardHtml;
    // Shell síncrono; percentuais reais entram via applyAllQuotaShells após o render.
    return `
        <div class="platform-quota-shell proxy-quota-shell quota-unknown"
             data-quota-provider="${esc(quotaKey)}"
             title="Cota semanal e sessao 5h">
            ${cardHtml}
        </div>`;
}

function formatLocalDateTime(iso) {
    // Timestamps das sessões são ISO-8601 UTC; exibe no fuso do navegador
    if (!iso) return '';
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) {
        return iso.replace('T', ' ').slice(0, 19);
    }
    return date.toLocaleString('pt-BR');
}

function sessionDestination(session, backends) {
    if (session.provider === 'generic-openai') {
        const backend = (backends || []).find((item) => item.backend_id === session.backend_id);
        return backend?.model || session.backend_id || 'API genérica';
    }
    if (session.backend_type === 'platform' || session.provider) {
        return session.provider || session.backend_id || 'Plataforma';
    }
    return session.gpu || 'Local';
}

function sessionRow(session, backends) {
    const label = session.detected_tag || session.affinity_key;
    const lastUsed = formatLocalDateTime(session.last_used_at);
    const tokens = session.tokens_processed ? ` · ${session.tokens_processed} tokens` : '';
    return `
    <div class="flex items-center justify-between gap-3 px-3 py-2 rounded-lg bg-slate-900/50 border border-slate-800/60" data-proxy-session="${esc(session.affinity_key)}">
        <div class="min-w-0">
            <p class="text-ui-body-sm font-bold text-slate-200 truncate">${esc(label)} <span class="text-slate-500 font-normal">→ ${esc(sessionDestination(session, backends))} / ${esc(session.internal_model)}</span></p>
            <p class="text-ui-label text-slate-500 font-mono truncate">${esc(session.affinity_key)} · ${esc(session.request_count)} requisição(ões)${esc(tokens)} · ${esc(lastUsed)}</p>
        </div>
        <div class="flex items-center gap-1 shrink-0">
            <button type="button" class="proxy-session-reassign w-7 h-7 flex items-center justify-center rounded bg-slate-800 text-slate-500 hover:text-violet-400 transition-all" title="Reatribuir sessão a outro backend" data-key="${esc(session.affinity_key)}"><i class="fas fa-random text-ui-label"></i></button>
            <button type="button" class="proxy-session-delete w-7 h-7 flex items-center justify-center rounded bg-slate-800 text-slate-500 hover:text-red-400 transition-all" title="Remover sessão sticky" data-key="${esc(session.affinity_key)}"><i class="fas fa-trash-alt text-ui-label"></i></button>
        </div>
    </div>`;
}


function bindDragEvents() {
    const list = document.getElementById('proxy-backends-list');
    if (!list) return;
    const cards = list.querySelectorAll('.proxy-backend-card');
    let draggedItem = null;
    let orderChanged = false;

    const moveUnit = (card) => card.closest('.platform-quota-shell') || card;

    const clearDropStyles = () => {
        list.querySelectorAll('.proxy-backend-card, .platform-quota-shell').forEach((el) => {
            el.classList.remove('opacity-50', 'ring-2', 'ring-violet-500', 'scale-[1.01]');
        });
    };

    const refreshVisibleRanks = () => {
        list.querySelectorAll('.proxy-backend-card').forEach((item, index) => {
            const rank = `${index + 1}º`;
            const badge = item.querySelector('.proxy-priority-rank');
            if (badge) badge.textContent = rank;
            const label = item.querySelector('.proxy-priority-label');
            if (label) label.textContent = `Prioridade de roteamento: ${rank}`;
            const icon = item.querySelector('.proxy-priority-bar i');
            if (icon) {
                icon.className = `fas ${index === 0 ? 'fa-crown' : 'fa-signal'}`;
            }
        });
    };

    cards.forEach(card => {
        let pointerStart = null;
        let pointerMoved = false;
        // Arrasta o shell de cota inteiro (quando existir) para não separar o anel do card.
        card.setAttribute('draggable', 'true');
        const unit = moveUnit(card);
        if (unit !== card) card.removeAttribute('draggable');
        unit.setAttribute('draggable', 'true');

        card.addEventListener('pointerdown', function(e) {
            if (e.button !== 0) return;
            pointerStart = { x: e.clientX, y: e.clientY };
            pointerMoved = false;
        });

        card.addEventListener('pointermove', function(e) {
            if (!pointerStart) return;
            const distance = Math.hypot(
                e.clientX - pointerStart.x,
                e.clientY - pointerStart.y,
            );
            if (distance > 5) {
                pointerMoved = true;
                this.dataset.suppressOpen = 'true';
            }
        });

        card.addEventListener('pointerup', function() {
            pointerStart = null;
            if (pointerMoved) {
                setTimeout(() => { this.dataset.suppressOpen = 'false'; }, 0);
            }
        });

        card.addEventListener('pointercancel', function() {
            pointerStart = null;
            pointerMoved = true;
            this.dataset.suppressOpen = 'true';
            setTimeout(() => { this.dataset.suppressOpen = 'false'; }, 0);
        });

        card.addEventListener('click', function() {
            if (pointerMoved || priorityDragActive || this.dataset.suppressOpen === 'true') return;
            const backendId = this.dataset.navigationBackendId || this.dataset.backendId || '';
            if (this.dataset.backendType === 'platform') {
                if (backendId) window.selectPlatform?.(backendId);
                return;
            }
            const modelPath = this.dataset.modelPath || '';
            const cardId = this.dataset.cardId || '';
            if (modelPath) window.selectModel?.(modelPath, cardId);
        });

        unit.addEventListener('dragstart', function(e) {
            draggedItem = this;
            orderChanged = false;
            priorityDragActive = true;
            card.dataset.suppressOpen = 'true';
            setTimeout(() => this.classList.add('opacity-50'), 0);
            e.dataTransfer.effectAllowed = 'move';
            e.dataTransfer.setData('text/plain', card.dataset.backendId || 'backend');
        });

        unit.addEventListener('dragend', async function() {
            const shouldSave = orderChanged;
            draggedItem = null;
            priorityDragActive = false;
            clearDropStyles();
            if (shouldSave) await savePriorityOrder();
            setTimeout(() => {
                card.dataset.suppressOpen = 'false';
                pointerMoved = false;
            }, 0);
        });

        unit.addEventListener('dragover', function(e) {
            e.preventDefault();
            if (this !== draggedItem) {
                this.classList.add('ring-2', 'ring-violet-500', 'scale-[1.01]');
                const rect = this.getBoundingClientRect();
                const horizontal = rect.width > rect.height;
                const after = horizontal
                    ? e.clientX > rect.left + rect.width / 2
                    : e.clientY > rect.top + rect.height / 2;
                list.insertBefore(draggedItem, after ? this.nextSibling : this);
                orderChanged = true;
                refreshVisibleRanks();
            }
        });

        unit.addEventListener('dragleave', function() {
            this.classList.remove('ring-2', 'ring-violet-500', 'scale-[1.01]');
        });

        unit.addEventListener('drop', function(e) {
            e.preventDefault();
            this.classList.remove('ring-2', 'ring-violet-500', 'scale-[1.01]');
        });
    });
}

async function savePriorityOrder() {
    const list = document.getElementById('proxy-backends-list');
    if (!list) return;
    const cards = list.querySelectorAll('.proxy-backend-card');
    const custom_priority = Array.from(cards).flatMap(c => {
        if (c.dataset.backendIds) {
            return c.dataset.backendIds.split(',');
        }
        return [c.dataset.backendId || c.dataset.proxyBackend];
    }).filter(Boolean);
    
    prioritySavePending = true;
    let saved = false;
    try {
        const res = await apiFetch('/proxy/config', {
            method: 'POST',
            headers: jsonHeaders(),
            body: JSON.stringify({ custom_priority })
        });
        if (res.ok) {
            showToast('Prioridade atualizada', 'success');
            tick = 0;
            saved = true;
        } else {
            const detail = await res.json().catch(() => ({}));
            throw new Error(detail.detail || `HTTP ${res.status}`);
        }
    } catch (e) {
        showToast('Erro ao atualizar prioridade', 'error');
    } finally {
        prioritySavePending = false;
    }
    if (!saved) updateProxyPanel(true);
}

function bindSessionActions() {
    document.querySelectorAll('.proxy-session-delete').forEach((btn) => {
        btn.onclick = () => proxyDeleteSession(btn.dataset.key);
    });
    document.querySelectorAll('.proxy-session-reassign').forEach((btn) => {
        btn.onclick = () => proxyReassignSession(btn.dataset.key);
    });
}

function groupBackends(backends) {
    if (!backends) return [];
    const grouped = [];
    const groups = new Map();

    for (const b of backends) {
        if (b.backend_type === 'platform' && b.model) {
            // Sidecar integrations share a port, but remain distinct providers.
            // Grouping by model alone can label an OpenCode Go model as Codex
            // when both providers expose the same model ID.
            const key = `platform:${String(b.provider || '').toLowerCase()}:${b.model}`;
            if (groups.has(key)) {
                const group = groups.get(key);
                group.in_flight += b.in_flight;
                group.max_parallel += b.max_parallel;
                group.effective_parallel += (b.effective_parallel || b.max_parallel);
                group.grouped_ids.push(b.backend_id);
                // Status logic for groups
                if (!b.is_rate_limited) {
                    group.all_rate_limited = false;
                }
                
                // Keep track of lowest startup_latency_ms if present
                if (b.startup_latency_ms != null) {
                    if (group.startup_latency_ms == null) {
                        group.startup_latency_ms = b.startup_latency_ms;
                    } else {
                        group.startup_latency_ms = Math.min(group.startup_latency_ms, b.startup_latency_ms);
                    }
                }
                
                if (b.role === 'primary') {
                    group.role = 'primary';
                }
            } else {
                const newGroup = { ...b, grouped_ids: [b.backend_id], all_rate_limited: !!b.is_rate_limited, port: "múltiplas" };
                groups.set(key, newGroup);
                grouped.push(newGroup);
            }
        } else {
            grouped.push(b);
        }
    }

    // Resolve state for grouped platforms
    for (const b of grouped) {
        if (b.grouped_ids && b.grouped_ids.length > 1) {
            if (b.all_rate_limited) {
                b.state = 'rate_limited';
                b.is_rate_limited = true;
            } else {
                b.is_rate_limited = false;
                if (b.in_flight >= b.effective_parallel) {
                    b.state = 'busy';
                } else {
                    b.state = 'online';
                }
            }
        }
    }

    return grouped;
}

function backendStableKey(backend) {
    if (Array.isArray(backend.grouped_ids) && backend.grouped_ids.length) {
        return `g:${backend.grouped_ids.join(',')}`;
    }
    return `b:${backend.backend_id || backend.port || backend.model || ''}`;
}

function backendsSignature(grouped) {
    return grouped.map((b) => `${backendStableKey(b)}:${b.quota_key || ''}`).join('|');
}

function findBackendCard(listEl, backend, index) {
    const key = backendStableKey(backend);
    const cards = [...listEl.querySelectorAll('.proxy-backend-card')];
    const byId = cards.find((card) => {
        if (Array.isArray(backend.grouped_ids) && backend.grouped_ids.length) {
            const ids = String(card.dataset.backendIds || '').split(',').filter(Boolean);
            return ids.join(',') === backend.grouped_ids.join(',');
        }
        return String(card.dataset.backendId || '') === String(backend.backend_id || '')
            || String(card.dataset.proxyBackend || '') === String(backend.port || '');
    });
    return byId || cards[index] || null;
}

function updateGaugeDom(root, kind, pct, color, centerText, hintText) {
    const gauge = root?.querySelector(`.quota-gauge[data-kind="${kind}"]`);
    if (!gauge) return;
    const ring = gauge.querySelector('.quota-gauge-ring');
    const pctEl = gauge.querySelector('.quota-gauge-pct');
    const resetEl = gauge.querySelector('.quota-gauge-reset-text')
        || gauge.querySelector('.quota-gauge-reset span:last-child');
    if (ring) {
        ring.style.setProperty('--quota-pct', String(pct == null ? 0 : pct));
        ring.style.setProperty('--quota-color', color || '#475569');
    }
    if (pctEl) pctEl.textContent = centerText;
    if (resetEl) resetEl.textContent = hintText;
}

function patchLocalGauges(card, backend) {
    const meta = card.querySelector('.local-meta-host');
    const host = card.querySelector('.quota-gauges-host');
    const tmp = document.createElement('div');
    tmp.innerHTML = localGaugesHtml(backend);
    const nextMeta = tmp.querySelector('.local-meta-host');
    const nextGauges = tmp.querySelector('.quota-gauges-host');
    if (!host && !meta) {
        const priority = card.querySelector('.proxy-priority-bar');
        if (priority) priority.insertAdjacentHTML('afterend', localGaugesHtml(backend));
        return;
    }
    if (meta && nextMeta) meta.replaceWith(nextMeta);
    else if (!meta && nextMeta) {
        const priority = card.querySelector('.proxy-priority-bar');
        if (priority) priority.insertAdjacentElement('afterend', nextMeta);
    }
    if (host && nextGauges) host.replaceWith(nextGauges);
    else if (!host && nextGauges) {
        const after = card.querySelector('.local-meta-host') || card.querySelector('.proxy-priority-bar');
        if (after) after.insertAdjacentElement('afterend', nextGauges);
    }
}

function patchPlatformGauges(shellOrCard, provider, quota) {
    const root = shellOrCard.closest?.('.platform-quota-shell') || shellOrCard;
    const card = root.querySelector?.('.proxy-backend-card') || shellOrCard;
    const accounts = card.querySelector('.quota-accounts-host');
    const gauges = card.querySelector('.quota-gauges-host');
    const preferredAuthIndex = root?.dataset?.focusedAuthIndex || null;
    const tmp = document.createElement('div');
    tmp.innerHTML = platformQuotaGaugesHtml(provider, quota, preferredAuthIndex);
    const nextAccounts = tmp.querySelector('.quota-accounts-host');
    const nextGauges = tmp.querySelector('.quota-gauges-host');
    if (accounts && nextAccounts) accounts.replaceWith(nextAccounts);
    if (gauges && nextGauges) gauges.replaceWith(nextGauges);
}

function patchBackendCard(card, backend, index, quotas) {
    if (!card) return;
    let state = backend.state;
    if (backend.backend_type === 'platform' && backend.is_rate_limited) {
        state = 'rate_limited';
    }
    const style = STATE_STYLES[state] || STATE_STYLES.offline;
    const stateColor = style.split(' ')[0];
    const statusEl = card.querySelector('.proxy-card-status');
    if (statusEl) {
        statusEl.className = `proxy-card-status ${stateColor}`;
        statusEl.innerHTML = `<span class="proxy-card-status-dot" aria-hidden="true"></span>${esc(STATE_LABELS[state] || backend.state)}`;
    }
    const rank = `${index + 1}º`;
    const badge = card.querySelector('.proxy-priority-rank');
    if (badge) badge.textContent = rank;
    const label = card.querySelector('.proxy-priority-label');
    if (label) label.textContent = `Prioridade de roteamento: ${rank}`;
    const icon = card.querySelector('.proxy-priority-bar i');
    if (icon) icon.className = `fas ${index === 0 ? 'fa-crown' : 'fa-signal'}`;

    const isPlatform = backend.backend_type === 'platform';
    const provider = String(backend.provider || '').toLowerCase();
    if (!isPlatform) {
        patchLocalGauges(card, backend);
        const workerCount = Array.isArray(backend.grouped_ids) ? backend.grouped_ids.length : 1;
        const stats = card.querySelectorAll('.proxy-card-stat-value');
        if (stats[0]) stats[0].textContent = String(workerCount);
        if (stats[1]) stats[1].textContent = String(backend.ctx_per_slot || '—');
        if (stats[2]) stats[2].textContent = String(backend.port ?? '—');
        const subtitle = card.querySelector('.proxy-card-subtitle');
        if (subtitle) {
            const role = backend.role === 'primary' ? 'Principal' : 'Secundário';
            subtitle.textContent = `${role} · Local · ${shortGpuLabel(backend.gpu)}`;
            subtitle.title = `${role} · Local · ${backend.gpu || 'CPU'}`;
        }
        const nameEl = card.querySelector('.proxy-card-name');
        if (nameEl) {
            nameEl.textContent = shortModelLabel(backend.model);
            nameEl.title = String(backend.model || '');
        }
        return;
    }
    if (QUOTA_PROVIDERS.has(provider) || backend.quota_key) {
        const quotaKey = backend.quota_key || provider;
        const shell = card.closest('.platform-quota-shell') || card.parentElement;
        patchPlatformGauges(shell || card, quotaKey, quotas[quotaKey] || null);
        if (shell?.classList) {
            const q = quotas[quotaKey];
            const available = !!(q && (q.available || q.session_remaining_pct != null || q.weekly_remaining_pct != null || q.monthly_remaining_pct != null));
            shell.classList.toggle('quota-unknown', !available);
        }
    }
    const latency = Number(backend.startup_latency_ms);
    const measured = Number.isFinite(latency) && latency > 0;
    const stats = card.querySelectorAll('.proxy-card-stat-value');
    if (stats[0]) stats[0].textContent = measured ? formatLatencyShort(latency) : '—';
    if (stats[1]) {
        stats[1].textContent = `${backend.in_flight}/${backend.effective_parallel ?? backend.max_parallel}`;
    }
}

function syncProxyQuotas(quotas) {
    lastProxyQuotas = quotas && typeof quotas === 'object' ? quotas : {};
    loadQuotaHelpers().then((mod) => {
        if (!mod) return;
        mod.applyAllQuotaShells?.(lastProxyQuotas);
    });
}

function render(status, sessions) {
    renderModeBadge(status.enabled);
    syncPrimaryHint(status);
    const body = document.getElementById('proxy-panel-body');
    if (body) body.classList.toggle('hidden', !status.enabled);

    const quotas = status.quotas && typeof status.quotas === 'object' ? status.quotas : {};
    lastProxyQuotas = quotas;

    const backendsEl = document.getElementById('proxy-backends-list');
    if (backendsEl) {
        const grouped = groupBackends(status.backends);
        const signature = backendsSignature(grouped);
        const canPatch = signature
            && signature === lastBackendsSignature
            && backendsEl.querySelector('.proxy-backend-card');

        if (canPatch) {
            grouped.forEach((backend, index) => {
                patchBackendCard(findBackendCard(backendsEl, backend, index), backend, index, quotas);
            });
        } else {
            lastBackendsSignature = signature;
            backendsEl.innerHTML = grouped.map((backend, index) => backendCard(backend, index)).join('')
                || '<p class="text-ui-label text-slate-600">Nenhuma instância online.</p>';
            bindDragEvents();
        }
        syncProxyQuotas(quotas);
    }
    const countEl = document.getElementById('proxy-sessions-count');
    if (countEl) countEl.innerText = `(${sessions.length})`;
    const ttlHint = document.getElementById('proxy-sessions-ttl-hint');
    if (ttlHint) {
        const ttl = Number(status.ttl_minutes) || 0;
        ttlHint.innerText = ttl
            ? `· auto-clean após ${ttl} min ociosas`
            : '';
    }
    const clearBtn = document.getElementById('proxy-sessions-clear-btn');
    if (clearBtn) clearBtn.disabled = sessions.length === 0;
    const sessionsEl = document.getElementById('proxy-sessions-list');
    if (sessionsEl) {
        const keysSig = sessions.map((s) => s.affinity_key).join('|');
        const liveSig = sessions.map((s) => (
            `${s.affinity_key}:${s.request_count}:${s.tokens_processed || 0}:${s.last_used_at || ''}:${s.internal_model || ''}:${s.provider || ''}:${s.backend_id || ''}:${s.backend_type || ''}:${s.gpu || ''}:${sessionDestination(s, status.backends)}`
        )).join('|');
        if (sessionsEl.dataset.sessionsKeys !== keysSig) {
            sessionsEl.dataset.sessionsKeys = keysSig;
            sessionsEl.dataset.sessionsLive = liveSig;
            sessionsEl.innerHTML = sessions.map((session) => sessionRow(session, status.backends)).join('')
                || '<p class="text-ui-label text-slate-600">Nenhuma sessão ativa.</p>';
            bindSessionActions();
        } else if (sessionsEl.dataset.sessionsLive !== liveSig) {
            sessionsEl.dataset.sessionsLive = liveSig;
            // Mesmas sessões: atualiza contadores/tokens sem recriar botões.
            sessionsEl.querySelectorAll('[data-proxy-session]').forEach((row) => {
                const key = row.getAttribute('data-proxy-session');
                const session = sessions.find((s) => String(s.affinity_key) === String(key));
                if (!session) return;
                const title = row.querySelector('.text-ui-body-sm');
                if (title) {
                    const label = session.detected_tag || session.affinity_key;
                    title.innerHTML = `${esc(label)} <span class="text-slate-500 font-normal">→ ${esc(sessionDestination(session, status.backends))} / ${esc(session.internal_model)}</span>`;
                }
                const meta = row.querySelector('.text-ui-label');
                if (meta) {
                    const lastUsed = formatLocalDateTime(session.last_used_at);
                    const tokens = session.tokens_processed ? ` · ${session.tokens_processed} tokens` : '';
                    meta.textContent = `${session.affinity_key} · ${session.request_count} requisição(ões)${tokens} · ${lastUsed}`;
                }
            });
        }
    }
}


export async function proxyDeleteSession(affinityKey) {
    const ok = await showConfirm(
        'Remover sessão sticky? A próxima requisição desta conversa será roteada novamente.',
    );
    if (!ok) return;
    const res = await apiFetch(`/proxy/sessions/${encodeURIComponent(affinityKey)}`, {
        method: 'DELETE',
    });
    if (res.ok) {
        showToast('Sessão removida', 'success');
        updateProxyPanel(true);
    } else {
        showToast('Falha ao remover sessão', 'error');
    }
}

export async function proxyClearAllSessions() {
    const ok = await showConfirm(
        'Limpar todas as sessões sticky? As próximas requisições serão roteadas do zero.',
    );
    if (!ok) return;
    const res = await apiFetch('/proxy/sessions', { method: 'DELETE' });
    if (res.ok) {
        const data = await res.json().catch(() => ({}));
        const n = typeof data.removed === 'number' ? data.removed : 0;
        showToast(
            n ? `${n} sessão(ões) removida(s)` : 'Nenhuma sessão para limpar',
            'success',
        );
        updateProxyPanel(true);
    } else {
        showToast('Falha ao limpar sessões', 'error');
    }
}

export async function proxyReassignSession(affinityKey) {
    const ok = await showConfirm(
        'Reatribuir sessão para o melhor backend disponível?',
        { danger: false, confirmLabel: 'Reatribuir' },
    );
    if (!ok) return;
    const res = await apiFetch(
        `/proxy/sessions/${encodeURIComponent(affinityKey)}/reassign`,
        { method: 'POST' },
    );
    if (res.ok) {
        showToast('Sessão reatribuída', 'success');
        updateProxyPanel(true);
    } else {
        showToast('Falha ao reatribuir sessão', 'error');
    }
}

export async function updateProxyPanel(force = false) {
    const panel = document.getElementById('proxy-panel');
    if (!panel) return;
    // Modo OFF: card compacto, sem tráfego de polling (task 08)
    if (!proxyModeEnabled()) {
        renderOff();
        return;
    }
    if (priorityDragActive || prioritySavePending) return;
    if (!force && (tick++ % POLL_EVERY_TICKS) !== 0) return;
    if (updating) return;
    updating = true;
    try {
        const res = await apiFetch('/proxy/status');
        if (!res.ok) return;
        const status = await res.json();
        let sessions = [];
        if (status.enabled) {
            const sessionsRes = await apiFetch('/proxy/sessions');
            if (sessionsRes.ok) sessions = await sessionsRes.json();
        }
        render(status, sessions);
    } catch (err) {
        // Painel é best-effort: não interrompe o polling principal
    } finally {
        updating = false;
    }
}

// ---------------------------------------------------------------------------
// Controles do Context Optimizer (task 14)
// ---------------------------------------------------------------------------

export async function toggleOptimizerEnabled(checkbox) {
    try {
        const res = await apiFetch('/proxy/config', {
            method: 'POST',
            headers: jsonHeaders(),
            body: JSON.stringify({
                context_optimizer: { enabled: checkbox.checked },
            }),
        });
        if (!res.ok) throw new Error('optimizer');
        const data = await res.json();
        const co = data.smart_proxy?.context_optimizer || {};
        const enabledEl = document.getElementById('optimizer-enabled-status');
        if (enabledEl) enabledEl.innerText = checkbox.checked ? 'Ativado' : 'Desativado';
        showToast(
            checkbox.checked ? 'Context Optimizer ativado' : 'Context Optimizer desativado',
            'success',
        );
        updateProxyPanel(true);
    } catch (err) {
        checkbox.checked = !checkbox.checked;
        showToast('Falha ao alternar Context Optimizer', 'error');
    }
}
