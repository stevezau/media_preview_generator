/* Automation page, Triggers tab: webhook URLs, secret, sources and delay. */
// Per-server webhook scoping: when set, the user is publishing to one
// configured server only. We append ?server_id=<id> to the visible URLs
// so the inbound webhook handler routes the resulting job to that server.
window._webhookServerId = '';

function _refreshWebhookUrls() {
    var qs = window._webhookServerId
        ? '?server_id=' + encodeURIComponent(window._webhookServerId)
        : '';
    var origin = window.location.origin;
    var inputs = {
        radarrUrl:   '/api/webhooks/radarr',
        sonarrUrl:   '/api/webhooks/sonarr',
        sportarrUrl: '/api/webhooks/sportarr',
        customUrl:   '/api/webhooks/custom',
    };
    Object.keys(inputs).forEach(function(id) {
        var el = document.getElementById(id);
        if (el) el.value = origin + inputs[id] + qs;
    });
}

async function _populateWebhookServerPicker() {
    var sel = document.getElementById('webhookServerScope');
    if (!sel) return;
    try {
        var data = await apiGet('/api/servers');
        var servers = (data.servers || []).filter(function(s) { return s.enabled !== false; });
        sel.innerHTML = '<option value="">All servers that have the file</option>';
        servers.forEach(function(s) {
            var opt = document.createElement('option');
            opt.value = s.id;
            opt.textContent = s.name + ' (' + window.MPGShared.serverTypeName(s.type) + ')';
            sel.appendChild(opt);
        });
        sel.addEventListener('change', function() {
            window._webhookServerId = sel.value;
            _refreshWebhookUrls();
        });
    } catch (e) {
        // The picker is optional; a failure must not block the trigger UI.
    }
}

document.addEventListener('DOMContentLoaded', function() {
    // Set webhook URLs from current origin
    _refreshWebhookUrls();
    _populateWebhookServerPicker();

    document.getElementById('webhookDelay').addEventListener('input', function() {
        _webhookTouched.add(this.id);
        document.getElementById('delayValue').textContent = this.value;
    });
    document.getElementById('webhookEnabled').addEventListener('change', function() {
        _webhookTouched.add(this.id);
        _syncWebhookHeaderPill();
    });
    const secret = document.getElementById('webhookSecret');
    secret.addEventListener('input', _syncWebhookSecretButtons);
    secret.addEventListener('keydown', function(event) {
        if (event.key === 'Enter') document.getElementById('webhookSecretSave').click();
    });

    document.getElementById('settingsLoadRetry').addEventListener('click', loadWebhookForm);
    loadWebhookForm();
});

// Auto-save: any control inside #pane-triggers without data-no-autosave saves through saveWebhookSettings.
// Bound only once the stored values are on the page, so the form's defaults are never saved over them.
async function loadWebhookForm() {
    if (!await loadWebhookSettings() || typeof window.bindAutoSave !== 'function') return;
    window.bindAutoSave({
        containerSelector: '#pane-triggers',
        saveFn: saveWebhookSettings,
        indicatorId: 'saveStatusIndicator',
    });
}

// The switch and slider the user changed since the last save. Only those are saved: a tab left open must not put old
// values back, and the slider can't show every delay the API takes (1 to 3600 seconds).
const _webhookTouched = new Set();
// The stored secret as the settings answer gave it: "****" when there is one, "" when there is none.
let _webhookSecret = '';

// The page header's pill mirrors the master switch, so the state is visible without scrolling.
function _syncWebhookHeaderPill() {
    var on = document.getElementById('webhookEnabled').checked;
    var pill = document.getElementById('automationWebhookPill');
    pill.className = 'pill header-pill ' + (on ? 'ok' : 'warn');
    pill.innerHTML = on
        ? '<i class="bi bi-check-circle-fill"></i> Webhooks on'
        : '<i class="bi bi-slash-circle-fill"></i> Webhooks off';
}

