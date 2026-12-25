/* Settings page: loading the form, saving it, and the controls on it. */
document.addEventListener('DOMContentLoaded', function() {
    // Tooltip init is handled centrally by app.js (_initBootstrapTooltips on
    // DOMContentLoaded). The per-GPU panel still inits its own tooltips
    // when it renders dynamically — see gpu_config_panel.js.

    // Wrap every numeric input flagged .has-stepper with −/+ buttons.
    if (window.MPGShared && window.MPGShared.attachSteppersTo) {
        window.MPGShared.attachSteppersTo(document);
    }

    // The GPU check starts now but renders after the settings, which carry gpu_config.
    loadSettingsForm(fetchGpuStatus());
    loadVersionInfo();
    document.getElementById('settingsLoadRetry').addEventListener('click', () => loadSettingsForm(fetchGpuStatus()));

    _wireMarkersSettings();
    loadMarkersUsage();
    loadMarkersLocalSources();

    // Quality slider display
    document.getElementById('thumbnailQuality').addEventListener('input', function() {
        document.getElementById('qualityValue').textContent = this.value;
    });

    // Issue #238 — wire the slow-path notice. The helper itself lives at module
    // scope (see _refreshThumbnailIntervalNotice below) so loadSettings() can
    // call it after restoring the saved value.
    document.getElementById('thumbnailInterval').addEventListener('input', _refreshThumbnailIntervalNotice);
    _refreshThumbnailIntervalNotice();

    // Tonemap algorithm description
    document.getElementById('tonemapAlgorithm').addEventListener('change', updateTonemapDescription);

    // Job Execution live values.
    document.getElementById('webhookRetryDelay').addEventListener('input', function() {
        document.getElementById('retryDelayValue').textContent = this.value;
    });
    document.getElementById('requeueMaxAge').addEventListener('input', function() {
        document.getElementById('requeueMaxAgeValue').textContent = _formatMinutesShort(this.value);
    });
    document.getElementById('autoRequeueOnRestart').addEventListener('change', function() {
        document.getElementById('requeueMaxAgeGroup').style.opacity = this.checked ? '1' : '0.5';
        document.getElementById('requeueMaxAge').disabled = !this.checked;
    });
});

// What the server holds, as this page would post it. Null until the settings have loaded.
let _savedSettings = null;

// Loads the stored settings, then turns autosave on. Until that works, the page shows its HTML defaults, which
// must never be saved over the stored values.
async function loadSettingsForm(gpuPromise) {
    // The GPU check can fail before the settings answer; loadGpuPanel still sees the failure.
    gpuPromise.catch(() => {});
    const failure = await loadSettings();
    _showSettingsLoadFailure(failure);
    if (failure !== null) {
        document.getElementById('gpuDetecting').classList.add('d-none');
        return;
    }
    window.MPGShared.attachSteppersTo(document);
    _savedSettings = _collectSettings();
    _rememberNumberFields();
    if (typeof window.bindAutoSave === 'function') {
        window.bindAutoSave({
            containerSelector: '.settings-content',
            saveFn: saveAllSettings,
            indicatorId: 'saveStatusIndicator',
        });
    }
    await loadGpuPanel(gpuPromise, window._gpuConfig || [], NO_GPU_TEXT);
    _savedSettings = { ..._savedSettings, gpu_config: collectGpuConfig() };
    _rememberNumberFields();
}

function _showSettingsLoadFailure(reason) {
    const failed = reason !== null;
    showSettingsLoadError(reason);
    document.querySelectorAll('[data-settings-form]').forEach((card) => {
        card.inert = failed;
        card.classList.toggle('opacity-50', failed);
    });
}

function _settingsNumberFields() {
    return Array.from(document.querySelectorAll('.settings-content input[type="number"]'))
        .filter((input) => !input.closest('[data-no-autosave]'));
}

function _rememberNumberFields() {
    _settingsNumberFields().forEach((input) => {
        if (input.value !== '') input.dataset.savedValue = input.value;
    });
}

