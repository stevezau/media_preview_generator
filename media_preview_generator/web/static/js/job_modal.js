// =========================================================================
// Job Details dialog: the Logs and Files tabs of one job.
//
// Loaded after app.js (base.html), whose globals it uses: jobs, the JOB_KIND_* and server maps, escapeHtml,
// apiGet, the toasts and the badge renderers.
// =========================================================================

let logsRefreshInterval = null;

let _rawLogs = [];
let _logsModalJobId = null;
let _modalJobSnapshot = null;
let _modalOpenSequence = 0;

// Queue filters and pagination must not limit an already-open job record.
function _modalJob(jobId = _logsModalJobId) {
    const queued = jobs.find(job => job.id === jobId);
    if (queued) {
        if (jobId === _logsModalJobId) _modalJobSnapshot = queued;
        return queued;
    }
    return _modalJobSnapshot?.id === jobId ? _modalJobSnapshot : null;
}
// On a retry chain, the attempt picked in the Attempts row. The log functions read that attempt's own log.
let _logsModalAttemptId = null;
let _logsTotalLines = 0;
let _logsLoadedOffset = 0;
let _logsKnownCount = 0;
// Moves on whenever the loaded lines are replaced, so an answer to an older request is dropped.
let _logsLoadToken = 0;
// Log requests in flight: the 5 s poll waits for them, so two answers never append the same lines.
let _logsRequests = 0;
const _LOGS_CHUNK_SIZE = 500;

function _logsTargetId() {
    return _logsModalAttemptId || _logsModalJobId;
}

function _isFinalStatus(status) {
    return status === 'completed' || status === 'failed' || status === 'cancelled';
}

// Writes markup only when it changed: the open dialog is redrawn every 5 s, and a rewrite drops focus and tooltips.
function _setHtml(el, html) {
    if (el._renderedHtml === html && el.firstChild) return false;
    el._renderedHtml = html;
    el.innerHTML = html;
    return true;
}

// Time from a job's start (or creation) to its end, or to now while it is pending or running. '' when unknown: a
// failed or cancelled job can lack completed_at, and counting on from its start would invent a duration.
function _jobDurationLabel(job) {
    if (!job) return '';
    const startStr = job.started_at || job.created_at;
    if (!startStr) return '';
    const start = new Date(startStr).getTime();
    if (!Number.isFinite(start)) return '';
    const endStr = job.completed_at;
    let end;
    if (endStr) {
        end = new Date(endStr).getTime();
        if (!Number.isFinite(end)) return '';
    } else if (job.status === 'running' || job.status === 'pending') {
        end = Date.now();
    } else {
        return '';
    }
    return formatDuration(Math.round((end - start) / 1000));
}

// A retry chain's attempts count the original: retry N is attempt N+1, of at most maxRetries+1.
function _attemptOrdinal(retry, maxRetries) {
    return { number: retry + 1, total: maxRetries + 1 };
}

// Title, status, Job ID and chips (job type, source, server, duration, attempts).
function _renderModalHeader(job) {
    const headerEl = document.getElementById('logsModalHeader');
    if (!headerEl) return;
    const dialog = document.getElementById('logsModal');
    if (dialog) dialog.dataset.kind = _hasOwnRunner(job) ? job.kind : JOB_KIND_PREVIEWS;
    if (!job) {
        _setHtml(headerEl, '<h5 class="modal-title mb-0">Job details</h5>');
        return;
    }
    const cfg = job.config || {};
    const isChain = !!cfg.is_retry_chain;
    const title = cfg.retry_basename || job.library_name || '(Unknown job)';
    const meta = (typeof _statusMeta === 'function')
        ? _statusMeta(job.status)
        : { label: job.status || '?', cls: 'bg-secondary', tip: '' };
    const tone = ({ 'bg-success': 'ok', 'bg-danger': 'bad', 'bg-warning': 'warn', 'bg-primary': 'run', 'bg-info': 'run' })[meta.cls.split(' ')[0]] || '';
    const statusBadge = `<span class="ov-pill ${tone}"`
        + (meta.tip ? ` title="${escapeHtml(meta.tip)}"` : '')
        + `>${escapeHtml(meta.label)}</span>`;

    const chips = [];
    if (typeof _jobKindBadgeHtml === 'function') {
        chips.push(_jobKindBadgeHtml(job));
    }
    if (cfg.source) {
        const source = _triggerSource(cfg.source);
        chips.push('<span class="ov-tag" title="' + escapeHtml(source.title) + '">'
            + '<i class="bi bi-' + source.icon + '" aria-hidden="true"></i>' + escapeHtml(source.label) + '</span>');
    }
    if (job.server_name) {
        chips.push('<span class="ov-tag">'
            + escapeHtml(job.server_name) + '</span>');
    }
    // The duration ticks on every redraw, so it is written into its own element after the markup.
    const dur = _jobDurationLabel(job);
    if (dur) {
        chips.push('<span class="ov-tag">'
            + '<i class="bi bi-clock" aria-hidden="true"></i><span class="job-duration"></span></span>');
    }
    if (isChain) {
        // While the next retry is waiting, ``retry_attempt`` is that retry's number, so it has not run yet.
        const ra = _chainRetriesStarted(job, cfg);
        const attempts = _attemptOrdinal(ra, cfg.retry_max_attempts || 5);
        let runsLabel = ra
            ? attempts.number + ' attempts · 1 original + ' + ra + ' retr' + (ra === 1 ? 'y' : 'ies')
            : '1 attempt · original only';
        if (_chainRetryIsWaiting(job, cfg)) runsLabel += ' · retry ' + (cfg.retry_attempt || 0) + ' scheduled';
        chips.push('<span class="ov-tag">'
            + '<i class="bi bi-arrow-clockwise" aria-hidden="true"></i>' + escapeHtml(runsLabel)
            + ' <span class="ov-faint">/ ' + attempts.total + ' max</span></span>');
    }

    // The id stays ``logsJobId``: the dialog's ``aria-describedby`` points at it.
    const jid = escapeHtml(job.id || '');
    const jidBlock = '<div class="ov-jobid" id="logsJobId">'
        + '<span title="Job ID">' + jid + '</span>'
        + '<button type="button" class="ov-ibtn" title="Copy Job ID" aria-label="Copy Job ID"'
        + ' onclick="onCopyJobId(\'' + escapeHtml(job.id || '') + '\', this)">'
        + '<i class="bi bi-clipboard" aria-hidden="true"></i>'
        + '</button>'
        + '</div>';

    _setHtml(headerEl,
        '<div class="job-details-title-row">'
        +   '<h5 class="modal-title job-details-title mb-0">' + escapeHtml(title) + '</h5>'
        +   statusBadge
        +   jidBlock
        + '</div>'
        + (chips.length
            ? '<div class="job-details-meta">' + chips.join('') + '</div>'
            : ''));
    const durationEl = headerEl.querySelector('.job-duration');
    if (durationEl) durationEl.textContent = dur;
}

// True while the chain head is waiting for its next retry (counting down, or queued for a slot).
function _chainRetryIsWaiting(job, cfg) {
    return job.status === 'pending' && (cfg.last_outcome === 'scheduled' || cfg.last_outcome === 'queued_for_slot');
}

// Retries that have actually started: the head's counter names the NEXT retry while one is waiting.
function _chainRetriesStarted(job, cfg) {
    const ra = cfg.retry_attempt || 0;
    return _chainRetryIsWaiting(job, cfg) ? Math.max(0, ra - 1) : ra;
}

// Outcomes that explain why "processed" is not "generated"; clean outcomes (generated, already existed) add nothing.
// Their labels are STATUS_META's, the same as on the Files badges.
const _FILES_BREAKDOWN_OUTCOMES = [
    'skipped_not_indexed',
    'skipped_file_not_found',
    'skipped_source_gone',
    'skipped_excluded',
    'skipped_invalid_hash',
    'no_media_parts',
    'failed',
];

// " · Gone from disk × 1 · 2 still waiting on Plex chapters", or '' when everything finished cleanly.
function _filesBreakdownSuffix(job) {
    const outcome = (job.progress && job.progress.outcome) || {};
    const parts = [];
    for (const key of _FILES_BREAKDOWN_OUTCOMES) {
        const n = Number(outcome[key]) || 0;
        if (n > 0) parts.push(_statusMeta(key).label + ' × ' + n.toLocaleString());
    }
    let chapterWaits = 0;
    for (const publisher of job.publishers || []) {
        const retryable = (publisher.retryable_counts || {}).published_pending_chapters;
        const counted = retryable !== undefined ? retryable : (publisher.counts || {}).published_pending_chapters;
        chapterWaits += Number(counted) || 0;
    }
    if (chapterWaits > 0) parts.push(chapterWaits.toLocaleString() + ' still waiting on Plex chapters');
    return parts.length ? ' · ' + parts.join(' · ') : '';
}

