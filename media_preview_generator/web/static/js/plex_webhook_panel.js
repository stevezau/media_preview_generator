// Plex-only automation surfaces (Plex Direct webhook + Recently added scan)
// for the Servers > Edit Plex modal. Functions are id-based and null-safe so
// the same code can run on both /servers (modal-driven) and /automation (legacy
// shim during migration). DOM wiring runs once at DOMContentLoaded; loaders are
// also re-invoked from servers.js when the Edit modal opens for a Plex server.
//
// Every call is scoped to the server being edited (`_pwpServerId`), which servers.js sets each time the Edit modal
// opens; without one the endpoints use the first configured Plex server.

let recentlyAddedScanners = [];
let _pwpServerId = null;
// The newest status request: an older answer is for a server or a state that has since been replaced.
let _statusRequest = 0;
// Kept for one opening of the modal: whether the user typed the webhook URL, and why their last action failed.
let _urlTyped = false;
let _actionError = '';

// Opens the panel on a server: nothing the last one left in it carries over.
function setPlexWebhookPanelServerId(serverId) {
    _pwpServerId = serverId || null;
    _statusRequest += 1;
    _urlTyped = false;
    _actionError = '';
    const input = document.getElementById('plexWebhookPublicUrl');
    if (input) input.value = '';
    _showWebhookError('');
    _setBadge(document.getElementById('plexWebhookStatusBadge'), 'checking', 'bg-secondary', 'Checking…');
    const result = document.getElementById('recentlyAddedScanResult');
    if (result) result.textContent = '';
    // The card is shown for Plex servers only.
    const card = document.getElementById('editPlexWebhookCard');
    if (card && !card.classList.contains('d-none')) loadPlexWebhookStatus();
}

// data-state is what other scripts read; the words are for the user.
function _setBadge(badge, state, colour, text) {
    if (!badge) return;
    badge.className = 'badge badge-status ' + colour;
    badge.dataset.state = state;
    badge.textContent = text;
}

function _showWebhookError(message) {
    const box = document.getElementById('plexWebhookError');
    if (!box) return;
    box.textContent = message;
    box.classList.toggle('d-none', !message);
}

function _withServerId(url) {
    if (!_pwpServerId) return url;
    const sep = url.includes('?') ? '&' : '?';
    return `${url}${sep}server_id=${encodeURIComponent(_pwpServerId)}`;
}

function _serverIdBody(extra) {
    const body = Object.assign({}, extra || {});
    if (_pwpServerId) body.server_id = _pwpServerId;
    return body;
}

function _formatScannerInterval(mins) {
    if (!mins) return '';
    mins = parseInt(mins, 10);
    if (mins < 60) return 'every ' + mins + ' min';
    if (mins % 60 === 0) {
        const h = mins / 60;
        return 'every ' + h + ' hour' + (h === 1 ? '' : 's');
    }
    return 'every ' + mins + ' min';
}

function _formatScannerLookback(hours) {
    const h = parseFloat(hours);
    if (isNaN(h) || h <= 0) return '';
    if (h < 1) return Math.round(h * 60) + ' min lookback';
    if (h < 24) return h + 'h lookback';
    return Math.round(h / 24) + 'd lookback';
}

async function loadPlexWebhookStatus() {
    const badge = document.getElementById('plexWebhookStatusBadge');
    if (!badge) return;
    const request = ++_statusRequest;
    try {
        const data = await apiGet(_withServerId('/api/settings/plex_webhook/status'));
        if (request === _statusRequest) applyPlexWebhookStatus(data);
    } catch (e) {
        if (request !== _statusRequest) return;
        console.error('Failed to load Plex webhook status:', e);
        _setBadge(badge, 'failed', 'bg-secondary', "Couldn't check");
    }
}

