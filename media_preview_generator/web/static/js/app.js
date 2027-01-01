/**
 * Media Preview Generator - Dashboard JavaScript
 */

// Global state
let socket = null;
let libraries = [];
let jobs = [];
let schedules = [];
let processingPaused = false;
const expandedJobFileRows = new Set();
// Tracks previous fallback state per worker_id so we show a toast exactly
// once when a worker switches from GPU to CPU (not on every poll tick).
const _fallbackStateByWorker = new Map();
let _elapsedTimerInterval = null;
let jobsLoadedOnce = false;
let jobPage = 1;
let jobPerPage = parseInt(localStorage.getItem('jobPerPage') || '50', 10);
let jobTotalPages = 1;
let jobTotal = 0;
let jobSearch = '';
let jobStatusFilter = 'active';
let jobServerFilter = '';
let jobLibraryFilter = '';
let jobKindFilter = '';
let jobFilterOptions = {servers: [], libraries: []};
let _jobFilterOptionsSignature = '';
let _jobSearchTimer = null;
let _jobsLoadSequence = 0;
let _jobsLoadRequest = null;

function changeJobSearch(value) {
    jobSearch = value.trim();
    jobPage = 1;
    _jobsLoadSequence += 1;
    clearTimeout(_jobSearchTimer);
    updateJobFilterSummary();
    _jobSearchTimer = setTimeout(() => loadJobs({force: true}), 250);
}

function changeJobStatus(value) {
    jobStatusFilter = value;
    jobPage = 1;
    renderStatusTabs();
    loadJobs({force: true});
}

// Latest /api/jobs/stats, kept so the status tabs and the Clear jobs menu can show counts.
let _jobStats = null;
// Latest chapter_warning_count from /api/jobs; drives the Chapter warnings tab.
let _chapterWarningCount = 0;

// The tabs and the hidden Status select describe the same filter; this keeps both in step with jobStatusFilter.
function renderStatusTabs() {
    const select = document.getElementById('jobStatusFilter');
    if (select) select.value = jobStatusFilter;
    document.querySelectorAll('#jobStatusTabs [data-status]').forEach(tab => {
        const on = tab.dataset.status === jobStatusFilter;
        tab.classList.toggle('on', on);
        tab.setAttribute('aria-pressed', String(on));
    });
    const warningTab = document.getElementById('chapterWarningsTab');
    if (warningTab) warningTab.hidden = !(_chapterWarningCount > 0 || jobStatusFilter === 'chapter_warnings');
    const warningCount = document.querySelector('[data-status-count="chapter_warnings"]');
    if (warningCount) warningCount.textContent = _chapterWarningCount > 0 ? _chapterWarningCount.toLocaleString() : '';
    renderChapterNotice();
    if (!_jobStats) return;
    document.querySelectorAll('[data-status-count]').forEach(el => {
        const key = el.dataset.statusCount;
        if (key === 'chapter_warnings') return;
        const n = key === 'active' ? Number(_jobStats.pending || 0) + Number(_jobStats.running || 0) : Number(_jobStats[key] || 0);
        el.textContent = n.toLocaleString();
    });
    document.querySelectorAll('[data-clear-count]').forEach(el => {
        el.textContent = Number(_jobStats[el.dataset.clearCount] || 0).toLocaleString();
    });
    updateClearJobsButton();
}

// Inside the Chapter warnings view the banner only says what to do; elsewhere it carries the count and the way in.
function renderChapterNotice() {
    const notice = document.getElementById('chapterWarningsNotice');
    const text = document.getElementById('chapterWarningsText');
    const review = document.getElementById('chapterWarningsReview');
    if (!notice || !text) return;
    const inView = jobStatusFilter === 'chapter_warnings';
    notice.classList.toggle('d-none', _chapterWarningCount <= 0);
    if (review) review.hidden = inView;
    text.textContent = inView
        ? 'These jobs finished with chapter problems. Open a job to see which files.'
        : `${countNoun(_chapterWarningCount, 'job')} finished with chapter problems. Open one to see which files.`;
}

async function dismissChapterWarnings() {
    try {
        await apiPost('/api/jobs/chapter-warnings/dismiss', {});
        await loadJobs({ force: true });
    } catch (error) {
        showFailure('dismiss the chapter warnings', error);
    }
}

// "Clear N jobs": N follows the ticked statuses.
function updateClearJobsButton() {
    const text = document.getElementById('clearJobsButtonText');
    const button = document.getElementById('clearJobsButton');
    if (!text || !button) return;
    const checked = Array.from(document.querySelectorAll('.clear-status-cb:checked')).map(cb => cb.value);
    const total = checked.reduce((sum, status) => sum + Number((_jobStats || {})[status] || 0), 0);
    text.textContent = `Clear ${countNoun(total, 'job')}`;
    button.disabled = checked.length === 0;
}
document.addEventListener('change', event => {
    if (event.target.closest && event.target.closest('.clear-status-cb')) updateClearJobsButton();
});

function jobFiltersActive() {
    return !!(jobSearch || jobStatusFilter !== 'active' || jobServerFilter || jobLibraryFilter || jobKindFilter);
}

function updateJobFilterSummary() {
    const clear = document.getElementById('clearJobFilters');
    const count = document.getElementById('jobFilterCount');
    const scope = document.getElementById('jobListScope');
    if (scope) {
        // A specific status is already named by its tab, so only the broad views and Chapter warnings add text.
        scope.textContent = jobStatusFilter === 'active' ? 'Unfinished jobs'
            : !jobStatusFilter ? 'All jobs and history'
            : jobStatusFilter === 'chapter_warnings' ? 'Chapter warnings'
            : '';
    }
    if (clear) clear.hidden = !jobFiltersActive();
    if (count) {
        // The status tab already says which status is listed, so a status-only filter needs no count.
        count.hidden = !(jobSearch || jobServerFilter || jobLibraryFilter || jobKindFilter);
        const everything = Number(_jobStats?.total);
        count.textContent = Number.isFinite(everything) && everything >= jobTotal
            ? `${jobTotal.toLocaleString()} of ${everything.toLocaleString()}`
            : countNoun(jobTotal, 'job');
        count.title = `${countNoun(jobTotal, 'job')} ${jobTotal === 1 ? 'matches' : 'match'} these filters`;
    }
    const dropdownFilters = [jobServerFilter, jobLibraryFilter, jobKindFilter].filter(Boolean).length;
    const toggleCount = document.getElementById('queueFiltersToggleCount');
    if (toggleCount) toggleCount.textContent = dropdownFilters ? ` (${dropdownFilters})` : '';
}

function toggleQueueFilters() {
    const row = document.querySelector('.queue-filter-row');
    const toggle = document.getElementById('queueFiltersToggle');
    if (!row || !toggle) return;
    toggle.setAttribute('aria-expanded', String(row.classList.toggle('filters-open')));
}

function updateJobLibraryChoices(resetSelection = false) {
    const select = document.getElementById('jobLibraryFilter');
    if (!select) return;
    const previousLabel = select.selectedOptions[0]?.textContent || 'Previously selected library';
    const choices = jobFilterOptions.libraries.filter(lib => !jobServerFilter || String(lib.server_id) === jobServerFilter);
    select.replaceChildren(new Option(ALL_LIBRARIES_LABEL, ''), ...choices.map(lib => new Option(`${lib.name} · ${lib.server_name || lib.server_id}`, JSON.stringify([String(lib.server_id), String(lib.id)]))));
    if (jobLibraryFilter && ![...select.options].some(option => option.value === jobLibraryFilter)) {
        if (resetSelection) jobLibraryFilter = '';
        else select.add(new Option(previousLabel, jobLibraryFilter));
    }
    select.value = jobLibraryFilter;
    select.title = select.selectedOptions[0]?.textContent || '';
}

function updateJobFilterOptions(options) {
    if (!options || !document.getElementById('jobServerFilter')) return;
    const signature = JSON.stringify(options);
    if (signature === _jobFilterOptionsSignature) return;
    _jobFilterOptionsSignature = signature;
    jobFilterOptions = {servers: options.servers || [], libraries: options.libraries || []};
    const select = document.getElementById('jobServerFilter');
    select.replaceChildren(new Option('All servers', ''), ...jobFilterOptions.servers.map(server => new Option(server.name || server.id, String(server.id))));
    if (jobServerFilter && ![...select.options].some(option => option.value === jobServerFilter)) select.add(new Option(jobServerFilter, jobServerFilter));
    select.value = jobServerFilter;
    updateJobLibraryChoices();
}

function _reloadFilteredJobs() {
    jobPage = 1;
    clearTimeout(_jobSearchTimer);
    updateJobFilterSummary();
    loadJobs({force: true});
}

function changeJobServer(value) {
    jobServerFilter = value;
    updateJobLibraryChoices(true);
    _reloadFilteredJobs();
}

function changeJobLibrary(value) {
    jobLibraryFilter = value;
    const select = document.getElementById('jobLibraryFilter');
    if (select) select.title = select.selectedOptions[0]?.textContent || '';
    _reloadFilteredJobs();
}

function changeJobKind(value) { jobKindFilter = value; _reloadFilteredJobs(); }

function clearJobFilters(status = 'active') {
    jobSearch = jobServerFilter = jobLibraryFilter = jobKindFilter = '';
    jobStatusFilter = status;
    for (const id of ['jobSearch', 'jobStatusFilter', 'jobServerFilter', 'jobKindFilter']) {
        const control = document.getElementById(id);
        if (control) control.value = id === 'jobStatusFilter' ? status : '';
    }
    renderStatusTabs();
    updateJobLibraryChoices();
    _reloadFilteredJobs();
}


const _HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

/**
 * Escape HTML special characters to prevent XSS attacks.
 *
 * Quotes are escaped too, so the result is safe both as element text and inside a quoted attribute value
 * (title="…", data-…="…"). A file or server name can contain '"'; the old textContent/innerHTML trick left it as is.
 * @param {string} str - String to escape
 * @returns {string} - Escaped string safe for innerHTML and quoted attribute values
 */
function escapeHtml(str) {
    if (str === null || str === undefined) {
        return '';
    }
    return String(str).replace(/[&<>"']/g, (c) => _HTML_ESCAPES[c]);
}

// "1 job", "1,234 jobs". ``plural`` is for a noun that doesn't take a plain "s".
function countNoun(count, noun, plural = noun + 's') {
    return `${Number(count).toLocaleString()} ${Number(count) === 1 ? noun : plural}`;
}

/**
 * Sanitize a small fragment of server-rendered HTML before it hits innerHTML.
 * Allows the formatting tags the server uses in notifications (<br>, <strong>,
 * <em>, <code>, <span>, <div>, <ul>/<li>, <a>) and strips everything else —
 * including every event handler attribute (`onclick="..."`), inline-script
 * tags, <iframe>, and any link scheme other than http, https and mailto. Defence in depth: the server
 * already escapes interpolated values via html.escape(), but a client-side
 * whitelist keeps the notification channel safe even if a future caller
 * forgets to escape something.
 * @param {string} html - HTML fragment
 * @returns {string} - Sanitized HTML fragment
 */
function sanitizeNotificationHtml(html) {
    if (!html) return '';
    var ALLOWED_TAGS = {
        'BR': [],
        'STRONG': [],
        'EM': [],
        'B': [],
        'I': [],
        'U': [],
        'CODE': [],
        'PRE': [],
        'UL': ['class'],
        'OL': ['class'],
        'LI': ['class'],
        'SPAN': ['class'],
        'DIV': ['class'],
        'P': ['class'],
        'SMALL': ['class'],
        // HTML5 disclosure widget — used by the migration card's "What
        // changed" expander. Without these, the unwrap path below would
        // collapse the entire <details> subtree (including allowed <ul>
        // /<li>) into one run-on text node.
        'DETAILS': ['class', 'open'],
        'SUMMARY': ['class'],
        'A': ['href', 'class', 'target', 'rel']
    };
    var template = document.createElement('template');
    template.innerHTML = html;
    var walker = document.createTreeWalker(template.content, NodeFilter.SHOW_ELEMENT);
    var toRemove = [];
    while (walker.nextNode()) {
        var el = walker.currentNode;
        var allowed = ALLOWED_TAGS[el.tagName];
        if (!allowed) {
            toRemove.push(el);
            continue;
        }
        // Strip attributes not on the whitelist; always strip anything that
        // looks like javascript:/data: URIs on href.
        for (var i = el.attributes.length - 1; i >= 0; i--) {
            var attr = el.attributes[i];
            if (allowed.indexOf(attr.name) === -1) {
                el.removeAttribute(attr.name);
                continue;
            }
            if (attr.name === 'href') {
                // Browsers ignore tabs/newlines inside a scheme ("java&#9;script:"), so strip them before checking.
                var v = attr.value.replace(/[\u0000-\u0020]/g, '').toLowerCase();
                var hasScheme = /^[a-z][a-z0-9+.-]*:/.test(v);
                if (hasScheme && !/^(https?|mailto):/.test(v)) {
                    el.removeAttribute('href');
                }
            }
        }
    }
    // Unwrap disallowed elements by promoting their children, not by
    // collapsing to textContent — otherwise an unknown wrapper element
    // would destroy the structure of every allowed descendant inside it.
    toRemove.forEach(function (el) {
        var parent = el.parentNode;
        if (!parent) return;
        while (el.firstChild) {
            parent.insertBefore(el.firstChild, el);
        }
        parent.removeChild(el);
    });
    return template.innerHTML;
}

// The words and pill tone for the ``state`` GET /api/system/version reports; null when there is nothing to say.
function versionStatus(data) {
    if (data.state === 'update') {
        return { text: data.latest_version ? `Update ${data.latest_version}` : 'Update available', tone: 'warn' };
    }
    if (data.state === 'current') return { text: 'Up to date', tone: 'ok' };
    if (data.state === 'unreleased') return { text: 'Unreleased build', tone: '' };
    return null;
}

var _libraryTypeLabels = {movie: 'Movies', show: 'TV Shows', sports: 'Sports', other_videos: 'Other Videos', photo: 'Photos',
    home_videos: 'Home videos', music_videos: 'Music videos', mixed: 'Mixed'};

function libraryTypeLabel(lib) {
    return _libraryTypeLabels[lib.display_type] || _libraryTypeLabels[lib.type] || lib.display_type || lib.type;
}

// The type beside a library's name in the job dialogs, left out when it would only repeat the name.
function _libraryTypeTag(lib) {
    const label = libraryTypeLabel(lib);
    const repeats = String(label || '').toLowerCase() === String(lib.name || '').toLowerCase();
    return repeats ? '' : ` <span class="ov-lib-tag">${escapeHtml(label)}</span>`;
}

async function copyToClipboard(text, successMessage = 'Copied to clipboard', errorMessage = 'Select the text and copy it yourself.') {
    const stringValue = String(text ?? '');

    try {
        if (window.isSecureContext && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
            await navigator.clipboard.writeText(stringValue);
            showToast('Copied', successMessage, 'success');
            return true;
        }
    } catch (error) {
        console.debug('Clipboard API unavailable, trying fallback copy.', error);
    }

    // Legacy fallback for non-secure contexts and stricter browser policies.
    // We attach a copy listener so clipboard data is set even if selection-based
    // copying is unreliable in modals or restricted environments.
    const activeElement = document.activeElement;
    const selection = window.getSelection();
    const storedRanges = [];
    if (selection) {
        for (let i = 0; i < selection.rangeCount; i += 1) {
            storedRanges.push(selection.getRangeAt(i));
        }
    }

    const textarea = document.createElement('textarea');
    textarea.value = stringValue;
    textarea.setAttribute('readonly', '');
    textarea.style.position = 'fixed';
    textarea.style.top = '0';
    textarea.style.left = '0';
    textarea.style.opacity = '0';
    textarea.style.pointerEvents = 'none';
    document.body.appendChild(textarea);
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, textarea.value.length);

    let copied = false;
    const onCopy = (event) => {
        if (!event.clipboardData) {
            return;
        }
        event.clipboardData.setData('text/plain', stringValue);
        event.preventDefault();
        copied = true;
    };

    document.addEventListener('copy', onCopy, true);
    try {
        copied = document.execCommand('copy') || copied;
    } catch (error) {
        copied = false;
    } finally {
        document.removeEventListener('copy', onCopy, true);
        document.body.removeChild(textarea);
        if (selection) {
            selection.removeAllRanges();
            storedRanges.forEach((range) => selection.addRange(range));
        }
        if (activeElement && typeof activeElement.focus === 'function') {
            activeElement.focus({ preventScroll: true });
        }
    }

    if (copied) {
        showToast('Copied', successMessage, 'success');
    } else {
        showFailure('copy', errorMessage);
    }

    return copied;
}

// Show or hide the secret in the input beside a reveal button, and keep the button's eye and pressed state with it.
function setSecretShown(button, shown) {
    button.parentElement.querySelector('input').type = shown ? 'text' : 'password';
    button.querySelector('i').className = `bi ${shown ? 'bi-eye-slash' : 'bi-eye'}`;
    button.setAttribute('aria-pressed', String(shown));
}

// Every reveal button on a page carries data-toggle-secret; delegated, so one added later works too.
function _onSecretToggleClick(event) {
    const button = event.target.closest('[data-toggle-secret]');
    if (button) setSecretShown(button, button.getAttribute('aria-pressed') !== 'true');
}
document.addEventListener('click', _onSecretToggleClick);

// Initialize dashboard
function initDashboard() {
    connectSocket();

    const perPageSelect = document.getElementById('jobPerPageSelect');
    if (perPageSelect) {
        perPageSelect.value = String(jobPerPage);
    }

    loadJobs();
    loadWorkerStatuses();
    refreshStatus();
    loadLibraries();
    loadSchedules().then(() => maybeAutoOpenScheduleEdit());
    loadJobStats();
    loadProcessingState();
    loadPendingWebhooks();
    requestNotificationPermission();

    // Set up auto-refresh
    // System status includes cached GPU detection — poll less frequently
    startPoller(refreshStatus, 120000);
    startPoller(loadJobStats, 10000);
    startPoller(loadJobs, 5000);
    startPoller(loadWorkerStatuses, 1000);
    startPoller(loadPendingWebhooks, 3000);
    document.addEventListener('visibilitychange', function () {
        if (!document.hidden) {
            loadJobs();
            loadWorkerStatuses();
        }
    });

    // Flush deferred job-queue updates when a priority dropdown closes
    document.addEventListener('hidden.bs.dropdown', function () {
        if (_jobQueueUpdatePending) {
            updateJobQueue();
        }
    });
    // ...and when the pointer leaves the queue, so an update deferred while it was over a row isn't stuck until the
    // next poll.
    document.addEventListener('mouseover', function (event) {
        if (_jobQueueUpdatePending && !event.target.closest('#jobQueue')) {
            updateJobQueue();
        }
    });
}

// Every running job sends job_updated up to once a second, and each reload lists every job, so one reload covers
// the updates that arrive within two seconds. An update that changes a shown job's status reloads at once.
let _jobsReloadTimer = null;
function loadJobsSoon() {
    if (_jobsReloadTimer) return;
    _jobsReloadTimer = setTimeout(function () {
        _jobsReloadTimer = null;
        loadJobs();
    }, 2000);
}

// Polls fn every ms, skipping ticks while the tab is hidden or the previous call is still running.
function startPoller(fn, ms) {
    let running = false;
    setInterval(async function () {
        if (document.hidden || running) return;
        running = true;
        try {
            await fn();
        } finally {
            running = false;
        }
    }, ms);
}

// SocketIO Connection
function connectSocket() {
    // Polling-only — matches allow_upgrades=False on the server. WebSocket
    // pinned a gunicorn thread per browser tab and dead CLOSE_WAIT sockets
    // exhausted the pool. Skip the WS upgrade attempt entirely so we don't
    // pay the failed-handshake round-trip on every reconnect.
    socket = io('/jobs', {
        transports: ['polling'],
        reconnection: true,
        reconnectionDelay: 1000
    });

    socket.on('connect', function() {
        // Nothing sent while the page was disconnected is sent again, so everything an event would change is read here.
        loadJobs();
        loadWorkerStatuses();
        loadJobStats();
        loadProcessingState();
    });

    socket.on('connect_error', function(error) {
        console.error('SocketIO connection error:', error);
    });

    // Job events
    socket.on('job_created', function(job) {
        loadJobs();
        loadJobStats();
        if (!_isUserVisibleJob(job)) return;
        showToast('Job created', `Job ${job.id.substring(0, 8)} is pending.`, 'info');
    });

    socket.on('job_updated', function(job) {
        const shown = jobs.find(j => j.id === job.id);
        if (shown && shown.status !== job.status) loadJobs();
        else loadJobsSoon();
    });

    // Another tab deleting or clearing jobs.
    socket.on('job_deleted', function() {
        loadJobs();
        loadJobStats();
    });

    socket.on('jobs_cleared', function() {
        loadJobs();
        loadJobStats();
    });

    socket.on('job_started', function(job) {
        loadJobs();
        loadJobStats();
    });

    socket.on('job_progress', function(data) {
        updateJobProgress(data.job_id, data.progress, data.publishers);
    });

    socket.on('worker_update', function(data) {
        updateWorkerStatuses(data.workers || []);
    });

    socket.on('job_completed', function(job) {
        loadJobs();
        loadJobStats();
        loadWorkerStatuses();
        if (!_isUserVisibleJob(job)) return;
        if (job.error) {
            showToast('Job completed with warnings', job.error, 'warning');
            showNotification('Job completed with warnings', job.error, 'warning');
        } else {
            showToast('Job completed', `Job ${job.id.substring(0, 8)} finished.`, 'success');
            showNotification('Job completed', `Finished ${job.library_name || 'all libraries'}.`, 'success');
        }
    });

    socket.on('job_failed', function(job) {
        loadJobs();
        loadJobStats();
        loadWorkerStatuses();
        if (!_isUserVisibleJob(job)) return;
        showToast('Job failed', job.error ? `Job ${job.id.substring(0, 8)}: ${job.error}` : `Job ${job.id.substring(0, 8)} failed. Open the job logs for the reason.`, 'danger');
        showNotification('Job failed', job.error || 'Open the job logs for the reason.', 'error');
    });

    socket.on('job_cancelled', function(job) {
        loadJobs();
        loadJobStats();
        loadWorkerStatuses();
        if (!_isUserVisibleJob(job)) return;
        showToast('Job cancelled', `Job ${job.id.substring(0, 8)} cancelled`, 'warning');
    });

    socket.on('job_paused', function(data) {
        loadJobs();
        loadWorkerStatuses();
    });

    socket.on('job_resumed', function(data) {
        loadJobs();
        loadWorkerStatuses();
    });

    socket.on('processing_paused_changed', function(data) {
        processingPaused = !!data.paused;
        renderGlobalPauseResume();
        updateWorkerStatuses(_latestDashboardWorkers);
        loadJobs();
        if (window.refreshQuietHoursState) window.refreshQuietHoursState();
        if (window.WorkerGroups) window.WorkerGroups.load();
    });

}

// API Helpers

/**
 * Read the CSRF token from the <meta name="csrf-token"> tag injected by Flask.
 * @returns {string} The CSRF token, or empty string if not found.
 */
function getCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
}

/**
 * Send one request to this app and return its answer. It never throws, so a caller can act on any status.
 *
 * An ended session sends the browser to the sign-in page. Pass ``signInOn401: false`` for a background check, which
 * must not move the user.
 *
 * @param {string} method - HTTP method.
 * @param {string} url - Path on this app.
 * @param {Object|FormData} [body] - Sent as JSON, or as a form when it is a FormData.
 * @param {{signInOn401?: boolean, text?: boolean, headers?: Object}} [options] - ``text``: the answer is plain text,
 *     not JSON.
 * @returns {Promise<{ok: boolean, status: number, data: any}>} ``status`` is 0 when no answer came (``data.error``
 *     says so); ``data`` is the body, or null when it can't be read.
 */
async function apiRequest(method, url, body, { signInOn401 = true, text = false, headers = {} } = {}) {
    const options = { method, headers };
    if (body instanceof FormData) {
        options.body = body;
    } else if (body !== undefined) {
        options.headers = { 'Content-Type': 'application/json', ...headers };
        options.body = JSON.stringify(body);
    }
    let response;
    try {
        response = await fetch(url, options);
    } catch (error) {
        console.warn(`No answer to ${method} ${url}:`, error);
        return { ok: false, status: 0, data: { error: "The app didn't answer. Check that it's running and that you can reach it." } };
    }
    if (response.status === 401 && signInOn401) window.location.href = '/login';
    const data = await (text ? response.text() : response.json()).catch(() => null);
    return { ok: response.ok, status: response.status, data };
}

// The reason an answer gives for a failure: its ``error``, else its ``message``; "" when it gives neither.
function apiReason(data) {
    const reason = data?.error || data?.message;
    return typeof reason === 'string' ? reason.trim() : '';
}

// apiRequest() for callers that only go on when it worked: returns the body, or throws an Error whose message is the
// server's own reason when it gave one. The error carries ``status`` and ``data``.
async function _apiCall(method, url, body, options) {
    const { ok, status, data } = await apiRequest(method, url, body, options);
    if (ok && data !== null) return data;
    const reason = apiReason(data);
    const error = new Error(reason || (ok
        ? "The app's answer couldn't be read. Reload the page."
        : `The app answered with an error (HTTP ${status}).`));
    error.status = status;
    error.data = data;
    throw error;
}

function apiGet(url, options) { return _apiCall('GET', url, undefined, options); }
function apiPost(url, data = {}, options) { return _apiCall('POST', url, data, options); }
function apiPut(url, data = {}, options) { return _apiCall('PUT', url, data, options); }
function apiPatch(url, data = {}, options) { return _apiCall('PATCH', url, data, options); }
function apiDelete(url, options) { return _apiCall('DELETE', url, undefined, options); }

// Opening GitHub from the Dashboard's star card or the top bar, or closing the card, means it is never shown again.
// Hidden, not removed: a link taken out of the page during its own click doesn't open.
function answerStarCard() {
    const card = document.getElementById('starCard');
    if (card) card.hidden = true;
    apiPost('/api/system/star-card/answered', {}, { signInOn401: false })
        .catch((err) => console.warn("Couldn't save the star card answer", err));
}

// Offered wherever Emby's plugin catalog doesn't list the plugin, so it can't be installed from this app.
const EMBY_MANUAL_GUIDE_URL = 'https://mediapreviewgenerator.dev/guides/#emby-the-media-preview-bridge-for-emby-plugin';

// Jellyfin and Emby restart to load a plugin, usually within 30 s and slower on a busy machine.
const PLUGIN_RESTART_DEADLINE_MS = 90000;
const PLUGIN_RESTART_POLL_MS = 3000;

/**
 * Install (or update) this app's plugin on a server, then wait for the server to come back with it.
 *
 * @param {string} serverId
 * @param {object} options
 * @param {function(): Promise<*>} options.probe - Reads the server's state; null or a throw while it can't be read.
 * @param {function(*): boolean} options.done - True when the probe's answer shows the plugin working.
 * @param {function()} [options.onRestarting] - The server took the install and the wait begins.
 * @param {function(): boolean} [options.stillWanted] - False stops the wait (the user moved on).
 * @returns {Promise<{ok: boolean, error: string, manual: boolean}>} ``ok`` once the server took the install;
 *     ``manual`` when the plugin has to be installed by hand.
 */
async function installPluginAndWait(serverId, { probe, done, onRestarting = () => {}, stillWanted = () => true }) {
    const { ok, status, data } = await apiRequest('POST', `/api/servers/${encodeURIComponent(serverId)}/install-plugin`);
    if (!ok || !data?.ok) {
        const error = data?.error || data?.message || `Couldn't install the plugin${status ? ` (HTTP ${status})` : ''}.`;
        return { ok: false, error, manual: !!data?.manual };
    }
    onRestarting();
    const deadline = Date.now() + PLUGIN_RESTART_DEADLINE_MS;
    while (Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, PLUGIN_RESTART_POLL_MS));
        if (!stillWanted()) break;
        const answer = await probe().catch(() => null);
        if (answer && done(answer)) break;
    }
    return { ok: true, error: '', manual: false };
}

// Load Functions
async function refreshStatus() {
    // Each of these handles its own failure, so one that can't be read leaves the others alone.
    checkWorkersConfigured();
    try {
        const status = await apiGet('/api/system/status');
        updateSystemStatus(status);
    } catch (error) {
        console.error('Failed to refresh system status:', error);
        const statusEl = document.getElementById('systemStatus');
        if (statusEl && error.status !== 401) {
            statusEl.innerHTML = '<div class="text-danger small"><i class="bi bi-exclamation-triangle me-2"></i>Couldn\'t load system status. Retrying.</div>';
        }
    }

    await updateMediaServersStatus();
}

// The server says when its saved workers leave nothing to process files with.
async function checkWorkersConfigured() {
    try {
        const config = await apiGet('/api/system/config');
        renderNoWorkersWarning(config.config_warning || '');
    } catch (error) {
        console.warn('Failed to load the worker configuration:', error);
    }
}