function _renderModalContext(job) {
    const context = document.getElementById('jobDetailsContext');
    const body = document.getElementById('jobDetailsContextBody');
    const errorBox = document.getElementById('jobDetailsError');
    const liveHint = document.getElementById('logsLiveHint');
    if (!context || !body) return;
    context.hidden = !job;
    if (liveHint) liveHint.hidden = !(job && job.status === 'running');
    if (errorBox) {
        errorBox.hidden = !(job && job.error);
        _setHtml(errorBox, job && job.error ? '<b>Job error</b>' + escapeHtml(job.error) : '');
    }
    if (!job) { _setHtml(body, ''); return; }
    const cfg = job.config || {};
    const progress = job.progress || {};
    const rows = [];
    const add = (label, value) => rows.push('<div><dt>' + label + '</dt><dd>' + escapeHtml(String(value)) + '</dd></div>');
    const processed = Number(progress.processed_items) || 0;
    const total = Number(progress.total_items) || 0;
    const filesText = total ? processed.toLocaleString() + ' of ' + total.toLocaleString() + ' processed' : processed.toLocaleString() + ' processed · total unknown';
    add('Files', filesText + _filesBreakdownSuffix(job));
    add('Priority', PRIORITY_LABELS[job.priority] || 'Not recorded');
    const requested = cfg.webhook_paths || cfg.file_paths;
    const requestedCount = Number(cfg.file_paths_count) || (Array.isArray(requested) ? requested.length : 0);
    if (requestedCount) add('Requested paths', requestedCount.toLocaleString());
    for (const [field, label] of [['created_at', 'Created'], ['started_at', 'Started'], ['completed_at', 'Finished']]) {
        if (job[field]) add(label, typeof formatDate === 'function' ? formatDate(job[field]) : job[field]);
    }
    const waitReason = cfg.resource_wait?.reason;
    const current = waitReason || progress.current_item;
    const active = job.status === 'running' || job.status === 'pending';
    const activityLabel = waitReason ? 'Waiting' : active ? 'Current activity' : 'Last activity';
    const activity = current || progress.current_file
        ? '<div class="ov-cur"><span class="ov-k">' + activityLabel + '</span>'
            + (current ? '<span>' + escapeHtml(current) + '</span>' : '')
            + (progress.current_file ? '<details class="job-file-path"><summary>Current file path</summary><code>' + escapeHtml(progress.current_file) + '</code></details>' : '')
            + '</div>'
        : '';
    const pathWasOpen = body.querySelector('details.job-file-path')?.open;
    if (_setHtml(body, '<dl class="job-details-facts">' + rows.join('') + '</dl>' + activity) && pathWasOpen) {
        body.querySelector('details.job-file-path')?.setAttribute('open', '');
    }
}

// The per-server results block above the tabs.
function _renderModalPublishers(job) {
    const block = document.getElementById('logsModalPublishers');
    if (block) {
        const html = job ? _renderPublishersBlock(job, { filterLinks: true }) : '';
        if (block._renderedHtml !== html) {
            _disposeBootstrapTooltips(block);
            block._renderedHtml = html;
            block.innerHTML = html;
            _initBootstrapTooltips(block);
        }
    }
    const slowPathNote = document.getElementById('jobSlowPathNote');
    if (slowPathNote) _setHtml(slowPathNote, job ? _renderSlowPathNote(job) : '');
    const resultDetails = document.getElementById('jobServerResults');
    if (resultDetails) {
        resultDetails.hidden = !block?.textContent.trim();
        const count = block?.querySelectorAll('.job-server-results').length || 0;
        document.getElementById('jobServerResultsCount').textContent = count ? `${count} ${count === 1 ? 'server' : 'servers'}` : '';
    }
}

// Everything above the tabs, and the footer's buttons: drawn when the dialog opens and again on every poll.
function _renderModalJob(job) {
    _renderModalHeader(job);
    _renderModalContext(job);
    _renderModalPublishers(job);
    _updateOperatorActions(job);
    const outcomeFilter = document.getElementById('fileOutcomeFilter');
    if (outcomeFilter) _showFileOutcomesForKind(outcomeFilter, job ? job.kind : '', job);
}

// Says whose log is shown when a retry attempt is picked. The label is the picked pill's own title.
function _renderLogsSubtitle() {
    const el = document.getElementById('logsSubtitle');
    if (!el) return;
    const job = _modalJob();
    const isChain = !!(job && job.config && job.config.is_retry_chain);
    if (!isChain || !_logsModalAttemptId || _logsModalAttemptId === _logsModalJobId) {
        el.classList.add('d-none');
        el.innerHTML = '';
        return;
    }
    const pill = document.querySelector('button.attempts-pill[data-attempt-id="' + CSS.escape(_logsModalAttemptId) + '"]');
    if (!pill) {
        el.classList.add('d-none');
        el.innerHTML = '';
        return;
    }
    const label = pill.getAttribute('title') || pill.getAttribute('aria-label') || 'Selected attempt';
    el.classList.remove('d-none');
    el.innerHTML = '<i class="bi bi-funnel me-1"></i>Showing logs for '
        + '<strong>' + escapeHtml(label) + '</strong>';
}

// Copy the Job ID to the clipboard and flash the button when the copy worked.
async function onCopyJobId(jobId, btn) {
    if (!jobId) return;
    if (!await copyToClipboard(jobId, 'Job ID copied')) return;
    if (btn) {
        const icon = btn.querySelector('i');
        if (icon) {
            const orig = icon.className;
            icon.className = 'bi bi-clipboard-check text-success';
            setTimeout(() => { icon.className = orig; }, 1200);
        }
    }
}
window.onCopyJobId = onCopyJobId;

// Footer buttons for the job's state; one that doesn't apply is hidden, not disabled:
//   * retry chain waiting for its next retry -> Retry now + Stop retrying
//   * retry chain pending or running         -> Stop retrying
//   * finished job                           -> Re-run job
function _updateOperatorActions(job) {
    const retryBtn = document.getElementById('opActionRetryNow');
    const cancelBtn = document.getElementById('opActionCancelChain');
    const reprocessBtn = document.getElementById('opActionReprocess');
    if (!retryBtn || !cancelBtn) return;

    retryBtn.classList.add('d-none');
    cancelBtn.classList.add('d-none');
    if (reprocessBtn) reprocessBtn.classList.add('d-none');
    if (!job) return;

    const cfg = job.config || {};
    const isChain = !!cfg.is_retry_chain;
    const status = job.status || '';
    const progress = job.progress || {};
    const hasPendingRetry = isChain && status === 'pending' && progress.retry_eta;
    const isActiveChain = isChain && (status === 'pending' || status === 'running');

    if (hasPendingRetry) retryBtn.classList.remove('d-none');
    if (isActiveChain) cancelBtn.classList.remove('d-none');
    if (reprocessBtn && _isFinalStatus(status)) {
        reprocessBtn.classList.remove('d-none');
    }
}

async function onOperatorReprocess() {
    const jobId = _logsModalJobId;
    const btn = document.getElementById('opActionReprocess');
    if (!jobId || btn?.disabled) return;
    if (btn) btn.disabled = true;
    try {
        await reprocessJob(jobId);
    } finally {
        if (btn) btn.disabled = false;
    }
}

// Redraws the open dialog after one of its own buttons changed the job, without waiting for the poll.
async function _redrawAfterAction(jobId) {
    const opening = _modalOpenSequence;
    const job = await _reloadModalJob(jobId);
    if (opening !== _modalOpenSequence || !job) return;
    _renderModalJob(job);
    _syncAttemptsRow(job);
}

async function onOperatorRetryNow() {
    const jobId = _logsModalJobId;
    if (!jobId) return;
    const btn = document.getElementById('opActionRetryNow');
    if (btn) { btn.disabled = true; btn.classList.add('disabled'); }
    try {
        await retryNowFromRow(jobId);
        await _redrawAfterAction(jobId);
    } finally {
        if (btn) { btn.disabled = false; btn.classList.remove('disabled'); }
    }
}

async function onOperatorCancelChain() {
    const jobId = _logsModalJobId;
    if (!jobId) return;
    if (!await appConfirm('Stop retrying this file? Any attempt running now is cancelled.',
        { title: 'Stop retrying', confirmText: 'Stop retrying', cancelText: 'Keep going' })) {
        return;
    }
    const btn = document.getElementById('opActionCancelChain');
    if (btn) { btn.disabled = true; btn.classList.add('disabled'); }
    try {
        await requestJobCancel(jobId);
        await _redrawAfterAction(jobId);
    } catch (err) {
        console.error('cancel-chain failed:', err);
        showFailure('stop retrying', err);
    } finally {
        if (btn) { btn.disabled = false; btn.classList.remove('disabled'); }
    }
}

// Keeps the address a link to what the dialog shows (?job, ?attempt, ?tab), without adding history entries.
// A null jobId takes those three out again.
function _replaceModalState(jobId, attemptId, tab) {
    const url = new URL(window.location.href);
    for (const key of ['job', 'attempt', 'tab']) url.searchParams.delete(key);
    if (jobId) {
        url.searchParams.set('job', jobId);
        if (attemptId) url.searchParams.set('attempt', attemptId);
        // Logs is the tab the dialog opens on, so the link leaves it out.
        if (tab && tab !== 'logs') url.searchParams.set('tab', tab);
    }
    history.replaceState(history.state, '', url);
}

// Opens the dialog for a ``?job=<id>`` address. app.js calls it after the first jobs load.
function _autoOpenModalFromUrl() {
    const params = new URLSearchParams(window.location.search);
    const jobId = params.get('job');
    if (!jobId) return;
    showLogsModal(jobId, { attemptId: params.get('attempt'), tab: params.get('tab') });
}

function openJobDetails(jobId, tab = 'logs', fileView = 'results') {
    showLogsModal(jobId, { tab: tab === 'files' ? 'files' : 'logs', fileView });
}

// The job's latest record: the queue's row, or read from the server when the queue's page doesn't have it.
async function _reloadModalJob(jobId) {
    if (!jobs.some(job => job.id === jobId)) {
        try {
            const fresh = await apiGet('/api/jobs/' + encodeURIComponent(jobId));
            if (jobId === _logsModalJobId) _modalJobSnapshot = fresh;
        } catch (_) { /* Keep the last known job; the next poll tries again. */ }
    }
    return _modalJob(jobId);
}

function _hideAttemptsRow() {
    const wrap = document.getElementById('attemptsDropdownWrap');
    if (!wrap) return;
    wrap.classList.add('d-none');
    document.getElementById('attemptsDropdown').replaceChildren();
    const reason = document.getElementById('retryReasonSubtitle');
    if (reason) { reason.className = 'd-none small text-muted mt-2'; reason.textContent = ''; }
    const hint = document.getElementById('attemptsHint');
    if (hint) {
        hint.className = 'badge attempts-state-chip d-none';
        hint.textContent = '';
    }
}

// Shows the Attempts row on a retry chain (loading it the first time) and hides it on any other job.
function _syncAttemptsRow(job, attemptId) {
    const wrap = document.getElementById('attemptsDropdownWrap');
    if (!wrap) return;
    if (!job?.config?.is_retry_chain) {
        _hideAttemptsRow();
    } else if (wrap.classList.contains('d-none')) {
        wrap.classList.remove('d-none');
        _loadAttemptsDropdown(job.id, attemptId);
    } else {
        _refreshAttemptsDropdown(job.id);
    }
}