async function loadWebhookSettings() {
    try {
        const data = await apiGet('/api/settings');
        showSettingsLoadError(null);
        ['webhookEnabled', 'webhookDelay', 'webhookSecret', 'webhookSecretGenerate'].forEach(function(id) {
            document.getElementById(id).disabled = false;
        });
        _webhookSecret = data.webhook_secret || '';
        document.getElementById('webhookEnabled').checked = data.webhook_enabled !== false;
        _syncWebhookHeaderPill();
        document.getElementById('webhookDelay').value = data.webhook_delay || 60;
        document.getElementById('delayValue').textContent = data.webhook_delay || 60;
        if (data.webhook_secret && data.webhook_secret !== '****') {
            document.getElementById('webhookSecret').value = data.webhook_secret;
        } else if (data.webhook_secret === '****') {
            document.getElementById('webhookSecret').placeholder = 'Secret configured (hidden)';
        }
        _syncWebhookSecretButtons();

        try {
            if (window._triggersScrollSpy) window._triggersScrollSpy.refresh();
        } catch (_e) { }
        return true;
    } catch (e) {
        console.error('Failed to load webhook settings:', e);
        showSettingsLoadError(e.message || '');
        return false;
    }
}

async function saveWebhookSettings() {
    // Taken before the post, so a change made while it is out is kept for the next save.
    const touched = Array.from(_webhookTouched);
    _webhookTouched.clear();
    const payload = {};
    if (touched.includes('webhookEnabled')) payload.webhook_enabled = document.getElementById('webhookEnabled').checked;
    if (touched.includes('webhookDelay')) payload.webhook_delay = parseInt(document.getElementById('webhookDelay').value, 10);
    if (!touched.length) return;
    try {
        await apiPost('/api/settings', payload);
    } catch (e) {
        touched.forEach((id) => _webhookTouched.add(id));
        throw e;
    }
}

// The secret has its own save: every change of it locks out senders using the old one, so a half-typed value must
// never go live.
function _syncWebhookSecretButtons() {
    const value = document.getElementById('webhookSecret').value;
    document.getElementById('webhookSecretSave').disabled = !value || value === _webhookSecret;
    document.getElementById('webhookSecretRemove').disabled = !_webhookSecret;
}

async function _mayReplaceWebhookSecret() {
    if (!_webhookSecret) return true;
    return window.appConfirm('Senders using the old secret stop working until you give them the new one.',
        { title: 'Replace the webhook secret', confirmText: 'Replace secret' });
}

async function _storeWebhookSecret(secret) {
    const button = document.getElementById('webhookSecretSave');
    button.disabled = true;
    let result;
    try {
        result = await apiPost('/api/settings', { webhook_secret: secret });
    } catch (e) {
        button.disabled = false;
        showFailure('save the webhook secret', e);
        return;
    }
    _webhookSecret = secret;
    _syncWebhookSecretButtons();
    _reportReregistered(result, 'Webhook secret saved.', 'the new secret');
}

function _reportReregistered(result, savedText, nowUsing) {
    const reregistered = (result && result.plex_webhooks_reregistered) || [];
    if (reregistered.length) {
        showToast('Plex webhook updated', 'Re-registered on plex.tv with ' + nowUsing + ': ' + reregistered.join(', ') + '.', 'info');
    } else {
        showToast('Saved', savedText, 'success');
    }
}

async function removeWebhookSecret() {
    const sure = await window.appConfirm('Senders using the secret stop working until you give them the access token.',
        { title: 'Remove the webhook secret', confirmText: 'Remove secret' });
    if (!sure) return;
    let result;
    try {
        result = await apiPost('/api/settings', { webhook_secret: null });
    } catch (e) {
        showFailure('remove the webhook secret', e);
        return;
    }
    _webhookSecret = '';
    const input = document.getElementById('webhookSecret');
    input.value = '';
    input.placeholder = 'Optional';
    _syncWebhookSecretButtons();
    // A registered Plex webhook was given a new secret, which the field has to show as set.
    if ((result.plex_webhooks_reregistered || []).length) await loadWebhookSettings();
    _reportReregistered(result, 'Webhook secret removed.', 'a new secret');
}

async function saveWebhookSecret() {
    const secret = document.getElementById('webhookSecret').value;
    if (await _mayReplaceWebhookSecret()) await _storeWebhookSecret(secret);
}

async function copyUrl(elementId) {
    const input = document.getElementById(elementId);
    const copied = await copyToClipboard(input.value, 'URL copied to clipboard.', 'Select the URL and copy it yourself.');
    const button = input.nextElementSibling;
    if (!copied || !button) return;
    button.classList.add('copied');
    setTimeout(function() { button.classList.remove('copied'); }, 1200);
}

async function generateSecret() {
    if (!await _mayReplaceWebhookSecret()) return;
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const hex = Array.from(bytes, function(b) { return b.toString(16).padStart(2, '0'); }).join('');
    const input = document.getElementById('webhookSecret');
    input.value = hex;
    setSecretShown(document.getElementById('webhookSecretToggle'), true);
    await _storeWebhookSecret(hex);
}