// Tracks whether the last /api/libraries call failed so modal renderers
// (which read the cached `libraries` array) can tell "no libraries" apart
// from "couldn't load libraries" and show the right message.
let librariesLoadError = null;
// The servers GET /api/libraries couldn't list, so a picker says why their libraries are missing.
let libraryListErrors = [];

// Map a backend status string from /api/system/media-servers into a
// (label, badge-class) pair so the dashboard renders consistently.
const _MEDIA_SERVER_STATUS_BADGES = {
    connected:     { label: 'Connected',     cls: 'bg-success' },
    unreachable:   { label: 'Unreachable',   cls: 'bg-warning text-dark' },
    unauthorised:  { label: 'Sign-in failed', cls: 'bg-warning text-dark' },
    misconfigured: { label: 'Misconfigured', cls: 'bg-danger' },
    disabled:      { label: 'Disabled',      cls: 'bg-secondary' },
};

// A server row shows its state as a coloured dot only; the label or error text rides in title + aria-label.
const _MEDIA_SERVER_DOT_CLASS = {
    connected:     'ok',
    unreachable:   'bad',
    unauthorised:  'bad',
    misconfigured: 'bad',
    disabled:      '',
};

// Class names that go into HTML unescaped: keep this a fixed list, never filled from stored text.
const _MEDIA_SERVER_TYPE_ICONS = {
    plex:     'bi-play-btn',
    emby:     'bi-emoji-laughing',
    jellyfin: 'bi-cup-hot',
};

// Vendor SVG logos shipped under /static/images/vendors/. Returns an
// <img> tag for the given server type, or null when the type is unknown
// (callers fall back to the Bootstrap icon).
function _vendorLogo(type, size) {
    const stype = (type || '').toLowerCase();
    if (!['plex', 'emby', 'jellyfin'].includes(stype)) return null;
    const px = Number(size) || 18;
    // alt="" + aria-hidden so screen-readers + copy/paste don't double-announce
    // the vendor name (visible badge text already says "Plex"/"Emby"/etc.).
    // Without this, users reading the row see "plexPlex 1 not indexed yet"
    // instead of just "Plex 1 not indexed yet" because the alt-text bleeds
    // into rendered textContent in many AT and copy paths.
    return (
        `<img src="/static/images/vendors/${stype}.svg" alt="" aria-hidden="true" ` +
        `width="${px}" height="${px}" class="vendor-logo" ` +
        `style="vertical-align: -3px; margin-right: 4px;">`
    );
}

// GPU vendor SVG logos. Returns an <img> tag for known vendors, or null when
// we don't ship an icon (caller falls back to the previous text badge). Type
// values come from the backend as uppercase strings ("NVIDIA", "INTEL", "AMD",
// "APPLE", and the exotic "ARM"/"VIDEOCORE"/"UNKNOWN" which intentionally
// don't have icons).
const _GPU_VENDOR_LOGO_TYPES = ['nvidia', 'intel', 'amd', 'apple'];

function _gpuVendorLogo(type, size) {
    const stype = (type || '').toLowerCase();
    if (!_GPU_VENDOR_LOGO_TYPES.includes(stype)) return null;
    const px = Number(size) || 18;
    const label = stype.toUpperCase();
    return (
        `<img src="/static/images/vendors/${stype}.svg" alt="" aria-hidden="true" ` +
        `width="${px}" height="${px}" class="gpu-vendor-logo" title="${label}" ` +
        `style="vertical-align: -3px; margin-right: 4px;">`
    );
}

window.MPGShared = window.MPGShared || {};
window.MPGShared.gpuVendorLogo = _gpuVendorLogo;

function updateSystemDisclosure() {
    const card = document.querySelector('.dashboard-system-card');
    const toggle = card?.querySelector('.system-details-toggle');
    if (!toggle) return;
    const expanded = window.innerWidth >= 768 || !card.classList.contains('system-details-collapsed');
    toggle.setAttribute('aria-expanded', String(expanded));
    toggle.setAttribute('aria-label', `${expanded ? 'Hide' : 'Show'} system details, ${document.getElementById('systemConnectionSummary').textContent}`);
    toggle.querySelector('i').className = `bi bi-chevron-${expanded ? 'up' : 'down'}`;
}

function toggleSystemDetails() {
    document.querySelector('.dashboard-system-card')?.classList.toggle('system-details-collapsed');
    updateSystemDisclosure();
}

function updateSystemConnections(servers, failed = false) {
    const card = document.querySelector('.dashboard-system-card');
    const summary = document.getElementById('systemConnectionSummary');
    if (!card || !summary) return;
    const connected = servers.filter(server => server.status === 'connected').length;
    const issue = failed || !servers.length || servers.some(server => !['connected', 'checking', 'connecting'].includes(server.status));
    summary.textContent = failed ? "Couldn't check the servers" : servers.length ?
        `${connected} of ${servers.length} connected` : 'No servers configured';
    if (issue && card.dataset.connectionIssue !== 'true') card.classList.remove('system-details-collapsed');
    card.dataset.connectionIssue = String(issue);
    updateSystemDisclosure();
}

window.matchMedia('(max-width: 767.98px)').addEventListener('change', updateSystemDisclosure);

// Refresh the dashboard "Media Servers" rows from /api/system/media-servers.
// Renders one row per configured server with vendor icon + status badge.
// Empty state nudges the user to /servers.
async function updateMediaServersStatus() {
    const container = document.getElementById('mediaServersStatus');
    const emptyCard = document.getElementById('noServersEmptyState');
    if (!container) return;

    let payload;
    try {
        payload = await apiGet('/api/system/media-servers');
    } catch (e) {
        console.warn('Failed to load media-server status:', e);
        container.innerHTML =
            '<div class="text-danger small">' +
            '<i class="bi bi-exclamation-triangle me-2"></i>' +
            "Couldn't load server status." +
            '</div>';
        updateSystemConnections([], true);
        return;
    }

    const servers = (payload && payload.servers) || [];
    updateSystemConnections(servers);
    if (servers.length === 0) {
        // Show the dashboard empty-state card and a small inline note.
        if (emptyCard) emptyCard.classList.remove('d-none');
        container.innerHTML =
            '<div class="small text-muted">' +
            '<i class="bi bi-hdd-network me-2"></i>' +
            'No servers added. ' +
            '<a href="/servers">Add one</a>.' +
            '</div>';
        return;
    }
    // Hide the empty-state once at least one server is configured.
    if (emptyCard) emptyCard.classList.add('d-none');

    const rows = servers.map(s => {
        const badge = _MEDIA_SERVER_STATUS_BADGES[s.status]
            || { label: s.status || 'Unknown', cls: 'bg-secondary' };
        const typeLabel = window.MPGShared.serverTypeName(s.type);
        const dotClass = _MEDIA_SERVER_DOT_CLASS[s.status] ?? 'warn';
        const stateText = s.error || badge.label;
        // URL is reference info, not the primary anchor — mono and faint under the name.
        const url = s.url ? `<div class="dash-server-host text-truncate" title="${escapeHtml(s.url)}">${escapeHtml(s.url)}</div>` : '';
        // Prefer the vendor SVG logo; fall back to the Bootstrap icon when
        // the server type is unknown (defensive — should never happen for
        // configured servers).
        const logo = _vendorLogo(s.type, 18) ||
            `<i class="bi ${_MEDIA_SERVER_TYPE_ICONS[s.type] || 'bi-hdd-network'}" aria-hidden="true"></i>`;
        const failed = dotClass === 'bad';
        return `
            <div class="dash-server${failed ? ' is-failed' : ''}">
                <span class="dash-server-logo">${logo}</span>
                <div class="dash-server-text">
                    <div class="dash-server-name text-truncate">${escapeHtml(s.name || typeLabel || 'Server')}</div>
                    ${url}
                </div>
                <span class="dot ${dotClass}" role="img" aria-label="${escapeHtml(stateText)}" title="${escapeHtml(stateText)}"></span>
            </div>
        `;
    }).join('');

    container.innerHTML = `<div class="dash-servers">${rows}</div>`;
}

function _storeLibraries(data) {
    libraries = data.libraries || [];
    libraryListErrors = data.errors || [];
    librariesLoadError = null;
}

async function loadLibraries() {
    try {
        _storeLibraries(await apiGet('/api/libraries'));
        if (document.getElementById('newJobModal')?.classList.contains('show')) {
            _renderJobLibraryList(libraries);
            _updateJobScopeBadge();
        }
        updateMediaServersStatus();
    } catch (error) {
        console.error('Failed to load libraries:', error);
        librariesLoadError = error.message || "The app didn't answer. Check the Logs page.";
        updateMediaServersStatus();
    }
}

// A job's bar, percentage or "12 of 3,000 files" already shows its progress; a backend step message that ends with the
// same numbers ("Checking Plex loudness… 382/124896", "0/1 completed") would say it twice. Only a trailing count that
// equals the job's own is removed, so other status text is left as the backend wrote it.
function _dedupeActivityCount(text, processed, total) {
    const shownProcessed = Number(processed) || 0;
    const shownTotal = Number(total) || 0;
    if (!text || shownTotal <= 0) return text;
    const match = String(text).match(/^(.*?)[\s·—:–-]*(\d[\d,]*)\s*\/\s*(\d[\d,]*)(?:\s+completed)?\s*$/i); // prose-ok: matches backend text
    if (!match) return text;
    if (Number(match[2].replace(/,/g, '')) !== shownProcessed || Number(match[3].replace(/,/g, '')) !== shownTotal) return text;
    return match[1].replace(/[\s…·.:—–-]+$/, '').trim(); // prose-ok: matches backend text
}
window._dedupeActivityCount = _dedupeActivityCount;

// "12 of 3,000 files", under a job's bar; a job waiting for a retry adds "checked". Empty for one file: its percentage
// says it all.
function _queueFilesText(progress, suffix = '') {
    const total = Number(progress?.total_items) || 0;
    return total > 1 ? `${Number(progress.processed_items || 0).toLocaleString()} of ${countNoun(total, 'file')}${suffix}` : '';
}

// What a job is doing or waiting for, without the count that is shown beside it.
function _jobActivity(job) {
    const progress = job.progress || {};
    const text = job.config?.resource_wait?.reason || progress.current_item;
    return _dedupeActivityCount(text, progress.processed_items, progress.total_items) || '';
}

// Pending rows already say "Pending" in the Status column, so the Progress cell shows only a short reason; the
// backend text stays untouched and is carried in the title. Unknown reasons lose just the "Queued: " prefix, or the older dash form.
const _QUEUE_REASON_SHORT = [
    [/^waiting to start\b/i, 'Waiting to start'],
];
function _queueReasonShort(text) {
    const stripped = String(text || '').replace(/^\s*Queued\s*:\s*/i, '').trim();
    const known = _QUEUE_REASON_SHORT.find(([pattern]) => pattern.test(stripped));
    return known ? known[1] : stripped;
}
window._queueReasonShort = _queueReasonShort;

// What a queue row says a job is doing. A pending job's reason is cut to a few words that fit on one line, and
// ``detail`` then holds the whole sentence.
function _queuePhase(job) {
    const progress = job.progress || {};
    const unfinished = ['running', 'pending'].includes(job.status) || job.config?.resource_wait?.reason;
    const text = unfinished ? _jobActivity(job) : '';
    const notStarted = job.status === 'pending' && !Number(progress.processed_items) && !(Number(progress.percent) > 0);
    return text && notStarted ? { text: _queueReasonShort(text), detail: text } : { text, detail: '' };
}

// Every full render of the queue and every live progress event in between write the phase here.
function _fillQueuePhase(el, { text, detail }) {
    el.textContent = text;
    el.classList.toggle('queue-phase-line', !!detail);
    for (const [name, value] of Object.entries({ title: detail, 'aria-label': detail, tabindex: detail && '0' })) {
        if (value) el.setAttribute(name, value);
        else el.removeAttribute(name);
    }
}

// ``{force: true}`` re-renders even while the pointer is over the queue: after the user's own Pause/Resume click has
// landed, the hover guard would otherwise keep the row stale until the pointer moves away.
async function loadJobs(options) {
    const force = !!(options && options.force === true);
    const params = new URLSearchParams({page: jobPage, per_page: jobPerPage});
    if (jobSearch) params.set('q', jobSearch);
    if (jobStatusFilter) params.set('status', jobStatusFilter);
    if (jobServerFilter) params.set('server_id', jobServerFilter);
    if (jobKindFilter) params.set('kind', jobKindFilter);
    if (jobLibraryFilter) {
        const [serverId, libraryId] = JSON.parse(jobLibraryFilter);
        params.set('library_server_id', serverId);
        params.set('library_id', libraryId);
    }
    const query = params.toString();
    // Polls and socket events must not supersede a slower response for the same page.
    // Explicit user actions still fetch fresh state after their mutation completes.
    if (!force && _jobsLoadRequest?.query === query && _jobsLoadRequest.sequence === _jobsLoadSequence) {
        return _jobsLoadRequest.promise;
    }
    const request = {query, force, sequence: ++_jobsLoadSequence, promise: null};
    _jobsLoadRequest = request;
    request.promise = _loadJobsPage(request);
    return request.promise;
}

async function _loadJobsPage(request) {
    const {force, sequence} = request;
    try {
        const data = await apiGet('/api/jobs?' + request.query);
        if (sequence !== _jobsLoadSequence) return;
        jobs = data.jobs || [];
        jobTotal = data.total || 0;
        jobTotalPages = data.pages || 1;
        const chapterWarnings = Number(data.chapter_warning_count);
        const hasChapterWarnings = Number.isInteger(chapterWarnings) && chapterWarnings > 0;
        _chapterWarningCount = hasChapterWarnings ? chapterWarnings : 0;
        renderStatusTabs();
        updateJobFilterOptions(data.filter_options);
        updateJobFilterSummary();
        if (jobPage > jobTotalPages) {
            jobPage = jobTotalPages;
        }
        const wasFirstLoad = !jobsLoadedOnce;
        jobsLoadedOnce = true;
        updateJobQueue(force);
        renderJobPagination();
        renderGlobalPauseResume();

        // Only on the first load: a later poll must not open the ``?job=<id>`` modal again.
        if (wasFirstLoad && typeof _autoOpenModalFromUrl === 'function') {
            _autoOpenModalFromUrl();
        }
    } catch (error) {
        if (sequence !== _jobsLoadSequence) return;
        console.error('Failed to load jobs:', error);
        // A transient failure after a good load keeps the rows already on screen; the next poll retries.
        const tbody = document.getElementById('jobQueue');
        if (tbody && !jobsLoadedOnce && error.status !== 401) {
            tbody.innerHTML = `
                <tr>
                    <td colspan="8" class="text-center text-muted py-4">
                        <i class="bi bi-exclamation-triangle me-2"></i>Couldn't load the job queue. Try again.
                        <button type="button" class="btn btn-sm btn-outline-secondary ms-2" onclick="loadJobs({force: true})">Retry</button>
                    </td>
                </tr>
            `;
        }
    } finally {
        if (_jobsLoadRequest === request) _jobsLoadRequest = null;
    }
}

async function loadSchedules() {
    try {
        const data = await apiGet('/api/schedules');
        schedules = data.schedules || [];
        // Lets the table explain a schedules file that failed to load instead of showing an empty list.
        window._schedulesLoadStatus = data.load_status || { status: 'ok' };
        updateScheduleList();
        if (typeof loadBuiltinJobs === 'function') loadBuiltinJobs();
    } catch (error) {
        console.error('Failed to load schedules:', error);
    }
}

// Check for ?editSchedule=<id> in the URL on page load — when a user
// clicked "Edit" on a scanner from the Triggers tab we want to scroll
// to the schedules table and open the edit modal for that specific
// schedule.  Only does work when the full schedule table is on the
// page (the Automation page); on the Dashboard it redirects to /automation
// so stale links still land in the right place.
function maybeAutoOpenScheduleEdit() {
    try {
        const params = new URLSearchParams(window.location.search);
        const editId = params.get('editSchedule');
        if (!editId) return;

        const scheduleTable = document.getElementById('scheduleList');
        if (!scheduleTable) {
            // Dashboard or any page without the full table — redirect to
            // the Automation page (Schedules tab) and let it handle the edit.
            window.location.replace(
                '/automation?tab=schedules&editSchedule=' + encodeURIComponent(editId) + '#schedules'
            );
            return;
        }

        // Scroll the schedules card into view with a bit of breathing
        // room below the sticky navbar.
        const row = scheduleTable.closest('.card');
        const navbar = document.querySelector('.navbar.sticky-top');
        const navHeight = navbar ? navbar.offsetHeight : 56;
        const target = (row || scheduleTable).getBoundingClientRect().top + window.scrollY - navHeight - 16;
        window.scrollTo({ top: target < 0 ? 0 : target, behavior: scrollBehavior() });

        if (schedules.some(s => s.id === editId)) {
            // Tiny delay so the scroll animation starts before the modal
            // opens — feels smoother than a dead-snap.
            setTimeout(() => showEditScheduleModal(editId), 200);
        } else {
            console.warn('editSchedule=' + editId + ' not found in schedules list');
            showToast('Schedule not found', 'That schedule was deleted or never existed.', 'warning');
        }

        // Clean the query param from the URL so a refresh doesn't re-trigger.
        if (window.history && window.history.replaceState) {
            const url = new URL(window.location.href);
            url.searchParams.delete('editSchedule');
            window.history.replaceState(null, '', url.pathname + url.search + url.hash);
        }
    } catch (e) {
        console.error('maybeAutoOpenScheduleEdit failed:', e);
    }
}


// A count on the Job statistics card opens the job list on just those jobs.
document.addEventListener('click', (event) => {
    const tile = event.target.closest('[data-stat-filter]');
    if (!tile) return;
    clearJobFilters(tile.dataset.statFilter);
    document.getElementById('jobStatusTabs')?.scrollIntoView({ block: 'center' });
});

async function loadJobStats() {
    // Job Statistics card lives only on the dashboard; bail when its
    // elements are absent so SocketIO reconnect from any other page
    // doesn't throw on the first getElementById().textContent assignment.
    if (!document.getElementById('statPending')) {
        return;
    }
    try {
        const stats = await apiGet('/api/jobs/stats');
        document.getElementById('statPending').textContent = stats.pending || 0;
        document.getElementById('statRunning').textContent = stats.running || 0;
        document.getElementById('statCompleted').textContent = stats.completed || 0;
        document.getElementById('statFailed').textContent = stats.failed || 0;
        document.getElementById('statCancelled').textContent = stats.cancelled || 0;
        document.getElementById('statTotal').textContent = stats.total || 0;
        document.querySelectorAll('[data-stat-filter]').forEach((tile) => {
            tile.classList.toggle('is-zero', tile.querySelector('.dash-stat-value').textContent === '0');
        });
        renderJobOutcomeBar(stats);
        _jobStats = stats;
        renderStatusTabs();
    } catch (error) {
        console.error('Failed to load job stats:', error);
    }
}

// 6px segmented bar under the stat tiles: finished outcomes plus whatever is still active.
function renderJobOutcomeBar(stats) {
    const bar = document.getElementById('jobOutcomeBar');
    if (!bar) return;
    const total = Number(stats.total) || 0;
    const segments = [
        ['completed', 'ok', Number(stats.completed) || 0],
        ['failed', 'bad', Number(stats.failed) || 0],
        ['cancelled', 'off', Number(stats.cancelled) || 0],
        ['active', 'run', (Number(stats.running) || 0) + (Number(stats.pending) || 0)],
    ].filter(([, , count]) => count > 0);
    bar.hidden = total === 0 || segments.length === 0;
    bar.innerHTML = segments.map(([label, tone, count]) =>
        `<i class="${tone}" style="flex: ${count} 1 0" title="${count.toLocaleString()} ${label}"></i>`).join('');
    bar.setAttribute('aria-label', 'Job outcomes: ' + segments.map(([label, , count]) => `${count} ${label}`).join(', '));
}

async function loadProcessingState() {
    try {
        const data = await apiGet('/api/processing/state');
        const changed = processingPaused !== !!data.paused;
        processingPaused = !!data.paused;
        renderGlobalPauseResume();
        updateWorkerStatuses(_latestDashboardWorkers);
        // Running Intro & Credits jobs show as held while Pause all is on; the first jobs render may predate this.
        if (changed && jobsLoadedOnce) loadJobs();
    } catch (error) {
        console.error('Failed to load processing state:', error);
    }
}

// The "N webhooks pending" chip in the Job Queue header. Each row shows its own countdown and Start now button.
async function loadPendingWebhooks() {
    const chip = document.getElementById('pendingWebhooksChip');
    const chipText = document.getElementById('pendingWebhooksChipText');
    const quickPill = document.getElementById('quickWebhookPending');
    if (!chip || !chipText) return;

    try {
        const data = await apiGet('/api/webhooks/pending');
        const pending = data.pending || [];
        if (quickPill) {
            quickPill.textContent = pending.length;
            quickPill.hidden = pending.length === 0;
        }
        if (pending.length === 0) {
            chip.classList.add('d-none');
            chip.classList.remove('d-inline-flex');
            return;
        }
        // ``d-inline-flex`` (rather than the default block) keeps the
        // chip aligned with the other right-side header controls (which
        // sit in a flex row already).
        chip.classList.remove('d-none');
        chip.classList.add('d-inline-flex');
        const n = pending.length;
        chipText.textContent = n === 1 ? '1 webhook pending' : `${n} webhooks pending`;
        chip.title = n === 1
            ? 'One webhook is pending. Click to jump to it.'
            : `${n} webhooks are pending. Click to jump to the next one.`;
    } catch (error) {
        // Network blip: hide rather than show a stale count.
        if (quickPill) quickPill.hidden = true;
        chip.classList.add('d-none');
        chip.classList.remove('d-inline-flex');
    }
}

// Click handler for the chip — scroll to the first job row carrying a
// webhook countdown. If the row isn't on the page yet (e.g. the queue
// hasn't loaded), fall back to scrolling to the queue card itself.
document.addEventListener('click', function (e) {
    const chip = e.target.closest && e.target.closest('#pendingWebhooksChip');
    if (!chip) return;
    e.preventDefault();
    const target =
        document.querySelector('[data-webhook-fire-at]')
        || document.querySelector('#jobQueue')
        || document.querySelector('.jobs-table');
    if (target) {
        target.scrollIntoView({ behavior: scrollBehavior(), block: 'center' });
        // Briefly highlight the row so the user's eye lands on it after
        // the scroll. The flash class is removed on transitionend so
        // re-clicks animate cleanly. CSS lives alongside other
        // job-row styles.
        const row = target.closest && target.closest('tr');
        if (row) {
            row.classList.add('queue-row-flash');
            setTimeout(function () { row.classList.remove('queue-row-flash'); }, 1500);
        }
    }
});

// Per-row "Start now": skips the webhook delay.
async function fireWebhookNow(jobId) {
    if (!jobId) return;
    try {
        await apiPost('/api/jobs/' + encodeURIComponent(jobId) + '/fire-webhook-now', {});
        showToast('Started now', 'Skipped the wait. The job is starting.', 'success');
        await Promise.all([loadJobs({force: true}), loadPendingWebhooks()]);
    } catch (error) {
        showFailure('start the job now', error);
    }
}

// Per-row "Retry now": skips the wait before a retry chain's next attempt.
async function retryNowFromRow(jobId) {
    if (!jobId) return;
    try {
        await apiPost('/api/jobs/' + encodeURIComponent(jobId) + '/retry-now', {});
        showToast('Retrying now', 'Skipped the wait before the next retry.', 'success');
        await loadJobs({force: true});
    } catch (error) {
        showFailure('retry the job now', error);
    }
}

// Pause lives in the Workers header because it controls workers. It is always offered, even with nothing queued,
// so a pause can be set before work arrives (webhooks, schedules); Resume replaces it while paused.
function renderGlobalPauseResume() {
    const pauseTitle = 'Pause all processing, including files being worked on. Reducing a worker group lets files in progress finish.';
    const resumeTitle = 'Resume all processing. Pause schedules and job pauses still apply.';
    const pauseBtn = `<button type="button" class="btn dash-btn-sm" onclick="pauseProcessing()" title="${escapeHtml(pauseTitle)}" aria-label="Pause all processing, including current files">
        <i class="bi bi-pause-fill" aria-hidden="true"></i><span>Pause</span>
    </button>`;
    const resumeBtn = `<button type="button" class="btn dash-btn-sm dash-resume" onclick="resumeProcessing()" title="${escapeHtml(resumeTitle)}" aria-label="Resume all processing">
        <i class="bi bi-play-fill" aria-hidden="true"></i><span>Resume</span>
    </button>`;
    const html = processingPaused ? resumeBtn : pauseBtn;
    const el = document.getElementById('globalPauseResumeQueue');
    if (el && el._html !== html) {
        el._html = html;
        _disposeBootstrapTooltips(el);
        el.innerHTML = html;
        _initBootstrapTooltips(el);
    }
    const pill = document.getElementById('workersPausedPill');
    if (pill) pill.hidden = !processingPaused;
}

async function pauseProcessing() {
    try {
        await apiPost('/api/processing/pause');
        processingPaused = true;
        renderGlobalPauseResume();
        await loadJobs();
        showToast('Paused', 'Files in progress are paused too.', 'warning');
        if (window.WorkerGroups) window.WorkerGroups.load();
    } catch (error) {
        showFailure('pause processing', error);
    }
}

async function resumeProcessing() {
    try {
        const result = await apiPost('/api/processing/resume');
        processingPaused = !!result.paused;
        renderGlobalPauseResume();
        await loadJobs();
        showToast('Resumed', processingPaused ? 'A pause schedule is still on. Work starts when it ends.' : 'Jobs paused on their own stay paused.', processingPaused ? 'warning' : 'success');
        if (window.WorkerGroups) window.WorkerGroups.load();
    } catch (error) {
        showFailure('resume processing', error);
    }
}

// Update Functions
function updateSystemStatus(status) {
    let html = '';

    if (status.running_job) {
        html = '<span class="pill run"><span class="dot run live" aria-hidden="true"></span>Processing</span>';
    } else if (status.pending_jobs > 0) {
        html = `<span class="pill"><span class="dot" aria-hidden="true"></span>${countNoun(status.pending_jobs, 'job')} pending</span>`;
    } else {
        html = '<span class="pill"><span class="dot" aria-hidden="true"></span>Idle</span>';
    }

    document.getElementById('systemStatus').innerHTML = html;

    // Timezone + Vulkan warnings live in the bell-icon notification
    // center (see loadNotifications()), not as dashboard banners.
}

// The "Copy diagnostic bundle" buttons of the bell's Vulkan warnings and the Settings Vulkan line.
async function copyVulkanDiagnosticBundle(btn) {
    let bundle;
    try {
        bundle = await apiGet('/api/system/vulkan/debug', { text: true });
    } catch (error) {
        showFailure('load the diagnostic bundle', error);
        return;
    }
    const copied = await copyToClipboard(bundle, 'Diagnostic bundle copied to clipboard.',
        'Open /api/system/vulkan/debug in a new tab and copy it from there.');
    // A second click while the button still says "Copied" would take that as its own label.
    if (!copied || !btn || btn.dataset.copied) return;
    const label = btn.innerHTML;
    btn.dataset.copied = 'true';
    btn.innerHTML = '<i class="bi bi-check2 me-1"></i>Copied to clipboard';
    setTimeout(() => {
        btn.innerHTML = label;
        delete btn.dataset.copied;
    }, 2000);
}

function renderNoWorkersWarning(message) {
    let banner = document.getElementById('noWorkersWarningBanner');
    if (!message) {
        if (banner) banner.classList.add('d-none');
        return;
    }
    if (!banner) {
        // Above the Workers card; a page without it has nowhere to show the warning.
        const workersBlock = document.getElementById('dashboard-workers');
        if (!workersBlock) return;
        const row = document.createElement('div');
        row.id = 'noWorkersWarningRow';
        row.className = 'mb-3';
        row.innerHTML = `<div class="alert alert-warning mb-0 d-flex align-items-center" id="noWorkersWarningBanner">
                <i class="bi bi-exclamation-triangle-fill me-2"></i>
                <span id="noWorkersWarningText"></span>
            </div>`;
        workersBlock.before(row);
        banner = document.getElementById('noWorkersWarningBanner');
    }
    const textEl = document.getElementById('noWorkersWarningText');
    if (textEl) textEl.textContent = message;
    banner.classList.remove('d-none');
}

// Library ids repeat across servers (Plex numbers from "1" on each), so DOM ids carry the server too.
function _libraryDomId(prefix, lib) {
    const server = String(lib.server_id || '').replace(/[^A-Za-z0-9_-]/g, '_');
    return escapeHtml(`${prefix}_${server ? server + '_' : ''}${lib.id}`);
}

function toggleJobFiles(jobId) {
    const detailRow = document.getElementById('job-detail-' + jobId);
    const btn = document.getElementById('job-files-toggle-' + jobId);
    if (!detailRow || !btn) return;
    const isExpanded = !detailRow.classList.contains('d-none');
    detailRow.classList.toggle('d-none');
    detailRow.setAttribute('aria-hidden', isExpanded ? 'true' : 'false');
    if (isExpanded) {
        expandedJobFileRows.delete(jobId);
    } else {
        expandedJobFileRows.add(jobId);
        const job = jobs.find(function (j) { return String(j.id) === String(jobId); });
        if (job) _loadJobFileList(job);
    }
    const icon = btn.querySelector('i');
    if (icon) {
        icon.classList.toggle('bi-chevron-down', isExpanded);
        icon.classList.toggle('bi-chevron-up', !isExpanded);
    }
    btn.setAttribute('aria-expanded', isExpanded ? 'false' : 'true');
}

