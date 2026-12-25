// Webhook activity history viewer; relies on the global helpers from app.js (apiGet, apiDelete, escapeHtml,
// showToast, appConfirm).
let allHistoryEvents = [];
let filteredHistoryEvents = [];
let historyPage = 1;
let historyPerPage = 25;
try { historyPerPage = parseInt(localStorage.getItem('historyPerPage') || '25', 10); } catch (e) { /* storage blocked: keep the default */ }
if (![10, 25, 50].includes(historyPerPage)) historyPerPage = 25;

document.addEventListener('DOMContentLoaded', function() {
    var hpSelect = document.getElementById('historyPerPageSelect');
    if (hpSelect) hpSelect.value = String(historyPerPage);
    const filters = document.getElementById('historyFilters');
    filters.addEventListener('submit', event => event.preventDefault());
    filters.addEventListener('input', () => { historyPage = 1; renderHistoryPage(); });
    // The Source and Server dropdown items and the Outcome tabs drive the hidden selects, which stay the single
    // source of filter state; they dispatch `input` so the listener above re-renders.
    filters.addEventListener('click', event => {
        const item = event.target.closest('[data-filter-select]');
        if (!item) return;
        const select = document.getElementById(item.dataset.filterSelect);
        select.value = item.dataset.value;
        select.dispatchEvent(new Event('input', { bubbles: true }));
    });
    filters.addEventListener('reset', () => setTimeout(() => { historyPage = 1; renderHistoryPage(); }, 0));
    loadHistory();
});

function historyServerKey(evt) {
    return evt.server_id || evt.server_name || evt.server_type || '__unknown';
}

function populateHistoryFilters() {
    [['historySource', evt => evt.source, evt => historySourceInfo(evt.source)[0]],
     ['historyStatus', evt => evt.status, evt => evt.status.replaceAll('_', ' ')],
     ['historyServer', historyServerKey, historyServerChoice]
    ].forEach(([id, key, label]) => {
        const select = document.getElementById(id);
        const value = select.value;
        select.querySelectorAll('option:not(:first-child)').forEach(option => option.remove());
        const choices = new Map();
        allHistoryEvents.forEach(evt => { if (key(evt)) choices.set(String(key(evt)), String(label(evt))); });
        Array.from(choices).sort((a, b) => a[1].localeCompare(b[1])).forEach(([value, label]) => select.add(new Option(label, value)));
        if (choices.has(value)) select.value = value;
    });
}

// Name and icon of every source a webhook is recorded under, for the table, the menus and their buttons.
const HISTORY_SOURCES = {
    radarr: ['Radarr', 'film'],
    sonarr: ['Sonarr', 'tv'],
    sportarr: ['Sportarr', 'trophy'],
    plex: ['Plex', 'play-btn'],
    emby: ['Emby', 'play-btn'],
    jellyfin: ['Jellyfin', 'play-btn'],
    custom: ['Custom', 'code-slash'],
    path: ['File path', 'file-earmark-play']
};

function historySourceInfo(source) {
    return HISTORY_SOURCES[source] || [source || 'Unknown', 'code-slash'];
}

// The server's own name, or its type when the event has only that. '' for an event that names no single server.
function historyServerName(evt) {
    return evt.server_name || (evt.server_type ? historySourceInfo(evt.server_type)[0] : '');
}

// What the Server menu calls an event: 'all' is the history's mark for a webhook meant for every server.
function historyServerChoice(evt) {
    if (evt.server_id === 'all') return 'Sent to every server';
    return historyServerName(evt) || 'Not recorded';
}

// Each row is something that happened, so the words name the event, not a job's present state.
const HISTORY_STATUS_LABELS = {
    triggered: 'Job started',
    queued: 'Job created',
    deduped: 'Duplicate',
    ignored: 'Ignored',
    ignored_no_path: 'No file path',
    ignored_no_paths: 'No file paths',
    test: 'Test',
    disabled: 'Disabled',
    error: 'Error'
};
// Tone and icon carry the state; the word stays so the pills are readable without colour.
const HISTORY_STATUS_PILLS = {
    triggered: ['ok', 'check-circle-fill'],
    queued: ['', 'plus-circle'],
    deduped: ['', 'copy'],
    ignored: ['', 'dash-circle'],
    disabled: ['', 'dash-circle'],
    ignored_no_path: ['bad', 'exclamation-triangle-fill'],
    ignored_no_paths: ['bad', 'exclamation-triangle-fill'],
    error: ['bad', 'exclamation-triangle-fill'],
    test: ['run', 'beaker']
};
const HISTORY_ALWAYS_TABS = ['triggered', 'queued', 'ignored', 'error'];

