// The path mapping and exclude path row editors of Edit server (servers.js) and of the setup wizard (setup.html).
// Folder browsing and path checks come from servers.js (window.MPGShared), which both pages load.
//
//   window.MPGShared.pathRows.renderMappings(tbody, rows, options)   replaces the rows; none leaves one blank row
//   window.MPGShared.pathRows.addMapping(tbody, row, options)        appends one row
//   window.MPGShared.pathRows.readMappings(tbody)                    the rows that have anything typed in them
//
// and the same three for exclude paths (renderExcludes, addExclude, readExcludes). options, all optional:
//   onRemove()                        called after a row's Remove button took it out
//   stackedLabels                     each cell carries its column's label, for a table that stacks on phones
(function () {
    'use strict';

    const SERVER_PATH = 'Path on the server';
    const APP_PATH = 'Path in this app';
    const APPS_PATH = 'Path on Apps (Sonarr, Radarr, Webhooks)';

    // The stacked (phone) layout hides the table header, so each cell carries its own label with the same ⓘ the
    // header has. Hidden on desktop, where the header shows.
    function cellLabel(text, tip, explain) {
        const more = explain
            ? ` data-explain-title="${escapeHtml(explain.title)}" data-explain-template="${escapeHtml(explain.template)}" aria-label="Explain ${escapeHtml(explain.title)}"`
            : '';
        return `<span class="sm-cell-lab">${escapeHtml(text)}<button type="button" class="info-icon" tabindex="0" data-bs-toggle="tooltip" data-bs-placement="top" title="${escapeHtml(tip)}"${more}><i class="bi bi-info-circle"></i></button></span>`;
    }

    function newRow(tbody, className, html, options) {
        const tr = document.createElement('tr');
        tr.className = className;
        tr.innerHTML = html;
        tr.querySelector('.row-remove').addEventListener('click', () => {
            tr.remove();
            if (options.onRemove) options.onRemove();
        });
        tbody.appendChild(tr);
        if (window._initBootstrapTooltips) window._initBootstrapTooltips(tr);
        return tr;
    }

    function removeCell(className, label) {
        return `<td class="sm-cell-x text-end"><button type="button" class="btn btn-sm btn-outline-danger row-remove ${className}" aria-label="${label}" title="${label}"><i class="bi bi-x-lg"></i></button></td>`;
    }

    function render(tbody, rows, options, add) {
        tbody.innerHTML = '';
        (rows && rows.length ? rows : [{}]).forEach((row) => add(tbody, row, options));
    }

    function splitPrefixes(text) {
        return text.split(/[;,]/).map((s) => s.trim()).filter(Boolean);
    }

    function mappingOf(tr) {
        const value = (selector) => tr.querySelector(selector).value.trim();
        const remote = value('.pm-remote');
        // Both keys: this build reads remote_prefix first; older builds' path resolvers read only plex_prefix.
        return {
            remote_prefix: remote,
            plex_prefix: remote,
            local_prefix: value('.pm-local'),
            webhook_prefixes: splitPrefixes(value('.pm-webhook')),
        };
    }

    function hasText(mapping) {
        return Boolean(mapping.remote_prefix || mapping.local_prefix || mapping.webhook_prefixes.length);
    }

    // A row without both paths maps nothing. It is kept as typed, and says so.
    function markHalfFilled(tr) {
        const mapping = mappingOf(tr);
        const half = hasText(mapping) && !(mapping.remote_prefix && mapping.local_prefix);
        tr.querySelector('.pm-half').classList.toggle('d-none', !half);
    }

    function addMapping(tbody, row, options = {}) {
        row = row || {};
        const label = (html) => (options.stackedLabels ? html : '');
        const aliases = Array.isArray(row.webhook_prefixes) ? row.webhook_prefixes.join('; ') : (row.webhook_prefixes || '');
        const localValue = row.local_prefix || '';
        const tr = newRow(tbody, 'pm-row', `
            <td data-l="${SERVER_PATH}">${label(cellLabel(SERVER_PATH, 'The path your server shows for the file.'))}<input type="text" class="form-control form-control-sm pm-remote" aria-label="${SERVER_PATH}" value="${escapeHtml(row.remote_prefix || row.plex_prefix || '')}" placeholder="/data/movies">
                <div class="small text-warning pm-half d-none">Fill in both paths, or this row maps nothing.</div></td>
            <td data-l="${APP_PATH}">
                ${label(cellLabel(APP_PATH, "The path to the same file inside this app's container (your volume mount)."))}
                <div class="input-group input-group-sm has-validation sm-vf">
                    <input type="text" class="form-control form-control-sm pm-local" aria-label="${APP_PATH}" value="${escapeHtml(localValue)}" placeholder="/mnt/movies">
                    <button type="button" class="btn btn-outline-secondary pm-browse" title="Browse folders" aria-label="Browse folders">
                        <i class="bi bi-folder2-open"></i>
                    </button>
                    <div class="invalid-feedback small"></div>
                    <div class="valid-feedback small">Path exists</div>
                </div>
            </td>
            <td data-l="${APPS_PATH}">${label(cellLabel(APPS_PATH, 'For Sonarr, Radarr or Tdarr webhooks that send a different path than your server reports.', { title: 'Webhook path mapping', template: 'infoWebhookPathTpl' }))}<input type="text" class="form-control form-control-sm pm-webhook" aria-label="${APPS_PATH}" value="${escapeHtml(aliases)}" placeholder="Leave blank if same as server"></td>
            ${removeCell('pm-remove', 'Remove mapping')}
        `, options);
        const localInput = tr.querySelector('.pm-local');
        localInput.addEventListener('input', window.MPGShared.debouncedValidatePath(localInput));
        if (localValue) window.MPGShared.validateLocalPathInput(localInput);
        tr.querySelector('.pm-browse').addEventListener('click', () => window.MPGShared.browseInto(localInput));
        tr.addEventListener('input', () => markHalfFilled(tr));
        markHalfFilled(tr);
        return tr;
    }

    function addExclude(tbody, row, options = {}) {
        row = row || {};
        const label = (html) => (options.stackedLabels ? html : '');
        const type = row.type === 'regex' ? 'regex' : 'path';
        return newRow(tbody, 'ep-row', `
            <td data-l="Path or pattern"><input type="text" class="form-control form-control-sm ep-value" aria-label="Path or pattern" value="${escapeHtml(row.value || '')}" placeholder="/data/Trailers/"></td>
            <td data-l="Match type">
                ${label(cellLabel('Match type', 'A path prefix skips everything under a folder. A regex matches the full file path.', { title: 'Exclude paths', template: 'infoExcludeTypeTpl' }))}
                <select class="form-select form-select-sm ep-type" aria-label="Match type">
                    <option value="path" ${type === 'path' ? 'selected' : ''}>Path prefix</option>
                    <option value="regex" ${type === 'regex' ? 'selected' : ''}>Regex</option>
                </select>
            </td>
            ${removeCell('ep-remove', 'Remove rule')}
        `, options);
    }

    function readMappings(tbody) {
        return Array.from(tbody.querySelectorAll('.pm-row'), mappingOf).filter(hasText);
    }

    function readExcludes(tbody) {
        return Array.from(tbody.querySelectorAll('.ep-row'), (tr) => ({
            value: tr.querySelector('.ep-value').value.trim(),
            type: tr.querySelector('.ep-type').value,
        })).filter((rule) => rule.value);
    }

    window.MPGShared = window.MPGShared || {};
    window.MPGShared.pathRows = {
        addMapping,
        addExclude,
        readMappings,
        readExcludes,
        renderMappings: (tbody, rows, options = {}) => render(tbody, rows, options, addMapping),
        renderExcludes: (tbody, rows, options = {}) => render(tbody, rows, options, addExclude),
    };
})();