// The server refuses a whole save over one bad number. A cleared field gets its saved value back; a number typed
// outside the field's limits is moved to the nearest one. A saved value outside them is left as it is. A history below
// one day gets its saved value back: 0 may be meant as "keep all", and one day would delete nearly everything.
function _makeNumberFieldsSavable() {
    _settingsNumberFields().forEach((input) => {
        const saved = input.dataset.savedValue;
        if (input.value === '') {
            if (saved !== undefined) input.value = saved;
        } else if (input.value !== saved) {
            if (input.validity.rangeUnderflow) input.value = input.id === 'jobHistoryDays' ? saved : input.min;
            if (input.validity.rangeOverflow) input.value = input.max;
        }
    });
    window.MPGShared.attachSteppersTo(document);
}

// Issue #238 — show or hide the slow-path notice based on the current value
// in the Thumbnail Interval input. <10s shows the notice; ≥10s hides it.
// Defined at module scope (rather than inside DOMContentLoaded) so
// ``loadSettings()`` can call it after restoring the saved value.
function _refreshThumbnailIntervalNotice() {
    var input = document.getElementById('thumbnailInterval');
    var notice = document.getElementById('thumbnailIntervalSlowPathNotice');
    var valueSpan = document.getElementById('thumbnailIntervalNoticeValue');
    if (!input || !notice) return;
    var v = parseInt(input.value, 10);
    if (Number.isFinite(v) && v < 10) {
        if (valueSpan) valueSpan.textContent = String(v);
        notice.classList.remove('d-none');
    } else {
        notice.classList.add('d-none');
    }
}

// Format a minute count as a short human-readable string (45 → "45m",
// 720 → "12h"). Used by the Max restart age slider so the live value reads
// in user-friendly units instead of raw minutes.
function _formatMinutesShort(mins) {
    var n = Math.max(0, Math.round(Number(mins) || 0));
    if (n < 60) return n + 'm';
    if (n < 1440) {
        var hours = Math.floor(n / 60);
        var rem = n % 60;
        return rem === 0 ? hours + 'h' : hours + 'h ' + rem + 'm';
    }
    var days = Math.floor(n / 1440);
    var hoursPart = Math.round((n % 1440) / 60);
    if (hoursPart === 24) { days += 1; hoursPart = 0; }
    return hoursPart === 0 ? days + 'd' : days + 'd ' + hoursPart + 'h';
}

const tonemapDescriptions = {
    hable: 'Preserves dark and bright details with a filmic look. Good all-round choice.',
    reinhard: 'Produces the brightest thumbnails, closest to how SDR content looks. Try it if your HDR thumbnails look too dark.',
    mobius: 'Keeps colours accurate and natural while still being brighter than Hable. A good middle ground.',
    clip: 'Keeps colours accurate for normal brightness, but very bright highlights get cut off.',
    gamma: 'Makes everything noticeably brighter, but can wash out colours and reduce contrast.',
    linear: 'Simple brightness stretch. Can look flat or washed out on some content.',
};

function updateTonemapDescription() {
    const algo = document.getElementById('tonemapAlgorithm').value;
    document.getElementById('tonemapDescription').textContent = tonemapDescriptions[algo] || '';
}

// Programmatic edits (dynamic rows etc.) call markDirty
// to tell auto-save a change happened.  With the auto-save helper, we just
// kick the shared per-container debounce chain.
function markDirty() {
    if (typeof window.autoSaveFlush === 'function') {
        window.autoSaveFlush('.settings-content');
    }
}