const PRIORITY_LABELS = {1: 'High', 2: 'Normal', 3: 'Low'};
const PRIORITY_ICONS = {1: 'bi-arrow-up', 2: 'bi-dash', 3: 'bi-arrow-down'};

function _priorityLabelHtml(pri) {
    return `<i class="bi ${PRIORITY_ICONS[pri] || 'bi-dash'}" aria-hidden="true"></i><span>${PRIORITY_LABELS[pri] || 'Normal'}</span>`;
}

// Running and pending jobs get a borderless dropdown (icon + word + caret); finished jobs show plain read-only text.
function renderPriorityCell(job) {
    const pri = job.priority || 2;
    const isActive = job.status === 'running' || job.status === 'pending';
    if (!isActive) {
        return `<span class="priority-readonly priority-${pri}">${_priorityLabelHtml(pri)}</span>`;
    }
    const items = [1, 2, 3].map(function (p) {
        const current = p === pri;
        return `<li><a class="dropdown-item priority-item priority-${p}${current ? ' active' : ''}" href="#" role="menuitemradio" aria-checked="${current}" onclick="setJobPriority('${escapeHtml(job.id)}', ${p}); return false;">${_priorityLabelHtml(p)}${current ? '<i class="bi bi-check2 ms-auto" aria-hidden="true"></i>' : ''}</a></li>`;
    }).join('');
    return `<div class="dropdown d-inline-block">
        <button class="btn priority-btn priority-${pri}" type="button" data-bs-toggle="dropdown" aria-expanded="false" aria-label="Priority: ${PRIORITY_LABELS[pri] || 'Normal'}. Change priority" title="Change priority">${_priorityLabelHtml(pri)}<i class="bi bi-chevron-down caret" aria-hidden="true"></i></button>
        <ul class="dropdown-menu">${items}</ul>
    </div>`;
}

async function setJobPriority(jobId, priority) {
    // Update in-memory array so deferred table rebuilds stay consistent
    const jobObj = jobs.find(function (j) { return j.id === jobId; });
    const oldPriority = jobObj ? jobObj.priority : null;
    if (jobObj) jobObj.priority = priority;

    // Optimistic DOM update for immediate visual feedback
    const row = document.getElementById('job-row-' + jobId);
    if (row) {
        const btn = row.querySelector('.priority-btn');
        if (btn) {
            btn.classList.remove('priority-1', 'priority-2', 'priority-3');
            btn.classList.add('priority-' + priority);
            btn.innerHTML = _priorityLabelHtml(priority) + '<i class="bi bi-chevron-down caret" aria-hidden="true"></i>';
            btn.setAttribute('aria-label', `Priority: ${PRIORITY_LABELS[priority] || 'Normal'}. Change priority`);
        }
    }

    try {
        await apiPost('/api/jobs/' + jobId + '/priority', {priority: priority});
    } catch (err) {
        if (jobObj && oldPriority !== null) jobObj.priority = oldPriority;
        loadJobs();
        showFailure('change the priority', err);
    }
}

// Render a small per-server badge for jobs/schedules tables. Returns an
// empty string when the row has no server attribution (back-compat with
// jobs created before the multi-server transition).
function _serverBadge(item) {
    const stype = (item && (item.server_type || (item.server && item.server.type) || '')).toLowerCase();
    const sname = item && (item.server_name || (item.server && item.server.name) || '');
    if (stype || sname) {
        const palette = { plex: 'bg-warning text-dark', emby: 'bg-success', jellyfin: 'bg-info text-dark' };
        const cls = palette[stype] || 'bg-secondary';
        const label = sname || window.MPGShared.serverTypeName(stype) || 'Server';
        const tooltip = window.MPGShared.serverTypeName(stype);
        // Prepend a tiny vendor logo when we have a known type (12px, fits a badge);
        // colour palette stays as the colour-blind-friendly fallback.
        const logoTag = _vendorLogo(stype, 12);
        const logo = logoTag ? logoTag.replace('margin-right: 4px;', 'margin-right: 3px; vertical-align: -2px;') : '';
        return ` <span class="badge ${cls} ms-1" title="${escapeHtml(tooltip)}">${logo}${escapeHtml(label)}</span>`;
    }
    // Jobs not pinned to a server show what started them instead.
    const t = _triggerSource(item);
    if (!t) return '';
    return ` <span class="badge ${t.cls} ms-1" title="${escapeHtml(t.title)}">${escapeHtml(t.label)}</span>`;
}

// The colour and icon of each ``config.source`` (and of the retired ones old history rows still have). Its name is
// the job's ``source_label`` (jobs/sources.py).
const TRIGGER_SOURCES = {
    radarr:      { cls: 'bg-warning text-dark', icon: 'film' },
    sonarr:      { cls: 'bg-info text-dark', icon: 'tv' },
    sportarr:    { cls: 'bg-info text-dark', icon: 'tv' },
    tdarr:       { cls: 'bg-secondary', icon: 'plug' },
    plex:        { cls: 'bg-warning text-dark', icon: 'play-circle' },
    emby:        { cls: 'bg-success', icon: 'plug' },
    jellyfin:    { cls: 'bg-info text-dark', icon: 'plug' },
    custom:      { cls: 'bg-secondary', icon: 'plug' },
    scheduled:   { cls: 'bg-secondary', icon: 'calendar-event' },
    schedule:    { cls: 'bg-secondary', icon: 'calendar-event' },
    recently_added: { cls: 'bg-secondary', icon: 'clock-history' },
    scheduled_recently_added: { cls: 'bg-secondary', icon: 'calendar-event' },
    manual:      { cls: 'bg-secondary', icon: 'person' },
    inspector:   { cls: 'bg-secondary', icon: 'search' },
    inspector_season: { cls: 'bg-secondary', icon: 'search' },
    reconcile:   { cls: 'bg-secondary', icon: 'arrow-repeat' },
    results_versions: { cls: 'bg-secondary', icon: 'arrow-up-circle' },
    theintrodb_recheck: { cls: 'bg-secondary', icon: 'arrow-repeat' },
    version_rerun: { cls: 'bg-secondary', icon: 'arrow-up-circle' },
    library_health: { cls: 'bg-secondary', icon: 'heart-pulse', title: 'Started by the Library Health check' },
};

// What started a job: badge class, icon, name and tooltip; null when nothing says. A source without a name is shown
// as stored.
function _triggerSource(job) {
    const key = String(job?.config?.source || (job?.parent_schedule_id ? 'schedule' : '')).trim().toLowerCase();
    if (!key) return null;
    const label = job.source_label || key;
    const title = job.source_label ? `Triggered by ${label}` : `Trigger: ${key}`;
    return { cls: 'bg-secondary', icon: 'globe2', title, ...TRIGGER_SOURCES[key], label };
}

// Single source of truth for status chip label + color, shared
// across every UI surface that renders an outcome:
//   * file-outcome cell badges per row       (job_modal.js → renderFileResultsTable)
//   * per-server aggregate badges            (this file → _renderPublishersBlock)
//   * per-server pills inside file rows      (job_modal.js → _renderFileServerPills)
//
// Both ProcessingResult AND PublisherStatus / MultiServerStatus enums
// resolve through this map so that semantically-equivalent statuses
// (e.g. file `skipped_bif_exists` ≡ publisher `skipped_output_exists`)
// always render the same label and color. Equivalences below.
// `footnote` marks a file outcome that no server's results list, so the job's results name it on its own.
const STATUS_META = {
    // Success — file generated this run OR successfully published to a server.
    generated:              { label: 'Generated',     cls: 'bg-success', tip: 'The preview was created.' },
    published:              { label: 'Generated',     cls: 'bg-success', tip: 'The preview was created and sent to this server.' },
    published_pending_chapters: { label: 'Chapters incomplete', cls: 'bg-warning text-dark', tip: 'Previews are ready. Some chapter thumbnails are missing. Open Files for the reason.' },
    published_chapters_failed: { label: 'Chapters failed', cls: 'bg-danger', tip: 'Previews are ready. Chapter thumbnails failed. Open Files for the reason.' },
    // Tiles / sidecar are on disk, but the server hadn't indexed the file at publish
    // time so the per-item registration call (Jellyfin Media Preview Bridge plugin or
    // /Items/{id}/Refresh) was skipped. The retry queue picks this back up — once the
    // server indexes the file, the registration fires and the row promotes to "Generated".
    published_pending_registration: { label: 'Generated (auto-retrying)', cls: 'bg-success', tip: 'Previews are saved, but the server hasn\'t scanned this file yet. The app retries on its own. If the retries run out, the next scheduled scan picks the file up.' },

    // Output already on disk; source unchanged — nothing to redo.
    skipped_bif_exists:     { label: 'Already existed', cls: 'bg-info text-dark', tip: 'The preview was already there, so it wasn\'t made again.' },
    skipped_output_exists:  { label: 'Already existed', cls: 'bg-info text-dark', tip: 'The preview was already there, so it wasn\'t made again.' },
    skipped:                { label: 'Already existed', cls: 'bg-info text-dark', tip: 'The preview was already there, so it wasn\'t made again.' },

    // The server doesn't list the file yet, so there is no item to show the
    // preview on. The retry queue tries again on a slow backoff.
    skipped_not_indexed:    { footnote: true, label: 'Not scanned yet', cls: 'bg-warning text-dark', tip: 'The server hasn\'t scanned this file yet. The app will retry.' },
    not_indexed:            { label: 'Not scanned yet', cls: 'bg-warning text-dark', tip: 'The server hasn\'t scanned this file yet. The app will retry.' },
    // Media server doesn't know about this file at all (path isn't in any
    // of its libraries, OR it just hasn't been picked up by a scan yet).
    // We've nudged a scan and the retry queue will try again.
    skipped_not_in_library: { label: 'Not in library', cls: 'bg-warning text-dark', tip: 'This server doesn\'t have this file yet. The app asked it to scan and will retry. If it never shows up, the file isn\'t in any of the server\'s libraries.' },

    // Hard failures.
    failed:                 { footnote: true, label: 'Failed',        cls: 'bg-danger', tip: 'This file couldn\'t be processed.' },
    partly_failed:          { footnote: true, label: 'Partly failed', cls: 'bg-warning text-dark', tip: 'At least one server has the result and another failed. Open the file for the reason.' },
    no_frames:              { label: 'No frames',     cls: 'bg-danger', tip: 'No frames could be read from this file. It may be damaged.' },

    // No server owns this file path.
    no_media_parts:         { footnote: true, label: 'No server has it', cls: 'bg-light text-dark border', tip: 'None of your servers has a library that contains this path.' },
    no_owners:              { label: 'No server has it', cls: 'bg-light text-dark border', tip: 'None of your servers has a library that contains this path.' },

    // Legacy / pipeline-specific outcomes.
    skipped_file_not_found: { footnote: true, label: 'Not found',     cls: 'bg-warning text-dark', tip: 'The file isn\'t on disk.' },
    skipped_source_gone:    { footnote: true, label: 'Gone from disk', cls: 'bg-secondary', tip: 'Deleted or replaced before this job reached it. Any replacement is processed by its own job.' },
    // No job produces these two; saved job history can still carry them.
    skipped_excluded:       { footnote: true, label: 'Excluded',      cls: 'bg-secondary', tip: 'The path matches an exclude rule.' },
    skipped_invalid_hash:   { footnote: true, label: 'Couldn\'t read file',  cls: 'bg-warning text-dark', tip: 'The app couldn\'t read this file to identify it.' },
    unresolved_plex:        { label: 'Not found in Plex',   cls: 'bg-danger', tip: 'Plex doesn\'t list this file.' },

    // Intro & Credits — file outcomes (markers.outcomes.FileOutcome) and per-server row statuses (ServerStatus).
    // markers_up_to_date / _none / _skipped / _waiting are both, with one label each.
    markers_published:      { label: 'Markers written', cls: 'bg-success', tip: 'At least one server now shows new markers. Open the file for markers that weren\'t found.' },
    markers_written:        { label: 'Markers written', cls: 'bg-success', tip: 'Markers were written to this server' },
    markers_up_to_date:     { label: 'Up to date', cls: 'bg-secondary', tip: 'The server already shows these markers' },
    markers_none:           { label: 'No markers found', cls: 'bg-secondary', tip: 'No source found an intro or credits for this file' },
    markers_no_owners:      { footnote: true, label: 'No server with Intro & Credits on', cls: 'bg-secondary', tip: 'No server with Intro & Credits turned on has this file' },
    markers_skipped:        { label: 'Skipped', cls: 'bg-secondary', tip: 'The server can\'t take markers now (for example a missing plugin), or the file is a trailer or extra.' },
    markers_left_to_job:    { label: 'Left to another job', cls: 'bg-secondary', tip: 'Another job that is paused is working on this file, so this job left it. Run this job again later if the file still needs it.' },
    markers_waiting:        { label: 'Waiting', cls: 'bg-info text-dark', tip: 'The server hasn\'t added the file yet, or can\'t take its markers now. The job tries again later.' },


    // Plex loudness: file outcomes and per-server row statuses (loudness/job.py).
    loudness_written:        { label: 'Loudness written', cls: 'bg-success', tip: 'Loudness was saved to Plex.' },
    loudness_up_to_date:     { label: 'Up to date', cls: 'bg-secondary', tip: 'Plex already has loudness for every audio track, or the file has none' },
    loudness_no_owners:      { footnote: true, label: 'No server with Loudness on', cls: 'bg-secondary', tip: 'No Plex server with Loudness turned on has this file' },
    loudness_not_in_library: { label: 'Not in Plex yet', cls: 'bg-info text-dark', tip: 'Plex had not added this file when it was checked. The job status shows whether another attempt is scheduled.' },
    loudness_waiting:        { label: 'Waiting for Plex', cls: 'bg-info text-dark', tip: 'Plex or the file wasn\'t available. The job status shows whether another attempt is scheduled.' },
    loudness_skipped:        { label: 'Skipped', cls: 'bg-secondary', tip: 'The file is a trailer or extra. Extras aren\'t analysed for loudness.' },
    loudness_left_to_job:    { label: 'Left to another job', cls: 'bg-secondary', tip: 'Another job that is paused is working on this file, so this job left it. Run this job again later if the file still needs it.' },

    // Plex voice activity: file outcomes (voice/job.py).
    voice_written:        { label: 'Voice activity written', cls: 'bg-success', tip: 'Voice activity was saved to Plex.' },
    voice_up_to_date:     { label: 'Up to date', cls: 'bg-secondary', tip: 'Plex already has voice activity for this file, or the file has no audio.' },
    voice_no_owners:      { footnote: true, label: 'No server with Voice activity on', cls: 'bg-secondary', tip: 'No Plex server with Voice activity turned on has this file.' },
    voice_not_in_library: { label: 'Not in Plex yet', cls: 'bg-info text-dark', tip: 'Plex had not added this file when it was checked. The job status shows whether another attempt is scheduled.' },
    voice_waiting:        { label: 'Waiting for Plex', cls: 'bg-info text-dark', tip: 'Plex or the file wasn\'t available. The job status shows whether another attempt is scheduled.' },
    voice_skipped:        { label: 'Skipped', cls: 'bg-secondary', tip: 'The file is a trailer or extra. Extras aren\'t analysed for voice activity.' },
    voice_left_to_job:    { label: 'Left to another job', cls: 'bg-secondary', tip: 'Another job that is paused is working on this file, so this job left it. Run this job again later if the file still needs it.' },
};

// What no picked library means, everywhere a job's or a schedule's libraries are named.
const ALL_LIBRARIES_LABEL = 'All libraries';
// The stored name is only for picked libraries: a schedule with none reads right whatever was saved with it.
function scheduleLibraryLabel(schedule) {
    const picked = schedule.library_ids?.length || schedule.library_id;
    return (picked && schedule.library_name) || ALL_LIBRARIES_LABEL;
}