// Redraws the open dialog every 5 s until its job has finished and the last log lines are read. A retry chain is
// polled for as long as it is open: it goes back to pending between retries.
function _startModalPoll(jobId, opening) {
    let status = _modalJob(jobId)?.status;
    let ticking = false;
    const timer = setInterval(async function() {
        if (ticking || opening !== _modalOpenSequence) return;
        ticking = true;
        try {
            const job = await _reloadModalJob(jobId);
            if (opening !== _modalOpenSequence || !job) return;
            if (job.status === 'running' && status !== 'running') document.getElementById('logsAutoScroll').checked = true;
            status = job.status;
            _renderModalJob(job);
            _syncAttemptsRow(job);
            const logsRead = await pollNewLogs();
            if (opening !== _modalOpenSequence) return;
            // Also while the Logs tab is in front, so the Files tab is current when it is opened.
            if (_fileResultsLoaded) await refreshFileResults({ poll: true });
            if (logsRead && _isFinalStatus(job.status) && !job.config?.is_retry_chain) clearInterval(timer);
        } finally {
            ticking = false;
        }
    }, 5000);
    logsRefreshInterval = timer;
}

async function showLogsModal(targetId, { attemptId = null, tab = null, fileView = 'results' } = {}) {
    if (!targetId) return;
    const opening = ++_modalOpenSequence;
    let targetJob = jobs.find(job => job.id === targetId);
    if (!targetJob) {
        try {
            targetJob = await apiGet('/api/jobs/' + encodeURIComponent(targetId));
        } catch (error) {
            if (opening === _modalOpenSequence) showFailure('load this job', error);
            return;
        }
        if (opening !== _modalOpenSequence) return;
    }
    _modalJobSnapshot = targetJob;
    _logsModalJobId = targetId;
    _logsModalAttemptId = null;
    const job = _modalJob(targetId);

    document.getElementById('logsSearchInput').value = '';
    _resetLogsState();

    // Reset the Files tab
    _fileResultsActiveFilter = '';
    _fileView = fileView === 'requested' ? 'requested' : 'results';
    _fileResultsLoaded = false;
    _fileRequestSequence++;
    _filePage = 1;
    _fileProcessedTotal = 0;
    _fileTruncatedOutcomes = [];
    _fileRowsShown = null;
    _syncFilesTabCount();
    document.getElementById('fileResultsBody').innerHTML =
        '<tr><td colspan="5" class="text-muted text-center">Click to load file results</td></tr>';
    document.getElementById('fileResultsCount').textContent = '';
    document.getElementById('fileResultsSearch').value = '';
    const outcomeFilter = document.getElementById('fileOutcomeFilter');
    if (outcomeFilter) outcomeFilter.value = '';
    document.getElementById('filePaginationFooter')?.classList.add('d-none');

    _renderModalJob(job);
    const resultDetails = document.getElementById('jobServerResults');
    if (resultDetails) resultDetails.open = !window.matchMedia('(max-width:767.98px)').matches;
    _configureFileView();
    _renderLogsSubtitle();
    _hideAttemptsRow();
    _syncAttemptsRow(job, attemptId);

    if (tab) {
        const btn = document.getElementById(tab === 'files' ? 'filesTab' : 'logsTab');
        if (btn) new bootstrap.Tab(btn).show();
    }
    _syncJobDetailsFooter();
    _replaceModalState(targetId, attemptId, tab);

    document.getElementById('logsAutoScroll').checked = job?.status === 'running';

    bootstrap.Modal.getOrCreateInstance(document.getElementById('logsModal')).show();

    refreshLogs();

    // Bootstrap keeps the last active tab across openings, and ``onFilesTabActivated`` only fires on a click, so a
    // dialog that opens on Files loads its results here.
    if (document.getElementById('filesTab')?.classList.contains('active')) {
        refreshFileResults();
    }

    if (logsRefreshInterval) clearInterval(logsRefreshInterval);
    if (job && (!_isFinalStatus(job.status) || job.config?.is_retry_chain)) _startModalPoll(targetId, opening);

    document.getElementById('logsModal').addEventListener('hidden.bs.modal', function() {
        if (logsRefreshInterval) {
            clearInterval(logsRefreshInterval);
            logsRefreshInterval = null;
        }
        if (_chainStateTickInterval) {
            clearInterval(_chainStateTickInterval);
            _chainStateTickInterval = null;
        }
        _replaceModalState(null);
        _logsModalJobId = null;
        _modalJobSnapshot = null;
        _modalOpenSequence++;
        _logsModalAttemptId = null;
    }, { once: true });
}

function scrollLogsTo(position) {
    const el = document.getElementById('logsContent');
    if (!el) return;
    _suppressScrollDetect = Date.now() + 600;
    if (position === 'top') {
        el.scrollTo({ top: 0, behavior: 'smooth' });
        document.getElementById('logsAutoScroll').checked = false;
    } else {
        el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
    }
}

let _suppressScrollDetect = 0;
document.addEventListener('DOMContentLoaded', () => {
    const el = document.getElementById('logsContent');
    if (!el) return;
    el.addEventListener('scroll', () => {
        if (Date.now() < _suppressScrollDetect) return;
        const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 30;
        if (!atBottom) {
            document.getElementById('logsAutoScroll').checked = false;
        }
    });
});

function _logQuery() {
    return document.getElementById('logsSearchInput').value || '';
}

// One log line as HTML: its level's colour, hidden when the search doesn't match, the matches marked. The search
// runs on the raw text and each piece is escaped after, so a match can't land inside an escaped character.
function colorizeLogLine(line, query = '') {
    const pattern = query ? new RegExp(`(${query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')})`, 'gi') : null;
    const pieces = pattern ? line.split(pattern) : [line];
    // split() with a capture group puts the matches at the odd positions.
    const html = pieces
        .map((piece, i) => (i % 2 ? `<mark class="log-highlight">${escapeHtml(piece)}</mark>` : escapeHtml(piece)))
        .join('');
    const hidden = pattern && pieces.length === 1 ? ' log-line-hidden' : '';
    return `<span class="log-line ${logLevelClass(line)}${hidden}">${html}</span>`;
}

function _logLinesHtml(lines) {
    const query = _logQuery();
    return lines.map(line => colorizeLogLine(line, query)).join('\n');
}

function _setLogsLineCount() {
    const el = document.getElementById('logsLineCount');
    if (!el) return;
    const total = _logsTotalLines.toLocaleString();
    el.textContent = !_logsTotalLines ? ''
        : _logsLoadedOffset > 0 ? `Showing last ${_rawLogs.length.toLocaleString()} of ${total} log lines`
            : `${total} log lines`;
}

function _scrollLogsIfFollowing() {
    if (!document.getElementById('logsAutoScroll').checked) return;
    const logsContent = document.getElementById('logsContent');
    _suppressScrollDetect = Date.now() + 600;
    logsContent.scrollTo({ top: logsContent.scrollHeight, behavior: 'smooth' });
}

// Takes ``lines`` (starting at ``offset``) as the loaded log, in place of what was shown.
function _replaceLogLines(lines, offset, total) {
    _logsLoadToken++;
    _rawLogs = lines;
    _logsLoadedOffset = offset;
    _logsKnownCount = offset + lines.length;
    _logsTotalLines = total;
    _setLogsLineCount();
    _updateEarlierLogsButton();
}

async function refreshLogs() {
    const targetId = _logsTargetId();
    if (!targetId) return;
    const token = ++_logsLoadToken;
    const superseded = () => token !== _logsLoadToken || _logsTargetId() !== targetId;
    const url = `/api/jobs/${encodeURIComponent(targetId)}/logs`;
    _logsRequests++;
    try {
        const probe = await apiGet(`${url}?offset=0&limit=0`);
        if (superseded()) return;
        const total = probe.total_lines || 0;
        const logsContent = document.getElementById('logsContent');

        if (probe.log_cleared_by_retention) {
            _replaceLogLines([], 0, 0);
            logsContent.innerHTML = [
                '<div class="alert alert-info mb-0" role="alert">',
                '<i class="bi bi-info-circle me-2"></i>',
                'Logs for this job were removed by log retention.',
                '</div>'
            ].join('');
            return;
        }

        if (total === 0) {
            _replaceLogLines([], 0, 0);
            logsContent.innerHTML = '<span class="text-muted">This job has not logged anything yet.</span>';
            return;
        }

        const startOffset = Math.max(0, total - _LOGS_CHUNK_SIZE);
        const data = await apiGet(`${url}?offset=${startOffset}&limit=${_LOGS_CHUNK_SIZE}`);
        if (superseded()) return;
        const lines = data.logs || [];
        _replaceLogLines(lines, startOffset, data.total_lines || total);
        logsContent.innerHTML = _logLinesHtml(lines);
        _scrollLogsIfFollowing();
    } catch (error) {
        console.error('Failed to load logs:', error);
        if (superseded()) return;
        if (_rawLogs.length === 0) {
            document.getElementById('logsContent').innerHTML = '<span class="text-danger">Couldn\'t load logs. Use Refresh to try again.</span>';
        } else {
            showFailure('refresh the logs', error);
        }
    } finally {
        _logsRequests--;
    }
}

// Appends the lines written since the last load. Returns true once every line on the server is shown.
async function pollNewLogs() {
    const targetId = _logsTargetId();
    if (!targetId || _logsRequests > 0) return false;
    const token = _logsLoadToken;
    _logsRequests++;
    try {
        for (;;) {
            const data = await apiGet(`/api/jobs/${encodeURIComponent(targetId)}/logs?offset=${_logsKnownCount}&limit=${_LOGS_CHUNK_SIZE}`);
            if (token !== _logsLoadToken || _logsTargetId() !== targetId) return false;
            // The "removed by log retention" answer is a notice, not a line; refreshLogs already shows it.
            if (data.log_cleared_by_retention) return true;
            const newLines = data.logs || [];
            _logsTotalLines = data.total_lines || _logsKnownCount;
            if (newLines.length === 0) return true;

            const logsContent = document.getElementById('logsContent');
            if (!logsContent.querySelector('.log-line')) logsContent.replaceChildren();
            const separator = logsContent.firstChild ? '\n' : '';
            logsContent.insertAdjacentHTML('beforeend', separator + _logLinesHtml(newLines));
            _rawLogs = _rawLogs.concat(newLines);
            _logsKnownCount += newLines.length;
            _setLogsLineCount();
            _scrollLogsIfFollowing();
            if (_logsKnownCount >= _logsTotalLines) return true;
        }
    } catch (error) {
        // The next poll tries again.
        console.error('Failed to poll new logs:', error);
        return false;
    } finally {
        _logsRequests--;
    }
}