// Returns null once the form shows the stored settings, else why it couldn't.
async function loadSettings() {
    try {
        const settings = await new SettingsManager().get();

        // Store gpu_config for the GPU panel
        window._gpuConfig = settings.gpu_config || [];
        document.getElementById('scanWorkers').value = settings.scan_workers ?? 0;
        document.getElementById('thumbnailInterval').value = settings.thumbnail_interval || 10;
        // Issue #238 — keep the slow-path notice in sync with the loaded value.
        _refreshThumbnailIntervalNotice();
        document.getElementById('thumbnailQuality').value = settings.thumbnail_quality || 4;
        document.getElementById('qualityValue').textContent = settings.thumbnail_quality || 4;
        document.getElementById('tonemapAlgorithm').value = settings.tonemap_algorithm || 'hable';
        updateTonemapDescription();

        // Logging settings
        document.getElementById('logLevel').value = settings.log_level || 'INFO';
        document.getElementById('logRotationSize').value = parseInt(settings.log_rotation_size) || 10;
        document.getElementById('logRetentionCount').value = settings.log_retention_count || 5;
        document.getElementById('jobHistoryDays').value = settings.job_history_days ?? 30;

        // Frame reuse (cross-server cache) — defaults match the v11 schema migration.
        const fr = settings.frame_reuse || {};
        document.getElementById('frameReuseEnabled').checked = fr.enabled !== false;
        document.getElementById('frameReuseTtlMinutes').value = fr.ttl_minutes ?? 60;
        document.getElementById('frameReuseMaxDiskMb').value = fr.max_cache_disk_mb ?? 2048;

        // Job Execution: the webhook_* keys apply to every job type, not only to webhooks.
        const incomingPriority = [1, 2, 3].includes(parseInt(settings.incoming_job_priority, 10))
            ? parseInt(settings.incoming_job_priority, 10)
            : 1;
        document.getElementById('incomingJobPriority').value = String(incomingPriority);

        // 0 is a real level (no nice): only a missing or unreadable one falls back to the default.
        const niceLevel = parseInt(settings.loudness_nice_level, 10);
        document.getElementById('loudnessNiceLevel').value = Number.isNaN(niceLevel) ? 10 : Math.min(19, Math.max(0, niceLevel));
        const routingRules = settings.routing_rules || {};
        document.querySelectorAll('[data-routing-rule]').forEach((input) => {
            input.checked = routingRules[input.dataset.routingRule] === true;
        });

        // 0 is a real setting (retries off): only a missing or unreadable count falls back to the default.
        const retryCount = parseInt(settings.webhook_retry_count, 10);
        document.getElementById('webhookRetryCount').value = Number.isNaN(retryCount) ? 5 : Math.min(10, Math.max(0, retryCount));
        document.getElementById('webhookRetryDelay').value = settings.webhook_retry_delay || 30;
        document.getElementById('retryDelayValue').textContent = settings.webhook_retry_delay || 30;

        const autoRequeue = settings.auto_requeue_on_restart !== false;
        document.getElementById('autoRequeueOnRestart').checked = autoRequeue;
        const maxAge = Math.min(1440, Math.max(5, parseInt(settings.requeue_max_age_minutes, 10) || 720));
        document.getElementById('requeueMaxAge').value = maxAge;
        document.getElementById('requeueMaxAgeValue').textContent = _formatMinutesShort(maxAge);
        document.getElementById('requeueMaxAgeGroup').style.opacity = autoRequeue ? '1' : '0.5';
        document.getElementById('requeueMaxAge').disabled = !autoRequeue;

        _applyMarkersSettings(settings.markers);

        // Show the multi-server hint when ≥2 enabled servers exist so users see
        // the most-relevant context for this setting.
        try {
            const servers = (settings.media_servers || []).filter(
                (s) => s && s.enabled !== false,
            );
            if (servers.length >= 2) {
                document.getElementById('frameReuseServerCount').textContent = servers.length;
                document.getElementById('frameReuseMultiServerHint').classList.remove('d-none');
            }
        } catch (_) {
            /* hint is best-effort; don't block save on a render glitch */
        }
        return null;
    } catch (error) {
        console.error('Failed to load settings:', error);
        return (error && error.message) || '';
    }
}