const JOB_KIND_INTRO_CREDITS = 'intro_credits';
const JOB_KIND_LOUDNESS = 'loudness';
const JOB_KIND_VOICE = 'voice';
// Match web.job_models.is_user_visible_job: retry attempts belong to their visible chain's lifecycle.
function _isUserVisibleJob(job) {
    const cfg = job && job.config || {};
    return !(cfg.is_retry && !cfg.is_retry_chain);
}
// Waiting rows whose server hasn't indexed the file yet (markers.outcomes.NOT_IN_LIBRARY); a "Retry: …" job follows.
const MARKERS_NOT_IN_LIBRARY = 'not_in_library';
const MARKERS_NOT_IN_LIBRARY_LABEL = 'Not in the server\'s library yet. Will retry';
// Server messages that only repeat the pill or the file's reason (markers/pipeline.py); the Files panel lists the rest.
// "Sources don't agree yet" is what rows recorded before 2026-09-24 said when nothing was written.
const MARKERS_ROUTINE_MESSAGE = /^(Up to date|No markers found|Sources don't agree yet|\d+ marker\(s\))$/;

function _isMarkersJob(job) {
    return !!job && job.kind === JOB_KIND_INTRO_CREDITS;
}
window._isMarkersJob = _isMarkersJob;

// Kinds with their own runner (job_kinds.SELF_PAUSED_KINDS): they pause on their own and list their files.
function _hasOwnRunner(job) {
    return !!job && (job.kind === JOB_KIND_INTRO_CREDITS || job.kind === JOB_KIND_LOUDNESS || job.kind === JOB_KIND_VOICE);
}
window._hasOwnRunner = _hasOwnRunner;

// job_kinds.parse_job_kind defaults a missing/unknown kind to previews server-side, so this mirrors that default.
const JOB_KIND_PREVIEWS = 'previews';

// What each job type is called, how it looks and where it is started, for every place that names one, in the order
// they are listed. `force` and `sorted` say which of the dialog's options that type's library job takes. `cpuOnly`
// mirrors job_kinds.CPU_ONLY_KINDS; `noun` is how a message names one of those.
const JOB_KINDS = {
    [JOB_KIND_PREVIEWS]: {
        label: 'Previews', icon: 'bi-film', start: 'Start previews job', defaultPriority: '2',
        endpoint: '/api/jobs', manualEndpoint: '/api/jobs/manual',
    },
    [JOB_KIND_INTRO_CREDITS]: {
        label: 'Intro & Credits', icon: 'bi-skip-forward', start: 'Start Intro & Credits job',
        defaultPriority: '3', endpoint: '/api/markers/jobs', started: 'Started the Intro & Credits job.', force: true,
    },
    [JOB_KIND_LOUDNESS]: {
        label: 'Plex loudness', icon: 'bi-soundwave', start: 'Start loudness job',
        defaultPriority: '3', endpoint: '/api/loudness/jobs', started: 'Started the loudness job.', sorted: true,
        cpuOnly: true, noun: 'loudness',
    },
    [JOB_KIND_VOICE]: {
        label: 'Plex voice activity', icon: 'bi-chat-quote', start: 'Start voice activity job',
        defaultPriority: '3', endpoint: '/api/voice/jobs', started: 'Started the voice activity job.', sorted: true,
        cpuOnly: true, noun: 'voice activity',
    },
};
const JOB_KIND_LABELS = Object.fromEntries(Object.entries(JOB_KINDS).map(([kind, spec]) => [kind, spec.label]));

function _jobKindKey(kind) {
    return JOB_KINDS[kind] ? kind : JOB_KIND_PREVIEWS;
}

function _jobKindSpec(job) {
    return JOB_KINDS[_jobKindKey(job && job.kind)];
}

// The one place every job's kind tag is built: the queue table row and the modal header (job_modal.js) both call it.
function _jobKindBadgeHtml(job) {
    const { label, icon } = _jobKindSpec(job);
    return `<span class="badge text-bg-dark me-1 job-kind-badge"><i class="bi ${icon} me-1" aria-hidden="true"></i>${escapeHtml(label)}</span>`;
}
window._jobKindBadgeHtml = _jobKindBadgeHtml;
window._jobKind = (kind) => ({ key: _jobKindKey(kind), ..._jobKindSpec({ kind }) });

function _queueMetadataHtml(job, title) {
    const primaryId = String(job.server_id || '');
    const seen = new Set(primaryId ? [primaryId] : []);
    const associated = (job.library_scope || []).filter(pair => {
        const id = String(pair.server_id || '');
        if (!id || seen.has(id)) return false;
        seen.add(id); return true;
    });
    const hasOrigin = !!(job.server_name || job.server_type || job.server);
    // A single-server job's server is in the type tile's tooltip; a tag per row only earns its place when servers differ.
    const spansServers = associated.length > 0 || (job.publishers || []).length > 1;
    const primary = hasOrigin && spansServers ? `<span title="Originating server">${_serverBadge(job)}</span>` : '';
    const ownerBadge = pair => _serverBadge({server_name: pair.server_name || pair.server_id, server_type: pair.server_type});
    let owners = '';
    if (associated.length === 1) owners = `<span class="queue-additional-owner" title="Associated library server">${primary ? '+ ' : ''}${ownerBadge(associated[0])}</span>`;
    else if (associated.length > 1) owners = `<details class="queue-owner-details"><summary aria-label="Show associated library servers">${primary ? '+' : ''}${associated.length} servers</summary><div class="queue-owner-list">${associated.map(pair => `<div>${ownerBadge(pair)}</div>`).join('')}</div></details>`;
    const servers = primary || owners ? `<span class="queue-server-group">${primary}${owners}</span>` : '';
    const trigger = _serverBadge({
        config: job.config, parent_schedule_id: job.parent_schedule_id, source_label: job.source_label,
    });
    const source = trigger ? `<span class="queue-trigger-context">${trigger}</span>` : '';
    const failedFiles = job.status === 'failed' ? Number(job.progress?.outcome?.failed) || 0 : 0;
    const failure = failedFiles > 0
        ? `<span class="queue-fail-note">${countNoun(failedFiles, 'file')} failed</span>` : '';
    return _libraryTagHtml(job, title) + servers + source + _jobKindBadgeHtml(job) + failure;
}

// The 30px tile left of a job's title: its type colour, or a red warning once it failed.
function _jobTypeTileHtml(job) {
    const failed = job.status === 'failed';
    const spec = _jobKindSpec(job);
    const icon = failed ? 'bi-exclamation-triangle-fill' : spec.icon;
    const server = job.server_name ? ` · ${job.server_name}` : '';
    const colour = failed ? 'class="tico bad"' : `class="tico" data-kind="${_jobKindKey(job.kind)}"`;
    return `<span ${colour} title="${escapeHtml(spec.label + server)}" aria-hidden="true"><i class="bi ${icon}"></i></span>`;
}

// 'own' = paused on its own (it has handed its job slot back), 'all' = held by Pause all (keeps its slot), '' = neither.
// Pause all doesn't set an Intro & Credits job's own flag, so the global flag is read here; a job paused before a
// restart comes back running + paused without a slot, which reads as 'own' too.
function _markersPauseState(job) {
    if (!['pending', 'running'].includes(job.status)) return '';
    if (job.paused) return 'own';
    return processingPaused ? 'all' : '';
}

// Queue titles from the backend start with "Intro & Credits: " or "Intro & Credits · " (after "Retry: " or "Verify: ");
// the kind badge says it already.
function _markersDisplayName(name) {
    const match = /^((?:Retry|Verify): )?Intro & Credits(?::| ·) (.+)$/.exec(name || '');
    return match ? (match[1] || '') + match[2] : (name || '');
}

// The libraries a job covers (``library_names`` from GET /api/jobs), left of its title; none when the title already
// names the one library.
function _libraryTagHtml(job, title) {
    const names = Array.isArray(job.library_names) ? job.library_names.filter(Boolean) : [];
    if (!names.length || (names.length === 1 && names[0] === title)) return '';
    const label = names.length <= 2 ? names.join(' · ') : `${names.length} libraries`;
    const tip = (names.length === 1 ? 'Library: ' : 'Libraries: ') + names.join(', ');
    return `<span class="badge border text-body-secondary fw-normal job-library-tag" title="${escapeHtml(tip)}">`
        + `<i class="bi bi-collection me-1" aria-hidden="true"></i>${escapeHtml(label)}</span>`;
}

// An Intro & Credits row's files (GET /api/jobs/<id>/file-list), read when the row opens. A finished job's list is
// kept; a running one's is read again at most every JOB_FILE_LIST_REFRESH_MS, since the queue re-renders every few
// seconds.
const _jobFileLists = new Map();
const JOB_FILE_LIST_REFRESH_MS = 15000;

function _markersFilesBlock(job) {
    return `<div id="job-file-list-${escapeHtml(job.id)}" class="job-file-list mb-2">${_markersFilesBody(job)}</div>`;
}

function _markersFilesBody(job) {
    const cached = _jobFileLists.get(String(job.id));
    const cfg = job.config || {};
    const paths = cfg.file_paths_ref ? (cached?.data?.files || []).map(file => file.path)
        : Array.isArray(cfg.webhook_paths) && cfg.webhook_paths.length ? cfg.webhook_paths : Array.isArray(cfg.file_paths) ? cfg.file_paths : [];
    const names = Array.isArray(cfg.webhook_basenames) ? cfg.webhook_basenames : [];
    if (paths.length || names.length) {
        // Match API-resolved media titles by actual path, preserving input order and duplicates.
        const titles = new Map((cached?.data?.files || []).map(file => [file.path, file.title]));
        const total = Number(cfg.file_paths_count) || paths.length || names.length;
        const requested = paths.length ? paths.slice(0, 5).map((path, index) => ({path, name: names[index] || '', title: titles.get(path) || ''})) : names.slice(0, 5).map(name => ({name}));
        return `<h3 class="job-detail-heading">Requested paths <span class="text-body-secondary">${total.toLocaleString()}</span></h3>`
            + _queueFileRows(requested)
            + (total > 5 ? `<p class="queue-files-note">Showing 5 of ${total.toLocaleString()} requested paths.</p>` : '')
            + `<button type="button" class="btn dash-btn-sm queue-files-all" onclick="openJobDetails('${escapeHtml(job.id)}', 'files', 'requested')">View all requested paths<i class="bi bi-arrow-right" aria-hidden="true"></i></button>`;
    }
    if (!cached || !cached.data) return '<div class="queue-state">Loading…</div>';
    if (cached.data.error) return '<div class="queue-state is-error">Couldn\'t load the file list. Try again, or open the logs.</div>';
    return _markersFilesHtml(cached.data, job);
}

// The video files the Inspector opens: the same list as utils.VIDEO_EXTENSIONS.
const _INSPECTABLE_FILE = /\.(avi|flv|m2ts|m4v|mkv|mov|mp4|mpeg|mpg|ts|webm|wmv)$/i;

function _queueFileRows(files) {
    return files.slice(0, 5).map(function (file, index) {
        const path = String(file.path || '');
        const basename = String(file.name || path.split(/[\\/]/).pop() || file.title || 'File');
        const title = String(file.title || '');
        const inspector = _INSPECTABLE_FILE.test(path) && (/^\//.test(path) || /^[a-z]:[\\/]/i.test(path) || /^\\\\/.test(path))
            ? `<a class="ibtn queue-inspector" href="/inspector?path=${escapeHtml(encodeURIComponent(path))}" target="_blank" rel="noopener" title="Open in the Inspector" aria-label="Open in the Inspector: ${escapeHtml(basename)}"><i class="bi bi-eye" aria-hidden="true"></i></a>` : '';
        return `<div class="queue-file-row"><div class="queue-file-text">${path
            ? `<details data-file-index="${index}"><summary>${escapeHtml(basename)}</summary><div class="queue-full-path">${escapeHtml(path)}</div></details>`
            : `<span>${escapeHtml(basename)}</span>`}${title && title !== basename ? `<span class="queue-file-title text-body-secondary">${escapeHtml(title)}</span>` : ''}</div>${inspector}</div>`;
    }).join('');
}

function _markersFilesHtml(data, job) {
    const files = Array.isArray(data.files) ? data.files : [];
    const total = Math.max(Number(data.total) || 0, files.length);
    if (!files.length) {
        return `<div class="queue-state">${job.status === 'pending' ? 'Files will be listed when the job runs.' : 'No files listed yet.'}</div>`;
    }
    return `<h3 class="job-detail-heading">Files <span class="text-body-secondary">${total.toLocaleString()}</span></h3>`
        + _queueFileRows(files)
        + `<button type="button" class="btn dash-btn-sm queue-files-all" onclick="openJobDetails('${escapeHtml(job.id)}', 'files')">View all files and results<i class="bi bi-arrow-right" aria-hidden="true"></i></button>`
        + (total > files.length ? `<p class="queue-files-note">Showing the first ${files.length.toLocaleString()} of ${total.toLocaleString()} files</p>` : '');
}

function _loadJobFileList(job) {
    const id = String(job.id);
    const cached = _jobFileLists.get(id);
    if (cached && cached.loading) return;
    if (cached && cached.status === job.status) {
        // A running job's list grows, and a failed read is tried again: both after the refresh interval.
        const changes = ['pending', 'running'].includes(job.status) || !!(cached.data && cached.data.error);
        if (!changes || Date.now() - cached.at < JOB_FILE_LIST_REFRESH_MS) return;
    }
    _jobFileLists.set(id, Object.assign({}, cached, { loading: true }));
    apiGet(`/api/jobs/${encodeURIComponent(id)}/file-list?limit=5`).then(function (data) {
        _jobFileLists.set(id, { data: data, status: job.status, at: Date.now() });
    }).catch(function (err) {
        // Kept until the refresh interval, so a failing read isn't asked again on every re-render.
        const failed = { files: [], total: 0, error: String((err && err.message) || err) };
        _jobFileLists.set(id, { data: (cached && cached.data) || failed, status: job.status, at: Date.now() });
    }).finally(function () {
        const box = document.getElementById('job-file-list-' + id);
        if (box) {
            const body = _markersFilesBody(job);
            if (box._body !== body) {
                const open = Array.from(box.querySelectorAll('details[open]')).map(el => el.dataset.fileIndex);
                box.innerHTML = body;
                box._body = body;
                open.forEach(index => box.querySelector(`details[data-file-index="${CSS.escape(index)}"]`)?.setAttribute('open', ''));
            }
        }
    });
}

// A webhook's Intro & Credits job is listed directly under the preview job it follows when that job is on this page.
function _orderFollowUps(list) {
    const ids = new Set(list.map(function (j) { return String(j.id); }));
    const leaderOf = function (job) {
        const lead = _hasOwnRunner(job) && job.config ? String(job.config.follows_job_id || '') : '';
        return lead && lead !== String(job.id) && ids.has(lead) ? lead : '';
    };
    const followers = new Map();
    for (const job of list) {
        const lead = leaderOf(job);
        if (lead) {
            if (!followers.has(lead)) followers.set(lead, []);
            followers.get(lead).push(job);
        }
    }
    const ordered = [];
    const placed = new Set();
    const emit = function (job) {
        const id = String(job.id);
        if (placed.has(id)) return;
        placed.add(id);
        ordered.push(job);
        (followers.get(id) || []).forEach(emit);
    };
    list.forEach(function (job) { if (!leaderOf(job)) emit(job); });
    // Followers whose leaders follow each other (never expected) still render.
    list.forEach(emit);
    return ordered;
}
window.STATUS_META = STATUS_META;

function _statusMeta(key) {
    return STATUS_META[key] || { label: key || '?', cls: 'bg-secondary', tip: '' };
}
window._statusMeta = _statusMeta;

// The outcomes no server's results list (file missing on disk, no server has it), shown under the per-server
// breakdown. Rendered live during a run from progress.outcome. Empty string when there's nothing to show.
function _renderJobFileIssues(outcome) {
    if (!outcome || typeof outcome !== 'object') return '';
    const keys = Object.keys(STATUS_META).filter(k => STATUS_META[k].footnote);
    return keys.map(function (k) {
        const n = outcome[k];
        if (!n || n <= 0) return '';
        const meta = _statusMeta(k);
        const tip = meta.tip ? ` title="${escapeHtml(meta.tip)}"` : '';
        const tone = meta.cls.includes('danger') ? 'job-result-error' : meta.cls.includes('warning') ? 'job-result-warning' : 'job-result-muted';
        return `<span class="job-result-item ${tone}"${tip}><span>${escapeHtml(meta.label)}</span> <strong>× ${n.toLocaleString()}</strong></span>`;
    }).filter(Boolean).join(' ');
}

// Intro & Credits "Decided by" counts (progress.marker_sources, markers/source_counts.py): one line per marker type,
// its source groups biggest first. A group names up to two sources ("TheIntroDB + IntroDB + 1 more"); past five
// groups the rest add up under "other", listed in its tooltip.
// Every marker source (marker_types.Source, and carry_over.CARRIED_OVER), for the job results and the Inspector:
// its card name, its name inside a sentence (``article``: a sentence puts "the" before that) and what it is.
const MARKER_SOURCE_INFO = {
    season_audio: { name: 'Season audio', inline: 'season audio', article: true,
        about: 'The theme music heard across the season' },
    season_audio_previous: { name: 'Previous season audio', inline: 'last season\'s audio',
        about: 'The theme music of the season before' },
    chapters: { name: 'Chapters', inline: 'chapters', article: true, about: 'Chapter names inside the file' },
    credits_text: { name: 'Credit text', inline: 'credit text', article: true,
        about: 'On-screen credits read from the video' },
    theintrodb: { name: 'TheIntroDB', inline: 'TheIntroDB', about: 'Online database of intros and credits' },
    introdb: { name: 'IntroDB', inline: 'IntroDB', about: 'Online database of intros' },
    skipdb: { name: 'SkipDB', inline: 'SkipDB', about: 'Online database of intros and credits' },
    server_markers: { name: 'Server markers', inline: 'server markers', article: true,
        about: 'Markers a server made itself' },
    server_markers_imported: { name: 'Imported markers', inline: 'server markers', article: true,
        about: 'Markers a server plugin copied from an online database' },
    user: { name: 'Your times', inline: 'your times', about: 'Times you set by hand' },
    // Not a source that answers: a marker kept from the file this one replaced.
    carried_over: { name: 'Replaced file', inline: 'the file it replaced',
        about: 'Markers kept from the file this one replaced' },
};
const MARKER_SOURCE_TYPE_LABELS = { intro: 'Intro', credits: 'Credits', recap: 'Recap', preview: 'Preview' };
const MARKER_SOURCE_GROUPS_SHOWN = 5;
const MARKER_SOURCES_TIP = 'Files each source decided in this job.';
const MARKER_SOURCES_DETAIL = '<p>A file counts once per marker type, under the sources its marker came from. A marker '
    + 'from a chapter set counts as chapters.</p><p>Markers already on your servers appear only when a source needed '
    + 'them as a second opinion.</p><p>Files that failed or weren\'t checked aren\'t counted.</p>';

function _markerSourceGroupLabel(group) {
    const names = String(group).split('+').map(function (id) { return MARKER_SOURCE_INFO[id]?.inline || id; });
    return names.length > 2 ? `${names[0]} + ${names[1]} + ${names.length - 2} more` : names.join(' + ');
}

function _renderMarkerSources(sources) {
    if (!sources || typeof sources !== 'object') return '';
    const lines = Object.keys(MARKER_SOURCE_TYPE_LABELS).map(function (type) {
        const counts = new Map();
        Object.entries(sources[type] || {}).forEach(function ([group, n]) {
            if (!(n > 0)) return;
            const label = _markerSourceGroupLabel(group);
            counts.set(label, (counts.get(label) || 0) + n);
        });
        if (!counts.size) return '';
        const ranked = Array.from(counts.entries())
            .sort(function (a, b) { return b[1] - a[1] || a[0].localeCompare(b[0]); });
        const shown = ranked.slice(0, MARKER_SOURCE_GROUPS_SHOWN).map(function ([label, n]) {
            return `${escapeHtml(label)} <span class="fw-semibold">${n.toLocaleString()}</span>`;
        });
        const rest = ranked.slice(MARKER_SOURCE_GROUPS_SHOWN);
        if (rest.length) {
            const total = rest.reduce(function (sum, entry) { return sum + entry[1]; }, 0);
            const tip = rest.map(function ([label, n]) { return `${label} ${n}`; }).join(' · ');
            shown.push(`<span title="${escapeHtml(tip)}">other <span class="fw-semibold">${total.toLocaleString()}</span></span>`);
        }
        return `<div class="marker-sources-line"><span class="text-body">${MARKER_SOURCE_TYPE_LABELS[type]}:</span> `
            + `${shown.join(' · ')}</div>`;
    }).filter(Boolean);
    if (!lines.length) return '';
    return `<div class="mt-2 marker-sources"><strong class="me-1">Decided by</strong>`
        + `<button type="button" class="info-icon align-baseline" tabindex="0" data-bs-toggle="tooltip" `
        + `data-bs-placement="top" title="${escapeHtml(MARKER_SOURCES_TIP)}" aria-label="What these counts mean" `
        + `data-explain-title="Decided by" data-explain-html="${escapeHtml(MARKER_SOURCES_DETAIL)}">`
        + `<i class="bi bi-info-circle"></i></button>`
        + `<div class="small text-muted mt-1">${lines.join('')}</div></div>`;
}

// "N files ran on the CPU because the GPU failed" (progress.cpu_fallback_files, JobTracker.cpu_fallback_files):
// files a GPU worker reran on the CPU. Nothing when none did.
function _renderCpuFallbackLine(count) {
    const n = Number(count) || 0;
    if (n <= 0) return '';
    const files = n === 1 ? '1 file ran' : `${n.toLocaleString()} files ran`;
    return `<div class="mt-1 small text-warning-emphasis cpu-fallback-line"><i class="bi bi-arrow-down-circle me-1"></i>`
        + `${files} on the CPU because the GPU failed</div>`;
}

// Job-details note for files that needed a slow decode because their built-in snapshot frames sit further apart than the
// thumbnail interval (progress.slow_path_files / slow_path_interval, JobTracker). Nothing when none did.
function _renderSlowPathNote(job) {
    const progress = (job && job.progress) || {};
    const n = Number(progress.slow_path_files) || 0;
    if (n <= 0) return '';
    const interval = escapeHtml(String(Number(progress.slow_path_interval) || ''));
    const lead = n === 1
        ? '1 file was much slower to process: its built-in snapshot frames are'
        : `${escapeHtml(n.toLocaleString())} files were much slower to process: their built-in snapshot frames are`;
    return `<div class="alert alert-info small mt-2 mb-0 slow-path-note" role="status">${lead} further apart than `
        + `your ${interval}-second thumbnail interval. A longer thumbnail interval lets more files `
        + `take the fast path.</div>`;
}

function _renderPublishersBlock(job, options) {
    // Per-server aggregate (one row per registered server with
    // status counts), NOT per-file. Per-file × per-server attribution
    // lives in the Files panel; rendering it here on jobs with hundreds
    // of files would stack hundreds of rows in the queue. Each entry:
    // {server_id, server_name, server_type, counts: {published: N, failed: M, ...}}.
    const rows = (job && Array.isArray(job.publishers)) ? job.publishers : [];
    // File-level issues (not found on disk, no media parts, …) aren't
    // attributable to a single server, but they belong WITH the per-server
    // breakdown — rendered as a note inside this same block, directly under
    // the server rows, rather than dangling at the bottom of the card.
    const outcome = (job && job.progress && job.progress.outcome) || (job && job.outcome) || null;
    const fileIssues = _renderJobFileIssues(outcome);
    const isMarkers = _isMarkersJob(job);
    const sourcesBlock = isMarkers ? _renderMarkerSources(job.progress && job.progress.marker_sources) : '';
    const cpuLine = _renderCpuFallbackLine(job && job.progress && job.progress.cpu_fallback_files);
    if (!rows.length && !fileIssues && !sourcesBlock && !cpuLine) return '';
    const lines = rows.map(function (entry) {
        const stype = (entry.server_type || '').toLowerCase();
        const logo = _vendorLogo(stype, 18) || '';
        const sname = entry.server_name || window.MPGShared.serverTypeName(stype) || 'Server';
        const counts = (entry && typeof entry.counts === 'object' && entry.counts) ? entry.counts : {};
        const fs = (entry && typeof entry.frame_sources === 'object' && entry.frame_sources) ? entry.frame_sources : null;
        const chapters = !isMarkers && entry.chapter_counts && typeof entry.chapter_counts === 'object'
            ? entry.chapter_counts : null;
        const hasChapters = chapters && Object.values(chapters).some(function (n) { return Number.isInteger(n) && n > 0; });
        // Plex results saved before chapter counts existed; Emby and Jellyfin never record chapters.
        const legacyPreviewUpdates = !isMarkers && stype === 'plex' && !chapters && fs && fs.output_existed > 0
            && Number.isInteger(counts.published) && counts.published > 0 ? counts.published : 0;
        const chapterStatuses = ['published_pending_chapters', 'published_chapters_failed'];
        const badgeSpecs = [];
        if (isMarkers) {
            // Intro & Credits: no frame provenance; per-server marker statuses in a fixed order.
            const order = ['markers_written', 'markers_up_to_date', 'markers_waiting',
                           'markers_skipped', 'markers_none', 'failed'];
            const present = Object.keys(counts).filter(function (k) { return counts[k] > 0; });
            order.concat(present.filter(function (k) { return order.indexOf(k) === -1; }))
                .forEach(function (status) {
                    if (!(counts[status] > 0)) return;
                    const m = _statusMeta(status);
                    badgeSpecs.push({label: m.label, cls: m.cls, count: counts[status], tip: m.tip});
                });
            // A server skipped for one shared reason (plugin missing…) says why on the same badge.
            const skipMessage = entry.messages && entry.messages.markers_skipped;
            if (present.length === 1 && present[0] === 'markers_skipped' && typeof skipMessage === 'string' && skipMessage) {
                badgeSpecs[0].suffix = skipMessage;
            }
        } else if (fs) {
            // Per-server breakdown by frame provenance: each server shows what
            // it actually did — freshly Generated (extracted), Reused (frames
            // cached from another server, no second FFmpeg), or Already
            // Existed (output already on disk).
            [['extracted', 'Generated', 'bg-success', 'Generated for this server.'],
             ['cache_hit', 'Reused', 'bg-info text-dark', 'Reused from another server.'],
             ['output_existed', 'Already existed', 'bg-secondary', 'The preview was already there, so it wasn\'t made again.']]
                .forEach(function (s) {
                    if (fs[s[0]] > 0) badgeSpecs.push({
                        label: hasChapters || legacyPreviewUpdates ? 'Preview ' + s[1].toLowerCase() : s[1],
                        cls: s[2], count: fs[s[0]],
                        tip: (hasChapters || legacyPreviewUpdates) && s[0] === 'output_existed'
                            ? 'Previews already existed and were reused.' : s[3]
                    });
                });
            // Plus attention-worthy statuses NOT captured by frame provenance
            // (failures, pending registration, index issues).
            ['failed', 'published_pending_registration', 'published_pending_chapters', 'published_chapters_failed', 'skipped_not_indexed', 'not_indexed', 'skipped_not_in_library', 'no_owners', 'no_frames']
                .filter(function (k) { return !hasChapters || !chapterStatuses.includes(k); })
                .forEach(function (k) { if (counts[k] > 0) { const m = _statusMeta(k); badgeSpecs.push({label: m.label, cls: m.cls, count: counts[k], tip: m.tip}); } });
        } else {
            // Fallback for jobs recorded before per-server frame_sources existed.
            const statusOrder = ['published', 'published_pending_registration', 'published_pending_chapters', 'published_chapters_failed', 'skipped_output_exists', 'skipped_not_indexed', 'not_indexed', 'skipped_not_in_library', 'skipped', 'no_owners', 'no_frames', 'failed'];
            const seen = new Set();
            statusOrder.filter(function (k) { seen.add(k); return counts[k] > 0; })
                .concat(Object.keys(counts).filter(function (k) { return !seen.has(k) && counts[k] > 0; }))
                .filter(function (k) { return !hasChapters || !chapterStatuses.includes(k); })
                .forEach(function (status) { const m = _statusMeta(status); badgeSpecs.push({label: m.label, cls: m.cls, count: counts[status], tip: m.tip}); });
        }
        if (legacyPreviewUpdates) {
            badgeSpecs.push({
                label: 'Previews updated', cls: 'bg-success', count: legacyPreviewUpdates,
                tip: 'These files were published. Older results don\'t say what changed.'
            });
        }
        if (hasChapters) {
            // Preview counts cannot say whether this job created chapter thumbnails or repaired their references.
            [
                ['updated', 'Chapters updated', 'bg-success', 'Chapter thumbnails were created or fixed for these files.'],
                ['already_existed', 'Chapters already existed', 'bg-secondary', 'Chapter thumbnails were already up to date for these files.'],
                ['ready', 'Chapters ready', 'bg-success', 'Chapter thumbnails are ready. This older result doesn\'t say whether this job changed them.'],
                ['none', 'No chapters', 'bg-secondary', 'These files have no chapters to make thumbnails for.'],
                ['skipped', 'Chapters skipped', 'bg-secondary', 'Chapter thumbnails aren\'t supported for these files (for example a version split into several files, or Dolby Vision without an HDR base layer), or Plex shows another version\'s chapter thumbnails for the title. Open Files for the reason.'],
                ['waiting', 'Chapters waiting for Plex', 'bg-warning text-dark', 'Plex hasn\'t indexed the source or analysed its chapters yet. Open Files for the reason.'],
                ['incomplete', 'Chapters incomplete', 'bg-warning text-dark', 'Older results don\'t say whether these are waiting or failed. Open Files for each reason.'],
                ['failed', 'Chapters failed', 'bg-danger', 'Chapter thumbnails failed. Open Files for the reason.']
            ].forEach(function (s) {
                if (Number.isInteger(chapters[s[0]]) && chapters[s[0]] > 0) {
                    badgeSpecs.push({label: s[1], cls: s[2], count: chapters[s[0]], tip: s[3],
                        filter: ['failed', 'waiting', 'skipped'].includes(s[0]) ? 'chapters_' + s[0] : ''});
                }
            });
        }
        if (!badgeSpecs.length) return '';
        const badges = badgeSpecs.map(function (b) {
            const tip = b.tip ? ` title="${escapeHtml(b.tip)}"` : '';
            const suffix = b.suffix ? ` · ${escapeHtml(b.suffix)}` : '';
            const tone = b.cls.includes('danger') ? 'job-result-error' : b.cls.includes('warning') ? 'job-result-warning'
                : b.cls.includes('success') ? 'job-result-ok' : b.cls.includes('bg-info') ? 'job-result-info' : '';
            const content = `<span>${escapeHtml(b.label)}${suffix}</span> <strong>× ${b.count}</strong>`;
            if (b.filter && options && options.filterLinks) {
                return `<button type="button" class="job-result-item job-result-link ${tone}"${tip} onclick="openFilesWithOutcome('${b.filter}')">${content}</button>`;
            }
            return `<div class="job-result-item ${tone}"${tip}>${content}</div>`;
        }).join(' ');
        return `<section class="job-server-results"><h4 class="job-detail-heading">${logo}${escapeHtml(sname)}</h4><div class="job-result-list">${badges}</div></section>`;
    }).filter(Boolean).join('');
    if (!lines && !fileIssues && !sourcesBlock && !cpuLine) return '';
    const cfg = (job && job.config) || {};
    const totalRuns = (cfg.retry_attempt || 0) + 1;
    const scope = cfg.is_retry_chain
        ? `<p class="small text-muted mb-2">Counts include all ${countNoun(totalRuns, 'attempt')}.</p>` : '';
    const header = '<h3 class="job-detail-heading">Results so far</h3>' + scope;
    const servers = lines ? `<div class="job-server-grid">${lines}</div>` : '';
    const issues = fileIssues
        ? `<section class="job-file-issues"><h4 class="job-detail-heading">File issues</h4><div class="job-result-list">${fileIssues}</div></section>` : '';
    return `<div class="job-results">${header}${servers}${issues}${cpuLine}${sourcesBlock}</div>`;
}

// The templates the retry ⓘ shows: the text every retry shares, then one paragraph for each type of server with
// files still waiting (``waiting_server_types``, see Job.to_dict). The job's own server_type is the webhook's sender,
// which needn't be the server that is waiting.
function _pickRetryInfoTpl(job) {
    const byType = { plex: 'infoRetryPlexTpl', emby: 'infoRetryEmbyTpl', jellyfin: 'infoRetryJellyfinTpl' };
    const waiting = (job && job.waiting_server_types) || [];
    return ['infoRetryChainTpl', ...waiting.filter((type) => byType[type]).map((type) => byType[type])].join(' ');
}

// Why an Intro & Credits, loudness or voice activity retry chain retries. The preview info templates
// (_pickRetryInfoTpl) explain preview files, so these job types get one line of their own instead.
function _ownRunnerRetryTip(job) {
    if (job.kind === JOB_KIND_LOUDNESS) return 'Checks loudness again when Plex or the file is available.';
    if (job.kind === JOB_KIND_VOICE) return 'Checks voice activity again when Plex or the file is available.';
    return 'Checks these files again. A server hadn\'t added them to its library yet.';
}

// Retry chip rendered next to the title on retry-chain rows. Shows
// ONLY while the chain is actually in flight — any other status
// (completed / failed / cancelled / paused) falls through the
// ``activelyRetrying`` guard and renders nothing. Critical invariant:
// is_retry / max_retries / retry_attempt config flags survive on the
// Job after termination, so gating on those alone would leave the
// chip stuck on a green-Completed row.
//
// Word choice: "Retry N/M" reads as what's actually happening from
// the user's perspective. The internal vocabulary (trickplay
// registration / per-item Refresh API) is a Jellyfin/Emby
// implementation detail surfaced via the tooltip if they hover.
function _renderRetryChip(job) {
    const cfg = job.config || {};
    if (!cfg.is_retry_chain) return '';
    const max = typeof cfg.max_retries === 'number' ? cfg.max_retries : 0;
    if (max <= 0) return '';
    const status = (job.status || '').toLowerCase();
    // A pending chain row always has a retry coming, with or without a countdown (Retry now clears it).
    const activelyRetrying = status === 'running' || status === 'pending';
    if (!activelyRetrying) return '';
    const attempt = typeof cfg.retry_attempt === 'number' ? cfg.retry_attempt : 0;
    if (_hasOwnRunner(job)) {
        return ' <span class="badge bg-warning text-dark ms-1 markers-chain-retry-chip" '
            + 'title="' + escapeHtml(_ownRunnerRetryTip(job)) + '">'
            + '<i class="bi bi-arrow-clockwise me-1"></i>Retry ' + attempt + '/' + max + '</span>';
    }
    // Trailing info-icon opens the shared #globalInfoModal with the
    // full retry-chain explanation (what's happening, why the wait,
    // backoff schedule, when it gives up). The text lives in
    // ``_shared_info_templates.html``; ``_pickRetryInfoTpl`` picks the parts.
    return ' <span class="badge bg-warning text-dark ms-1 d-inline-flex align-items-center" '
        + 'title="Retrying. Click the info icon for details.">'
        + '<i class="bi bi-arrow-clockwise me-1"></i>Retry ' + attempt + '/' + max
        + ' <button type="button" class="info-icon btn btn-link p-0 ms-1 align-baseline text-dark"'
        + ' data-bs-toggle="tooltip" data-bs-placement="top"'
        + ' data-explain-template="' + _pickRetryInfoTpl(job) + '"'
        + ' data-explain-title="Why this is retrying"'
        + ' title="Why this is retrying"'
        + ' aria-label="Why this is retrying">'
        + '<i class="bi bi-info-circle"></i></button>'
        + '</span>';
}

// "Retry: …" Intro & Credits jobs from before retries ran in their job's own row re-check files a server hadn't added
// to its library yet. They are ordinary jobs, so the chip stays after they finish. A retry chain's row has the chain
// chip (_renderRetryChip) instead.
function _renderMarkersRetryChip(job) {
    if (job.config && job.config.is_retry_chain) return '';
    const attempt = job.config && Number(job.config.retry_attempt);
    if (!attempt || attempt < 1) return '';
    return ' <span class="badge bg-warning text-dark markers-retry-chip" '
        + 'title="Checks these files again. A server hadn\'t added them to its library yet.">'
        + '<i class="bi bi-arrow-clockwise me-1"></i>Retry ' + attempt + '</span>';
}

function _markersPauseNote(state, job) {
    if (state === 'own' && job?.config?.pause_reasons?.includes('schedule')) return 'Paused by its job schedule. The next scheduled start ends the pause. Other pauses still apply.';
    if (state === 'own') return 'This job is paused. Resume it to continue. A pause schedule or Pause all can still hold it.';
    if (state === 'all') return 'Held by Pause all. It continues when you resume.';
    return '';
}

// Each job owns its pause independently from the global controls.
function _markersPauseButton(job) {
    if (!['pending', 'running'].includes(job.status)) return '';
    if (job.config && job.config.is_retry_chain
        && ['scheduled', 'queued_for_slot', 'running'].includes(job.config.last_outcome)) return '';
    const jid = escapeHtml(job.id);
    if (job.paused) {
        return `<button class="ibtn ok" onclick="resumeJob('${jid}')" title="Resume this job" aria-label="Resume job">
                    <i class="bi bi-play-fill"></i>
                </button>`;
    }
    return `<button class="ibtn" onclick="pauseJob('${jid}')" title="Pause this job" aria-label="Pause job">
                    <i class="bi bi-pause-fill"></i>
                </button>`;
}

let _jobQueueUpdatePending = false;

// Rows ticked for bulk actions: queued and running ones can be cancelled, finished ones deleted. Survives
// re-renders; pruned when a job disappears.
const selectedJobIds = new Set();
const _FINISHED_STATUSES = new Set(['completed', 'failed', 'cancelled']);

function _isSelectableJob(job) {
    return job.status === 'pending' || job.status === 'running' || _FINISHED_STATUSES.has(job.status);
}

function _visibleSelectableJobIds() {
    return jobs.filter(_isSelectableJob).map((job) => String(job.id));
}

function _selectedByKind() {
    const status = new Map(jobs.map((job) => [String(job.id), job.status]));
    const ids = Array.from(selectedJobIds);
    return {
        active: ids.filter((id) => !_FINISHED_STATUSES.has(status.get(id))),
        finished: ids.filter((id) => _FINISHED_STATUSES.has(status.get(id))),
    };
}

function _pruneJobSelection() {
    const selectable = new Set(_visibleSelectableJobIds());
    for (const id of Array.from(selectedJobIds)) {
        if (!selectable.has(id)) selectedJobIds.delete(id);
    }
}

// With rows ticked, the toolbar swaps the "clear all finished" dropdown for actions on just those rows.
function _syncJobSelectionControls() {
    const selectable = _visibleSelectableJobIds();
    const count = selectedJobIds.size;
    const { active, finished } = _selectedByKind();
    const bar = document.getElementById('selectionBar');
    if (bar) {
        bar.classList.toggle('d-none', count === 0);
        document.getElementById('selectionCount').textContent = `${count.toLocaleString()} selected`;
        document.getElementById('cancelSelectedButtonText').textContent = `Cancel (${active.length.toLocaleString()})`;
        document.getElementById('deleteSelectedButtonText').textContent = `Delete finished (${finished.length.toLocaleString()})`;
        document.getElementById('cancelSelectedButton').disabled = active.length === 0;
        document.getElementById('deleteSelectedButton').disabled = finished.length === 0;
    }
    const clearDropdown = document.getElementById('clearJobsDropdown');
    if (clearDropdown) clearDropdown.classList.toggle('d-none', count > 0);
    const selectAll = document.getElementById('selectAllQueued');
    if (selectAll) {
        selectAll.disabled = selectable.length === 0;
        selectAll.checked = selectable.length > 0 && count === selectable.length;
        selectAll.indeterminate = count > 0 && count < selectable.length;
    }
}

function toggleJobSelected(jobId, checked) {
    if (checked) selectedJobIds.add(String(jobId));
    else selectedJobIds.delete(String(jobId));
    _syncJobSelectionControls();
}

document.addEventListener('change', (event) => {
    const cb = event.target.closest && event.target.closest('.job-select-cb');
    if (cb) toggleJobSelected(cb.dataset.jobId, cb.checked);
});

function toggleAllJobsSelected(checked) {
    selectedJobIds.clear();
    document.querySelectorAll('#jobQueue .job-select-cb').forEach((cb) => {
        cb.checked = checked;
        if (checked) selectedJobIds.add(String(cb.dataset.jobId));
    });
    _syncJobSelectionControls();
}

function clearJobSelection() {
    toggleAllJobsSelected(false);
}

async function cancelSelectedJobs() {
    const ids = _selectedByKind().active;
    if (ids.length === 0) return;
    const noun = ids.length === 1 ? 'job' : 'jobs';
    if (!await appConfirm(`Cancel ${countNoun(ids.length, 'job')}? Running jobs stop now, and a job waiting to retry is cancelled with its retry.`, { title: 'Cancel jobs', confirmText: `Cancel ${noun}`, cancelText: `Keep ${noun}` })) return;

    try {
        const result = await apiPost('/api/jobs/cancel-bulk', { job_ids: ids });
        ids.forEach((id) => selectedJobIds.delete(id));
        await loadJobs({ force: true });
        loadJobStats();
        const skipped = (result.skipped || []).length;
        showToast('Jobs cancelled', `Cancelled ${countNoun(result.cancelled.length, 'job')}${skipped ? `. ${skipped} couldn't be cancelled (already finished or removed).` : '.'}`, skipped ? 'warning' : 'info');
    } catch (error) {
        showFailure('cancel the jobs', error);
    }
}

async function deleteSelectedFinishedJobs() {
    const ids = _selectedByKind().finished;
    if (ids.length === 0) return;
    const noun = ids.length === 1 ? 'finished job' : 'finished jobs';
    if (!await appConfirm(`Delete ${countNoun(ids.length, 'finished job')} from the history? Their logs and results are removed too.`, { title: 'Delete finished jobs', confirmText: `Delete ${noun}`, cancelText: 'Keep' })) return;

    try {
        const result = await apiPost('/api/jobs/clear', { job_ids: ids });
        ids.forEach((id) => selectedJobIds.delete(id));
        await loadJobs({ force: true });
        loadJobStats();
        const skipped = (result.skipped || []).length;
        showToast('Jobs deleted', `Deleted ${countNoun(result.cleared, 'job')}${skipped ? `. ${skipped} couldn't be deleted (still running or retrying).` : '.'}`, skipped ? 'warning' : 'info');
    } catch (error) {
        showFailure('delete the jobs', error);
    }
}

function updateJobQueue(force) {
    const tbody = document.getElementById('jobQueue');
    // The Job Queue table only exists on the dashboard. SocketIO connect/job
    // events fire on every page, so bail when the target DOM is absent —
    // otherwise reconnect from /settings or /servers crashes with
    // "Cannot set properties of null (setting 'innerHTML')".
    if (!tbody) {
        return;
    }

    // Defer rebuild while a priority dropdown is open to avoid destroying it
    if (tbody.querySelector('.dropdown-menu.show')) {
        _jobQueueUpdatePending = true;
        return;
    }
    // Defer while the user is hovering inside the table — a wholesale
    // tbody.innerHTML rebuild mid-hover destroys the button under the
    // cursor and the click never lands. Symptom from the field: the
    // red Cancel-job X "flashes red" on hover but never actually fires
    // the cancel because the row gets re-rendered between mousedown
    // and mouseup. The :hover check is a Bootstrap pattern (CSS
    // pseudo-class is queryable via :is(...:hover) on tbody.matches);
    // we use a `querySelector(':hover')` that walks any descendant
    // currently hovered. Safe because we'll rebuild on the next tick.
    if (force !== true && (tbody.matches(':hover') || tbody.querySelector(':hover'))) {
        _jobQueueUpdatePending = true;
        _pruneJobSelection();
        _syncJobSelectionControls();
        return;
    }
    _jobQueueUpdatePending = false;
    _pruneJobSelection();
    _syncJobSelectionControls();

    if (jobs.length === 0) {
        if (jobTotal === 0) {
            tbody.innerHTML = `
                <tr>
                    <td colspan="8" class="queue-empty">
                        <i class="bi bi-inbox" aria-hidden="true"></i>
                        <div class="queue-empty-title">${jobFiltersActive() ? 'No jobs match these filters.' : 'Nothing pending'}</div>
                        <div class="queue-empty-sub">${jobFiltersActive() ? 'Change a filter or use Clear filters to see other jobs.' : 'Start a job, or open the All tab to see past jobs.'}</div>
                        ${jobFiltersActive() ? '' : '<button type="button" class="btn btn-primary dash-btn-primary queue-empty-action" onclick="showNewJobModal()"><i class="bi bi-play-fill me-2" aria-hidden="true"></i>Start new job</button>'}
                    </td>
                </tr>
            `;
        } else {
            tbody.innerHTML = `
                <tr>
                    <td colspan="8" class="text-center text-muted py-4">
                        No jobs on this page. Go back a page.
                    </td>
                </tr>
            `;
        }
        _syncElapsedTimer();
        return;
    }

    let html = '';

    const activeJobIds = new Set(jobs.map((job) => String(job.id)));
    for (const expandedId of Array.from(expandedJobFileRows)) {
        if (!activeJobIds.has(expandedId)) {
            expandedJobFileRows.delete(expandedId);
        }
    }

    for (const job of _orderFollowUps(jobs)) {
        const isMarkers = _isMarkersJob(job);
        const ownRunner = _hasOwnRunner(job);
        const markersPause = _markersPauseState(job);
        const statusBadge = getStatusBadge(
            job.status, job.paused || markersPause === 'all', job.error, job.progress && job.progress.outcome,
            _markersPauseNote(markersPause, job), true,
        );
        const progress = (Number(job.progress?.percent) || 0).toFixed(1);
        const created = formatRelativeTime(job.created_at);
        let actionButtons = '';

        // Per-row countdown flags. Computed once and reused for both
        // the action-button group below AND the progress cell further
        // down so the two stay consistent (button visible IFF
        // countdown is visible).
        const _scheduledAtPre = job.config && job.config.scheduled_at;
        const _retryEtaPre = job.progress && job.progress.retry_eta;
        const _inWorkerRetryWaitPre = ['pending', 'running'].includes(job.status)
            && !!_retryEtaPre && new Date(_retryEtaPre).getTime() > Date.now() - 1500;
        const _isRetryRowPre = !!(job.config && (job.config.is_retry || job.config.is_retry_chain));
        const isWaitingRetryRow =
            (job.status === 'pending' && _isRetryRowPre && _scheduledAtPre) || _inWorkerRetryWaitPre;
        const isActiveRetryChain = !!job.config?.is_retry_chain && ['pending', 'running'].includes(job.status);
        const webhookFireAt = job.config && job.config.webhook_fire_at;
        const isWaitingWebhookRow =
            job.status === 'pending'
            && !isWaitingRetryRow
            && !!webhookFireAt
            && new Date(webhookFireAt).getTime() > Date.now() - 1500;

        if (job.status === 'running' || job.status === 'pending') {
            // The two "skip the wait" buttons differ: Start now cancels a webhook's delay and dispatches the job, Retry now
            // cuts short a retry chain's backoff.
            const fireWebhookBtn = isWaitingWebhookRow
                ? `<button class="ibtn warn" onclick="fireWebhookNow('${escapeHtml(job.id)}')" title="Skip the wait and start this job now" aria-label="Start now">
                    <i class="bi bi-lightning-fill"></i>
                </button>`
                : '';
            // Retry now drives retry chains (preview and Intro & Credits); a "Retry: …" Intro & Credits or loudness
            // job just waits out its delay.
            const retryNowBtn = isWaitingRetryRow && (!ownRunner || !!(job.config && job.config.is_retry_chain))
                ? `<button class="ibtn warn" onclick="retryNowFromRow('${escapeHtml(job.id)}')" title="Skip the wait and retry now" aria-label="Retry now">
                    <i class="bi bi-arrow-clockwise"></i>
                </button>`
                : '';
            actionButtons = `<div class="rowact" role="group" aria-label="Job actions">
                <button class="ibtn" onclick="showLogsModal('${escapeHtml(job.id)}')" title="View logs" aria-label="View logs">
                    <i class="bi bi-file-text"></i>
                </button>
                ${fireWebhookBtn}${retryNowBtn}${_markersPauseButton(job)}
                <button class="ibtn danger" onclick="cancelJob('${escapeHtml(job.id)}')" title="Cancel" aria-label="Cancel job">
                    <i class="bi bi-x-lg"></i>
                </button>
            </div>`;
        } else {
            actionButtons = `<div class="rowact" role="group" aria-label="Job actions">
                <button class="ibtn" onclick="showLogsModal('${escapeHtml(job.id)}')" title="View logs" aria-label="View logs">
                    <i class="bi bi-file-text"></i>
                </button>
                <button class="ibtn" onclick="reprocessJob('${escapeHtml(job.id)}')" title="Re-run" aria-label="Re-run job">
                    <i class="bi bi-arrow-repeat"></i>
                </button>
                <button class="ibtn danger" onclick="deleteJob('${escapeHtml(job.id)}')" title="Delete" aria-label="Delete job">
                    <i class="bi bi-trash"></i>
                </button>
            </div>`;
        }

        const isFilesExpanded = expandedJobFileRows.has(String(job.id));
        const filesToggleBtn = `<button type="button" class="exp job-details-toggle" id="job-files-toggle-${escapeHtml(job.id)}"
                        onclick="toggleJobFiles('${escapeHtml(job.id)}')" aria-expanded="${isFilesExpanded ? 'true' : 'false'}" aria-controls="job-detail-${escapeHtml(job.id)}" title="Job details" aria-label="Job details">
                   <span class="visually-hidden">Job details</span><i class="bi ${isFilesExpanded ? 'bi-chevron-up' : 'bi-chevron-down'}"></i>
                 </button>`;
        const retryLabel = _renderRetryChip(job) || (isMarkers ? _renderMarkersRetryChip(job) : '');
        const priorityCell = renderPriorityCell(job);
        const scheduledAt = job.config && job.config.scheduled_at;
        // Two paths land in retry-wait: pending jobs awaiting their first
        // dispatch (scheduled_at on config) and running jobs whose worker
        // is sleeping out the backoff before the first item (retry_eta on
        // progress). Without the second branch, the queue row falls back
        // to the normal progress bar at 0% and the percent jumps as the
        // worker pool emits stale completed/total updates over the top.
        const retryEta = job.progress && job.progress.retry_eta;
        const inWorkerRetryWait = !!retryEta && new Date(retryEta).getTime() > Date.now() - 1500;
        const countdownTarget = inWorkerRetryWait ? retryEta : scheduledAt;
        // ``isWaitingRetryRow`` / ``isWaitingWebhookRow`` were computed
        // earlier (alongside the action-button group) so the same row
        // ALWAYS shows matching button + progress-cell state. Don't
        // recompute here — a divergent value would let the Fire-now /
        // Retry-now button appear without the corresponding countdown
        // (or vice versa).
        let progressCell;
        let countingDown = false;
        if (isWaitingWebhookRow) {
            const remaining = Math.max(0, Math.ceil((new Date(webhookFireAt).getTime() - Date.now()) / 1000));
            const label = remaining > 0 ? `Starting in ${remaining} s` : 'Starting…';
            progressCell = `<span class="text-warning small" data-webhook-fire-at="${escapeHtml(webhookFireAt)}"><i class="bi bi-hourglass-split me-1"></i>${label}</span>`;
        } else if (isWaitingRetryRow) {
            const remaining = Math.max(0, Math.ceil((new Date(countdownTarget).getTime() - Date.now()) / 1000));
            const { wait: waitWord, done: doneWord, why } = _countdownWords(job);
            countingDown = remaining > 0;
            const label = remaining > 0 ? `${waitWord} ${_formatCountdown(remaining)}` : doneWord;
            progressCell = `<span class="text-warning small queue-countdown" tabindex="0" data-bs-toggle="tooltip" title="${escapeHtml(why)}" data-scheduled-at="${escapeHtml(countdownTarget)}" data-countdown-label="${waitWord}" data-countdown-done="${doneWord}"><i class="bi bi-hourglass-split me-1"></i>${label}</span>`;
        } else if (isActiveRetryChain) {
            const checked = `<span class="queue-phase text-body-secondary" data-queue-checked>${_queueFilesText(job.progress, ' checked')}</span>`;
            const chapterRetry = (job.publishers || []).some(publisher => Number(publisher.retryable_counts?.published_chapters_failed) > 0);
            const retryLabel = job.paused || markersPause ? 'Retry paused'
                : job.status === 'running' ? 'Retry in progress' : 'Waiting to retry';
            progressCell = `<span class="small text-warning">${retryLabel}${chapterRetry ? ' · Chapter thumbnails' : ''}</span>${checked}`;
        } else {
            // Bar colour per status comes from queue.css via [data-status].
            const processed = Number(job.progress.processed_items) || 0;
            const total = Number(job.progress.total_items) || 0;
            const hasProgress = total > 0 || Number(progress) > 0;
            progressCell = job.status === 'pending' && !processed && Number(progress) === 0
                ? `<span class="small text-body-secondary">Pending${total ? ` · ${countNoun(total, 'file')}` : ''}</span>`
                : hasProgress
                ? `<div class="mini"><div class="progress queue-progress" data-status="${escapeHtml(job.status)}"${markersPause ? ' data-held="true"' : ''}><div class="progress-bar" role="progressbar" aria-label="Job progress" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${progress}" style="transform: scaleX(${Math.min(100, Math.max(0, Number(progress))) / 100})"></div></div><span class="mini-pct" data-queue-percent>${progress}%</span></div>
                    <div class="queue-items" data-queue-items>${_queueFilesText(job.progress)}</div>`
                : `<span class="small text-body-secondary">${job.status === 'pending' ? 'Pending' : job.status === 'running' ? 'Starting…' : 'No progress recorded'}</span>`;

        }
        const followsId = ownRunner && job.config && job.config.follows_job_id
            && jobs.some(function (j) { return String(j.id) === String(job.config.follows_job_id); })
            ? String(job.config.follows_job_id)
            : '';
        const followTip = `Follows job ${followsId.substring(0, 8)}`;
        const rowTitle = isMarkers ? _markersDisplayName(job.library_name) : (job.kind === JOB_KIND_LOUDNESS || job.kind === JOB_KIND_VOICE)
            ? (job.library_name || '').replace(/^((?:Retry|Verify): )?Plex (?:loudness|voice activity)(?::| ·) (.+)$/, '$1$2') : (job.library_name || '');
        const nameHtml = (followsId
            ? `<i class="bi bi-arrow-return-right job-follow-arrow" tabindex="0" data-bs-toggle="tooltip" title="${escapeHtml(followTip)}" aria-label="${escapeHtml(followTip)}"></i>` : '')
            + `<span class="queue-job-title">${escapeHtml(rowTitle) || ALL_LIBRARIES_LABEL}</span>`;
        const wait = job.config?.resource_wait;
        const phase = _queuePhase(job);
        if (phase.detail && !isWaitingRetryRow && !isWaitingWebhookRow && !isActiveRetryChain) progressCell = '';
        const phaseEl = document.createElement('span');
        phaseEl.className = 'queue-phase text-body-secondary';
        // The countdown's tooltip says what it waits for.
        if (!countingDown) _fillQueuePhase(phaseEl, phase);
        html += `
            <tr id="job-row-${escapeHtml(job.id)}" class="job-row${followsId ? ' job-row-follow-up' : ''}${isFilesExpanded ? ' open' : ''}">
                <td class="queue-select" data-label="Select">${_isSelectableJob(job) ? `<input type="checkbox" class="form-check-input job-select-cb" aria-label="Select job ${escapeHtml(job.id.substring(0, 8))}" data-job-id="${escapeHtml(job.id)}" onclick="event.stopPropagation()"${selectedJobIds.has(String(job.id)) ? ' checked' : ''}>` : ''}</td>
                <td class="queue-id" data-label="ID"><code class="jid" title="${escapeHtml(job.id)}">${escapeHtml(job.id.substring(0, 8))}</code></td>
                <td class="queue-job" data-label="Job">
                    <div class="queue-job-main">${filesToggleBtn}${_jobTypeTileHtml(job)}<div class="queue-job-copy"><div class="queue-title-line">${nameHtml}</div>
                    <div class="queue-metadata">${_queueMetadataHtml(job, rowTitle)}</div></div></div>
                </td>
                <td class="queue-status" data-label="Status">${statusBadge}${retryLabel}</td>
                <td class="queue-priority" data-label="Priority">${priorityCell}</td>
                <td class="queue-progress-cell" data-label="Progress">${progressCell}${phaseEl.outerHTML}</td>
                <td class="queue-created text-body-secondary" data-label="Created"><time datetime="${escapeHtml(job.created_at)}" title="${escapeHtml(formatDate(job.created_at))}">${created}</time></td>
                <td class="queue-actions" data-label="Actions">${actionButtons}</td>
            </tr>`;
        const detailActions = `<div class="job-detail-actions"><button class="btn dash-btn-sm" onclick="openJobDetails('${escapeHtml(job.id)}')"><i class="bi bi-file-text" aria-hidden="true"></i>Open logs and files</button></div>`;
        const filesBlock = `<section class="job-detail-files">${_markersFilesBlock(job)}</section>`;
        const publishersBlock = _renderPublishersBlock(job);
        const activityText = _jobActivity(job);
        const started = job.started_at ? `<span>Started <b>${escapeHtml(formatDate(job.started_at))}</b>${job.status === 'running' ? ` · Job elapsed <b data-elapsed-since="${escapeHtml(job.started_at)}">${formatElapsed(job.started_at)}</b>` : ''}${job.completed_at ? ` · Finished <b>${escapeHtml(formatDate(job.completed_at))}</b>` : ''}</span>` : '';
        const nextEligible = wait?.next_eligible ? `<p class="small mb-0">Next eligible: ${escapeHtml(formatDate(wait.next_eligible))}</p>` : '';
        const activity = activityText || started
            ? `<section class="job-current-activity"><h3 class="job-detail-heading">${['running', 'pending'].includes(job.status) ? 'Current activity' : 'Last activity'}</h3><p class="mb-1 queue-full-path">${escapeHtml(activityText)}</p>${nextEligible}${started ? `<div class="small text-body-secondary">${started}</div>` : ''}${detailActions}</section>` : `<section class="job-current-activity">${detailActions}</section>`;
        const error = job.error ? `<section class="job-detail-error"><h3 class="job-detail-heading text-danger-emphasis"><i class="bi bi-exclamation-triangle me-1"></i>Error</h3><p class="mb-0 queue-full-path">${escapeHtml(job.error)}</p></section>` : '';
        html += `<tr id="job-detail-${escapeHtml(job.id)}" class="${isFilesExpanded ? '' : 'd-none'} job-files-detail" aria-hidden="${isFilesExpanded ? 'false' : 'true'}">
            <td colspan="8" class="job-expanded-cell"><div class="job-expanded-content">
                <div class="queue-detail-grid">
                    <div class="queue-detail-summary">${error}${activity}<div class="queue-results" id="queue-publishers-${escapeHtml(job.id)}">${publishersBlock}</div></div>
                    ${filesBlock}
                </div>
            </div></td></tr>`;

    }

    const openPaths = Array.from(tbody.querySelectorAll('details[data-file-index][open]')).map(el => ({
        row: el.closest('tr').id, index: el.dataset.fileIndex,
    }));
    const openOwners = Array.from(tbody.querySelectorAll('.queue-owner-details[open]')).map(el => el.closest('tr').id);
    const focusedOwnerRow = tbody.contains(document.activeElement) && document.activeElement.matches('.queue-owner-details > summary')
        ? document.activeElement.closest('tr').id : null;
    _disposeBootstrapTooltips(tbody);
    tbody.innerHTML = html;
    openPaths.forEach(({row, index}) => document.getElementById(row)?.querySelector(`details[data-file-index="${CSS.escape(index)}"]`)?.setAttribute('open', ''));
    openOwners.forEach(row => document.getElementById(row)?.querySelector('.queue-owner-details')?.setAttribute('open', ''));
    if (focusedOwnerRow) document.getElementById(focusedOwnerRow)?.querySelector('.queue-owner-details > summary')?.focus({preventScroll: true});
    jobs.forEach(function (job) {
        if (expandedJobFileRows.has(String(job.id)) && document.getElementById('job-file-list-' + job.id)) _loadJobFileList(job);
    });

    // Status badges and ⓘs (the Retry chip's) get their tooltips; ⓘs also get the app-wide ⓘ rule.
    _initBootstrapTooltips(tbody);

    _syncElapsedTimer();
}

function renderJobPagination() {
    const footer = document.getElementById('jobPaginationFooter');
    const info = document.getElementById('jobPaginationInfo');
    const controls = document.getElementById('jobPaginationControls');
    const perPageSelect = document.getElementById('jobPerPageSelect');

    if (!footer) return;

    if (jobTotal === 0) {
        footer.classList.add('d-none');
        return;
    }
    footer.classList.remove('d-none');

    perPageSelect.value = String(jobPerPage);

    const start = (jobPage - 1) * jobPerPage + 1;
    const end = Math.min(jobPage * jobPerPage, jobTotal);
    info.textContent = `Showing ${start.toLocaleString()} to ${end.toLocaleString()} of ${jobTotal.toLocaleString()}`;

    renderPager(controls, jobPage, jobTotalPages, goToJobPage);
}

// Page links for a list: previous, a window of five pages with the first and last, next.
function renderPager(controls, page, totalPages, onPage) {
    const item = (target, html, {label = '', current = false, disabled = false} = {}) =>
        `<li class="page-item${current ? ' active' : ''}${disabled ? ' disabled' : ''}">`
        + `<button type="button" class="page-link" data-page="${target}"${label ? ` aria-label="${label}"` : ''}`
        + `${current ? ' aria-current="page"' : ''}${disabled ? ' disabled' : ''}>${html}</button></li>`;
    const gap = '<li class="page-item disabled"><span class="page-link">&hellip;</span></li>';

    const maxVisible = 5;
    let rangeStart = Math.max(1, page - Math.floor(maxVisible / 2));
    const rangeEnd = Math.min(totalPages, rangeStart + maxVisible - 1);
    rangeStart = Math.max(1, Math.min(rangeStart, rangeEnd - maxVisible + 1));

    let html = item(page - 1, '&lsaquo;', {label: 'Previous', disabled: page <= 1});
    if (rangeStart > 1) html += item(1, '1') + (rangeStart > 2 ? gap : '');
    for (let p = rangeStart; p <= rangeEnd; p++) html += item(p, String(p), {current: p === page});
    if (rangeEnd < totalPages) html += (rangeEnd < totalPages - 1 ? gap : '') + item(totalPages, String(totalPages));
    html += item(page + 1, '&rsaquo;', {label: 'Next', disabled: page >= totalPages});

    controls.onclick = (event) => {
        const button = event.target.closest('button[data-page]');
        if (button) onPage(Number(button.dataset.page));
    };
    // A list that reloads on a timer must not drop the focused page button.
    if (controls._renderedHtml === html && controls.firstChild) return;
    controls._renderedHtml = html;
    controls.innerHTML = html;
}

function goToJobPage(page) {
    if (page < 1 || page > jobTotalPages) return;
    jobPage = page;
    loadJobs();
}

function changeJobPerPage(value) {
    jobPerPage = parseInt(value, 10) || 50;
    jobPage = 1;
    localStorage.setItem('jobPerPage', String(jobPerPage));
    loadJobs();
}

function updateJobProgress(jobId, progress, publishers) {
    const job = jobs.find(item => String(item.id) === String(jobId));
    // A job that isn't listed gets its progress from /api/jobs when it is.
    if (!job) return;
    job.progress = Object.assign({}, job.progress, progress || {});
    if (publishers !== undefined) job.publishers = publishers;
    const row = document.getElementById('job-row-' + jobId);
    if (!row) return;
    // Countdown owners keep their own clock, rather than a progress event overwriting the wait label.
    const waiting = row.querySelector('[data-scheduled-at], [data-webhook-fire-at]');
    const pct = Number(job.progress.percent) || 0;
    if (!waiting) {
        const bar = row.querySelector('.queue-progress .progress-bar');
        if (bar) {
            bar.style.transform = `scaleX(${Math.min(100, Math.max(0, pct)) / 100})`;
            bar.setAttribute('aria-valuenow', pct.toFixed(1));
        }
        const label = row.querySelector('[data-queue-percent]');
        if (label) label.textContent = pct.toFixed(1) + '%';
        const count = row.querySelector('[data-queue-items]');
        if (count) count.textContent = _queueFilesText(job.progress);
        const checked = row.querySelector('[data-queue-checked]');
        if (checked) checked.textContent = _queueFilesText(job.progress, ' checked');
        const phase = row.querySelector('.queue-phase:not([data-queue-checked])');
        if (phase) _fillQueuePhase(phase, _queuePhase(job));
    }
    const detail = document.getElementById('job-detail-' + jobId);
    const activity = detail?.querySelector('.job-current-activity p');
    if (activity) activity.textContent = _jobActivity(job);
    const results = document.getElementById('queue-publishers-' + jobId);
    if (results) {
        const html = _renderPublishersBlock(job);
        if (results._renderedHtml !== html) {
            _disposeBootstrapTooltips(results);
            results.innerHTML = html;
            results._renderedHtml = html;
            _initBootstrapTooltips(results);
        }
    }
}

// Worker Status Functions

// Keep worker nodes keyed while groups and task progress refresh independently.
// Native filename disclosures retain their open state across progress events.
let _latestDashboardWorkers = [];
window.addEventListener('worker-groups-updated', function () {
    if (_latestDashboardWorkers.length) updateWorkerStatuses(_latestDashboardWorkers);
});

function renderWorkersOccupancy(workers) {
    const count = document.getElementById('workersHeaderCount');
    const meter = document.getElementById('workersOccupancyMeter');
    const total = workers.length;
    const busy = workers.filter(w => w.status === 'processing');
    const paused = busy.filter(w => processingPaused || w.paused).length;
    if (count) {
        count.textContent = total === 0 ? 'No workers' : `${busy.length} / ${total} busy${paused ? ` · ${paused} paused` : ''}`;
    }
    if (meter) {
        meter.innerHTML = workers.map(w => {
            const isBusy = w.status === 'processing';
            return `<i class="${isBusy ? (processingPaused || w.paused ? 'paused' : 'on') : ''}"></i>`;
        }).join('');
    }
    renderGlobalPauseResume();
}

function updateWorkerStatuses(workers) {
    const container = document.getElementById('workerStatusContainer');
    // Bail when the dashboard's worker container isn't on the current page
    // — otherwise SocketIO reconnect from /settings et al. crashes here.
    if (!container) {
        return;
    }
    _latestDashboardWorkers = workers || [];
    window.WorkerGroups?.setWorkerActivity(_latestDashboardWorkers);

    if (!workers || workers.length === 0) {
        container.querySelectorAll('[data-worker-key]').forEach(node => node.remove());
        renderWorkersOccupancy([]);
        return;
    }

    // Workers panel header: one pill per worker (filled = busy) and "N / M busy" beside it.
    renderWorkersOccupancy(workers);

    // Surface GPU→CPU fallback transitions as a warning toast (once per switch).
    for (const w of workers) {
        const prev = _fallbackStateByWorker.get(w.worker_id) || false;
        const now = !!w.fallback_active;
        if (now && !prev) {
            const title = w.fallback_title || w.current_title || 'this file';
            const reason = w.fallback_reason || "The GPU couldn't process this file.";
            showToast(
                'Switched to CPU',
                `${w.worker_name} switched to the CPU for "${title}": ${reason}`,
                'warning'
            );
        }
        _fallbackStateByWorker.set(w.worker_id, now);
    }

    let fallback = container.querySelector('[data-worker-fallback]');
    if (!fallback) {
        fallback = document.createElement('div');
        fallback.className = 'worker-group-workers';
        fallback.dataset.workerFallback = '';
        container.appendChild(fallback);
    }

    const anyOnNode = workers.some(w => !!w.node);
    const seenKeys = new Set();
    for (const worker of workers) {
        const key = `${worker.worker_type}_${worker.worker_id}`;
        seenKeys.add(key);
        const host = window.WorkerGroups?.getDashboardWorkerHost(worker.group_id, worker.group_name, worker.member_id) || fallback;
        let col = container.querySelector(`[data-worker-key="${CSS.escape(key)}"]`);
        if (!col) {
            // First sighting of this slot — stamp the static DOM shape
            // once. From here on we only mutate text/class on existing
            // nodes, so there's no flicker.
            col = document.createElement('div');
            col.className = 'worker-slot';
            col.dataset.workerKey = key;
            col.innerHTML = `
                <article class="card workers-panel-card wk" data-card data-status="idle">
                    <div class="card-body">
                        <div class="worker-card-heading wk-top"><span data-name-wrap class="kind"><span class="node-chip" data-node-chip hidden></span><i class="bi" data-icon aria-hidden="true"></i><strong data-name></strong></span><span class="worker-id wk-n" data-worker-id></span><span class="pill warn" data-status-badge hidden></span></div>
                        <span class="pill warn d-none" data-fallback-badge><i class="bi bi-arrow-down-circle" aria-hidden="true"></i>On CPU</span>
                        <div class="small text-warning d-none" data-fallback-note><i class="bi bi-exclamation-triangle me-1"></i><span data-fallback-reason></span></div>
                        <div class="wk-idle-note" data-idle-note>Waiting for work</div>
                        <div class="worker-current-job" data-current-job>
                            <details class="worker-file wk-title" data-file><summary data-title></summary><div class="queue-full-path" data-file-path></div></details>
                            <div class="worker-card-context wk-meta"><span class="worker-job-type task" data-kind-chip><i class="bi" data-kind-icon aria-hidden="true"></i><span data-worker-kind></span></span><button type="button" class="worker-job-link jobref" data-worker-job></button><button type="button" class="worker-job-logs" data-worker-logs hidden><i class="bi bi-file-text" aria-hidden="true"></i>Logs</button></div>
                        </div>
                        <div class="progress" data-progress-wrap><div class="progress-bar" data-progress></div></div>
                        <div class="worker-card-metrics" data-metrics><span data-percent></span><span class="d-none" data-chapter-stage></span><span class="worker-speed"><span class="text-body-secondary">Speed </span><strong data-speed></strong></span><span class="worker-eta"><span class="text-body-secondary">ETA </span><strong data-eta></strong></span></div>
                    </div>
                </article>`;
            const jobLink = col.querySelector('[data-worker-job]');
            jobLink.addEventListener('click', function () {
                if (jobLink.dataset.jobId) openJobDetails(jobLink.dataset.jobId);
            });
            const logsButton = col.querySelector('[data-worker-logs]');
            logsButton.addEventListener('click', function () {
                if (logsButton.dataset.jobId) openJobDetails(logsButton.dataset.jobId, 'logs');
            });
        }
        if (col.parentElement !== host) host.appendChild(col);
        if (!col.querySelector('[data-icon]').classList.contains('me-2')) {
            // Cosmetic: slightly tighter icon spacing.
            col.querySelector('[data-icon]').classList.add('me-2');
        }
        _patchWorkerCard(col, worker, anyOnNode);
    }

    // Drop the cards of workers that are gone (a job ending, a pool resize).
    for (const col of container.querySelectorAll('[data-worker-key]')) {
        if (!seenKeys.has(col.dataset.workerKey)) {
            col.remove();
        }
    }
}

// One name and colour per node state for every page that shows one (Nodes, Workers, the dashboard): red gets no
// work (its Setup Health has a Must fix), amber still works in part, grey isn't checked yet or is switched off.
// ``short`` is the "0 now" chip's text, the same words the server gives a member with no workers; ``causes`` the
// ones for an offline node that answered (restarting, asking to wait), which has nothing to fix, for a worker node
// ahead of this app, where this app is the one to update, and for a node that is updating.
window.NODE_STATES = Object.freeze({
    ready: { tone: 'ok', label: 'Ready', short: '' },
    update_needed: { tone: 'bad', label: 'Update needed', short: 'node needs an update', causes: { app_behind: 'app needs an update', updating: 'node updating' } },
    access_problem: { tone: 'bad', label: 'Access problem', short: 'fix media access first' },
    gpu_lost: { tone: 'warn', label: 'GPU lost', short: 'GPU lost' },
    no_ffmpeg: { tone: 'bad', label: 'FFmpeg missing', short: 'FFmpeg missing on node' },
    duplicate: { tone: 'bad', label: 'Added twice', short: 'node added twice' },
    temp_problem: { tone: 'bad', label: 'Temp folder problem', short: "node's temp folder can't be used" },
    offline: { tone: 'bad', label: 'Offline', short: 'node offline', causes: { restarting: 'node restarting', rate_limited: 'node asks to wait' } },
    key_refused: { tone: 'bad', label: 'Key refused', short: 'key refused' },
    connecting: { tone: 'off', label: 'Connecting…', short: 'connecting to node' },
    disabled: { tone: 'off', label: 'Paused', short: 'node paused' },
});

function _patchWorkerCard(col, worker, anyOnNode = false) {
    const fallbackActive = !!worker.fallback_active;
    const isProcessing = worker.status === 'processing';
    const paused = isProcessing && (processingPaused || worker.paused);
    const card = col.querySelector('[data-card]');
    const icon = col.querySelector('[data-icon]');
    const nameEl = col.querySelector('[data-name]');
    const fallbackBadge = col.querySelector('[data-fallback-badge]');
    const fallbackNote = col.querySelector('[data-fallback-note]');
    const fallbackReason = col.querySelector('[data-fallback-reason]');
    const statusEl = col.querySelector('[data-status-badge]');
    const titleEl = col.querySelector('[data-title]');
    const progressWrap = col.querySelector('[data-progress-wrap]');
    const progress = col.querySelector('[data-progress]');
    const metrics = col.querySelector('[data-metrics]');
    const percent = col.querySelector('[data-percent]');
    const speed = col.querySelector('[data-speed]');
    const eta = col.querySelector('[data-eta]');
    const chapterStage = col.querySelector('[data-chapter-stage]');
    const chapterProgress = isProcessing ? worker.chapter_progress : null;
    // Older running workers only report a phase, so keep their activity indeterminate.
    const isChapterWork = isProcessing && (!!chapterProgress || /^Chapter thumbnails for /i.test(worker.current_phase || ''));
    const loudnessStream = isProcessing && /^Loudness\s+(\d+)\/(\d+)$/i.exec((worker.current_phase || '').trim());
    const isLoudnessWork = isProcessing && (worker.job_kind === 'loudness' || !!loudnessStream);
    const isVoiceWork = isProcessing && worker.job_kind === 'voice';

    // Attribute on the card itself so the .workers-panel-card[data-status]
    // CSS rule can flip the row's accent without re-rendering anything.
    if (card.getAttribute('data-status') !== worker.status) {
        card.setAttribute('data-status', worker.status);
    }
    progressWrap.hidden = !isProcessing;
    metrics.hidden = !isProcessing;
    card.dataset.paused = String(!!paused);
    const workerId = col.querySelector('[data-worker-id]');
    workerId.textContent = `#${worker.slot_number}`;
    workerId.setAttribute('aria-label', `Worker ${worker.slot_number}`);
    workerId.title = `Worker ${worker.slot_number}`;
    const kind = col.querySelector('[data-worker-kind]');
    kind.textContent = isProcessing && worker.job_kind ? (JOB_KIND_LABELS[worker.job_kind] || worker.job_kind) : '';
    kind.parentElement.hidden = !kind.textContent;
    const kindKey = _jobKindKey(worker.job_kind);
    col.querySelector('[data-kind-icon]').className = 'bi ' + JOB_KINDS[kindKey].icon;
    col.querySelector('[data-kind-chip]').dataset.kind = kindKey;
    col.querySelector('[data-idle-note]').hidden = isProcessing;
    card.classList.toggle('busy', isProcessing);
    card.classList.toggle('idle', !isProcessing);
    col.querySelector('[data-current-job]').hidden = !isProcessing;
    const jobLink = col.querySelector('[data-worker-job]');
    jobLink.hidden = !isProcessing || !worker.job_id;
    jobLink.dataset.jobId = isProcessing ? worker.job_id || '' : '';
    jobLink.innerHTML = worker.job_id
        ? `<i class="bi bi-box-arrow-up-right" aria-hidden="true"></i>${escapeHtml(String(worker.job_id).substring(0, 8))}` : '';
    jobLink.title = worker.job_id ? 'Open job ' + worker.job_id : '';
    jobLink.setAttribute('aria-label', worker.job_id ? 'Open job ' + worker.job_id : 'Job details');
    const logsButton = col.querySelector('[data-worker-logs]');
    logsButton.hidden = jobLink.hidden;
    logsButton.dataset.jobId = jobLink.dataset.jobId;
    logsButton.title = 'Job logs';
    logsButton.setAttribute('aria-label', worker.job_id ? 'View logs for job ' + worker.job_id : 'View job logs');
    const file = col.querySelector('[data-file]');
    file.hidden = !isProcessing;
    const fullPath = worker.current_file || worker.current_title || '';
    const path = col.querySelector('[data-file-path]');
    if (path.textContent !== fullPath) path.textContent = fullPath;

    // Card border (warning ring on fallback)
    card.classList.toggle('border-warning', fallbackActive);

    // Icon (gpu-card vs cpu, fallback flips to cpu)
    const iconClass = (fallbackActive || isChapterWork || isLoudnessWork || isVoiceWork)
        ? 'bi-cpu'
        : (worker.worker_type === 'GPU' ? 'bi-gpu-card' : 'bi-cpu');
    if (!icon.classList.contains(iconClass)) {
        icon.className = `bi me-2 ${iconClass}`;
    }

    // The group header names the hardware, so the card says only what kind of worker it is; the full name is the tooltip.
    const kindName = worker.worker_type === 'GPU' ? 'GPU worker' : 'CPU worker';
    if (nameEl.textContent !== kindName) {
        nameEl.textContent = kindName;
    }
    nameEl.title = worker.worker_name || '';
    // A worker on a node shows the node's name in front, as every other place that names its device does. Once any
    // worker runs on a node, this app's own say "Main" so the two can be told apart; with none, no chip at all.
    const nodeChip = col.querySelector('[data-node-chip]');
    const nodeName = worker.node ? worker.node.name || worker.node.id || '' : '';
    const chipText = nodeName || (!worker.node && anyOnNode ? 'Main' : '');
    if (nodeChip.textContent !== chipText) nodeChip.textContent = chipText;
    nodeChip.hidden = !chipText;
    nodeChip.title = nodeName ? `Runs on node ${nodeName}` : chipText ? "Runs on this app's machine" : '';

    // Fallback badge + note
    fallbackBadge.classList.toggle('d-none', !fallbackActive);
    if (fallbackActive) {
        fallbackBadge.title = worker.fallback_reason || "The GPU couldn't process this file.";
    }
    const showFallbackNote = fallbackActive && !!worker.fallback_reason;
    fallbackNote.classList.toggle('d-none', !showFallbackNote);
    if (showFallbackNote && fallbackReason.textContent !== worker.fallback_reason) {
        fallbackReason.textContent = worker.fallback_reason;
        fallbackNote.title = worker.fallback_reason;
    }

    // Status badge: only the exceptional states get a pill; busy and idle show through the card style.
    // A node that stopped answering outranks pause and retirement: it is why the card's file is not progressing.
    const nodeDown = !!worker.node && !!worker.node_state && !['ready', 'gpu_lost'].includes(worker.node_state);
    const nodeState = window.NODE_STATES[worker.node_state];
    const nodeStateText = String(nodeState ? nodeState.label : worker.node_state);
    // "Node offline", "Node FFmpeg missing": only a capitalised word is lowered, never a name like FFmpeg or GPU.
    const nodeStatus = /^[A-Z][a-z]/.test(nodeStateText) ? nodeStateText[0].toLowerCase() + nodeStateText.slice(1) : nodeStateText;
    // An offline node that answered ("node restarting", "node asks to wait") isn't called offline, nor is a node
    // ahead of this app said to need the update ("app needs an update").
    const nodeCause = nodeState?.causes?.[worker.node_cause];
    const nodeText = nodeCause ? nodeCause[0].toUpperCase() + nodeCause.slice(1) : `Node ${nodeStatus}`;
    // A job paused by hand still runs its current file (#452): only a frozen FFmpeg is "Paused".
    const finishing = isProcessing && (worker.retiring || worker.job_paused);
    const workerStatus = nodeDown ? nodeText : paused ? (worker.retiring ? 'Paused, then stops' : 'Paused') : finishing ? 'Finishing current file' : isProcessing ? 'Processing' : 'Idle';
    if (statusEl.textContent !== workerStatus) {
        statusEl.textContent = workerStatus;
    }
    const nodeBad = nodeDown && nodeState?.tone === 'bad';
    statusEl.classList.toggle('bad', nodeBad);
    statusEl.classList.toggle('warn', !nodeBad);
    statusEl.hidden = !(nodeDown || paused || finishing);
    card.classList.toggle('worker-long-status', finishing);

    const title = isProcessing ? worker.current_title || worker.current_file || 'Processing…' : '';
    if (titleEl.textContent !== title) titleEl.textContent = title;
    titleEl.title = title;

    const ffmpegStarted = !!worker.ffmpeg_started;
    const chapterTotal = Math.max(0, Number(chapterProgress?.total) || 0);
    const chapterProcessed = Math.min(chapterTotal, Math.max(0, Number(chapterProgress?.processed) || 0));
    const chapterDeterminate = chapterTotal > 0 && !['preparing', 'waiting'].includes(chapterProgress?.stage);
    const progressPercent = isChapterWork
        ? (chapterTotal ? chapterProcessed / chapterTotal * 100 : 0)
        : (isProcessing ? (worker.progress_percent || 0) : 0);
    // Between two steps of a file no FFmpeg runs, and the bar stays where the file is.
    const indeterminate = isChapterWork ? !chapterDeterminate : isProcessing && !(progressPercent > 0) && (!ffmpegStarted || isLoudnessWork || isVoiceWork);
    const desiredWidth = indeterminate ? '35%' : (isProcessing ? `${progressPercent.toFixed(1)}%` : '0%');
    if (progress.style.width !== desiredWidth) {
        progress.style.width = desiredWidth;
    }
    progress.classList.toggle('bg-warning', fallbackActive);
    progress.classList.toggle('progress-bar-striped', indeterminate);
    progress.classList.toggle('progress-bar-animated', indeterminate && !paused);
    progress.classList.toggle('worker-indeterminate', indeterminate);
    progress.style.animationPlayState = paused ? 'paused' : '';
    progressWrap.setAttribute('role', 'progressbar');
    progressWrap.setAttribute('aria-label', isLoudnessWork ? 'Loudness analysis' : isVoiceWork ? 'Voice activity' : isChapterWork ? 'Chapter thumbnails' : JOB_KIND_LABELS[JOB_KIND_PREVIEWS]);
    progressWrap.setAttribute('aria-valuemin', '0');
    progressWrap.setAttribute('aria-valuemax', '100');
    if (indeterminate) progressWrap.removeAttribute('aria-valuenow');
    else progressWrap.setAttribute('aria-valuenow', progressPercent.toFixed(1));

    // Footer — when FFmpeg hasn't started yet, show the live sub-phase
    // string the worker emitted (e.g. "Looking up the file on EmbyTest…",
    // "Reusing cached frames", "Publishing to Plex…") in place of a
    // generic "Working…", so a 30s wait on a slow reverse-lookup
    // actually reads as that, not as a hung worker. Hide speed + ETA
    // chips during this phase — they're meaningless without FFmpeg
    // reporting and would otherwise crowd the phase text.
    //
    // Visual styling:
    // * Resolution / publishing phases — neutral text, default styling.
    //   "Working…" or e.g. "Looking up the file on EmbyTest…".
    // * Reuse phases ("Reusing sibling BIF" / "Reusing cached frames")
    //   — success-coloured + ✓ icon. These are the cases the worker
    //   short-circuits FFmpeg via cache; without distinct styling, a
    //   user watching the row sees a brief phase string flicker by
    //   and assumes "nothing happened" (user-flagged on job
    //   7a9d025b). The green check makes "fast cache hit" obvious.
    const _PHASE_REUSE_RE = /(reusing|reused|already exists|skipped)/i;
    chapterStage.classList.toggle('d-none', !isChapterWork || !chapterProgress);
    if (isChapterWork) {
        const stages = {
            preparing: 'Checking chapters', waiting: 'Waiting for chapter access',
            extracting: 'Generating', registering: 'Registering with Plex',
            complete: 'Ready', failed: 'Failed', skipped: 'Skipped',
        };
        const failures = Math.max(0, Number(chapterProgress?.failed) || 0);
        const stageLabel = stages[chapterProgress?.stage] || 'Processing chapters';
        chapterStage.textContent = `${stageLabel}${failures ? ` · ${failures} failed` : ''}`;
        percent.textContent = chapterDeterminate
            ? `Chapters ${chapterProcessed}/${chapterTotal} · ${progressPercent.toFixed(0)}%`
            : (chapterProgress ? 'Chapter thumbnails' : 'Generating chapter thumbnails');
        percent.title = chapterDeterminate
            ? 'Chapter thumbnails done so far.'
            : 'Working on chapter thumbnails.';
        percent.classList.remove('text-truncate', 'text-success', 'fw-semibold');
        percent.style.flex = '';
        percent.style.minWidth = '';
        speed.parentElement.hidden = true;
        eta.parentElement.hidden = true;
    } else if (isProcessing && !ffmpegStarted) {
        const phaseRaw = (worker.current_phase || '').trim();
        const isReusePhase = phaseRaw && _PHASE_REUSE_RE.test(phaseRaw);
        const phaseLabel = loudnessStream ? `Analysing audio · stream ${loudnessStream[1]}/${loudnessStream[2]}` : phaseRaw || (isLoudnessWork ? 'Analysing audio…' : 'Working…');
        const phaseDisplay = isReusePhase ? `✓ ${phaseLabel}` : phaseLabel;
        if (percent.textContent !== phaseDisplay) percent.textContent = phaseDisplay;
        if (percent.title !== phaseLabel) percent.title = phaseLabel;
        percent.classList.add('text-truncate');
        percent.style.flex = '1 1 auto';
        percent.style.minWidth = '0';
        // Toggle a success colour on the percent label when we're in a
        // reuse phase. Same Bootstrap utility class the Files panel's
        // "Frames reused" badge uses, so colour semantics stay
        // consistent across the UI.
        percent.classList.toggle('text-success', !!isReusePhase);
        percent.classList.toggle('fw-semibold', !!isReusePhase);
        speed.parentElement.hidden = true;
        eta.parentElement.hidden = true;
    } else {
        // An Intro & Credits file has several steps: the running one is named beside the file's percent.
        const stepLabel = isProcessing && worker.job_kind === 'intro_credits' ? (worker.current_phase || '').trim() : '';
        const stepped = !!stepLabel;
        const percentText = stepped ? `${stepLabel} · ${progressPercent.toFixed(0)}%` : `${progressPercent.toFixed(1)}%`;
        const percentTitle = stepped ? percentText : '';
        if (percent.title !== percentTitle) percent.title = percentTitle;
        percent.classList.remove('text-success', 'fw-semibold');
        percent.classList.toggle('text-truncate', stepped);
        percent.style.flex = stepped ? '1 1 auto' : '';
        percent.style.minWidth = stepped ? '0' : '';
        speed.parentElement.hidden = false;
        eta.parentElement.hidden = false;
        if (percent.textContent !== percentText) percent.textContent = percentText;
        // The backend's "0.0x" means not measured yet; showing it reads as a stalled worker.
        const speedKnown = worker.speed && worker.speed !== '0.0x';
        const speedText = paused || !isProcessing || !speedKnown ? '—' : worker.speed;
        if (speed.textContent !== speedText) speed.textContent = speedText;
        const etaText = paused || !isProcessing ? '—' : (worker.eta || '—');
        if (eta.textContent !== etaText) eta.textContent = etaText;
    }
}

async function loadWorkerStatuses() {
    try {
        const data = await apiGet('/api/jobs/workers');
        updateWorkerStatuses(data.workers || []);
    } catch (error) {
        // The cards keep the last state that was read: an unanswered poll says nothing about the workers.
        console.error('Failed to load worker statuses:', error);
    }
}


// Browser Notifications
let notificationsEnabled = false;

async function requestNotificationPermission() {
    if (!('Notification' in window)) return;

    if (Notification.permission === 'granted') {
        notificationsEnabled = true;
    } else if (Notification.permission !== 'denied') {
        const permission = await Notification.requestPermission();
        notificationsEnabled = (permission === 'granted');
    }
}

function showNotification(title, body, type = 'info') {
    if (!notificationsEnabled) return;

    new Notification(title, {
        body: body,
        icon: '/static/images/icon.png',
        tag: 'plex-preview-generator'
    });
}

// Action Functions
function showNewJobModal() {
    document.getElementById('jobLibraryAll').checked = true;
    MediaScanFilters.reset('job');
    const sortByEl = document.getElementById('jobSortBy');
    if (sortByEl) sortByEl.value = 'default';
    // Back to Previews only; the priority is only reset when the last open left it on the Low default.
    const wasOwnRunner = !_jobKindIsPreviews();
    document.querySelectorAll('input[name="jobKind"]').forEach(cb => { cb.checked = cb.id === 'jobKindPreviews'; });
    const markersForce = document.getElementById('jobMarkersForce');
    if (markersForce) markersForce.checked = false;
    _showJobKindControls();
    if (wasOwnRunner) document.getElementById('jobPriority').value = '2';

    // Each library checkbox carries its server id, because Plex numbers libraries from "1" on every server (#244).
    _renderJobLibraryList(libraries);
    _updateJobScopeBadge();
    document.getElementById('jobLibrariesError')?.setAttribute('hidden', '');

    openModal(document.getElementById('newJobModal'));
}

// Start new job (prefix 'job') and the schedule dialog (prefix 'schedule') share the helpers below. Every element id
// and library checkbox class is `<prefix>...`, so one function serves both dialogs.
const _JOB_DIALOG_IDS = {
    job: { modal: 'newJobModal', summary: 'jobSummary' },
    schedule: { modal: 'newScheduleModal', summary: 'scheduleSummary' },
};

function _libraryCheckboxes(prefix, checkedOnly = false) {
    return Array.from(document.querySelectorAll(`.${prefix}-library-checkbox${checkedOnly ? ':checked' : ''}`));
}

function _libraryListErrorsHtml() {
    if (!libraryListErrors.length) return '';
    const lines = libraryListErrors.map((e) =>
        `<div>Couldn't load libraries from <strong>${escapeHtml(e.server_name || e.server_id)}</strong>: ${escapeHtml(e.error)}</div>`).join('');
    return '<div class="text-warning small d-flex align-items-start gap-2 mb-2" data-library-errors>'
        + '<i class="bi bi-exclamation-triangle-fill mt-1"></i>'
        + `<div>${lines}<a href="/servers" class="text-decoration-none">Check the Servers page</a>.</div></div>`;
}

function _renderJobLibraryList(libs, prefix = 'job') {
    const listEl = document.getElementById(`${prefix}LibraryList`);
    if (!listEl) return;

    const captionEl = document.getElementById(`${prefix}LibraryListCaption`);
    if (captionEl) {
        const distinctServers = new Set();
        for (const l of libs || []) {
            if (l && l.server_id) distinctServers.add(l.server_id);
        }
        const serverCount = distinctServers.size;
        captionEl.innerHTML = serverCount > 0
            ? `<i class="bi bi-collection me-1"></i>${countNoun((libs || []).length, 'library', 'libraries')} across ${countNoun(serverCount, 'server')}`
            : '';
    }
    if (!libs || libs.length === 0) {
        if (librariesLoadError) {
            listEl.innerHTML =
                '<div class="text-warning small d-flex align-items-start gap-2">' +
                '<i class="bi bi-exclamation-triangle-fill mt-1"></i>' +
                '<span>Couldn\'t load libraries: ' + escapeHtml(librariesLoadError) + ' ' +
                '<a href="/servers" class="text-decoration-none">Check the Servers page</a>.</span>' +
                '</div>';
        } else {
            listEl.innerHTML = _libraryListErrorsHtml()
                || '<div class="text-muted small">No libraries for this server. Add one on the Servers page.</div>';
        }
        return;
    }

    // Group by server so same-named libraries on different servers
    // (e.g. "Movies" on Plex and "Movies" on Emby) show clearly
    // distinct under their vendor header.
    const groups = new Map();
    for (const lib of libs) {
        const key = lib.server_id || '__legacy__';
        if (!groups.has(key)) {
            groups.set(key, {
                server_id: lib.server_id || '',
                server_name: lib.server_name || '',
                server_type: lib.server_type || '',
                libs: [],
            });
        }
        groups.get(key).libs.push(lib);
    }
    const sections = [];
    for (const [_, grp] of groups) {
        const stype = (grp.server_type || '').toLowerCase();
        const logo = _vendorLogo(stype, 14) || '';
        const head = `<div class="ov-lg-h">${logo}<strong>${escapeHtml(grp.server_name || window.MPGShared.serverTypeName(stype) || 'Server')}</strong>`
            + `<span class="ov-lg-count">${grp.libs.length}</span>`
            + `<button type="button" class="ov-link ${prefix}-select-server">Select server</button></div>`;
        const rows = grp.libs.map(lib => `
            <div class="form-check ov-lib">
                <input class="form-check-input ${prefix}-library-checkbox" type="checkbox"
                       value="${escapeHtml(lib.id)}" id="${_libraryDomId(`${prefix}Lib`, lib)}"
                       data-server-id="${escapeHtml(lib.server_id || '')}"
                       data-server-name="${escapeHtml(lib.server_name || '')}"
                       data-library-kind="${escapeHtml(lib.type || lib.kind || '')}" disabled>
                <label class="form-check-label" for="${_libraryDomId(`${prefix}Lib`, lib)}">
                    ${escapeHtml(lib.name)}${_libraryTypeTag(lib)}
                </label>
                ${lib.scan_note ? `<div class="form-text text-warning-emphasis">${escapeHtml(lib.scan_note)}</div>` : ''}
            </div>
        `).join('');
        sections.push(`<div class="ov-lg" data-server-group="${escapeHtml(grp.server_id)}">${head}${rows}</div>`);
    }
    listEl.innerHTML = _libraryListErrorsHtml() + sections.join('');

    // Refresh the scope badge whenever any library tick changes, so the
    // user always knows which server(s) the submit will target.
    _libraryCheckboxes(prefix).forEach(cb => {
        cb.addEventListener('change', () => _updateJobScopeBadge(prefix));
    });
    // "Select server" ticks that server's rows only, leaving the rest as they are.
    listEl.querySelectorAll(`.${prefix}-select-server`).forEach(link => {
        link.addEventListener('click', () => {
            const allCb = document.getElementById(`${prefix}LibraryAll`);
            if (allCb && allCb.checked) {
                allCb.checked = false;
                toggleAllLibraries(allCb, prefix);
            }
            link.closest('.ov-lg').querySelectorAll(`.${prefix}-library-checkbox`).forEach(cb => {
                cb.disabled = false;
                cb.checked = true;
            });
            _updateJobScopeBadge(prefix);
        });
    });
}

// Compute the computed-scope preview (one server vs. fan-out) from the
// current tick state — same per-checkbox data-server-id values that
// startNewJob collapses into the request's ``server_id`` field. This is
// the authoritative scope computation; the backend's
// ``infer_server_from_library_ids`` is a refusing fallback for clients
// that don't send server_id (see issue #244).
function _updateJobScopeBadge(prefix = 'job') {
    MediaScanFilters.refresh(prefix);
    _syncJobDialog(prefix);
    const badge = document.getElementById(`${prefix}ScopeBadge`);
    if (!badge) return;
    const show = (scope, icon, html) => {
        badge.dataset.scope = scope;
        badge.innerHTML = `<i class="bi ${icon}" aria-hidden="true"></i><span>${html}</span>`;
    };
    const hide = () => {
        badge.dataset.scope = 'none';
        badge.innerHTML = '';
    };

    const allCb = document.getElementById(`${prefix}LibraryAll`);
    if (allCb && allCb.checked) {
        show('all', 'bi-globe2', _jobKindIsPreviews(prefix)
            ? 'Previews for every enabled library on all servers'
            : _jobKindIsMarkers(prefix)
                ? 'Intro &amp; Credits for every library that has it on'
                : _jobKindIsVoice(prefix) ? 'Voice activity for every library that has it on'
                    : 'Loudness for every library that has it on');
        return;
    }

    const ticked = _libraryCheckboxes(prefix, true);
    if (ticked.length === 0) {
        hide();
        return;
    }
    const serverNames = new Set();
    let singleServerName = '';
    for (const cb of ticked) {
        const sid = cb.dataset.serverId || '';
        if (!sid) continue;
        serverNames.add(sid);
        singleServerName = cb.dataset.serverName || sid;
    }
    const what = _jobKindIsPreviews(prefix) ? 'Previews' : _jobKindIsMarkers(prefix) ? 'Intro &amp; Credits' : _jobKindIsVoice(prefix) ? 'Voice activity' : 'Loudness';
    if (serverNames.size === 1) {
        show('one', 'bi-bullseye', `${what} on <strong>${escapeHtml(singleServerName)}</strong> only`);
    } else if (serverNames.size > 1) {
        const reuse = _jobKindIsPreviews(prefix) ? '. Frames are extracted once and reused across servers.' : '';
        show('many', 'bi-diagram-3', `${what} on <strong>${serverNames.size} servers</strong>${reuse}`);
    } else {
        hide();
    }
}

// The dialog's type-driven chrome: header tile and card colour (data-kind), the Start button's label, the footer
// summary, the Regenerate warning and which priority carries the "default" tag.
function _syncJobDialog(prefix = 'job') {
    const modal = document.getElementById(_JOB_DIALOG_IDS[prefix].modal);
    if (!modal) return;
    const kinds = _jobKinds(prefix);
    const types = kinds.map(kind => JOB_KINDS[kind]);
    modal.dataset.kind = kinds[0];

    const priority = document.getElementById(`${prefix}Priority`);
    // A schedule's Default priority follows each job type, so no single choice carries the "default" tag there.
    if (priority && prefix === 'job') {
        priority.dataset.segDefault = _jobDefaultPriority();
        if (window.OverlaySegments) window.OverlaySegments.sync(priority);
    }
    const startLabel = document.getElementById('jobStartLabel');
    if (startLabel && prefix === 'job') {
        startLabel.textContent = types.length > 1 ? `Start ${types.length} jobs` : types[0].start;
    }

    const regenerate = document.getElementById('jobRegenerateAll')?.checked;
    const modeHint = document.getElementById('jobProcessingModeHint');
    if (modeHint) {
        modeHint.textContent = regenerate
            ? 'Rebuilds every preview, including ones that already exist.'
            : 'Skips files that already have a preview.';
        modeHint.classList.toggle('ov-warn', !!regenerate);
    }

    const summary = document.getElementById(_JOB_DIALOG_IDS[prefix].summary);
    if (summary) {
        const all = document.getElementById(`${prefix}LibraryAll`)?.checked;
        const picked = _libraryCheckboxes(prefix, true).length;
        const scope = all ? ALL_LIBRARIES_LABEL : countNoun(picked, 'library', 'libraries');
        const priorityName = PRIORITY_LABELS[parseInt(priority?.value, 10)] || (prefix === 'schedule' ? 'Default priority' : 'Normal');
        const parts = [scope];
        if (prefix === 'schedule') {
            const lookback = document.getElementById('scheduleLookback');
            const lookbackText = lookback?.options[lookback.selectedIndex]?.text.toLowerCase() || '';
            parts.unshift(document.getElementById('scheduleFilesRecent')?.checked ? `Recently added, ${lookbackText}` : 'Whole library');
        }
        const taskChips = types.map(type => `<span class="ov-task"><i class="bi ${type.icon}" aria-hidden="true"></i>${escapeHtml(type.label)}</span>`).join('');
        summary.innerHTML = taskChips
            + `<span>${parts.map(escapeHtml).join(' · ')} · <b>${priorityName}</b></span>`;
    }
}

// Nothing ticked: the toast stays (existing flows read it) and the same sentence appears under the list.
function _jobLibrariesMissing(prefix = 'job') {
    showToast('Nothing selected', 'Pick at least one library.', 'warning');
    document.getElementById(`${prefix}LibrariesError`)?.removeAttribute('hidden');
    document.getElementById(`${prefix}LibraryList`)?.scrollIntoView({ block: 'nearest' });
}

Object.keys(_JOB_DIALOG_IDS).forEach(prefix => {
    const form = document.getElementById(prefix === 'job' ? 'newJobForm' : 'newScheduleForm');
    form?.addEventListener('change', () => {
        document.getElementById(`${prefix}LibrariesError`)?.setAttribute('hidden', '');
        _syncJobDialog(prefix);
    });
});

function _jobKindIsPreviews(prefix = 'job') {
    const box = document.getElementById(`${prefix}KindPreviews`);
    return !!(box && box.checked);
}

function _jobKindIsMarkers(prefix = 'job') {
    const box = document.getElementById(`${prefix}KindMarkers`);
    return !!(box && box.checked);
}

function _jobKindIsLoudness(prefix = 'job') {
    const box = document.getElementById(`${prefix}KindLoudness`);
    return !!(box && box.checked);
}

function _jobKindIsVoice(prefix = 'job') {
    const box = document.getElementById(`${prefix}KindVoice`);
    return !!(box && box.checked);
}

// The ticked job types, in the order their jobs are started: previews first.
function _jobKinds(prefix = 'job') {
    const kinds = [];
    if (_jobKindIsPreviews(prefix)) kinds.push('previews');
    if (_jobKindIsMarkers(prefix)) kinds.push('intro_credits');
    if (_jobKindIsLoudness(prefix)) kinds.push('loudness');
    if (_jobKindIsVoice(prefix)) kinds.push('voice');
    return kinds;
}

// The first ticked type decides (previews come first), so only a dialog without Previews defaults to Low.
function _jobDefaultPriority() {
    return JOB_KINDS[_jobKinds()[0] || JOB_KIND_PREVIEWS].defaultPriority;
}

// Processing mode belongs to Previews alone (Intro & Credits has a "re-check" switch instead). Order is for Previews
// and loudness; Intro & Credits keeps a season together. Scan filters apply to every type. A schedule on Recently
// added has no filters or order: it only looks at the newest files.
function _showJobKindControls(prefix = 'job') {
    const markers = _jobKindIsMarkers(prefix);
    const previews = _jobKindIsPreviews(prefix);
    const loudness = _jobKindIsLoudness(prefix) || _jobKindIsVoice(prefix);
    const recentlyAdded = !!document.getElementById(`${prefix}FilesRecent`)?.checked;
    const toggle = function (id, hidden) {
        const el = document.getElementById(id);
        if (el) el.hidden = hidden;
    };
    toggle(`${prefix}ProcessingModeGroup`, !previews);
    toggle(`${prefix}SortByGroup`, !(previews || loudness) || recentlyAdded);
    toggle(`${prefix}MarkersForceGroup`, !markers);
    toggle(`${prefix}ScanFiltersGroup`, recentlyAdded);
    _updateJobScopeBadge(prefix);
}

// Ticking job types also picks the default priority in Start new job. At least one type stays ticked.
function onJobKindChange(changed, prefix = 'job') {
    if (!_jobKinds(prefix).length && changed) changed.checked = true;
    _showJobKindControls(prefix);
    if (prefix === 'job') {
        const priority = document.getElementById('jobPriority');
        if (priority) priority.value = _jobDefaultPriority();
    } else if (typeof refreshScheduleFilesUi === 'function') {
        refreshScheduleFilesUi();
    }
    _syncJobDialog(prefix);
}

function toggleAllLibraries(checkbox, prefix = 'job') {
    _libraryCheckboxes(prefix).forEach(cb => {
        cb.disabled = checkbox.checked;
        if (checkbox.checked) {
            cb.checked = false;
        }
    });
    _updateJobScopeBadge(prefix);
}

// Select-all / None affordance for the multi-select picker.
function setAllLibrariesChecked(checked, prefix = 'job') {
    const allCb = document.getElementById(`${prefix}LibraryAll`);
    if (allCb && allCb.checked) {
        allCb.checked = false;
        toggleAllLibraries(allCb, prefix);
    }
    _libraryCheckboxes(prefix).forEach(cb => {
        cb.disabled = false;
        cb.checked = checked;
    });
    _updateJobScopeBadge(prefix);
}

// Job title from the picked library names: one name, a short list, or a count when the list gets long.
function _jobLibraryLabel(names, pickedCount) {
    if (pickedCount === 1) return names[0] || 'Selected library';
    if (names.length !== pickedCount) return `${pickedCount} libraries`;
    const joined = names.join(', ');
    return joined.length <= 60 ? joined : `${names.slice(0, 2).join(', ')} + ${names.length - 2} more`;
}

// Starts each built job ({url, payload, message, name}) in order. The dialog closes once any job has started, so a
// later failure never invites a resubmit of the ones already queued. Each is sent once: without an answer the app may
// still have created the job, and a second request would start it twice.
async function _submitNewJobs(jobs) {
    const modalEl = document.getElementById('newJobModal');
    const opening = modalOpening(modalEl);
    let started = 0;
    let failure = null;
    for (const job of jobs) {
        try {
            await apiPost(job.url, job.payload);
            started += 1;
        } catch (error) {
            failure = { job, error };
            break;
        }
    }
    if (started) hideModalSafely(modalEl, opening);
    loadJobs({ force: true });
    loadJobStats();
    if (failure) {
        showFailure(`start the ${failure.job.name} job`, failure.error.status === 0
            ? "The app didn't answer, so the job may have started. Check the queue before you try again."
            : failure.error);
        return;
    }
    showToast('Job started', jobs.length === 1 ? jobs[0].message : `Started ${jobs.length} jobs.`, 'success');
}

// The libraries ticked in Start new job as {server_id, library_id} pairs, and the job title's name for them. Library
// ids repeat across servers (Plex numbers its libraries from "1" on every server, #244), so each tick carries its
// server. No pairs means All libraries. Null, with the reason shown, when nothing is ticked.
function _pickedLibraries() {
    if (document.getElementById('jobLibraryAll').checked) return { pairs: [], label: ALL_LIBRARIES_LABEL };
    const ticked = Array.from(document.querySelectorAll('.job-library-checkbox:checked'));
    if (!ticked.length) {
        _jobLibrariesMissing();
        return null;
    }
    const pairs = ticked.map(cb => ({ server_id: (cb.dataset.serverId || '').trim(), library_id: cb.value }));
    const names = pairs
        .map(p => (libraries.find(l => String(l.id) === p.library_id && (l.server_id || '') === p.server_id) || {}).name)
        .filter(Boolean);
    return { pairs, label: _jobLibraryLabel(names, pairs.length) };
}

// An Intro & Credits, loudness or voice activity job. An empty library list means every library with that feature
// turned on. The media filters (added date, seasons, release year) go along as scan_filters.
function _buildLibraryKindJob(kind) {
    const spec = JOB_KINDS[kind];
    const picked = _pickedLibraries();
    if (!picked) return null;
    const scanFilters = MediaScanFilters.read('job');
    if (scanFilters === null) return null;
    const payload = {
        libraries: picked.pairs,
        priority: parseInt(document.getElementById('jobPriority').value, 10) || Number(spec.defaultPriority),
        library_name: `${spec.label}: ${picked.label}`,
    };
    if (spec.force) payload.force = document.getElementById('jobMarkersForce').checked;
    const sortBy = spec.sorted ? document.getElementById('jobSortBy')?.value : '';
    if (sortBy && sortBy !== 'default') payload.sort_by = sortBy;
    if (Object.keys(scanFilters).length) payload.scan_filters = scanFilters;
    return { url: spec.endpoint, payload, message: spec.started, name: spec.label };
}

// The answer to a Check servers request (Re-run on a Check servers job): job_id is
// null when Intro & Credits is off everywhere; only one Check servers job is queued or running at a time.
function _showCheckServersAnswer(result) {
    if (!result || !result.job_id) {
        showToast('Nothing to check', (result && result.reason) || 'Intro & Credits is off on every server.', 'warning');
        return;
    }
    loadJobs();
    loadJobStats();
    if (result.paused) {
        showToast('Already pending', 'A Check servers job is paused. Resume or cancel it on the Dashboard.', 'warning');
        return;
    }
    if (result.already_queued) {
        showToast('Already pending', 'A Check servers job is already pending.', 'info');
        return;
    }
    showToast('Job started', 'Started the Check servers job.', 'success');
}

// Validates every ticked type first, then starts one job per type (previews, Intro & Credits, loudness, voice activity).
async function startNewJob() {
    const jobs = [];
    for (const kind of _jobKinds()) {
        const job = kind === JOB_KIND_PREVIEWS ? _buildPreviewsJob() : _buildLibraryKindJob(kind);
        if (!job) return;
        jobs.push(job);
    }
    await _submitNewJobs(jobs);
}

function _buildPreviewsJob() {
    const forceRegenerate = document.getElementById('jobRegenerateAll').checked;
    const picked = _pickedLibraries();
    if (!picked) return null;
    const libraryName = picked.label;
    const selectedLibraryIds = [...new Set(picked.pairs.map(pair => pair.library_id))];
    // Pin ``server_id`` when every tick belongs to one server (#244): the backend can't infer it from library ids.
    const selectedServerIds = new Set(picked.pairs.map(pair => pair.server_id).filter(Boolean));
    // A tick with no server can't be paired; fall back to flat ids for the whole request.
    const libraryPairs = picked.pairs.every(pair => pair.server_id) ? picked.pairs : [];

    const priority = parseInt(document.getElementById('jobPriority').value, 10) || 2;
    const sortByEl = document.getElementById('jobSortBy');
    const sortBy = sortByEl ? sortByEl.value : '';

    const scanFilters = MediaScanFilters.read('job');
    if (scanFilters === null) return null;
    const jobConfig = { force_generate: forceRegenerate, ...scanFilters };
    if (sortBy) {
        jobConfig.sort_by = sortBy;
    }

    // Explicit ``server_id`` when every ticked library belongs to one
    // server — the UI already knows this from the rendered library
    // groups (data-server-id attribute) and shouldn't make the backend
    // re-derive it from library_ids alone. Multi-server selections
    // stay unpinned so the cross-server fan-out path still works.
    const jobPayload = {
        library_ids: selectedLibraryIds,
        library_name: libraryName,
        priority: priority,
        config: jobConfig,
    };
    if (libraryPairs.length > 0) {
        jobPayload.libraries = libraryPairs;
    }
    if (selectedServerIds.size === 1) {
        jobPayload.server_id = Array.from(selectedServerIds)[0];
    }

    return { url: '/api/jobs', payload: jobPayload, message: 'Started the previews job.', name: 'previews' };
}

async function cancelJob(jobId) {
    if (!await appConfirm('Cancel this job? Files being processed stop now.', { title: 'Cancel job', confirmText: 'Cancel job', cancelText: 'Keep running' })) return;

    try {
        await requestJobCancel(jobId);
    } catch (error) {
        showFailure('cancel the job', error);
    }
}

// Cancel a job (or stop a retry chain) and reload the list. Callers ask for confirmation in their own words.
async function requestJobCancel(jobId) {
    await apiPost(`/api/jobs/${encodeURIComponent(jobId)}/cancel`);
    await loadJobs({ force: true });
    loadJobStats();
}

async function pauseJob(jobId) {
    try {
        await apiPost(`/api/jobs/${jobId}/pause`);
        await loadJobs({ force: true });
        showToast('Job paused', 'Resume it from the job row.', 'warning');
    } catch (error) {
        showFailure('pause the job', error);
    }
}

async function resumeJob(jobId) {
    try {
        const result = await apiPost(`/api/jobs/${jobId}/resume`);
        await loadJobs({ force: true });
        if (result && result.processing_paused === true) {
            showToast('Job resumed', 'Pause all is still on. The job starts when you resume.', 'warning');
        } else if (result && result.paused) {
            showToast('Job resumed', 'Its job schedule still holds it. It continues at the next scheduled start.', 'warning');
        } else {
            showToast('Job resumed', 'The job continues.', 'success');
        }
    } catch (error) {
        showFailure('resume the job', error);
    }
}

async function deleteJob(jobId) {
    if (!await appConfirm('Delete this job from the history? Its logs and results are removed too.', { title: 'Delete job', confirmText: 'Delete' })) return;

    try {
        await apiDelete(`/api/jobs/${jobId}`);
        loadJobs();
        loadJobStats();
    } catch (error) {
        showFailure('delete the job', error);
    }
}

async function reprocessJob(jobId) {
    try {
        const job = await apiPost(`/api/jobs/${jobId}/reprocess`);
        if (job && 'job_id' in job) {
            _showCheckServersAnswer(job);
            return;
        }
        loadJobs();
        loadJobStats();
        const pending = `Job ${job.id.substring(0, 8)} is pending.`;
        if (job.processing_paused) {
            showToast('Job re-run started', `${pending} The Pause schedule still holds it.`, 'warning');
        } else {
            showToast('Job re-run started', pending, 'success');
        }
    } catch (error) {
        if (error.status === 409) {
            showToast('Can\'t re-run yet', 'The job is still running or pending.', 'warning');
        } else {
            showFailure('re-run the job', error);
        }
    }
}

async function clearJobsByStatus() {
    const checkboxes = document.querySelectorAll('.clear-status-cb:checked');
    const statuses = Array.from(checkboxes).map(cb => cb.value);

    if (statuses.length === 0) {
        showToast('Nothing selected', 'Pick at least one status.', 'warning');
        return;
    }

    const labels = statuses.length > 1 ? `${statuses.slice(0, -1).join(', ')} and ${statuses[statuses.length - 1]}` : statuses[0];
    if (!await appConfirm(`Clear all ${labels} jobs from the history?`, { title: 'Clear jobs', confirmText: 'Clear' })) return;

    try {
        const result = await apiPost('/api/jobs/clear', { statuses });
        loadJobs();
        loadJobStats();
        showToast('Jobs cleared', `Cleared ${countNoun(result.cleared, `${labels} job`)}.`, 'info');
    } catch (error) {
        showFailure('clear the jobs', error);
    }
}

// Helper Functions
const LOG_LEVEL_CLASS = {
    DEBUG: 'log-level-debug',
    INFO: 'log-level-info',
    SUCCESS: 'log-level-info',
    WARNING: 'log-level-warning',
    ERROR: 'log-level-error',
    CRITICAL: 'log-level-critical',
};

// Job log lines read "[clock] LEVEL - message". The colour follows that prefix only, never a level word in the message.
function logLevelClass(line) {
    const match = /^\[[^\]]*\] (DEBUG|INFO|SUCCESS|WARNING|ERROR|CRITICAL) - /.exec(line);
    return match ? LOG_LEVEL_CLASS[match[1]] : '';
}

// Every outcome the job counted, in STATUS_META's order, ready for a title attribute.
function _buildOutcomeTooltip(outcome) {
    if (!outcome || typeof outcome !== 'object') return '';
    const order = Object.keys(STATUS_META);
    const rank = key => (order.indexOf(key) + 1) || order.length + 1;
    const lines = Object.keys(outcome)
        .filter(key => outcome[key] > 0)
        .sort((a, b) => rank(a) - rank(b))
        .map(key => `${escapeHtml(_statusMeta(key).label)}: ${outcome[key].toLocaleString()}`);
    return lines.length > 0 ? lines.join('&#10;') : 'No files processed yet';
}

// ``asPill`` renders the queue's pill (icon + label, tone by status); other callers keep the dot + label.
function getStatusBadge(status, paused, error, outcome, pauseNote, asPill) {
    if (paused === undefined) paused = false;
    if (error === undefined) error = null;
    if (outcome === undefined) outcome = null;

    var tooltipText = _buildOutcomeTooltip(outcome);
    if (error) {
        // The error can quote a file name or a server's words, so it's escaped for the title attribute.
        var errorText = escapeHtml(error);
        tooltipText = tooltipText
            ? tooltipText + '&#10;' + errorText
            : errorText;
    }
    if (pauseNote && status === 'running' && paused) {
        tooltipText = escapeHtml(pauseNote) + (tooltipText ? '&#10;' + tooltipText : '');
    }
    var tooltipAttrs = tooltipText
        ? ' data-bs-toggle="tooltip" data-bs-placement="top" data-bs-html="false" title="' + tooltipText + '"'
        : '';

    // The CSS lives under .status-dot in style.css; the queue's pill look is in queue.css (#jobQueue .status-dot).
    function dot(cls, label, tone, icon) {
        var lead = asPill
            ? (icon === 'live' ? '<span class="dot run live" aria-hidden="true"></span>' : '<i class="bi ' + icon + '" aria-hidden="true"></i>')
            : '';
        return '<span class="status-dot ' + cls + (asPill ? ' pill ' + tone : '') + '"' + (tooltipAttrs || ' title="' + label + '"') + ' aria-label="' + label + '">' + lead + '<span class="status-label">' + label + '</span></span>';
    }

    if ((status === 'running' || status === 'pending') && paused) return dot('status-warning', 'Paused', 'warn', 'bi-pause-circle');
    if (status === 'completed' && error) return dot('status-warning', 'Completed with warnings', 'warn', 'bi-exclamation-circle');

    var clsMap = {
        'pending':   'status-pending',
        'running':   'status-running',
        'completed': 'status-completed',
        'failed':    'status-failed',
        'cancelled': 'status-cancelled'
    };
    var labelMap = {
        'pending':   'Pending',
        'running':   'Running',
        'completed': 'Completed',
        'failed':    'Failed',
        'cancelled': 'Cancelled'
    };
    var toneMap = {pending: 'warn', running: 'run', completed: 'ok', failed: 'bad', cancelled: 'warn'};
    var iconMap = {pending: 'bi-hourglass-split', running: 'live', completed: 'bi-check-circle', failed: 'bi-x-circle', cancelled: 'bi-slash-circle'};
    return dot(clsMap[status] || 'status-pending', labelMap[status] || status, toneMap[status] || '', iconMap[status] || 'bi-circle');
}

function formatDate(dateStr) {
    if (!dateStr) return '-';
    const date = new Date(dateStr);
    return date.toLocaleString();
}

// The `behavior` for a scripted scroll: asking for 'smooth' overrides the stylesheet's reduced-motion rule.
function scrollBehavior() {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth';
}

// Relative time reads at a glance; callers put the absolute date in a tooltip. Older than a week: a short date.
function formatRelativeTime(dateStr) {
    if (!dateStr) return '<span class="text-muted">—</span>';
    const date = new Date(dateStr);
    return `<span class="text-nowrap" title="${escapeHtml(date.toLocaleString())}">${relativeTimeText(date.getTime())}</span>`;
}

// How long ago a moment (epoch milliseconds) was, as every page words it: "5 min ago", the date after a week.
function relativeTimeText(epochMs) {
    const diffSec = Math.round((Date.now() - epochMs) / 1000);
    if (diffSec < 5) return 'just now';
    if (diffSec < 60) return `${diffSec}s ago`;
    if (diffSec < 3600) return `${Math.round(diffSec / 60)} min ago`;
    if (diffSec < 86400) return `${Math.round(diffSec / 3600)} h ago`;
    if (diffSec < 86400 * 7) return `${Math.round(diffSec / 86400)} d ago`;
    return new Date(epochMs).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

// A delayed Intro & Credits verify job checks replaced files again; it isn't a retry of a failure.
function _isMarkersVerifyJob(job) {
    return _isMarkersJob(job) && !!(job.config && job.config.verify);
}

// The words of a wait countdown: ``wait`` before the time left, ``done`` once it has run out, ``why`` in its tooltip.
// A verify job checks again and a webhook's Intro & Credits or loudness job waits out the webhook delay; the rest are
// retries, a verify job's own included.
function _countdownWords(job) {
    if (_isMarkersVerifyJob(job) && !job.config.retry_attempt) {
        return {
            wait: 'Checking again', done: 'Waiting to check again',
            why: 'Servers often rescan a replaced file after its markers are sent, so this app checks them again.',
        };
    }
    if (_isWebhookStartWait(job)) {
        return {
            wait: 'Starting', done: 'Pending',
            why: 'This gives the servers time to add these files to their libraries first.',
        };
    }
    return {
        wait: 'Retry starting', done: 'Waiting to retry',
        why: 'Some of this job couldn\'t be finished yet. For example, a file wasn\'t on disk, a server hadn\'t added it to its library, or Plex was busy. This app tries again when the countdown ends.',
    };
}

function _isWebhookStartWait(job) {
    const cfg = (job && job.config) || {};
    return !!job && job.kind !== 'previews' && !cfg.retry_attempt && !cfg.verify && !!cfg.retry_not_before;
}

// Retry countdowns: "in 45 s" below 90 seconds, then rounded minutes ("in 5 min").
function _formatCountdown(seconds) {
    return seconds >= 90 ? `in ${Math.round(seconds / 60)} min` : `in ${seconds} s`;
}

// "6s", "1m 8s", "2h 14m": parts that are zero are left out.
function formatDuration(totalSeconds) {
    const secs = Math.max(0, Math.floor(totalSeconds));
    const parts = [[Math.floor(secs / 3600), 'h'], [Math.floor((secs % 3600) / 60), 'm'], [secs % 60, 's']];
    return parts.filter(([n]) => n > 0).map(([n, unit]) => n + unit).join(' ') || '0s';
}

function formatElapsed(startDateStr) {
    if (!startDateStr) return '';
    return formatDuration((Date.now() - new Date(startDateStr).getTime()) / 1000);
}

function _updateElapsedTimers() {
    document.querySelectorAll('[data-elapsed-since]').forEach(function (el) {
        el.textContent = formatElapsed(el.getAttribute('data-elapsed-since'));
    });
    document.querySelectorAll('[data-scheduled-at]').forEach(function (el) {
        var scheduled = new Date(el.getAttribute('data-scheduled-at')).getTime();
        var remaining = Math.max(0, Math.ceil((scheduled - Date.now()) / 1000));
        var text = remaining > 0
            ? el.getAttribute('data-countdown-label') + ' ' + _formatCountdown(remaining)
            : el.getAttribute('data-countdown-done');
        el.innerHTML = '<i class="bi bi-hourglass-split me-1"></i>' + escapeHtml(text);
    });
    // Webhook debounce countdown — same shape as the retry countdown
    // above, different label ("Starting in N s") and a separate
    // data attribute so the row knows which copy to show. Lives on the
    // same 1Hz tick interval so we don't multiply timers.
    document.querySelectorAll('[data-webhook-fire-at]').forEach(function (el) {
        var fireAt = new Date(el.getAttribute('data-webhook-fire-at')).getTime();
        var remaining = Math.max(0, Math.ceil((fireAt - Date.now()) / 1000));
        if (remaining > 0) {
            el.innerHTML = '<i class="bi bi-hourglass-split me-1"></i>Starting in ' + remaining + ' s';
        } else {
            el.innerHTML = '<i class="bi bi-hourglass-split me-1"></i>Starting…';
        }
    });
}

// One 1 Hz ticker runs while the page shows something that counts: a retry's or a webhook's countdown, or a running
// job's elapsed time.
function _syncElapsedTimer() {
    const counting = !!document.querySelector('[data-elapsed-since], [data-scheduled-at], [data-webhook-fire-at]');
    if (counting && !_elapsedTimerInterval) {
        _elapsedTimerInterval = setInterval(_updateElapsedTimers, 1000);
    } else if (!counting && _elapsedTimerInterval) {
        clearInterval(_elapsedTimerInterval);
        _elapsedTimerInterval = null;
    }
}

// Open a dialog. Every dialog opens through this: getOrCreateInstance keeps one Modal object per element (a second
// one leaves its backdrop on the page), a dialog opened over another takes the keyboard from it, and one still closing
// opens again once it has closed (Bootstrap would ignore show(), or end the new opening with the old one's `hidden`).
function openModal(modalEl) {
    const modal = window.bootstrap.Modal.getOrCreateInstance(modalEl);
    if (_closingModals.has(modalEl)) {
        modalEl.addEventListener('hidden.bs.modal', () => openModal(modalEl), { once: true });
        return modal;
    }
    _pauseUnderlyingFocusTraps(modalEl);
    modal.show();
    return modal;
}

// A dialog opened over another one (an ⓘ or a confirmation inside Start job) must own the keyboard: Bootstrap's focus
// trap on the dialog underneath pulls focus back into it, so Escape would close the wrong one. Bootstrap has no public
// API for stacked dialogs, so the underlying traps (private, Bootstrap 5.3.2) are paused until the top one is gone;
// test_escape_closes_only_the_confirmation catches a break on upgrade. Only an active trap is paused: one already
// paused belongs to the dialog above it, and waking it early would leave it marked active without its listeners.
function _pauseUnderlyingFocusTraps(topEl) {
    const paused = [];
    document.querySelectorAll('.modal.show').forEach((el) => {
        if (el === topEl) return;
        const trap = window.bootstrap.Modal.getInstance(el)?._focustrap;
        if (trap?._isActive) { trap.deactivate(); paused.push({ el, trap }); }
    });
    // A dialog that closed meanwhile must not take the keyboard back.
    topEl.addEventListener('hidden.bs.modal', () => paused.forEach(({ el, trap }) => {
        if (el.classList.contains('show')) trap.activate();
    }), { once: true });
}

let _confirmWaiting = false;  // a question that opens once the last one has closed

/**
 * Bootstrap-modal replacement for the native browser ``confirm()``.
 *
 * Returns a Promise that resolves to ``true`` when the user clicks the
 * confirm button and ``false`` when they cancel/dismiss the dialog
 * (clicking outside, pressing Escape, or hitting the X). Same await-able
 * shape as the OS confirm so call sites stay simple:
 *
 *     if (!await appConfirm('Cancel this job?')) return;
 *
 * Options:
 *   - title (string, default "Confirm")
 *   - confirmText (string, default "Confirm") — primary button label
 *   - cancelText (string, default "Cancel") — secondary button label
 *   - variant ("danger" | "warning" | "primary", default "danger") —
 *     drives the primary button colour + icon. Most callers are
 *     destructive (cancel/delete/clear/restore) so danger is the
 *     default.
 *
 * The shared modal lives in base.html so every page gets it without
 * having to reimport partials.
 */
function appConfirm(message, opts = {}) {
    const modalEl = document.getElementById('appConfirmModal');
    if (!modalEl || !window.bootstrap) {
        // Defensive fallback — if Bootstrap isn't loaded yet (unlikely
        // outside the very first paint) we'd otherwise hang forever
        // waiting for a never-fired modal event. Reverting to native
        // confirm in that edge case is annoying but at least functional.
        return Promise.resolve(window.confirm(message));
    }
    // One question at a time: a second press of the button that asked would otherwise answer the next question too.
    if (_confirmWaiting || _openModals.has(modalEl)) return Promise.resolve(false);
    const titleEl = document.getElementById('appConfirmModalTitleText');
    const iconEl = document.getElementById('appConfirmModalIcon');
    const bodyEl = document.getElementById('appConfirmModalBody');
    const okBtn = document.getElementById('appConfirmModalOkBtn');
    const cancelBtn = document.getElementById('appConfirmModalCancelBtn');

    titleEl.textContent = opts.title || 'Confirm';
    bodyEl.textContent = message;
    cancelBtn.textContent = opts.cancelText || 'Cancel';
    okBtn.textContent = opts.confirmText || 'Confirm';

    const variant = opts.variant || 'danger';
    okBtn.className = `btn btn-${variant}`;
    const iconMap = { danger: 'bi-exclamation-triangle', warning: 'bi-exclamation-triangle', primary: 'bi-question-circle' };
    iconEl.className = `bi ${iconMap[variant] || iconMap.danger}`;
    const iconTile = document.getElementById('appConfirmModalIconTile');
    if (iconTile) iconTile.dataset.variant = iconMap[variant] ? variant : 'danger';

    return new Promise((resolve) => {
        let resolved = false;
        const onOk = () => {
            resolved = true;
            hideModalSafely(modalEl);
            // Resolve AFTER hide so callers running follow-up DOM work
            // (e.g. removing a row) don't fight the modal's own teardown.
            resolve(true);
        };
        const onHidden = () => {
            okBtn.removeEventListener('click', onOk);
            modalEl.removeEventListener('hidden.bs.modal', onHidden);
            if (!resolved) resolve(false);
        };
        // From this opening on: the same dialog may still be closing after its last question.
        _confirmWaiting = true;
        modalEl.addEventListener('show.bs.modal', () => {
            _confirmWaiting = false;
            okBtn.addEventListener('click', onOk);
            modalEl.addEventListener('hidden.bs.modal', onHidden);
        }, { once: true });
        // A destructive answer takes a deliberate move: Cancel holds focus until the user picks the other button.
        modalEl.addEventListener('shown.bs.modal', () => (variant === 'danger' ? cancelBtn : okBtn).focus(), { once: true });
        openModal(modalEl);
    });
}

// Bootstrap ignores hide() while a dialog is still opening (the backdrop fades in, then the dialog), so hiding one on
// a quick click or a save that returns within that ~0.5 s left it on screen over finished work. Dialogs are tracked
// from their own events, which bubble to the document: still opening, open (from show until hide), still closing, and
// how many times each has opened, so a late answer can tell whether the dialog it was for is still the one on screen.
const _openingModals = new WeakSet();
const _openModals = new WeakSet();
const _closingModals = new WeakSet();
const _modalOpenings = new WeakMap();
document.addEventListener('show.bs.modal', (event) => {
    if (event.defaultPrevented) return;
    _openingModals.add(event.target);
    _openModals.add(event.target);
    _modalOpenings.set(event.target, (_modalOpenings.get(event.target) || 0) + 1);
});
document.addEventListener('shown.bs.modal', (event) => _openingModals.delete(event.target));
document.addEventListener('hide.bs.modal', (event) => {
    if (event.defaultPrevented) return;
    _openModals.delete(event.target);
    _closingModals.add(event.target);
});
// Before the dialog's own listeners (capture), one of which may open it again.
document.addEventListener('hidden.bs.modal', (event) => {
    _openingModals.delete(event.target);
    _closingModals.delete(event.target);
}, true);

/**
 * Which opening of a dialog a request starts in, to pass to {@link hideModalSafely} with its answer.
 *
 * @param {HTMLElement|null} modalEl - The modal's element.
 * @returns {{count: number}|null} That opening; null when the dialog isn't open (or missing).
 */
function modalOpening(modalEl) {
    if (!modalEl || !_openModals.has(modalEl)) return null;
    return { count: _modalOpenings.get(modalEl) || 0 };
}

/**
 * Hide a Bootstrap modal, waiting for it to finish opening first when it hasn't yet. Every dialog closes through this.
 *
 * After an async answer, pass the opening the request started in ({@link modalOpening}): an answer that comes after
 * the user closed that dialog (and maybe opened it again) leaves it alone.
 *
 * @param {HTMLElement|null} modalEl - The modal's element; nothing happens when it's missing.
 * @param {{count: number}|null} [opening] - The opening the request started in; omitted: hide whatever is open.
 */
function hideModalSafely(modalEl, opening) {
    if (!modalEl || !window.bootstrap) return;
    if (opening !== undefined) {
        const sameOpening = opening && opening.count === (_modalOpenings.get(modalEl) || 0);
        if (!sameOpening || !_openModals.has(modalEl)) return;
    }
    const modal = window.bootstrap.Modal.getOrCreateInstance(modalEl);
    if (_openingModals.has(modalEl)) {
        modalEl.addEventListener('shown.bs.modal', () => modal.hide(), { once: true });
    } else {
        modal.hide();
    }
}

// Up to three toasts stack. The newest keeps the original element (and its ids); one still on screen is cloned
// into the stack above it first. Errors stay until closed, the rest hide after five seconds.
const _TOAST_STACK_MAX = 3;
const _TOAST_ICONS = {
    'success': 'bi-check-circle',
    'danger': 'bi-exclamation-circle',
    'warning': 'bi-exclamation-triangle',
    'info': 'bi-info-circle'
};

function _archiveVisibleToast(toast) {
    const clone = toast.cloneNode(true);
    clone.removeAttribute('id');
    clone.classList.add('toast-stacked');
    clone.querySelectorAll('[id]').forEach(el => el.removeAttribute('id'));
    toast.before(clone);
    const stacked = toast.parentElement.querySelectorAll('.toast-stacked');
    for (let i = 0; i < stacked.length - (_TOAST_STACK_MAX - 1); i++) stacked[i].remove();
    clone.querySelector('.btn-close')?.addEventListener('click', () => clone.remove());
    if (clone.dataset.type !== 'danger') setTimeout(() => clone.remove(), 5000);
}

function showToast(title, message, type = 'info') {
    let toast = document.getElementById('toastNotification');
    if (toast.classList.contains('show') || toast.classList.contains('showing')) _archiveVisibleToast(toast);
    if (bootstrap.Toast.getInstance(toast)) {
        // Disposing a toast still fading in or out makes Bootstrap's queued transition callback throw on its cleared
        // element; the old toast finishes that harmlessly off the page and a fresh copy takes its place.
        const fresh = toast.cloneNode(true);
        fresh.classList.remove('show', 'showing', 'hide');
        toast.replaceWith(fresh);
        toast = fresh;
    }
    const toastTitle = document.getElementById('toastTitle');
    const toastBody = document.getElementById('toastBody');
    const toastIcon = document.getElementById('toastIcon');
    toastTitle.textContent = title;
    toastBody.textContent = message;

    toast.dataset.type = _TOAST_ICONS[type] ? type : 'info';
    toast.setAttribute('role', type === 'danger' ? 'alert' : 'status');
    toast.setAttribute('aria-live', type === 'danger' ? 'assertive' : 'polite');
    toastIcon.className = `bi ${_TOAST_ICONS[type] || _TOAST_ICONS.info} me-2`;

    new bootstrap.Toast(toast, { autohide: type !== 'danger', delay: 5000 }).show();
}

// Every failure toast has one shape: the title names what failed ("Couldn't save the schedule"), the body says why.
function showFailure(action, err) {
    const reason = typeof err === 'string' ? err : (err && err.message) || '';
    showToast(`Couldn't ${action}`, reason.trim() || "The app didn't answer. Check the Logs page.", 'danger');
}

// "What's New" changelog popup (runs on every page via base.html)
async function checkWhatsNew() {
    try {
        const { ok, data } = await apiRequest('GET', '/api/system/whats-new', undefined, { signInOn401: false });
        if (!ok || !data || !data.has_new || !data.entries || data.entries.length === 0) return;

        const body = document.getElementById('whatsNewBody');
        if (!body) return;

        let html = '';
        for (const entry of data.entries) {
            const date = entry.date ? new Date(entry.date).toLocaleDateString() : '';
            html += `<div class="mb-4">`;
            html += `<h5 class="d-flex align-items-center gap-2">`;
            html += `<span class="badge bg-primary">${escapeHtml(entry.version)}</span>`;
            html += `<span>${escapeHtml(entry.name)}</span>`;
            if (date) html += `<small class="text-muted ms-auto">${escapeHtml(date)}</small>`;
            html += `</h5>`;
            if (entry.body) {
                html += `<div class="changelog-body text-break">${_renderMarkdownBasic(entry.body)}</div>`;
            }
            if (entry.url) {
                html += `<a href="${escapeHtml(entry.url)}" target="_blank" class="small text-decoration-none">`;
                html += `<i class="bi bi-box-arrow-up-right me-1"></i>View on GitHub</a>`;
            }
            html += `</div>`;
        }
        body.innerHTML = html;

        const modalEl = document.getElementById('whatsNewModal');
        openModal(modalEl);

        modalEl.addEventListener('hidden.bs.modal', function () {
            apiRequest('POST', '/api/system/whats-new/dismiss');
        }, { once: true });
    } catch (e) {
        console.debug('What\'s new check skipped:', e);
    }
}

function _renderMarkdownBasic(md) {
    // GitHub release bodies arrive with CRLF and frequently use leading
    // whitespace under top-level headings — handle both before any line-anchored
    // regex runs, otherwise headings/lists silently fail to match.
    let html = escapeHtml(md).replace(/\r\n/g, '\n').replace(/\r/g, '\n');
    // Headings: tolerate up to 4 leading spaces (CommonMark allows 0–3, GitHub
    // bodies sometimes go further when authors hand-indent under a section).
    html = html.replace(/^[ \t]{0,4}### (.+)$/gm, '<h6 class="mt-3 mb-1">$1</h6>');
    html = html.replace(/^[ \t]{0,4}## (.+)$/gm, '<h5 class="mt-3 mb-1">$1</h5>');
    // Inline code BEFORE bold so a `**foo**` inside `code` doesn't get bolded.
    html = html.replace(/`([^`]+)`/g, '<code>$1</code>');
    html = html.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
    // Markdown links — extremely common in release notes (PRs, issues, docs).
    // Restrict the URL to safe schemes so a hand-crafted body can't drop a
    // javascript:/data: link into the modal.
    html = html.replace(/\[([^\]]+)\]\(((?:https?:|mailto:)[^)\s]+)\)/g, function (_m, text, url) {
        return '<a href="' + url + '" target="_blank" rel="noopener noreferrer">' + text + '</a>';
    });
    html = html.replace(/^[ \t]*[*-] (.+)$/gm, '<li>$1</li>');
    html = html.replace(/(<li>.*<\/li>\n?)+/g, function (m) { return '<ul class="mb-2">' + m + '</ul>'; });
    html = html.replace(/\n{2,}/g, '<br><br>');
    html = html.replace(/\n/g, '<br>');
    return html;
}

// checkWhatsNew() is called from the dashboard page (index.html) only,
// to avoid hitting the GitHub API on every page navigation.


// ============================================================================
// Settings > Backups panel
// ============================================================================
//
// Lists every (live, .bak) pair this app maintains and lets the user one-click
// swap them. The panel only shows on Settings (the trigger is the panel
// element itself; absent on every other page).

function _formatBackupTime(epoch) {
    if (!epoch) return '—';
    const d = new Date(epoch * 1000);
    return d.toLocaleString();
}

function _formatBackupLabel(b) {
    if (b.legacy) return 'Previous version';
    // timestamp is YYYYMMDD-HHMMSS (UTC). Render as local time.
    const ts = b.timestamp || '';
    if (ts.length === 15) {
        const iso = `${ts.slice(0, 4)}-${ts.slice(4, 6)}-${ts.slice(6, 8)}T${ts.slice(9, 11)}:${ts.slice(11, 13)}:${ts.slice(13, 15)}Z`;
        const d = new Date(iso);
        if (!Number.isNaN(d.getTime())) return d.toLocaleString();
    }
    return _formatBackupTime(b.mtime);
}

// A form POST, not a fetch: the browser streams the zip to disk and the page keeps its state.
function downloadFullBackup() {
    const form = document.createElement('form');
    form.method = 'POST';
    form.action = '/api/settings/full-backup/download';
    const field = document.createElement('input');
    field.type = 'hidden';
    field.name = 'csrf_token';
    field.value = getCsrfToken();
    form.appendChild(field);
    document.body.appendChild(form);
    form.submit();
    form.remove();
}

// A restore replaces what every value on the page was read from, so the page is loaded again before an auto-save can
// write the old values back over it. The result message is kept for the loaded page.
const RESTORE_NOTICE_KEY = 'restoreNotice';

function _reloadAfterRestore(message, type) {
    if (typeof window.stopAutoSave === 'function') window.stopAutoSave();
    sessionStorage.setItem(RESTORE_NOTICE_KEY, JSON.stringify({ message, type }));
    window.location.reload();
}

function _showRestoreNotice() {
    const notice = sessionStorage.getItem(RESTORE_NOTICE_KEY);
    if (!notice) return;
    sessionStorage.removeItem(RESTORE_NOTICE_KEY);
    const { message, type } = JSON.parse(notice);
    showToast('Backup restored', message, type);
}

async function restoreFullBackup(file) {
    if (!await appConfirm(`Replace your settings, schedules, webhook history and access token with the ones in ${file.name}? The current files are backed up first, so you can restore them from the list below. If the backup has another access token, sign in with that one afterwards.`, { title: 'Restore from backup', confirmText: 'Restore', variant: 'warning' })) return;
    const btn = document.getElementById('restoreFullBackupBtn');
    const origHtml = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Restoring…';
    try {
        const body = new FormData();
        body.append('backup', file);
        const result = await apiPost('/api/settings/full-backup/restore', body);
        const restored = (result.restored || []).join(', ');
        const notes = [`Restored ${restored || 'nothing'}.`];
        if ((result.restored || []).includes('auth.json')) {
            notes.push(result.token_from_env
                ? 'WEB_AUTH_TOKEN is set, so the access token stays the same.'
                : 'Scripts and webhooks need the access token from the backup.');
        }
        if (result.warning) notes.push(result.warning);
        _reloadAfterRestore(notes.join(' '), result.warning ? 'warning' : 'success');
    } catch (e) {
        showFailure('restore the backup', e);
    } finally {
        btn.disabled = false;
        btn.innerHTML = origHtml;
    }
}

function _initFullBackupControls() {
    const download = document.getElementById('downloadFullBackupBtn');
    const restore = document.getElementById('restoreFullBackupBtn');
    const input = document.getElementById('fullBackupFile');
    if (!download || !restore || !input) return;
    download.addEventListener('click', downloadFullBackup);
    restore.addEventListener('click', () => input.click());
    input.addEventListener('change', () => {
        const file = input.files && input.files[0];
        input.value = '';
        if (file) restoreFullBackup(file);
    });
}

async function refreshBackupsPanel() {
    const panel = document.getElementById('backupRestorePanel');
    if (!panel) return;
    panel.innerHTML = '<div class="text-muted small"><span class="spinner-border spinner-border-sm me-1"></span>Checking for backups…</div>';
    try {
        const data = await apiGet('/api/settings/backups');
        const pending = document.getElementById('fullBackupPending');
        if (pending) pending.hidden = !data.markers_restore_pending;
        const files = data.files || [];
        if (!files.length) {
            panel.innerHTML = '<div class="text-muted small">No config files to back up yet.</div>';
            return;
        }
        // One row per managed file (a dropdown, not one row per snapshot), so frequent saves don't grow the panel.
        const blocks = files.map((f, idx) => {
            const liveAge = _formatBackupTime(f.live_mtime);
            const headerBadge = f.bak_newer
                ? '<span class="badge backup-badge ms-2" title="The newest backup is newer than the current file.">backup is newer</span>'
                : (f.has_bak ? '' : '<span class="badge backup-badge ms-2">no backups yet</span>');

            const backups = f.backups || [];
            const selectId = 'backupSelect-' + idx;
            const selectHtml = backups.length
                ? `
                    <div class="backup-controls">
                        <span class="backup-count">${countNoun(backups.length, 'backup')}</span>
                        <select id="${selectId}" class="form-select form-select-sm" data-no-autosave
                                aria-label="Backup for ${escapeHtml(f.name)}">
                            ${backups.map((b) => {
                                const unreadable = b.readable === false;
                                const label = escapeHtml(_formatBackupLabel(b))
                                    + (b.legacy ? ' (legacy)' : '')
                                    + (unreadable ? " (can't be read)" : '');
                                return `<option value="${escapeHtml(b.filename)}"${unreadable ? ' disabled' : ''}>${label}</option>`;
                            }).join('')}
                        </select>
                        <button type="button" class="btn btn-sm btn-outline-secondary flex-shrink-0"
                                data-restore-file="${escapeHtml(f.name)}"
                                data-restore-select="${selectId}"${backups.some((b) => b.readable !== false) ? '' : ' disabled'}>
                            <i class="bi bi-arrow-counterclockwise me-1"></i>Restore selected
                        </button>
                    </div>
                `
                : '<div class="backup-empty">No backups yet. One is made the next time you save.</div>';

            return `
                <div class="backup-row">
                    <div class="backup-file">
                        <code>${escapeHtml(f.name)}</code>${headerBadge}
                        <div class="backup-live">Current file saved: ${escapeHtml(liveAge)}</div>
                    </div>
                    ${selectHtml}
                </div>
            `;
        }).join('');
        panel.innerHTML = blocks;
        panel.querySelectorAll('[data-restore-file]').forEach((btn) => {
            btn.addEventListener('click', async (ev) => {
                const target = ev.currentTarget;
                const file = target.dataset.restoreFile;
                const select = document.getElementById(target.dataset.restoreSelect);
                const backup = select ? select.value : '';
                if (!file || !backup) return;
                if (!await appConfirm(`Restore ${file} from ${backup}? The current contents are saved as a backup first, so you can undo this restore.`, { title: 'Restore backup', confirmText: 'Restore', variant: 'warning' })) return;
                target.disabled = true;
                const origHtml = target.innerHTML;
                target.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Restoring…';
                try {
                    const result = await apiPost('/api/settings/backups/restore', { file, backup });
                    const warning = result && result.warning;
                    _reloadAfterRestore(`${file} restored from ${backup}.${warning ? ` ${warning}` : ''}`, warning ? 'warning' : 'success');
                } catch (e) {
                    showFailure('restore the backup', e);
                    target.disabled = false;
                    target.innerHTML = origHtml;
                }
            });
        });
    } catch (e) {
        panel.innerHTML = `<div class="text-warning small"><i class="bi bi-exclamation-triangle me-1"></i>Couldn't list backups: ${escapeHtml((e && e.message) || "The app didn't answer. Check the Logs page.")}</div>`;
    }
}

// The backup limits save themselves, one at a time: a limit nobody has set here follows the container's environment,
// and saving the other one must not write a value over it. One that couldn't be read can't be edited.
async function _initBackupRetentionControls() {
    const fields = [['configBackupKeep', 'config_backup_keep'], ['configBackupMaxAgeDays', 'config_backup_max_age_days']]
        .map(([id, key]) => [document.getElementById(id), key]);
    if (fields.some(([input]) => !input)) return;
    // The input event makes the buttons beside a field follow it.
    const show = (input, value) => {
        input.value = value;
        input.dispatchEvent(new Event('input', { bubbles: true }));
    };
    fields.forEach(([input]) => {
        // Saved here; auto-save must leave them alone. Set before the first await, so before auto-save binds.
        input.setAttribute('data-no-autosave', '');
        input.disabled = true;
        show(input, '');
    });
    let stored;
    try {
        stored = await apiGet('/api/settings');
    } catch (e) {
        showFailure('load the backup settings', e);
        return;
    }
    fields.forEach(([input, key]) => {
        input.disabled = false;
        show(input, stored[key]);
        input.addEventListener('change', async () => {
            const typed = parseInt(input.value, 10);
            if (!Number.isFinite(typed)) {
                show(input, stored[key]);
                return;
            }
            const value = Math.min(Number(input.max), Math.max(Number(input.min), typed));
            show(input, value);
            try {
                await apiPost('/api/settings', { [key]: value });
                stored[key] = value;
                showToast('Saved', 'Backup settings saved.', 'success');
            } catch (e) {
                showFailure('save the backup settings', e);
            }
        });
    });
}

document.addEventListener('DOMContentLoaded', () => {
    // On every page: a restored access token sends the reload to sign-in first, and sign-in lands elsewhere.
    _showRestoreNotice();
    if (document.getElementById('backupRestorePanel')) {
        refreshBackupsPanel();
        _initFullBackupControls();
        const btn = document.getElementById('refreshBackupsBtn');
        if (btn) btn.addEventListener('click', refreshBackupsPanel);
        _initBackupRetentionControls();
    }
    // Tooltips are initialised here for every page. For elements added after page load, call
    // window._initBootstrapTooltips(scope), see below.
    _initBootstrapTooltips(document);

    // Config-health banner (issue #278): runs on every page so a
    // read-only /config is visible even on the Settings/Schedules
    // pages, not just the dashboard. Polled so it clears once the user
    // fixes permissions (no restart needed).
    if (document.getElementById('configHealthBanner')) {
        checkConfigHealth();
        startPoller(checkConfigHealth, 60000);
    }
});

/**
 * Fetch config-dir health and render the global banner.
 * Red (danger) when /config isn't writable: the app can't save anything;
 * yellow (warning) for non-fatal advisories (network fs, low space).
 * Clears when everything is healthy. Media folders with a problem are a
 * card in the bell (notifications.py), not a banner.
 */
async function checkConfigHealth() {
    const banner = document.getElementById('configHealthBanner');
    if (!banner) return;
    // It runs in the background on every page, the setup wizard included, so it never sends anyone to sign in. An
    // answer it can't use leaves the banner as it was.
    const { ok, data } = await apiRequest('GET', '/api/system/config-health', undefined, { signInOn401: false });
    if (!ok || !data) return;
    const cfg = data.config || {};
    const cards = [];

    if (cfg.writable === false) {
        cards.push(`
            <div class="alert alert-danger d-flex align-items-start mb-2" role="alert">
                <i class="bi bi-x-octagon-fill me-2 mt-1"></i>
                <div>
                    <div class="fw-semibold">${escapeHtml(cfg.detail || "Config folder isn't writable")}</div>
                    <div class="small mt-1">${escapeHtml(cfg.hint || '')}</div>
                    <div class="small mt-1 text-muted">Settings, schedules, and job history can't be saved until this is fixed.</div>
                </div>
            </div>`);
    }
    // Advisories are opinions about the setup, not failures — the app works.
    // Each can be dismissed forever. (The writable=false card above cannot: it
    // is the reason nothing saves.)
    (cfg.warnings || []).forEach((w) => {
        const kind = escapeHtml(w.kind || '');
        cards.push(`
            <div class="alert alert-warning d-flex align-items-start mb-2" role="alert">
                <i class="bi bi-exclamation-triangle-fill me-2 mt-1"></i>
                <div class="small flex-grow-1">${escapeHtml(w.message || '')}</div>
                <button type="button" class="btn-close ms-2" aria-label="Dismiss this advisory"
                        title="Dismiss. This won't show again."
                        data-dismiss-config-warning="${kind}"></button>
            </div>`);
    });
    // The cards are alerts: putting the same ones in again would make a screen reader repeat them and drop the focus.
    const html = cards.join('');
    if (banner._html === html) return;
    banner._html = html;
    banner.innerHTML = html;
    banner.classList.toggle('d-none', !html);

    banner.querySelectorAll('[data-dismiss-config-warning]').forEach((btn) => {
        btn.addEventListener('click', () => {
            const kind = btn.getAttribute('data-dismiss-config-warning');
            // Hidden before the answer. Clearing _html lets the next poll bring it back if the app didn't keep the choice.
            btn.closest('.alert')?.remove();
            banner._html = null;
            banner.classList.toggle('d-none', !banner.querySelector('.alert'));
            apiRequest('POST', '/api/system/config-health/dismiss', { kind }, { signInOn401: false });
        });
    });
}
window.checkConfigHealth = checkConfigHealth;

/**
 * App-wide ⓘ rule. Every info icon uses the `.info-icon` class:
 *   - hover shows one short sentence (its `title`);
 *   - when a detail is attached, the hover text ends with "Click for more.", the icon gets `.info-icon-more`
 *     (pointer cursor + chevron) and a click opens the shared #globalInfoModal;
 *   - with no detail, a click does nothing and the cursor stays default.
 *
 * A detail is attached by any of: a `_explanationHtml` DOM property (set by JS), `data-explain-template="<id>"`
 * naming one `<template>` or several separated by spaces (shown one after another), or a `data-explain-html` attribute. Authors write only the short sentence; the suffix
 * and the class come from `_applyInfoIconAffordance`, so an ⓘ can't say "click" when a click does nothing.
 */
const INFO_ICON_MORE_HINT = 'Click for more.';
// Hand-written variants of the hint from before the helper owned it; stripped so it is never doubled.
const INFO_ICON_HINT_SUFFIX_RE = /\s*(?:[—–-]\s*)?click for (?:more|details)\.?\s*$/i; // prose-ok: matches backend text

function _infoIconDetailHtml(el) {
    if (el._explanationHtml) return el._explanationHtml;
    const tplId = el.dataset.explainTemplate;
    if (tplId) {
        const html = tplId.split(' ').map((id) => document.getElementById(id)?.innerHTML || '').join('');
        if (html.trim()) return html;
    }
    return el.dataset.explainHtml || '';
}

function _infoIconHint(el) {
    // Bootstrap moves `title` into `data-bs-original-title` once a tooltip exists.
    const text = el.getAttribute('data-bs-original-title') ?? el.getAttribute('title') ?? '';
    return text.replace(INFO_ICON_HINT_SUFFIX_RE, '').trim();
}

function _applyInfoIconAffordance(el) {
    const hasDetail = !!_infoIconDetailHtml(el);
    el.classList.toggle('info-icon-more', hasDetail);
    let hint = _infoIconHint(el);
    if (hasDetail) {
        if (hint && !/[.!?]$/.test(hint)) hint += '.';
        hint = hint ? `${hint} ${INFO_ICON_MORE_HINT}` : INFO_ICON_MORE_HINT;
    }
    const attr = el.hasAttribute('data-bs-original-title') ? 'data-bs-original-title' : 'title';
    if ((el.getAttribute(attr) || '') !== hint) el.setAttribute(attr, hint);
    if (!el.hasAttribute('aria-label')) el.setAttribute('aria-label', hint || 'More information');
}

// A title alone is not reliably announced on a focusable control, so icon-only buttons get it as their name.
function _labelIconOnlyButtons(root) {
    root.querySelectorAll('button[title]:not([aria-label])').forEach((btn) => {
        if (!btn.textContent.trim()) btn.setAttribute('aria-label', btn.getAttribute('title'));
    });
}
window._applyInfoIconAffordance = _applyInfoIconAffordance;

/**
 * Initialise Bootstrap tooltips on every `[data-bs-toggle="tooltip"]`
 * element under ``scope`` (defaults to the whole document), after
 * applying the ⓘ rule above to every `.info-icon` there. Safe to
 * call multiple times — Bootstrap's `Tooltip.getInstance(el)` short-
 * circuits if a tooltip already exists for the element.
 *
 * Pages with dynamic content (modals, library refreshes, etc.) should
 * call this after the new DOM lands so the tooltips render.
 */
function _initBootstrapTooltips(scope) {
    const root = scope || document;
    const icons = Array.from(root.querySelectorAll('.info-icon'));
    if (root.classList && root.classList.contains('info-icon')) icons.push(root);
    icons.forEach(_applyInfoIconAffordance);
    _labelIconOnlyButtons(root);
    if (typeof bootstrap === 'undefined' || !bootstrap.Tooltip) return;
    root.querySelectorAll('[data-bs-toggle="tooltip"]').forEach((el) => {
        if (!bootstrap.Tooltip.getInstance(el)) {
            new bootstrap.Tooltip(el);
        }
    });
}
window._initBootstrapTooltips = _initBootstrapTooltips;

// Call before replacing `scope`'s HTML: a tooltip open on a removed element otherwise stays on screen.
function _disposeBootstrapTooltips(scope) {
    if (!scope || typeof bootstrap === 'undefined' || !bootstrap.Tooltip) return;
    scope.querySelectorAll('[data-bs-toggle="tooltip"]').forEach((el) => {
        const tip = bootstrap.Tooltip.getInstance(el);
        if (tip) tip.dispose();
    });
}

function _openGlobalInfoModal({ title, html, docsHref }) {
    const modalEl = document.getElementById('globalInfoModal');
    if (!modalEl || typeof bootstrap === 'undefined' || !bootstrap.Modal) return;
    const titleEl = document.getElementById('globalInfoTitle');
    const bodyEl = document.getElementById('globalInfoBody');
    const docsLink = document.getElementById('globalInfoDocsLink');
    if (titleEl) titleEl.textContent = title || 'About this setting';
    // innerHTML is safe here UNDER A STRICT CONTRACT: explanation
    // strings must be built from constant literals only. Never
    // interpolate user / library / path / URL data into this field —
    // tooltip / label fields are text-escaped elsewhere, but
    // `explanation` is not. Sources today: backend _FLAG_METADATA
    // dicts (static prose), <template> elements (authored inline),
    // data-explain-html attrs (authored inline). A future contributor
    // adding `f"<p>Library {lib_name}…</p>"` to an explanation would
    // silently open XSS. Keep it literal.
    if (bodyEl) {
        bodyEl.innerHTML = html
            || '<p class="text-muted">No detailed explanation available.</p>';
    }
    if (docsLink) {
        if (docsHref) {
            docsLink.href = docsHref;
            docsLink.classList.remove('d-none');
        } else {
            docsLink.classList.add('d-none');
        }
    }
    // openModal() first: paused traps wake (and refocus their dialog) before focus goes back to the ⓘ. Bootstrap
    // restores focus only for its own data-api triggers, not for dialogs opened from script.
    const opener = document.activeElement;
    openModal(modalEl);
    modalEl.addEventListener('hidden.bs.modal', () => {
        if (opener && opener.isConnected && typeof opener.focus === 'function') opener.focus();
    }, { once: true });
}

// `.info-modal-link` is a text link ("See how decisions are made") that opens a detail the same way an ⓘ does.
document.addEventListener('click', (ev) => {
    const btn = ev.target.closest('.info-icon, .info-modal-link');
    if (!btn) return;
    // XSS contract: see _openGlobalInfoModal — detail HTML is authored, never built from user data.
    const html = _infoIconDetailHtml(btn);
    if (!html) return;
    ev.preventDefault();
    _openGlobalInfoModal({
        title: btn.dataset.explainTitle || _infoIconHint(btn) || 'About this setting',
        html,
        docsHref: btn.dataset.explainDocs || '',
    });
});
window._openGlobalInfoModal = _openGlobalInfoModal;
// Explicit export so non-app.js scripts (servers.js, schedule_modal.js,
// inline templates) can call ``window.appConfirm(...)`` without relying
// on top-level-script-functions-become-globals semantics.
window.appConfirm = appConfirm;