async function loadEarlierLogs() {
    const targetId = _logsTargetId();
    if (!targetId || _logsLoadedOffset <= 0) return;
    const token = _logsLoadToken;
    const superseded = () => token !== _logsLoadToken || _logsTargetId() !== targetId;

    const btn = document.getElementById('logsLoadEarlierBtn');
    if (btn) { btn.disabled = true; btn.textContent = 'Loading...'; }

    _logsRequests++;
    try {
        const newStart = Math.max(0, _logsLoadedOffset - _LOGS_CHUNK_SIZE);
        const limit = _logsLoadedOffset - newStart;
        const data = await apiGet(`/api/jobs/${encodeURIComponent(targetId)}/logs?offset=${newStart}&limit=${limit}`);
        if (superseded()) return;
        const earlierLines = data.logs || [];

        if (earlierLines.length === 0) {
            _logsLoadedOffset = 0;
            _updateEarlierLogsButton();
            return;
        }

        const logsContent = document.getElementById('logsContent');
        const prevScrollHeight = logsContent.scrollHeight;

        _rawLogs = earlierLines.concat(_rawLogs);
        _logsLoadedOffset = newStart;
        logsContent.insertAdjacentHTML('afterbegin', _logLinesHtml(earlierLines) + '\n');
        logsContent.scrollTop += logsContent.scrollHeight - prevScrollHeight;

        _setLogsLineCount();
        _updateEarlierLogsButton();
    } catch (error) {
        console.error('Failed to load earlier logs:', error);
        if (!superseded()) showFailure('load earlier logs', error);
    } finally {
        _logsRequests--;
        if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-arrow-up me-1"></i>Load earlier logs'; }
    }
}

async function loadAllLogs() {
    const targetId = _logsTargetId();
    if (!targetId) return;
    const token = ++_logsLoadToken;
    const superseded = () => token !== _logsLoadToken || _logsTargetId() !== targetId;

    const btn = document.getElementById('logsLoadAllBtn');
    if (btn) { btn.disabled = true; btn.textContent = 'Loading...'; }

    _logsRequests++;
    try {
        const data = await apiGet(`/api/jobs/${encodeURIComponent(targetId)}/logs`);
        if (superseded()) return;
        const allLines = data.logs || [];
        _replaceLogLines(allLines, 0, allLines.length);
        document.getElementById('logsContent').innerHTML = _logLinesHtml(allLines);
    } catch (error) {
        console.error('Failed to load all logs:', error);
        if (!superseded()) showFailure('load all the logs', error);
    } finally {
        _logsRequests--;
        if (btn) { btn.disabled = false; btn.textContent = 'Load all'; }
    }
}

// ========================================================================
// Attempts dropdown — chain-row drill-down
// ========================================================================
//
// A retry chain is one row in the queue; each attempt is a job of its own with its own log. The dialog's Attempts
// row picks whose log to show.

// Status → Bootstrap badge class (background + text colour for the pill).
const _ATTEMPT_STATUS_CLASS = {
    'completed': 'btn-outline-success',
    'failed':    'btn-outline-danger',
    'cancelled': 'btn-outline-secondary',
    'running':   'btn-outline-primary',
    'pending':   'btn-outline-warning',
    'deleted':   'btn-outline-secondary',
};

// One small server-type icon per server an attempt was still waiting on, after its number. The first attempt has none.
function _renderPendingServerChips(pendingServers) {
    if (!Array.isArray(pendingServers) || pendingServers.length === 0) return '';
    const chips = pendingServers.map(s => {
        const icon = _MEDIA_SERVER_TYPE_ICONS[(s.server_type || '').toLowerCase()] || 'bi-hdd-network';
        const name = s.server_name || s.server_type || '?';
        const count = s.count || 0;
        const title = escapeHtml(name + ' pending × ' + count);
        return '<span class="ms-1 attempts-pending-chip" title="' + title + '" aria-label="' + title + '">'
            + '<i class="bi ' + icon + '"></i></span>';
    });
    return chips.join('');
}

// The same servers for the tooltip: " · pending: JellyTest × 4, EmbyTest × 1".
function _pendingServerTooltipSuffix(pendingServers) {
    if (!Array.isArray(pendingServers) || pendingServers.length === 0) return '';
    const parts = pendingServers.map(s => {
        const name = s.server_name || s.server_type || '?';
        return name + ' × ' + (s.count || 0);
    });
    return ' · pending: ' + parts.join(', ');
}

// One pill of the Attempts row: "▶ 1" for the original, "↻ N" for retry N-1, in its status colour. An attempt cleared
// from history is a disabled "(deleted)" pill.
function _renderAttemptOption(a, max) {
    const clsBase = _ATTEMPT_STATUS_CLASS[a.status] || 'btn-outline-secondary';
    const dur = a.duration_sec == null ? '' : formatDuration(Math.round(a.duration_sec));
    const durSuffix = dur ? ' · ' + dur : '';
    const ordinal = _attemptOrdinal(a.is_originating ? 0 : a.retry_attempt, max);
    if (a.is_originating && !a.id) {
        return '<button type="button" class="btn btn-sm btn-outline-secondary disabled" disabled'
            + ' title="Attempt 1 was removed by log retention.">'
            + '<i class="bi bi-slash-circle me-1"></i>Attempt 1 (deleted)</button>';
    }
    if (a.placeholder) {
        return '<button type="button" class="btn btn-sm btn-outline-secondary disabled" disabled'
            + ' title="Cleared from history">'
            + '<i class="bi bi-slash-circle me-1"></i>Attempt ' + ordinal.number + ' (deleted)</button>';
    }
    const pendingChips = _renderPendingServerChips(a.pending_servers);
    const pendingTip = _pendingServerTooltipSuffix(a.pending_servers);
    let label;
    let tooltip;
    if (a.is_originating) {
        label = '<i class="bi bi-play-fill me-1"></i>1';
        tooltip = 'Attempt 1 (original) · ' + a.status + durSuffix + pendingTip;
    } else {
        label = '<i class="bi bi-arrow-clockwise me-1"></i>' + ordinal.number;
        tooltip = 'Attempt ' + ordinal.number + ' of ' + ordinal.total
            + ' (retry #' + a.retry_attempt + ') · ' + a.status + durSuffix + pendingTip;
    }
    return '<button type="button" class="btn btn-sm ' + clsBase + ' attempts-pill"'
        + ' data-attempt-id="' + escapeHtml(a.id) + '"'
        + ' data-is-originating="' + (a.is_originating ? '1' : '0') + '"'
        + ' onclick="onAttemptSelected(this)"'
        + ' title="' + escapeHtml(tooltip) + '"'
        + ' aria-label="' + escapeHtml(tooltip) + '">' + label + pendingChips + '</button>';
}

// Marks the picked pill: its outline colour becomes solid.
function _setActivePill(button) {
    const wrap = document.getElementById('attemptsDropdown');
    if (!wrap) return;
    wrap.querySelectorAll('button.attempts-pill').forEach(b => {
        b.classList.remove('active');
        b.setAttribute('aria-current', 'false');
        b.className = b.className.replace(/\bbtn-(success|danger|secondary|primary|warning)\b/g,
            'btn-outline-$1');
    });
    if (button) {
        button.classList.add('active');
        button.setAttribute('aria-current', 'true');
        button.className = button.className.replace(/\bbtn-outline-(success|danger|secondary|primary|warning)\b/g,
            'btn-$1');
    }
}

// The chip beside the pills: the countdown to the next retry, the running attempt or how the chain ended.
let _chainStateTickInterval = null;