// ---------- Intro & Credits ----------------------------------------------------

function _markersSourceItems() {
    return Array.from(document.querySelectorAll('#markersSourceList .markers-source'));
}

function _applyMarkersSettings(markers) {
    const block = markers && typeof markers === 'object' ? markers : {};
    const detect = block.detect || {};
    document.getElementById('markersDetectIntro').checked = detect.intro !== false;
    document.getElementById('markersDetectCredits').checked = detect.credits !== false;
    document.getElementById('markersDetectRecap').checked = detect.recap === true;
    const creditsWindow = block.credits_window || {};
    document.getElementById('markersCreditsWindowTv').value = creditsWindow.tv_s == null ? '' : String(creditsWindow.tv_s);
    document.getElementById('markersCreditsWindowMovie').value = creditsWindow.movie_s == null ? '' : String(creditsWindow.movie_s);

    if (!Array.isArray(block.sources)) return;
    const list = document.getElementById('markersSourceList');
    const byId = new Map(_markersSourceItems().map((li) => [li.dataset.id, li]));
    const ordered = [];
    block.sources.forEach((source) => {
        const li = source && byId.get(String(source.id));
        if (!li || ordered.includes(li)) return;
        ordered.push(li);
        li.querySelector('.markers-source-enabled').checked = source.enabled !== false;
        if (li.dataset.id === 'theintrodb') {
            // The API only ever sends "****" for a stored key; the real key never reaches the page.
            li.dataset.hasKey = source.api_key ? '1' : '0';
            document.getElementById('markersTheIntroDbKey').value = '';
            document.getElementById('markersShare').checked = source.share === true;
            const mode = source.share_mode === 'mine' ? 'mine' : 'sure';
            li.dataset.shareStored = source.share === true || mode === 'mine' ? '1' : '0';
            document.getElementById(mode === 'mine' ? 'markersShareModeMine' : 'markersShareModeSure').checked = true;
        }
    });
    byId.forEach((li) => { if (!ordered.includes(li)) ordered.push(li); });
    ordered.forEach((li) => list.appendChild(li));
    _refreshMarkersSourceControls();
}

// "" is Automatic, sent as null.
function _creditsWindowValue(id) {
    const value = document.getElementById(id).value;
    return value === '' ? null : Number(value);
}

function _collectMarkersSettings() {
    return {
        detect: {
            intro: document.getElementById('markersDetectIntro').checked,
            credits: document.getElementById('markersDetectCredits').checked,
            recap: document.getElementById('markersDetectRecap').checked,
        },
        credits_window: {
            tv_s: _creditsWindowValue('markersCreditsWindowTv'),
            movie_s: _creditsWindowValue('markersCreditsWindowMovie'),
        },
        sources: _markersSourceItems().map((li) => {
            const entry = { id: li.dataset.id, enabled: li.querySelector('.markers-source-enabled').checked };
            if (li.dataset.id === 'theintrodb') {
                const typed = document.getElementById('markersTheIntroDbKey').value.trim();
                // "****" tells the server to keep the stored key; "" clears it.
                entry.api_key = typed || (li.dataset.hasKey === '1' ? '****' : '');
                // An omitted field keeps the stored value, so a stored choice is always sent back, even when it
                // is now the default; a saved default is left out.
                const share = document.getElementById('markersShare').checked;
                const mine = document.getElementById('markersShareModeMine').checked;
                if (share || mine) li.dataset.shareStored = '1';
                if (share || li.dataset.shareStored === '1') entry.share = share;
                if (mine || li.dataset.shareStored === '1') entry.share_mode = mine ? 'mine' : 'sure';
            }
            return entry;
        }),
    };
}