function applyPlexWebhookStatus(data) {
    const input = document.getElementById('plexWebhookPublicUrl');
    if (input && !_urlTyped) input.value = data.public_url || data.default_url || '';

    const badge = document.getElementById('plexWebhookStatusBadge');
    const registerBtn = document.getElementById('plexWebhookRegisterBtn');
    const unregisterBtn = document.getElementById('plexWebhookUnregisterBtn');
    const noPassWarn = document.getElementById('plexWebhookNoPlexPass');
    const warnBox = document.getElementById('plexWebhookWarning');

    if (!badge || !registerBtn || !unregisterBtn) return;

    if (noPassWarn) noPassWarn.classList.add('d-none');
    // A failed action's reason stays until the next action or opening; this render only clears its own.
    _showWebhookError(_actionError);
    if (warnBox) {
        warnBox.classList.add('d-none');
        warnBox.textContent = '';
        if (data.warning) {
            warnBox.innerHTML = '<i class="bi bi-exclamation-triangle me-1"></i>' + escapeHtml(data.warning);
            warnBox.classList.remove('d-none');
        }
    }

    if (data.has_plex_pass === false) {
        _setBadge(badge, 'no-pass', 'bg-warning text-dark', 'No Plex Pass');
        if (noPassWarn) noPassWarn.classList.remove('d-none');
        registerBtn.disabled = true;
        unregisterBtn.classList.add('d-none');
        return;
    }

    registerBtn.disabled = false;

    if (data.error && data.error_reason !== 'plex_pass_required') {
        _setBadge(badge, 'failed', 'bg-warning text-dark', 'Check failed');
        if (!_actionError) _showWebhookError(data.error);
    }

    const regSpan = registerBtn.querySelector('span');
    if (data.registered_in_plex) {
        _setBadge(badge, 'registered', 'bg-success', 'Registered');
        if (regSpan) regSpan.textContent = 'Re-register with Plex';
        unregisterBtn.classList.remove('d-none');
    } else {
        if (!data.error) _setBadge(badge, 'not-registered', 'bg-secondary', 'Not registered');
        if (regSpan) regSpan.textContent = 'Register with Plex';
        unregisterBtn.classList.add('d-none');
    }
}

function resetPlexWebhookUrl() {
    const origin = window.location.origin;
    const input = document.getElementById('plexWebhookPublicUrl');
    if (!input) return;
    const path = _pwpServerId
        ? '/api/webhooks/server/' + encodeURIComponent(_pwpServerId)
        : '/api/webhooks/incoming';
    input.value = origin + path;
    _urlTyped = true;
    if (typeof showToast === 'function') {
        showToast('URL reset', origin + path, 'info');
    }
}

async function registerPlexWebhook() {
    const btn = document.getElementById('plexWebhookRegisterBtn');
    const input = document.getElementById('plexWebhookPublicUrl');
    if (!btn || !input) return;
    const url = input.value.trim();
    const serverId = _pwpServerId;
    _actionError = '';
    _showWebhookError('');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Registering…';
    try {
        const body = _serverIdBody({ public_url: url });
        await apiPost('/api/settings/plex_webhook/register', body);
        showToast('Plex webhook registered', '', 'success');
    } catch (e) {
        const msg = (e && e.message) ? e.message : '';
        showFailure('register the Plex webhook', msg);
        if (serverId === _pwpServerId) {
            _actionError = msg;
            _showWebhookError(msg);
        }
    } finally {
        btn.disabled = false;
        btn.innerHTML = '<i class="bi bi-plus-circle me-1"></i><span>Register with Plex</span>';
        loadPlexWebhookStatus();
    }
}

async function unregisterPlexWebhook() {
    const btn = document.getElementById('plexWebhookUnregisterBtn');
    if (!btn) return;
    _actionError = '';
    _showWebhookError('');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Removing…';
    try {
        await apiPost('/api/settings/plex_webhook/unregister', _serverIdBody({}));
        showToast('Plex webhook removed', 'It is removed from your Plex account.', 'success');
    } catch (e) {
        showFailure('remove the Plex webhook', e);
    } finally {
        btn.disabled = false;
        btn.innerHTML = '<i class="bi bi-x-circle me-1"></i>Remove from Plex';
        loadPlexWebhookStatus();
    }
}