function _renderChainStateChip(chainId) {
    const chip = document.getElementById('attemptsHint');
    if (!chip) return;
    if (_chainStateTickInterval) { clearInterval(_chainStateTickInterval); _chainStateTickInterval = null; }
    const job = _modalJob(chainId);
    if (!job) { chip.className = 'badge attempts-state-chip d-none'; chip.textContent = ''; return; }
    const status = job.status || '';
    const attempt = (job.config && job.config.retry_attempt) || 0;
    const max = (job.config && job.config.retry_max_attempts) || 0;
    const progress = job.progress || {};
    const retryEta = progress.retry_eta || null;
    chip.classList.remove('d-none', 'bg-success', 'bg-danger', 'bg-warning', 'bg-info', 'bg-secondary', 'text-dark');
    chip.classList.add('attempts-state-chip');
    // The same help as the queue row's Retry chip: an ⓘ for previews, a tooltip for the other job types.
    const isLoudness = job.kind === JOB_KIND_LOUDNESS || job.kind === JOB_KIND_VOICE;
    const ownRunner = _hasOwnRunner(job);
    chip.title = ownRunner ? _ownRunnerRetryTip(job) : '';
    const _infoIcon = ownRunner ? '' : ' <button type="button" class="info-icon btn btn-link p-0 ms-1 align-baseline"'
        + ' data-explain-template="' + _pickRetryInfoTpl(job) + '"'
        + ' data-explain-title="Why this file is retrying"'
        + ' title="Why this file is being retried."'
        + ' aria-label="About retries"'
        + ' style="color: inherit;">'
        + '<i class="bi bi-info-circle"></i></button>';
    if (status === 'completed') {
        const hasWarning = isLoudness && !!job.error;
        chip.classList.add(hasWarning ? 'bg-warning' : 'bg-success');
        if (hasWarning) chip.classList.add('text-dark');
        _setChainChipHtml(chip, '<i class="bi bi-check2-circle me-1"></i>'
            + (hasWarning ? 'Completed with warnings' : 'Completed') + _infoIcon);
    } else if (status === 'failed') {
        chip.classList.add('bg-danger');
        _setChainChipHtml(chip, '<i class="bi bi-exclamation-circle me-1"></i>Failed' + _infoIcon);
    } else if (status === 'cancelled') {
        chip.classList.add('bg-secondary');
        _setChainChipHtml(chip, '<i class="bi bi-slash-circle me-1"></i>Cancelled' + _infoIcon);
    } else if (status === 'running') {
        chip.classList.add('bg-info', 'text-dark');
        const ordinal = _attemptOrdinal(attempt, max);
        const label = attempt && max
            ? `Attempt ${ordinal.number}/${ordinal.total} running`
            : 'Attempt running';
        _setChainChipHtml(chip, `<i class="bi bi-lightning-charge-fill me-1"></i>${label}${_infoIcon}`);
    } else if (status === 'pending' && retryEta) {
        chip.classList.add('bg-warning', 'text-dark');
        const ofMax = (attempt && max) ? ` (retry ${attempt} of ${max})` : '';
        _setChainChipHtml(chip, `<i class="bi bi-hourglass-split me-1"></i>Next attempt in <span class="attempts-countdown"></span>${ofMax}${_infoIcon}`);
        // Only the time is rewritten each second, so the chip's ⓘ can keep focus.
        const tick = () => {
            const remaining = Math.max(0, Math.ceil((new Date(retryEta).getTime() - Date.now()) / 1000));
            chip.querySelector('.attempts-countdown').textContent = formatDuration(remaining);
            if (remaining === 0) {
                clearInterval(_chainStateTickInterval);
                _chainStateTickInterval = null;
            }
        };
        _chainStateTickInterval = setInterval(tick, 1000);
        tick();
    } else {
        // Pending with no retry time yet.
        chip.classList.add('bg-secondary');
        _setChainChipHtml(chip, '<i class="bi bi-hourglass me-1"></i>Pending' + _infoIcon);
    }
}

// The ⓘ keeps a native title, not a Bootstrap tooltip that a rewrite would leave behind; the app-wide ⓘ rule still
// sets its text and pointer.
function _setChainChipHtml(chip, html) {
    if (!_setHtml(chip, html)) return;
    const icon = chip.querySelector('.info-icon');
    if (icon && typeof window._applyInfoIconAffordance === 'function') window._applyInfoIconAffordance(icon);
}

// Retry rows cleared from history leave holes in the run numbers; fill them with disabled placeholders.
function _withClearedPlaceholders(attempts) {
    const present = new Set(attempts.filter(a => !a.is_originating).map(a => a.retry_attempt));
    const head = _modalJob();
    const started = head && head.config ? _chainRetriesStarted(head, head.config) : 0;
    const highest = Math.max(0, started, ...present);
    const out = [];
    let nextRetry = 1;
    for (const a of attempts) {
        if (a.is_originating) { out.push(a); continue; }
        for (; nextRetry < a.retry_attempt; nextRetry++) {
            if (!present.has(nextRetry)) out.push({placeholder: true, retry_attempt: nextRetry});
        }
        out.push(a);
        nextRetry = Math.max(nextRetry, a.retry_attempt + 1);
    }
    for (; nextRetry <= started; nextRetry++) {
        if (!present.has(nextRetry)) out.push({placeholder: true, retry_attempt: nextRetry});
    }
    return highest ? out : attempts;
}

async function _loadAttemptsDropdown(chainId, attemptId) {
    const wrap = document.getElementById('attemptsDropdown');
    if (!wrap) return;
    const opening = _modalOpenSequence;
    _setHtml(wrap, '<small class="text-muted">Loading attempts…</small>');
    try {
        const data = await apiGet('/api/jobs/' + encodeURIComponent(chainId) + '/attempts');
        // The dialog was closed, or shows another job, since this was asked.
        if (opening !== _modalOpenSequence) return;
        const attempts = data.attempts || [];
        if (attempts.length === 0) {
            _setHtml(wrap, '<small class="text-muted">No attempts yet.</small>');
            _logsModalAttemptId = null;
            _renderChainStateChip(chainId);
            refreshLogs();
            return;
        }
        const max = data.max_attempts || attempts[attempts.length - 1].retry_attempt || 0;
        let html = '';
        for (const a of _withClearedPlaceholders(attempts)) {
            html += _renderAttemptOption(a, max);
        }
        _setHtml(wrap, html);
        // The ``?attempt=`` of a link, else the newest attempt that still has a log (they are listed oldest first).
        let defaultIdx = attemptId ? attempts.findIndex(a => a.id === attemptId) : -1;
        if (defaultIdx < 0) {
            for (let i = attempts.length - 1; i >= 0; i--) {
                if (attempts[i].id) { defaultIdx = i; break; }
            }
        }
        if (defaultIdx >= 0) {
            const target = wrap.querySelector(`button[data-attempt-id="${CSS.escape(attempts[defaultIdx].id)}"]`);
            if (target) {
                _setActivePill(target);
                _logsModalAttemptId = attempts[defaultIdx].id;
            }
        } else {
            _logsModalAttemptId = null;
        }
        _renderChainStateChip(chainId);
        _renderLogsSubtitle();
        _renderRetryReasonSubtitle(attempts);
        refreshLogs();
    } catch (error) {
        console.error('Failed to load attempts:', error);
        if (opening !== _modalOpenSequence) return;
        _setHtml(wrap, '<small class="text-danger">Couldn\'t load attempts. Reload the page to try again.</small>');
        const chip = document.getElementById('attemptsHint');
        if (chip) { chip.className = 'badge attempts-state-chip d-none'; chip.textContent = ''; }
        _logsModalAttemptId = null;
    }
}

// "Retried 3× because JellyTest was still indexing", under the pills. Read from each retry's stored retry_reason,
// which outlives the success that clears the live pending_servers; a retry without one falls back to those. Hidden
// when no retry has started or no reason is known.
function _renderRetryReasonSubtitle(attempts) {
    const el = document.getElementById('retryReasonSubtitle');
    if (!el) return;
    const hide = () => { el.className = 'd-none small text-muted mt-2'; el.textContent = ''; };
    if (!Array.isArray(attempts) || attempts.length === 0) return hide();

    // Only retries carry a reason; the first attempt is what triggered them.
    const children = attempts.filter(a => !a.is_originating);
    if (children.length === 0) return hide();

    const pendingCounts = new Map();  // server_name -> attempts-blocked count
    const chapterWaitCounts = new Map();  // server_name -> attempts that waited on chapter thumbnails
    let unresolvedAttempts = 0;
    let staleAttempts = 0;
    let nodeFailedAttempts = 0;
    let failedAttempts = 0;
    for (const a of children) {
        const r = a.retry_reason;
        if (r && typeof r === 'object') {
            if ((r.unresolved | 0) > 0) unresolvedAttempts += 1;
            if ((r.stale_paths | 0) > 0) staleAttempts += 1;
            if ((r.node_failed | 0) > 0) nodeFailedAttempts += 1;
            if ((r.failed | 0) > 0) failedAttempts += 1;
            const chapterWaits = r.chapter_waits_by_server || {};
            for (const name of Object.keys(chapterWaits)) {
                if (name) chapterWaitCounts.set(name, (chapterWaitCounts.get(name) || 0) + 1);
            }
            const pbs = r.pending_by_server || {};
            for (const name of Object.keys(pbs)) {
                if (!name) continue;
                // A server counted as waiting on chapters is not also "still indexing".
                if ((chapterWaits[name] | 0) >= (pbs[name] | 0)) continue;
                pendingCounts.set(name, (pendingCounts.get(name) || 0) + 1);
            }
        } else {
            // No stored reason yet: a server with 4 pending files still counts once for this attempt.
            const pending = Array.isArray(a.pending_servers) ? a.pending_servers : [];
            const seen = new Set();
            for (const s of pending) {
                const name = s.server_name || s.server_type || '';
                if (!name || seen.has(name)) continue;
                seen.add(name);
                pendingCounts.set(name, (pendingCounts.get(name) || 0) + 1);
            }
        }
    }

    const phrases = [];
    if (pendingCounts.size > 0) {
        // Name the server(s) that blocked the most attempts.
        const ranked = [...pendingCounts.entries()].sort((a, b) => b[1] - a[1]);
        const topCount = ranked[0][1];
        const blockers = ranked.filter(([, n]) => n === topCount).map(([name]) => name);
        const namesText = blockers.length === 1
            ? blockers[0]
            : blockers.slice(0, -1).join(', ') + ' + ' + blockers[blockers.length - 1];
        const verb = blockers.length === 1 ? 'was' : 'were';
        phrases.push(namesText + ' ' + verb + ' still indexing');
    }
    if (chapterWaitCounts.size > 0) {
        const names = [...chapterWaitCounts.keys()];
        const namesText = names.length === 1
            ? names[0]
            : names.slice(0, -1).join(', ') + ' + ' + names[names.length - 1];
        phrases.push(namesText + " hadn't made chapter thumbnails yet");
    }
    if (unresolvedAttempts > 0) {
        phrases.push("some paths couldn't be matched to any server");
    }
    if (staleAttempts > 0) {
        phrases.push("some files were missing on disk");
    }
    if (nodeFailedAttempts > 0) {
        phrases.push("a node couldn't run some files");
    }
    if (failedAttempts > 0) {
        phrases.push("some files failed");
    }

    if (phrases.length === 0) return hide();

    const reasonText = phrases.length === 1
        ? phrases[0]
        : phrases.slice(0, -1).join(', ') + ', and ' + phrases[phrases.length - 1];
    el.className = 'small text-muted mt-2';
    // Count retries that started (the head's counter), not the child rows that survived "Clear job history".
    const head = _modalJob();
    const started = head && head.config ? _chainRetriesStarted(head, head.config) : children.length;
    if (started === 0) return hide();
    el.textContent = 'Retried ' + started + '× because ' + reasonText;
}