function _refreshMarkersSourceControls() {
    const items = _markersSourceItems();
    items.forEach((li, index) => {
        li.querySelector('.markers-source-up').disabled = index === 0;
        li.querySelector('.markers-source-down').disabled = index === items.length - 1;
    });
    const theintrodb = document.querySelector('#markersSourceList .markers-source[data-id="theintrodb"]');
    const keyInput = document.getElementById('markersTheIntroDbKey');
    const hasKey = theintrodb && theintrodb.dataset.hasKey === '1';
    keyInput.placeholder = hasKey ? '****' : '(optional)';
    document.getElementById('markersTheIntroDbClearKey').classList.toggle('d-none', !(hasKey || keyInput.value));
    document.querySelector('.markers-key-toggle').classList.toggle('has-key', Boolean(hasKey || keyInput.value));
    const hasUsableKey = Boolean(hasKey || keyInput.value.trim());
    const sourceOn = Boolean(theintrodb && theintrodb.querySelector('.markers-source-enabled').checked);
    const canShare = hasUsableKey && sourceOn;
    document.getElementById('markersShare').disabled = !canShare;
    document.querySelectorAll('#markersShareMode input').forEach((input) => { input.disabled = !canShare; });
    const needs = document.getElementById('markersShareNeedsKey');
    needs.hidden = canShare;
    needs.textContent = hasUsableKey ? 'Turn on TheIntroDB above to share.' : 'Add your own free TheIntroDB key above to share.';
    // A stored key is shown right away (masked); an empty one stays folded behind the key button.
    const keyRow = document.getElementById('markersTheIntroDbKeyRow');
    if (hasKey && keyRow.hidden && !keyRow.dataset.userToggled) {
        keyRow.hidden = false;
        document.querySelector('.markers-key-toggle').setAttribute('aria-expanded', 'true');
    }
}

function _markersOrderChanged() {
    _refreshMarkersSourceControls();
    // Autosave only listens to form controls, so the list announces a reorder itself.
    document.getElementById('markersSourceList').dispatchEvent(new Event('change', { bubbles: true }));
}

function _moveMarkersSource(button) {
    const li = button.closest('.markers-source');
    const list = li.parentElement;
    const up = button.classList.contains('markers-source-up');
    // Move the neighbour rather than this row so the focused button stays in the document and keeps focus.
    if (up && li.previousElementSibling) list.insertBefore(li.previousElementSibling, li.nextElementSibling);
    else if (!up && li.nextElementSibling) list.insertBefore(li.nextElementSibling, li);
    else return;
    _markersOrderChanged();
    if (button.disabled) li.querySelector(up ? '.markers-source-down' : '.markers-source-up').focus();
}

function _wireMarkersSettings() {
    const list = document.getElementById('markersSourceList');
    const keyInput = document.getElementById('markersTheIntroDbKey');
    let dragged = null;
    let orderBeforeDrag = '';
    const currentOrder = () => _markersSourceItems().map((li) => li.dataset.id).join(',');

    list.addEventListener('change', (event) => {
        if (event.target === list) markDirty();
    });
    list.addEventListener('click', (event) => {
        const button = event.target.closest('.markers-source-up, .markers-source-down');
        if (button) _moveMarkersSource(button);
    });
    list.addEventListener('dragstart', (event) => {
        const grip = event.target.closest && event.target.closest('.markers-source-grip');
        if (!grip) return;
        dragged = grip.closest('.markers-source');
        orderBeforeDrag = currentOrder();
        dragged.classList.add('dragging');
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', dragged.dataset.id);
        event.dataTransfer.setDragImage(dragged, 16, 16);
    });
    list.addEventListener('dragover', (event) => {
        if (!dragged) return;
        event.preventDefault();
        const over = event.target.closest && event.target.closest('.markers-source');
        if (!over || over === dragged) return;
        const rect = over.getBoundingClientRect();
        const after = event.clientY > rect.top + rect.height / 2;
        list.insertBefore(dragged, after ? over.nextElementSibling : over);
    });
    list.addEventListener('drop', (event) => {
        if (dragged) event.preventDefault();
    });
    list.addEventListener('dragend', () => {
        if (!dragged) return;
        dragged.classList.remove('dragging');
        dragged = null;
        if (currentOrder() !== orderBeforeDrag) _markersOrderChanged();
    });

    keyInput.addEventListener('input', _refreshMarkersSourceControls);
    document.querySelector('#markersSourceList .markers-source[data-id="theintrodb"] .markers-source-enabled')
        .addEventListener('change', _refreshMarkersSourceControls);
    const keyToggle = document.querySelector('.markers-key-toggle');
    keyToggle.addEventListener('click', () => {
        const row = document.getElementById('markersTheIntroDbKeyRow');
        row.dataset.userToggled = '1';
        row.hidden = !row.hidden;
        keyToggle.setAttribute('aria-expanded', String(!row.hidden));
        if (!row.hidden) keyInput.focus();
    });
    document.getElementById('markersTheIntroDbClearKey').addEventListener('click', () => {
        document.querySelector('#markersSourceList .markers-source[data-id="theintrodb"]').dataset.hasKey = '0';
        keyInput.value = '';
        _refreshMarkersSourceControls();
        markDirty();
    });
    _refreshMarkersSourceControls();
}