async function loadRecentlyAddedScanners() {
    // The server-edit modal surfaces a summary line + a deep-link
    // to the Schedules page; the full per-scanner list/edit UI lives
    // on /automation. We render a one-line summary into
    // #recentlyAddedScannerSummary and keep the status badge accurate.
    const summary = document.getElementById('recentlyAddedScannerSummary');
    const scanBtn = document.getElementById('recentlyAddedScanNowBtn');
    const badge = document.getElementById('recentlyAddedStatusBadge');
    if (!summary || !badge) return;
    try {
        const data = await apiGet('/api/schedules');
        const all = (data && data.schedules) || [];
        recentlyAddedScanners = all.filter(function(s) {
            if (!s.config || s.config.job_type !== 'recently_added') return false;
            if (!_pwpServerId) return true;
            const sid = s.server_id || '';
            return sid === '' || sid === _pwpServerId;
        });

        if (recentlyAddedScanners.length === 0) {
            if (scanBtn) scanBtn.classList.add('d-none');
            _setBadge(badge, 'none', 'bg-secondary', 'No schedule');
            summary.innerHTML =
                '<i class="bi bi-info-circle me-1"></i>' +
                'No Recently added scan is set up for this server yet. ' +
                'Click <strong>Edit schedules</strong> below to add one.';
        } else {
            const on = _enabledScanners().length;
            if (on) {
                _setBadge(badge, 'active', 'bg-success', on === 1 ? '1 schedule active' : on + ' schedules active');
                if (scanBtn) scanBtn.classList.remove('d-none');
            } else {
                _setBadge(badge, 'off', 'bg-secondary', 'All off');
                if (scanBtn) scanBtn.classList.add('d-none');
            }

            const items = recentlyAddedScanners.map(function(s) {
                const interval = s.trigger_type === 'interval'
                    ? _formatScannerInterval(s.trigger_value)
                    : (s.trigger_value ? 'cron: ' + s.trigger_value : '');
                const lookback = _formatScannerLookback((s.config || {}).lookback_hours);
                const library = s.library_name || 'All libraries';
                const tail = (lookback ? ' · ' + lookback : '');
                return '<li>' + escapeHtml(s.name) +
                    ' <span class="text-muted">' +
                    escapeHtml(library) + ' · ' + escapeHtml(interval) + escapeHtml(tail) +
                    '</span></li>';
            }).join('');
            summary.innerHTML = '<ul class="list-unstyled mb-0 small">' + items + '</ul>';
        }
    } catch (e) {
        console.error('Failed to load scanner schedules:', e);
        summary.innerHTML = '<span class="text-danger"><i class="bi bi-exclamation-triangle me-1"></i>' + escapeHtml("Couldn't load the schedules" + (e.message ? ': ' + e.message : '.')) + '</span>';
        _setBadge(badge, 'failed', 'bg-warning text-dark', 'Check failed');
    }
}

function _enabledScanners() {
    return recentlyAddedScanners.filter(function(s) { return s.enabled !== false; });
}

async function scanAllRecentlyAddedNow() {
    const btn = document.getElementById('recentlyAddedScanNowBtn');
    const result = document.getElementById('recentlyAddedScanResult');
    if (!btn || !result) return;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Scanning…';
    result.textContent = '';
    result.className = 'small mt-2';
    const scanners = _enabledScanners();
    try {
        const runs = await Promise.allSettled(scanners.map(function(s) {
            return apiPost('/api/schedules/' + encodeURIComponent(s.id) + '/run', {});
        }));
        const failed = [];
        runs.forEach(function(run, i) {
            if (run.status !== 'rejected') return;
            const reason = run.reason && run.reason.message;
            failed.push(scanners[i].name + (reason ? ' (' + reason + ')' : ''));
        });
        const started = scanners.length - failed.length;
        const startedText = 'Started ' + started + (started === 1 ? ' scan' : ' scans') + '. Progress shows on the Dashboard.';
        if (!failed.length) {
            result.className = 'small mt-2 text-success';
            result.innerHTML = '<i class="bi bi-check-circle me-1"></i>' + startedText;
        } else {
            const failedText = "Couldn't start " + failed.join(', ') + '.';
            result.className = 'small mt-2 text-danger';
            result.innerHTML = '<i class="bi bi-exclamation-triangle me-1"></i>' +
                escapeHtml(started ? failedText + ' ' + startedText : failedText);
        }
    } finally {
        btn.disabled = false;
        btn.innerHTML = '<i class="bi bi-play-circle me-1"></i>Scan all now';
    }
}

// Wire up the buttons whenever the panel mark-up is in the DOM. Safe to call
// multiple times — listeners are registered with a guard attribute.
function _wirePlexWebhookPanel() {
    const wire = (id, evt, fn) => {
        const el = document.getElementById(id);
        if (!el || el.dataset.pwpwired === '1') return;
        el.addEventListener(evt, fn);
        el.dataset.pwpwired = '1';
    };
    wire('plexWebhookRegisterBtn', 'click', registerPlexWebhook);
    wire('plexWebhookUnregisterBtn', 'click', unregisterPlexWebhook);
    wire('plexWebhookResetUrlBtn', 'click', resetPlexWebhookUrl);
    wire('recentlyAddedScanNowBtn', 'click', scanAllRecentlyAddedNow);
    wire('plexWebhookPublicUrl', 'input', () => { _urlTyped = true; });
}

document.addEventListener('DOMContentLoaded', _wirePlexWebhookPanel);