// The poll's reload of the Attempts row: the picked pill stays picked and new attempts appear beside it.
async function _refreshAttemptsDropdown(chainId) {
    const wrap = document.getElementById('attemptsDropdown');
    if (!wrap) return;
    const opening = _modalOpenSequence;
    try {
        const data = await apiGet('/api/jobs/' + encodeURIComponent(chainId) + '/attempts');
        if (opening !== _modalOpenSequence) return;
        const attempts = data.attempts || [];
        if (attempts.length === 0) {
            _renderChainStateChip(chainId);
            return;
        }
        const max = data.max_attempts || attempts[attempts.length - 1].retry_attempt || 0;
        const previouslySelected = _logsModalAttemptId;
        let html = '';
        for (const a of _withClearedPlaceholders(attempts)) {
            html += _renderAttemptOption(a, max);
        }
        _setHtml(wrap, html);
        // Restore previous selection, otherwise pick newest selectable.
        let targetId = null;
        if (previouslySelected) {
            const found = attempts.find(a => a.id === previouslySelected);
            if (found) targetId = found.id;
        }
        if (!targetId) {
            for (let i = attempts.length - 1; i >= 0; i--) {
                if (attempts[i].id) { targetId = attempts[i].id; break; }
            }
        }
        if (targetId) {
            const target = wrap.querySelector(`button[data-attempt-id="${CSS.escape(targetId)}"]`);
            if (target) _setActivePill(target);
            const targetChanged = targetId !== previouslySelected;
            _logsModalAttemptId = targetId;
            _renderLogsSubtitle();
            if (targetChanged) {
                // The logs on screen belong to the chain row, not this attempt.
                _resetLogsState();
                refreshLogs();
            }
        }
        _renderChainStateChip(chainId);
        _renderRetryReasonSubtitle(attempts);
    } catch (error) {
        // Silent: the row keeps what it shows and the next poll tries again.
        console.debug('Attempts poll-refresh failed:', error);
    }
}


// Forget the loaded log lines so the next refreshLogs() starts from the newly targeted job or attempt.
function _resetLogsState() {
    _logsLoadToken++;
    _rawLogs = [];
    _logsTotalLines = 0;
    _logsLoadedOffset = 0;
    _logsKnownCount = 0;
    document.getElementById('logsLineCount').textContent = '';
    document.getElementById('logsContent').innerHTML = '<span class="text-muted">Loading…</span>';
    _updateEarlierLogsButton();
}

function onAttemptSelected(button) {
    const attemptId = button?.dataset?.attemptId;
    if (!attemptId) return;
    if (attemptId === _logsModalAttemptId) return;  // already selected — no-op
    _logsModalAttemptId = attemptId;
    _setActivePill(button);
    _resetLogsState();
    _renderLogsSubtitle();
    refreshLogs();
    const filesActive = document.getElementById('filesTabPane') &&
        document.getElementById('filesTabPane').classList.contains('active');
    _replaceModalState(_logsModalJobId, _logsModalAttemptId, filesActive ? 'files' : 'logs');
}

function _updateEarlierLogsButton() {
    const wrap = document.getElementById('logsEarlierWrap');
    if (!wrap) return;
    if (_logsLoadedOffset > 0) {
        wrap.classList.remove('d-none');
    } else {
        wrap.classList.add('d-none');
    }
}

function filterLogs() {
    if (_rawLogs.length === 0) return;
    document.getElementById('logsContent').innerHTML = _logLinesHtml(_rawLogs);
}

function clearLogSearch() {
    document.getElementById('logsSearchInput').value = '';
    filterLogs();
}

async function copyLogs() {
    const text = _rawLogs.length > 0 ? _rawLogs.join('\n') : '';
    if (!text.trim()) {
        showToast('Nothing to copy', 'This job has no logs yet.', 'warning');
        return;
    }
    await copyToClipboard(text, 'Logs copied to clipboard');
}