// Shared by every online source's usage line (today only TheIntroDB shows one): once a LOW-priority lookup would be
// refused, say so plainly instead of a number that would otherwise look like slow, ordinary usage.
function _formatSourceUsageLine(usage, sourceName) {
    if (!usage) return '—';
    if (usage.low_priority_exhausted) {
        if (usage.resets_at) {
            const resets = new Date(usage.resets_at).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
            return `Daily limit reached. Lookups resume at ${resets}`;
        }
        return `Daily limit reached. Lookups resume when ${sourceName} resets its daily limit.`;
    }
    const used = usage.used;
    return Number.isFinite(used) ? `${used} of today's lookups used · limit set by ${sourceName}` : '—';
}

async function loadMarkersUsage() {
    const line = document.getElementById('markersTheIntroDbUsage');
    try {
        const response = await fetch('/api/markers/sources/usage');
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        line.textContent = _formatSourceUsageLine(data && data.theintrodb, 'TheIntroDB');
        const sharing = data && data.sharing;
        const counts = document.getElementById('markersShareCounts');
        if (sharing && Number.isFinite(sharing.sent_today)) {
            counts.textContent = `${sharing.sent_today} sent today · ${sharing.waiting} waiting · ${sharing.already_there} already on TheIntroDB`;
            counts.hidden = false;
        } else {
            counts.hidden = true;
        }
    } catch (_error) {
        line.textContent = '—';
    }
}

async function loadMarkersLocalSources() {
    const rows = ['season_audio', 'credits_text']
        .map((id) => [id, document.querySelector(`#markersSourceList .markers-source[data-id="${id}"]`)])
        .filter(([, row]) => row);
    if (!rows.length) return;
    try {
        const response = await fetch('/api/markers/sources/local');
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        rows.forEach(([id, row]) => {
            const status = data && data[id];
            if (!status || typeof status.available !== 'boolean') return;
            // The switch keeps the stored choice: a job in another container (or after an image update) may run it.
            row.querySelector('.markers-source-unavailable').hidden = status.available;
            const reason = row.querySelector('.markers-source-reason');
            reason.textContent = status.available ? '' : String(status.message || '');
            reason.hidden = status.available;
        });
    } catch (_error) {
        // Unknown: leave the rows as they are.
    }
}

const NO_GPU_TEXT = 'No GPU detected. CPU processing will be used.';

function fetchGpuStatus() {
    return apiGet('/api/system/status');
}

// The GPU panel, its first load and its rescan live in static/js/gpu_config_panel.js (loaded above), shared with
// the setup wizard.

function rescanGPUs() {
    rescanGpuPanel(document.getElementById('gpuRescanBtn'), NO_GPU_TEXT);
}