function renderHistoryOutcomeTabs() {
    const current = document.getElementById('historyStatus').value;
    const counts = {};
    allHistoryEvents.forEach(evt => { counts[evt.status] = (counts[evt.status] || 0) + 1; });
    const present = Object.keys(HISTORY_STATUS_LABELS).filter(status => counts[status] || HISTORY_ALWAYS_TABS.includes(status));
    const tabs = [['', 'All', allHistoryEvents.length]].concat(
        present.map(status => [status, HISTORY_STATUS_LABELS[status], counts[status] || 0]));
    document.getElementById('historyOutcomeTabs').innerHTML = tabs.map(([value, label, count]) =>
        '<button type="button" class="' + (value === current ? 'on' : '') + '" data-filter-select="historyStatus" data-value="' + escapeHtml(value) +
        '" aria-pressed="' + (value === current) + '">' + escapeHtml(label) + ' <span class="c">' + count + '</span></button>').join('');
}

function renderHistoryDropdown(selectId, menuId, labelId) {
    const select = document.getElementById(selectId);
    const menu = document.getElementById(menuId);
    menu.innerHTML = Array.from(select.options).map(option =>
        '<button type="button" class="dropdown-item' + (option.value === select.value ? ' active' : '') + '" data-filter-select="' + selectId +
        '" data-value="' + escapeHtml(option.value) + '">' + escapeHtml(option.value ? option.text : 'All') + '</button>').join('');
    const selected = select.options[select.selectedIndex];
    document.getElementById(labelId).textContent = select.value ? selected.text : 'All';
}

function renderHistoryFilterControls() {
    renderHistoryOutcomeTabs();
    renderHistoryDropdown('historySource', 'historySourceMenu', 'historySourceLabel');
    renderHistoryDropdown('historyServer', 'historyServerMenu', 'historyServerLabel');
    const active = ['historySearch', 'historySource', 'historyStatus', 'historyServer']
        .some(id => document.getElementById(id).value.trim());
    document.getElementById('historyReset').classList.toggle('d-none', !active);
}

function filterHistoryEvents() {
    const search = document.getElementById('historySearch').value.trim().toLowerCase();
    const source = document.getElementById('historySource').value;
    const status = document.getElementById('historyStatus').value;
    const server = document.getElementById('historyServer').value;
    return allHistoryEvents.filter(evt => (!source || evt.source === source) && (!status || evt.status === status) &&
        (!server || String(historyServerKey(evt)) === server) &&
        (!search || [evt.title, evt.path, ...(evt.files_preview || [])].filter(Boolean).join(' ').toLowerCase().includes(search)));
}

async function loadHistory() {
    const refresh = document.getElementById('historyRefresh');
    refresh.disabled = true;
    document.getElementById('historyError').classList.add('d-none');
    document.getElementById('historyLoading').classList.remove('d-none');
    try {
        const data = await apiGet('/api/webhooks/history');
        allHistoryEvents = data.events || [];
        populateHistoryFilters();
        renderHistoryPage();
    } catch (e) {
        console.error('Failed to load history:', e);
        document.getElementById('historyLoading').classList.add('d-none');
        document.getElementById('historyError').classList.remove('d-none');
    } finally {
        refresh.disabled = false;
    }
}