async function downloadLogs() {
    const targetId = _logsTargetId();
    if (!targetId) {
        showToast('Nothing to download', 'This job has no logs yet.', 'warning');
        return;
    }

    try {
        const data = await apiGet(`/api/jobs/${targetId}/logs`);
        const allLines = data.logs || [];
        if (allLines.length === 0) {
            showToast('Nothing to download', 'This job has no logs yet.', 'warning');
            return;
        }
        const text = allLines.join('\n');
        const blob = new Blob([text], { type: 'text/plain' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `job-${targetId}-logs.txt`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
    } catch (error) {
        console.error('Failed to download logs:', error);
        showFailure('download logs', error);
    }
}

// ========================================================================
// Per-File Results (Files tab in the Job Details modal)
// ========================================================================

var _fileResultsActiveFilter = '';
var _fileResultsLoaded = false;
var _filePage = 1;
var _savedFilePerPage = Number(localStorage.getItem('filePerPage'));
var _filePerPage = [50, 100, 250, 500].includes(_savedFilePerPage) ? _savedFilePerPage : 100;
var _fileRequestSequence = 0;
var _fileView = 'results';
var _fileTotalPages = 1;
var _fileFilteredCount = 0;
var _fileTotal = 0;
// The server caps a job's file list per outcome: truncated_outcomes names the full ones (their later files aren't
// listed or counted) and processed_total is how many files the job really did.
var _fileProcessedTotal = 0;
var _fileTruncatedOutcomes = [];
var _fileSearchDebounce = null;
// The query the rows on screen answer, so a failed poll keeps them only when it asked the same thing.
var _fileRowsShown = null;

// A file whose previews already existed counts as generated when only its chapter thumbnails changed; the badge says
// what actually changed (#436).
function _onlyChaptersUpdated(file) {
    var servers = file.servers || [];
    // A Plex server keeps its scrubber result in artifacts.bif (its status turns "published"); others report it directly.
    return file.outcome === 'generated' && servers.length > 0 && servers.every(function (s) {
        var bif = ((s && s.artifacts) || {}).bif;
        return (bif ? bif.status : (s || {}).status) === 'skipped_output_exists';
    }) && servers.some(function (s) { return ((s.artifacts || {}).chapters || {}).updated === true; });
}

// Outcome badges take their label and colour from STATUS_META (app.js).
function _fileOutcomeMeta(key) {
    var m = (typeof window !== 'undefined' && window._statusMeta)
        ? window._statusMeta(key)
        : { label: key, cls: 'bg-secondary' };
    return { label: m.label, badge: m.cls };
}

// The list is capped under the outcome, or under one of these two groups for files whose chapter thumbnails didn't all
// work (jobs.py, _file_result_bucket), which no file carries as its outcome.
var _CHAPTER_BUCKET_LABELS = { chapter_incomplete: 'Chapters incomplete', chapter_skipped: 'Chapters skipped' };

function _truncatedOutcomeLabel(outcome) {
    return _CHAPTER_BUCKET_LABELS[outcome] || _fileOutcomeMeta(outcome).label;
}

// Each job kind has its own outcomes; options tagged with another kind are hidden (untagged ones are shared).
function _showFileOutcomesForKind(select, kind, job) {
    var current = _hasOwnRunner({ kind: kind }) ? kind : JOB_KIND_PREVIEWS;
    _syncChapterOutcomeOptions(select, current === 'previews' && _jobHasChapterResults(job));
    Array.prototype.forEach.call(select.querySelectorAll('option, optgroup'), function (opt) {
        var other = !!opt.dataset.kind && opt.dataset.kind !== current;
        opt.hidden = other;
        opt.disabled = other;
    });
}

// The chapter filters exist only for jobs with chapter results, so other jobs never carry their labels.
function _syncChapterOutcomeOptions(select, wanted) {
    var group = select.querySelector('optgroup[data-chapters]');
    if (!wanted) {
        if (group) group.remove();
        return;
    }
    if (group) return;
    group = document.createElement('optgroup');
    group.label = 'Chapter thumbnails';
    group.dataset.kind = 'previews';
    group.dataset.chapters = '1';
    [['chapters_failed', 'Chapters failed'], ['chapters_waiting', 'Chapters waiting for Plex'],
     ['chapters_skipped', 'Chapters skipped']].forEach(function (o) {
        var opt = document.createElement('option');
        opt.value = o[0];
        opt.textContent = o[1];
        opt.dataset.kind = 'previews';
        group.appendChild(opt);
    });
    var previews = select.querySelector('optgroup[data-kind="previews"]');
    select.insertBefore(group, previews ? previews.nextSibling : null);
}

// Same evidence the Results-by-server block uses to show chapter counts, plus the older per-status counts.
function _jobHasChapterResults(job) {
    var rows = job && Array.isArray(job.publishers) ? job.publishers : [];
    return rows.some(function (entry) {
        if (!entry || typeof entry !== 'object') return false;
        var chapters = entry.chapter_counts;
        if (chapters && typeof chapters === 'object' && Object.keys(chapters).length) {
            return Object.values(chapters).some(function (n) { return Number.isInteger(n) && n > 0; });
        }
        var counts = entry.counts && typeof entry.counts === 'object' ? entry.counts : {};
        return counts.published_chapters_failed > 0 || counts.published_pending_chapters > 0;
    });
}

function _requestedJobPaths() {
    const cfg = _modalJob()?.config || {};
    const paths = Array.isArray(cfg.webhook_paths) && cfg.webhook_paths.length ? cfg.webhook_paths : cfg.file_paths;
    return Array.isArray(paths) ? paths.filter(path => typeof path === 'string') : [];
}

function _configureFileView() {
    const paths = _requestedJobPaths();
    const count = Number(_modalJob()?.config?.file_paths_count) || paths.length;
    const select = document.getElementById('fileResultsView');
    if (!select) return;
    if (!count) _fileView = 'results';
    select.hidden = !count;
    select.value = _fileView;
    select.options[1].textContent = 'Requested paths (' + count.toLocaleString() + ')';
    const requested = _fileView === 'requested';
    document.getElementById('fileOutcomeFilter').hidden = requested;
    document.getElementById('requestedPathsNote').hidden = !requested;
    const table = document.getElementById('fileResultsTable');
    table.dataset.view = _fileView;
    table.querySelectorAll('thead th').forEach((cell, index) => {
        cell.hidden = requested && index > 0;
        if (index === 0) { cell.textContent = requested ? 'Requested path' : 'File'; cell.colSpan = requested ? 5 : 1; }
    });
    const search = document.getElementById('fileResultsSearch');
    search.placeholder = requested ? 'Search requested paths' : 'Search files';
    search.setAttribute('aria-label', requested ? 'Search requested paths' : 'Search files');
}

function onFileViewChanged(select) {
    _fileView = select.value === 'requested' ? 'requested' : 'results';
    _filePage = 1;
    _fileResultsLoaded = false;
    _configureFileView();
    refreshFileResults();
}

function _renderRequestedPaths(data) {
    const paths = _requestedJobPaths();
    const query = document.getElementById('fileResultsSearch').value.trim().toLowerCase();
    const matches = query ? paths.filter(path => path.toLowerCase().includes(query)) : paths;
    _fileTotal = data ? data.total : paths.length;
    _fileFilteredCount = data ? data.filtered_count : matches.length;
    _fileTotalPages = data ? data.total_pages : Math.max(1, Math.ceil(matches.length / _filePerPage));
    if (data) _filePage = data.page;
    _filePage = Math.min(_filePage, _fileTotalPages);
    _fileTruncatedOutcomes = [];
    _fileProcessedTotal = 0;
    _fileResultsLoaded = true;
    _syncFilesTabCount();
    const offset = (_filePage - 1) * _filePerPage;
    const page = data ? data.files.map(file => file.file) : matches.slice(offset, offset + _filePerPage);
    const tbody = document.getElementById('fileResultsBody');
    if (page.length) {
        _renderFileRows(tbody, page.map(path => {
            const name = path.replace(/[\\/]+$/, '').split(/[\\/]/).pop() || path;
            return { key: path, html: '<tr><td colspan="5" class="job-file-name"><div class="job-file-heading"><small class="text-truncate" title="'
                + escapeHtml(path) + '">' + escapeHtml(name) + '</small></div><details class="job-file-path"><summary>Full path</summary><code>'
                + escapeHtml(path) + '</code></details></td></tr>' };
        }));
    } else {
        tbody.innerHTML = '<tr><td colspan="5" class="text-body-secondary text-center">No matching requested paths</td></tr>';
    }
    document.getElementById('fileResultsCount').textContent = page.length
        ? 'Showing ' + (offset + 1).toLocaleString() + ' to ' + (offset + page.length).toLocaleString() + ' of ' + _fileFilteredCount.toLocaleString() + ' requested paths'
        : '0 of ' + _fileTotal.toLocaleString() + ' requested paths match';
    renderFilePagination();
}

function _syncJobDetailsFooter(filesActive = document.getElementById('filesTab')?.classList.contains('active')) {
    const footer = document.querySelector('#logsModal .modal-footer');
    if (!footer) return;
    footer.dataset.tab = filesActive ? 'files' : 'logs';
}

// The Files tab carries the number of files so the count is visible before the tab is opened.
function _syncFilesTabCount() {
    const badge = document.getElementById('filesTabCount');
    if (!badge) return;
    badge.hidden = !_fileResultsLoaded || !_fileTotal;
    badge.textContent = _fileTotal ? _fileTotal.toLocaleString() : '';
}

// Bootstrap keyboard and programmatic tab selection follow the same footer state.
document.getElementById('filesTab')?.addEventListener('shown.bs.tab', () => _syncJobDetailsFooter(true));
document.getElementById('logsTab')?.addEventListener('shown.bs.tab', () => _syncJobDetailsFooter(false));

function onLogsTabActivated() {
    _syncJobDetailsFooter(false);
    // The address follows the tab in both directions, so a copied link opens on the tab being looked at.
    _replaceModalState(_logsModalJobId, _logsModalAttemptId, 'logs');
}

function onFilesTabActivated() {
    _syncJobDetailsFooter(true);
    if (!_fileResultsLoaded) {
        refreshFileResults();
    }
    _replaceModalState(_logsModalJobId, _logsModalAttemptId, 'files');
}

// The Files tab always reads the job's own list, not a picked attempt's: retries record their files on it.
// ``poll`` marks the 5 s refresh, which leaves a shown list in place when it fails.
async function refreshFileResults({ poll = false } = {}) {
    var targetId = _logsModalJobId;
    if (!targetId) return;
    var requestSequence = ++_fileRequestSequence;
    const requested = _fileView === 'requested';
    if (requested && !_modalJob()?.config?.file_paths_ref) { _renderRequestedPaths(); return; }
    var query = null;
    try {
        var params = 'page=' + _filePage + '&per_page=' + _filePerPage;
        if (requested) params += '&view=requested';
        else if (_fileResultsActiveFilter) params += '&outcome=' + encodeURIComponent(_fileResultsActiveFilter);
        var search = (document.getElementById('fileResultsSearch').value || '').trim();
        if (search) params += '&search=' + encodeURIComponent(search);

        query = targetId + '?' + params;
        var data = await apiGet('/api/jobs/' + targetId + '/files?' + params);
        if (requestSequence !== _fileRequestSequence || targetId !== _logsModalJobId) return;
        _fileRowsShown = query;
        if (requested) { _renderRequestedPaths(data); return; }
        _fileResultsLoaded = true;
        _filePage = data.page || 1;
        _fileTotalPages = data.total_pages || 1;
        _fileFilteredCount = data.filtered_count || 0;
        _fileTotal = data.total || 0;
        _fileProcessedTotal = data.processed_total || 0;
        _fileTruncatedOutcomes = data.truncated_outcomes || [];
        _syncFilesTabCount();

        renderFileResultsTable(data.files || []);
        renderFilePagination();
    } catch (e) {
        if (requestSequence !== _fileRequestSequence || targetId !== _logsModalJobId) return;
        if (poll && query === _fileRowsShown) {
            document.getElementById('fileResultsCount').textContent = "Couldn't refresh the list. Showing the last one loaded.";
            return;
        }
        _fileRowsShown = null;
        document.getElementById('fileResultsCount').textContent = '';
        document.getElementById('filePaginationFooter').classList.add('d-none');
        document.getElementById('fileResultsBody').innerHTML =
            '<tr><td colspan="5" class="text-body-secondary text-center">Couldn\'t load ' + (requested ? 'requested paths' : 'file results') + '. '
            + '<button type="button" class="btn btn-sm btn-outline-secondary" onclick="refreshFileResults()">Try again</button></td></tr>';
    }
}

function renderFileResultsTable(files) {
    var tbody = document.getElementById('fileResultsBody');
    var countEl = document.getElementById('fileResultsCount');

    if (!files || files.length === 0) {
        tbody.innerHTML = '<tr><td colspan="5" class="text-muted text-center">No matching files</td></tr>';
        countEl.textContent = _fileFilteredCount === 0 && _fileTotal > 0
            ? '0 of ' + countNoun(_fileTotal, 'file') + (_fileTotal === 1 ? ' matches' : ' match')
            : '';
        return;
    }

    var start = (_filePage - 1) * _filePerPage + 1;
    var end = start + files.length - 1;
    var label = 'Showing ' + start.toLocaleString() + ' to ' + end.toLocaleString() + ' of ' + _fileFilteredCount.toLocaleString();
    if (_fileFilteredCount !== _fileTotal) label += ' (' + _fileTotal.toLocaleString() + ' in list)';
    if (_fileTruncatedOutcomes.length) label += ' (' + _fileProcessedTotal.toLocaleString() + ' items processed)';
    countEl.textContent = label;

    // Intro & Credits pills name each server's status: several servers can end differently for one file.
    var showServerStatus = typeof _hasOwnRunner === 'function'
        && _hasOwnRunner(_modalJob());
    var rows = [];
    for (var i = 0; i < files.length; i++) {
        var f = files[i];
        var meta = _fileOutcomeMeta(f.outcome);
        if (_onlyChaptersUpdated(f)) meta = { label: 'Chapters updated', badge: meta.badge };
        var fileName = f.file || '';
        var shortName = fileName.split('/').pop() || fileName;
        var reason = escapeHtml(f.reason || '');
        var workerRaw = f.worker || '';
        var workerBadge = _compactWorkerBadge(workerRaw);
        var serversHtml = _renderFileServerPills(f.servers || [], showServerStatus);
        // A full path opens the Inspector on the file; a row with only a BIF opens that preview's frames. The button's
        // `flex-shrink-0` keeps a long name from pushing it off-screen.
        var inspectorBtn = '';
        var inspectorHref = '';
        if (fileName.charAt(0) === '/') {
            inspectorHref = '/inspector?path=' + encodeURIComponent(fileName);
        } else if (f.bif_path) {
            inspectorHref = '/inspector?bif=' + encodeURIComponent(f.bif_path);
        }
        if (inspectorHref) {
            inspectorBtn = '<a href="' + inspectorHref
                + '" target="_blank" rel="noopener" class="btn btn-sm btn-outline-secondary job-file-inspector ms-2 flex-shrink-0"'
                + ' title="Open in the Inspector" aria-label="Open in the Inspector"><i class="bi bi-eye"></i></a>';
        }

        var serverNotes = _renderFileServerNotes(f.servers || [], showServerStatus);

        rows.push({ key: fileName, html: '<tr>'
            + '<td class="job-file-name">'
            +   '<div class="job-file-heading">'
            +     '<small class="text-truncate" title="' + escapeHtml(fileName) + '">' + escapeHtml(shortName) + '</small>'
            +     inspectorBtn
            +   '</div>'
            +   (fileName ? '<details class="job-file-path"><summary>Full path</summary><code>' + escapeHtml(fileName) + '</code></details>' : '')
            + '</td>'
            + '<td data-label="Outcome"><span class="badge ' + escapeHtml(meta.badge) + '">' + escapeHtml(meta.label) + '</span></td>'
            + '<td data-label="Servers">' + serversHtml + '</td>'
            + '<td data-label="Details">' + serverNotes + '<small class="text-body-secondary" title="' + escapeHtml(f.reason || '') + '">' + reason + '</small></td>'
            + '<td data-label="Worker">' + (workerBadge || '<small class="text-body-secondary" aria-label="Worker not recorded">—</small>') + '</td>'
            + '</tr>' });
    }
    _renderFileRows(tbody, rows);
}

// Updates the table row by row, keyed by file: an unchanged row keeps its element, and a changed one keeps its open
// "Full path" and focus, so the 5 s refresh of a running job doesn't close what is being read.
function _renderFileRows(tbody, rows) {
    const old = new Map();
    for (const row of Array.from(tbody.children)) {
        if (row.dataset.key === undefined) row.remove();
        else old.set(row.dataset.key, row);
    }
    const focused = tbody.contains(document.activeElement) ? document.activeElement : null;
    const focusedKey = focused?.closest('tr').dataset.key;
    const seen = new Map();
    let before = tbody.firstElementChild;
    for (const { key, html } of rows) {
        // The same file can be listed twice.
        const nth = seen.get(key) || 0;
        seen.set(key, nth + 1);
        const id = nth + ':' + key;
        let row = old.get(id);
        old.delete(id);
        if (!row || row._markup !== html) {
            const template = document.createElement('template');
            template.innerHTML = html;
            const fresh = template.content.firstElementChild;
            fresh.dataset.key = id;
            fresh._markup = html;
            if (row) {
                if (row.querySelector('details[open]')) fresh.querySelector('details')?.setAttribute('open', '');
                if (before === row) before = fresh;
                row.replaceWith(fresh);
            }
            row = fresh;
        }
        if (row !== before) tbody.insertBefore(row, before);
        before = row.nextElementSibling;
    }
    old.forEach(row => row.remove());
    // Replacing or moving a row drops focus; hand it to the same control of the same file.
    if (focused && document.activeElement !== focused) {
        const row = Array.from(tbody.children).find(tr => tr.dataset.key === focusedKey);
        row?.querySelector(focused.tagName)?.focus({ preventScroll: true });
    }
}

// One line per server whose outcome needs its own words: a server that hasn't indexed the file yet (a "Retry: …" job
// checks it again), and on Intro & Credits jobs any message beyond the pill's status, e.g. "Keeping Plex's credits".
function _renderFileServerNotes(servers, showMessages) {
    return servers.map(function (s) {
        if (!s) return '';
        var artifacts = s.artifacts || {};
        if (artifacts.chapters) {
            var chapter = artifacts.chapters;
            var bifStatus = (artifacts.bif || {}).status;
            var bifReady = bifStatus === 'published' || bifStatus === 'skipped_output_exists';
            // Older jobs used pending for both waiting and failed extraction, so only an explicit waiting is Plex's wait.
            var labels = { ready: 'Ready', waiting: 'Waiting for Plex', pending: 'Incomplete', failed: 'Failed', none: 'No chapters', skipped: 'Skipped' };
            var chapterText = labels[chapter.status] || 'Incomplete';
            if (Number.isFinite(chapter.total) && chapter.total > 0 && Number.isFinite(chapter.completed)) {
                chapterText += ' (' + Math.max(0, Math.floor(chapter.completed))
                    + '/' + Math.floor(chapter.total) + ')';
            }
            var artifactText = (s.name || 'Server') + ': Previews: '
                + (bifReady ? 'Ready' : (_fileOutcomeMeta(bifStatus).label || 'Incomplete'))
                + '; Chapter thumbnails: ' + chapterText;
            if (chapter.message && chapter.status !== 'ready' && chapter.status !== 'none') {
                artifactText += ': ' + chapter.message;
            }
            var artifactCls = chapter.status === 'failed' ? 'text-danger-emphasis'
                : (chapter.status === 'pending' || chapter.status === 'waiting') ? 'text-warning-emphasis' : 'text-muted';
            return '<div class="small chapter-server-note ' + artifactCls + '">'
                + escapeHtml(artifactText) + '</div>';
        }
        var text;
        var cls = 'text-muted';
        if (s.reason_code === MARKERS_NOT_IN_LIBRARY) {
            text = MARKERS_NOT_IN_LIBRARY_LABEL;
            cls = 'text-warning-emphasis markers-not-in-library';
        } else if (showMessages && s.message && !MARKERS_ROUTINE_MESSAGE.test(s.message)) {
            text = s.message;
            if (s.status === 'failed') cls = 'text-danger-emphasis';
            else if (s.status === 'markers_waiting') cls = 'text-warning-emphasis';
        } else {
            return '';
        }
        return '<div class="small markers-server-note ' + cls + '">'
            + escapeHtml((s.name || 'Server') + ': ' + text) + '</div>';
    }).join('');
}

// "G1" / "C2" in place of "GPU Worker 1 (card name)", which crowds out the file name. The tooltip has the full label.
function _compactWorkerBadge(worker) {
    if (!worker) return '';
    var match = String(worker).match(/^(GPU|CPU)\s+Worker\s+(\d+)/i);
    if (!match) {
        // A label of another shape is shown as it is.
        return '<small class="text-muted">' + escapeHtml(worker) + '</small>';
    }
    var prefix = match[1].toUpperCase() === 'GPU' ? 'G' : 'C';
    var idx = match[2];
    return '<span class="badge bg-light text-dark border font-monospace"'
        + ' title="' + escapeHtml(worker) + '" aria-label="' + escapeHtml(worker) + '" style="font-size: 0.7rem;">'
        + prefix + idx + '</span>';
}

// One pill per server for a file row, coloured by server type, with STATUS_META's words in the tooltip. An Intro &
// Credits server with its own words (not a routine message) shows those.
var _FILE_SERVER_PALETTE = {
    plex:     'bg-warning text-dark',
    emby:     'bg-success',
    jellyfin: 'bg-info text-dark',
};
function _renderFileServerPills(servers, showStatus) {
    if (!servers || !servers.length) return '<small class="text-muted">&mdash;</small>';
    var html = '';
    for (var i = 0; i < servers.length; i++) {
        var s = servers[i] || {};
        var t = String(s.type || '').toLowerCase();
        var cls = _FILE_SERVER_PALETTE[t] || 'bg-secondary';
        var label = s.name || (t ? t.charAt(0).toUpperCase() + t.slice(1) : 'Server');
        var status = String(s.status || '').toLowerCase();
        // A server that didn't get the file published is dimmed.
        var dim = (status && status !== 'published' && status !== 'markers_written') ? ' style="opacity:.55;"' : '';
        var meta = _fileOutcomeMeta(status);
        var chapter = (s.artifacts || {}).chapters;
        var chapterLabel = chapter && { waiting: 'Waiting for Plex', failed: 'Chapters failed', pending: 'Chapters incomplete' }[chapter.status];
        var chapterTip = chapterLabel && (chapterLabel + (chapter.message ? ': ' + chapter.message : ''));
        var tip = s.reason_code === MARKERS_NOT_IN_LIBRARY
            ? MARKERS_NOT_IN_LIBRARY_LABEL
            : chapterTip || (showStatus && s.message && !MARKERS_ROUTINE_MESSAGE.test(s.message) && s.message)
                || meta.label || status || '';
        var title = tip ? (escapeHtml(label) + ': ' + escapeHtml(tip)) : escapeHtml(label);
        html += '<span class="badge me-1 ' + cls + '"' + dim + ' title="' + title + '">'
            + escapeHtml(label) + (showStatus && status ? ' \u00b7 ' + escapeHtml(meta.label) : '') + '</span>';
    }
    return html;
}

function renderFilePagination() {
    var footer = document.getElementById('filePaginationFooter');
    var info = document.getElementById('filePaginationInfo');
    var controls = document.getElementById('filePaginationControls');
    var perPageSelect = document.getElementById('filePerPageSelect');
    if (!footer) return;

    if (_fileTotal === 0) {
        footer.classList.add('d-none');
        return;
    }
    footer.classList.remove('d-none');
    perPageSelect.value = String(_filePerPage);

    var start = (_filePage - 1) * _filePerPage + 1;
    var end = Math.min(_filePage * _filePerPage, _fileFilteredCount);
    var base = _fileFilteredCount
        ? 'Showing ' + start.toLocaleString() + ' to ' + end.toLocaleString() + ' of ' + _fileFilteredCount.toLocaleString()
        : '0 matches';
    if (_fileView === 'requested') base += ' requested paths';
    if (_fileTruncatedOutcomes.length) {
        base += ' files in list (' + _fileProcessedTotal.toLocaleString()
             +  ' items processed, list truncated for ' + _fileTruncatedOutcomes.map(_truncatedOutcomeLabel).join(', ') + ')';
    }
    info.textContent = base;

    renderPager(controls, _filePage, _fileTotalPages, goToFilePage);
}

function goToFilePage(page) {
    if (page < 1 || page > _fileTotalPages) return;
    _filePage = page;
    refreshFileResults();
}

function changeFilePerPage(value) {
    var selected = Number(value);
    _filePerPage = [50, 100, 250, 500].includes(selected) ? selected : 100;
    _filePage = 1;
    localStorage.setItem('filePerPage', String(_filePerPage));
    refreshFileResults();
}

// Count rows in Results by server jump to the Files tab with that outcome selected.
function openFilesWithOutcome(outcome) {
    var select = document.getElementById('fileOutcomeFilter');
    var tab = document.getElementById('filesTab');
    if (!select || !tab) return;
    select.value = outcome;
    _fileResultsActiveFilter = select.value || '';
    _filePage = 1;
    _fileResultsLoaded = false;
    new bootstrap.Tab(tab).show();
    refreshFileResults();
}

function onFileOutcomeFilterChanged(select) {
    _fileResultsActiveFilter = select.value || '';
    _filePage = 1;
    refreshFileResults();
}

function filterFileResults() {
    if (_fileSearchDebounce) clearTimeout(_fileSearchDebounce);
    _fileSearchDebounce = setTimeout(function() {
        _filePage = 1;
        refreshFileResults();
    }, 300);
}

function clearFileSearch() {
    document.getElementById('fileResultsSearch').value = '';
    _filePage = 1;
    refreshFileResults();
}