async function loadVersionInfo() {
    try {
        const response = await fetch('/api/system/version');
        const data = await response.json();

        document.getElementById('currentVersion').textContent = data.label || 'unknown';

        if (data.latest_version) {
            document.getElementById('latestVersion').textContent = data.latest_version;
        } else {
            document.getElementById('latestVersion').innerHTML =
                '<span class="text-muted">unavailable</span>';
        }

        const pill = document.getElementById('updateStatusPill');
        const status = versionStatus(data);
        if (status) {
            pill.className = 'pill ' + status.tone;
            pill.innerHTML = '<span class="dot"></span>';
            pill.append(status.text);
            pill.hidden = false;
        }
        if (data.state === 'update') {
            const msg = `Version ${data.latest_version} is available (you have ${data.label}).`;
            document.getElementById('updateMessage').textContent = msg;
            document.getElementById('updateAlert').classList.remove('d-none');
        }
    } catch (error) {
        document.getElementById('currentVersion').textContent = 'unavailable';
        document.getElementById('latestVersion').innerHTML =
            '<span class="text-muted">unavailable</span>';
    }
}

function _collectSettings() {
    return {
        gpu_config: collectGpuConfig(),
        scan_workers: parseInt(document.getElementById('scanWorkers').value) || 0,
        thumbnail_interval: parseInt(document.getElementById('thumbnailInterval').value),
        thumbnail_quality: parseInt(document.getElementById('thumbnailQuality').value),
        tonemap_algorithm: document.getElementById('tonemapAlgorithm').value,
        log_level: document.getElementById('logLevel').value,
        log_rotation_size: document.getElementById('logRotationSize').value + ' MB',
        log_retention_count: parseInt(document.getElementById('logRetentionCount').value),
        job_history_days: parseInt(document.getElementById('jobHistoryDays').value, 10),
        frame_reuse: {
            enabled: document.getElementById('frameReuseEnabled').checked,
            ttl_minutes: parseInt(document.getElementById('frameReuseTtlMinutes').value, 10) || 60,
            max_cache_disk_mb: parseInt(document.getElementById('frameReuseMaxDiskMb').value, 10) || 2048,
        },
        incoming_job_priority: parseInt(document.getElementById('incomingJobPriority').value, 10) || 1,
        loudness_nice_level: (() => {
            const level = parseInt(document.getElementById('loudnessNiceLevel').value, 10);
            return Number.isNaN(level) ? 10 : Math.min(19, Math.max(0, level));
        })(),
        routing_rules: Object.fromEntries(
            Array.from(document.querySelectorAll('[data-routing-rule]'), (input) => [input.dataset.routingRule, input.checked]),
        ),
        webhook_retry_count: Math.min(
            10,
            Math.max(0, parseInt(document.getElementById('webhookRetryCount').value, 10) || 0),
        ),
        webhook_retry_delay: parseInt(document.getElementById('webhookRetryDelay').value, 10) || 30,
        auto_requeue_on_restart: document.getElementById('autoRequeueOnRestart').checked,
        requeue_max_age_minutes: parseInt(document.getElementById('requeueMaxAge').value, 10) || 720,
        markers: _collectMarkersSettings(),
    };
}

// What differs from the last read or save. Only that is posted, so a tab left open never puts old values back over
// changes made elsewhere. The server merges each block over the stored one, so a block holds changed keys only.
function _changedValue(before, now) {
    if (JSON.stringify(before) === JSON.stringify(now)) return undefined;
    if (Array.isArray(now)) return _changedEntries(before || [], now);
    if (now === null || typeof now !== 'object') return now;
    const changed = {};
    Object.keys(now).forEach((key) => {
        const value = _changedValue(before?.[key], now[key]);
        if (value !== undefined) changed[key] = value;
    });
    return changed;
}