function renderHistoryPage() {
    const loading = document.getElementById('historyLoading');
    const empty = document.getElementById('historyEmpty');
    const table = document.getElementById('historyTable');
    const tbody = document.getElementById('historyBody');

    loading.classList.add('d-none');
    filteredHistoryEvents = filterHistoryEvents();
    renderHistoryFilterControls();
    document.getElementById('historyFilterCount').textContent = `${filteredHistoryEvents.length} of ${allHistoryEvents.length} webhooks`;
    document.getElementById('historyNoMatches').classList.toggle('d-none', !allHistoryEvents.length || !!filteredHistoryEvents.length);

    if (allHistoryEvents.length === 0) {
        empty.classList.remove('d-none');
        table.classList.add('d-none');
        renderHistoryPagination();
        return;
    }

    empty.classList.add('d-none');
    table.classList.toggle('d-none', !filteredHistoryEvents.length);
    tbody.innerHTML = '';

    const total = filteredHistoryEvents.length;
    const totalPages = Math.max(1, Math.ceil(total / historyPerPage));
    if (historyPage > totalPages) historyPage = totalPages;
    const start = (historyPage - 1) * historyPerPage;
    const pageEvents = filteredHistoryEvents.slice(start, start + historyPerPage);

    pageEvents.forEach(function(evt, localIdx) {
        const idx = start + localIdx;
        const tr = document.createElement('tr');
        tr.id = 'history-row-' + idx;

        const [sourceName, sourceIcon] = historySourceInfo(evt.source);
        const sourceClass = HISTORY_SOURCES[evt.source] ? evt.source : 'custom';
        const sourceBadge = '<span class="source-badge ' + sourceClass + '"><i class="bi bi-' + sourceIcon + '"></i>' + escapeHtml(sourceName) + '</span>';

        const statusClass = evt.status || 'ignored';
        const statusLabel = HISTORY_STATUS_LABELS[evt.status] || evt.status;
        const [statusTone, statusIcon] = HISTORY_STATUS_PILLS[statusClass] || ['', 'dash-circle'];
        const hasFiles = evt.status === 'triggered' && evt.files_preview && evt.files_preview.length > 0;
        const pathCount = typeof evt.path_count === 'number' ? evt.path_count : (evt.files_preview ? evt.files_preview.length : 0);
        // The expander sits in a fixed-width slot (empty when there is nothing to expand) so every title starts at
        // the same x.
        const expander = hasFiles
            ? '<button type="button" class="ibtn ibtn-sm wh-exp" id="history-files-toggle-' + idx + '" onclick="toggleHistoryFiles(' + idx + '); event.stopPropagation();" aria-expanded="false" aria-controls="history-detail-' + idx + '" aria-label="Show files" title="Show files"><i class="bi bi-chevron-down"></i></button>'
            : '';
        const titleCell = '<div class="wh-title' + (hasFiles ? ' has-files' : '') + '"' + (hasFiles ? ' onclick="toggleHistoryFiles(' + idx + ')"' : '') + '>' +
            '<span class="wh-exp-slot">' + expander + '</span><span class="wh-name">' + escapeHtml(evt.title || '-') + '</span></div>';

        // A server named after its own source ("Plex" on a Plex event) repeats the source chip.
        const serverName = historyServerName(evt);
        const serverCell = serverName && serverName.toLowerCase() !== sourceName.toLowerCase()
            ? '<span class="pill">' + escapeHtml(serverName) + '</span>' : '';

        tr.className = 'wh-row';
        tr.innerHTML =
            '<td class="wh-time">' + formatRelativeTime(evt.timestamp) + '</td>' +
            '<td class="wh-src">' + sourceBadge + '</td>' +
            '<td class="wh-srv">' + serverCell + '</td>' +
            '<td class="wh-title-cell">' + titleCell + '</td>' +
            '<td class="wh-status"><span class="pill status-badge ' + statusTone + ' ' + escapeHtml(statusClass) + '"><i class="bi bi-' + statusIcon + '"></i>' + escapeHtml(statusLabel) + '</span></td>';
        tbody.appendChild(tr);

        if (hasFiles) {
            const filesList = evt.files_preview
                .map(function(f) { return '<div class="wh-file">' + escapeHtml(f) + '</div>'; })
                .join('');
            const overflow = pathCount > evt.files_preview.length
                ? '<div class="wh-file mt-1">(+' + (pathCount - evt.files_preview.length) + ' more)</div>'
                : '';
            const detailTr = document.createElement('tr');
            detailTr.id = 'history-detail-' + idx;
            detailTr.className = 'd-none history-files-detail';
            detailTr.setAttribute('aria-hidden', 'true');
            detailTr.innerHTML = '<td colspan="5" class="wh-detail small"><strong>Files:</strong><div class="mt-1">' + filesList + overflow + '</div></td>';
            tbody.appendChild(detailTr);
        }
    });

    renderHistoryPagination();
}

function renderHistoryPagination() {
    const footer = document.getElementById('historyPaginationFooter');
    const info = document.getElementById('historyPaginationInfo');
    const controls = document.getElementById('historyPaginationControls');
    const perPageSelect = document.getElementById('historyPerPageSelect');
    if (!footer) return;

    const total = filteredHistoryEvents.length;
    if (total === 0) {
        footer.classList.add('d-none');
        return;
    }
    footer.classList.remove('d-none');
    perPageSelect.value = String(historyPerPage);

    const totalPages = Math.max(1, Math.ceil(total / historyPerPage));
    const start = (historyPage - 1) * historyPerPage + 1;
    const end = Math.min(historyPage * historyPerPage, total);
    info.textContent = `Showing ${start.toLocaleString()} to ${end.toLocaleString()} of ${total.toLocaleString()}`;

    renderPager(controls, historyPage, totalPages, goToHistoryPage);
}

function goToHistoryPage(page) {
    var totalPages = Math.max(1, Math.ceil(filteredHistoryEvents.length / historyPerPage));
    if (page < 1 || page > totalPages) return;
    historyPage = page;
    renderHistoryPage();
}

function changeHistoryPerPage(value) {
    historyPerPage = parseInt(value, 10) || 25;
    historyPage = 1;
    try { localStorage.setItem('historyPerPage', String(historyPerPage)); } catch (e) { /* storage blocked: not remembered */ }
    renderHistoryPage();
}

function toggleHistoryFiles(index) {
    const detailRow = document.getElementById('history-detail-' + index);
    const btn = document.getElementById('history-files-toggle-' + index);
    if (!detailRow || !btn) return;
    const isExpanded = !detailRow.classList.contains('d-none');
    detailRow.classList.toggle('d-none');
    detailRow.setAttribute('aria-hidden', isExpanded ? 'true' : 'false');
    const icon = btn.querySelector('i');
    if (icon) {
        icon.classList.toggle('bi-chevron-down', isExpanded);
        icon.classList.toggle('bi-chevron-up', !isExpanded);
    }
    btn.setAttribute('aria-expanded', isExpanded ? 'false' : 'true');
}

async function clearHistory() {
    if (!await window.appConfirm('Clear all webhook activity? This cannot be undone.', { title: 'Clear webhook activity', confirmText: 'Clear' })) return;
    try {
        await apiDelete('/api/webhooks/history');
        loadHistory();
    } catch (e) {
        showFailure('clear webhook activity', e);
    }
}