// The GPU and source lists: the server matches each entry by its device or id. A reordered list names every entry,
// because that is how the server takes the new order.
function _changedEntries(before, now) {
    const key = (entry) => (entry.id === undefined ? 'device' : 'id');
    const stored = new Map(before.map((entry) => [entry[key(entry)], entry]));
    const reordered = before.map((entry) => entry[key(entry)]).join() !== now.map((entry) => entry[key(entry)]).join();
    return now
        .map((entry) => ({ [key(entry)]: entry[key(entry)], ..._changedValue(stored.get(entry[key(entry)]) || {}, entry) }))
        .filter((entry) => reordered || Object.keys(entry).length > 1);
}

async function saveAllSettings() {
    if (!_savedSettings) return;
    _makeNumberFieldsSavable();
    const settings = _collectSettings();
    const changed = _changedValue(_savedSettings, settings);
    // Autosave fires whenever a field loses focus, and every post makes a config backup that rotates an older one out.
    if (changed === undefined) return;

    const result = await new SettingsManager().save(changed);
    _savedSettings = settings;
    _rememberNumberFields();

    if (result && result.warning) {
        // Surface non-fatal clamps/validation notes as a toast in addition
        // to the Saved indicator.
        showToast('Saved with a warning', result.warning, 'warning');
    }
}

async function regenerateToken() {
    if (!await window.appConfirm('Regenerate the access token? Every open session (including this one) will be signed out.', { title: 'Regenerate token', confirmText: 'Regenerate' })) {
        return;
    }

    try {
        const response = await fetch('/api/token/regenerate', { method: 'POST' });
        const data = await response.json();

        if (data.success) {
            // Show the new token inline (selectable + with a copy button)
            // instead of a popup that disappears on dismiss. The user has
            // to explicitly click "log me out" once they've copied it.
            const panel = document.getElementById('newTokenPanel');
            document.getElementById('newTokenValue').value = data.token;
            panel.classList.remove('d-none');
            panel.scrollIntoView({ behavior: 'smooth', block: 'center' });
            document.getElementById('newTokenCopyBtn').onclick = async () => {
                const copied = await copyToClipboard(data.token, 'New access token copied to clipboard.', 'Select the token and copy it yourself.');
                if (!copied) document.getElementById('newTokenValue').select();
            };
            document.getElementById('newTokenLogoutBtn').onclick = () => {
                window.location.href = '/login';
            };
        } else {
            showFailure('regenerate the token', data.error);
        }
    } catch (error) {
        showFailure('regenerate the token', error);
    }
}

// Settings → Web Authentication → "Set custom token" form.
// Posts to /api/token/set, surfaces server-side errors inline (env var locked,
// length, mismatch). On success the server already cleared the session, so
// just send the user to /login to enter the new token.
async function setCustomToken() {
    const tok = document.getElementById('customAuthToken').value;
    const conf = document.getElementById('customAuthTokenConfirm').value;
    const result = document.getElementById('customTokenResult');
    result.className = 'small mb-3';
    result.textContent = '';

    if (!tok) {
        result.classList.add('text-danger');
        result.textContent = 'Enter an access token first.';
        return;
    }
    if (tok.length < 8) {
        result.classList.add('text-danger');
        result.textContent = 'The access token must be at least 8 characters.';
        return;
    }
    if (tok !== conf) {
        result.classList.add('text-danger');
        result.textContent = 'The two access tokens do not match.';
        return;
    }
    if (!await window.appConfirm('Set the new access token? Every open session (including this one) will be signed out.', { title: 'Set access token', confirmText: 'Set token' })) {
        return;
    }
    try {
        const data = await apiPost('/api/token/set', { token: tok, confirm_token: conf });
        if (data.success) {
            // No popup — they entered the new token themselves and the
            // login screen confirms it worked. Just redirect.
            window.location.href = '/login';
        } else {
            result.classList.add('text-danger');
            result.textContent = data.error || "Couldn't set the token.";
        }
    } catch (error) {
        result.classList.add('text-danger');
        result.textContent = "Couldn't set the token: " + (error && error.message ? error.message : 'the app did not answer.');
    }
}
