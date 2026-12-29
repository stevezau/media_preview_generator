// What pages share: the request helper (also used by worker groups), and for Servers, Nodes and setup: server type names, the ⓘ button, a preview's thumbnails and the Setup Health buckets and rows.
// Loaded in <head>, before any page script; escapeHtml (app.js) is only needed once something renders. Each page adds its own badge text, action buttons and notes to a row.

(function () {
    'use strict';

    // apiRequest() (app.js) with the rule these pages follow: an expired session sends a failed read to Sign in, and a
    // failed write stays on the page, so typed changes aren't lost, and the caller says why.
    // What a failed answer of requestJson says went wrong; fallback when it says nothing.
    function errorText(r, fallback) {
        const error = r.data && r.data.error;
        if (typeof error === 'string' && error) return error;
        if (error && typeof error === 'object' && error.message) return error.message;
        return `${fallback} (HTTP ${r.status})`;
    }

    function requestJson(method, url, body, options = {}) {
        return apiRequest(method, url, body, { signInOn401: method === 'GET', ...options });
    }

    const SERVER_TYPE_NAMES = { plex: 'Plex', emby: 'Emby', jellyfin: 'Jellyfin' };

    function isServerType(type) {
        return Object.hasOwn(SERVER_TYPE_NAMES, String(type || '').toLowerCase());
    }

    // A server type as it is written on screen. An unknown type comes back as given, no type as ''.
    function serverTypeName(type) {
        return isServerType(type) ? SERVER_TYPE_NAMES[String(type).toLowerCase()] : String(type || '');
    }

    // An ⓘ button. `detailHtml` (authored literal HTML, never file or server data) makes a click open it in the info
    // modal; app.js's _applyInfoIconAffordance then adds "Click for more." and the pointer. `label` names the button
    // where the tooltip text doesn't.
    function infoIcon(title, { detailHtml, className, label } = {}) {
        const classes = className ? `info-icon ${className}` : 'info-icon';
        const detail = detailHtml ? ` data-explain-html="${escapeHtml(detailHtml)}"` : '';
        const name = label ? ` aria-label="${escapeHtml(label)}"` : '';
        return `<button type="button" class="${classes}" tabindex="0" data-bs-toggle="tooltip" data-bs-placement="top" title="${escapeHtml(title)}"${detail}${name}><i class="bi bi-info-circle"></i></button>`;
    }

    // The image of one thumbnail of a preview, as /api/inspector/file describes the preview.
    function thumbnailUrl(preview, index) {
        const i = Math.max(0, Math.min(index, preview.frame_count - 1));
        if (preview.kind === 'trickplay') {
            const params = new URLSearchParams({
                server_id: preview.server_id || '', sheets_dir: preview.sheets_dir || preview.path || '', index: String(i),
                tile_width: String(preview.tile_width || 10), tile_height: String(preview.tile_height || 10),
            });
            return `/api/bif/trickplay/frame?${params}`;
        }
        return `/api/bif/frame?path=${encodeURIComponent(preview.path)}&index=${i}`;
    }

    // ---------- Setup Health -------------------------------------------------------------------------------------

    // Informational checks show only when they say they're meant to be seen. A critical failure is "Must fix" even
    // when dismissed: the dismiss endpoint takes any check id, so this is what stops a blocker being silenced.
    function splitChecks(sections) {
        const mustFix = [];
        const recommended = [];
        const allGood = [];
        (sections || []).forEach((section) => {
            (section.checks || []).forEach((check) => {
                if ((check.severity || 'info') === 'info' && check.informational !== true) return;
                const item = { check, sectionId: section.id || '', sectionTitle: section.title || section.id || '' };
                if (check.ok === false && check.severity === 'critical') mustFix.push(item);
                else if (check.ok === false && check.severity === 'recommended' && check.dismissed !== true) recommended.push(item);
                else allGood.push(item);
            });
        });
        return { mustFix, recommended, allGood };
    }

    function subhead(title) {
        const head = document.createElement('div');
        head.className = 'rd-cat';
        head.textContent = title;
        return head;
    }

    // Rows are grouped under their section's title; dismissed ones come last under their own subhead, so they don't
    // read as passing.
    function bucket(tier, title, items, expanded, iconHtml, rowFor) {
        const det = document.createElement('details');
        det.className = 'readiness-bucket';
        det.dataset.tier = tier;
        // Bootstrap's focus trap counts <details> as focusable but focusing one does nothing: as a dialog's last
        // such element, a Shift+Tab out of the dialog stayed on the page behind it. Its <summary> stays tabbable.
        det.tabIndex = -1;
        if (expanded) det.open = true;
        const sum = document.createElement('summary');
        sum.className = 'd-flex align-items-center gap-2 user-select-none';
        sum.innerHTML = `${iconHtml}<span class="fw-semibold">${escapeHtml(title)}</span><span class="badge ms-1">${items.length}</span>`;
        det.appendChild(sum);
        const inner = document.createElement('div');
        inner.className = 'readiness-bucket-body';
        const dismissed = tier === 'ok' ? items.filter((item) => item.check.dismissed === true) : [];
        let lastSection = null;
        items.filter((item) => !dismissed.includes(item)).forEach((item) => {
            if (item.sectionId !== lastSection && item.sectionTitle) {
                lastSection = item.sectionId;
                inner.appendChild(subhead(item.sectionTitle));
            }
            inner.appendChild(rowFor(item.check));
        });
        if (dismissed.length) {
            inner.appendChild(subhead(`Dismissed (${dismissed.length})`));
            dismissed.forEach((item) => inner.appendChild(rowFor(item.check)));
        }
        det.appendChild(inner);
        return det;
    }

    // Appends "Must fix", "Recommended" and "All good", skipping empty ones. The first with something to show is open.
    function appendBuckets(body, { mustFix, recommended, allGood }, rowFor) {
        if (mustFix.length) {
            body.appendChild(bucket('critical', 'Must fix', mustFix, true, '<i class="bi bi-x-octagon-fill text-danger me-2"></i>', rowFor));
        }
        if (recommended.length) {
            body.appendChild(bucket('recommended', 'Recommended', recommended, !mustFix.length, '<i class="bi bi-exclamation-triangle-fill text-warning me-2"></i>', rowFor));
        }
        if (allGood.length) {
            body.appendChild(bucket('ok', 'All good', allGood, !mustFix.length && !recommended.length, '<i class="bi bi-check-circle-fill text-success me-2"></i>', rowFor));
        }
    }

    // A check's value as HTML.
    function formatValue(value) {
        if (value === true) return 'On';
        if (value === false) return 'Off';
        if (value === null || value === undefined) return '—';
        return escapeHtml(typeof value === 'object' ? JSON.stringify(value) : String(value));
    }

    // Numeric strings equal their numbers: some probes report "1" where the recommendation is 1.
    function sameValue(a, b) {
        if (typeof a === 'object' || typeof b === 'object') return JSON.stringify(a) === JSON.stringify(b);
        // eslint-disable-next-line eqeqeq
        return a == b;
    }

    function currently(html) {
        return `<div class="readiness-currently text-muted mt-1">${html}</div>`;
    }

    // The current and recommended values of a check; '' when there is nothing to show. A structured value (an object)
    // doesn't fit a row: the ⓘ explanation carries it.
    function valueDiff(check, ok) {
        const has = (v) => v !== null && v !== undefined;
        const { current, recommended, label } = check;
        if (!has(current) && !has(recommended)) return '';
        const structured = [current, recommended].some((v) => has(v) && typeof v === 'object');
        if (!has(recommended)) {
            // A label that already names the value ("Plex 1.43.2") is the current value.
            if (typeof current === 'string' && typeof label === 'string' && label.includes(current)) return '';
            if (structured) return currently('<span class="text-body-tertiary">Current state. Details in ⓘ.</span>');
            return currently(`Currently <code>${formatValue(current)}</code>`);
        }
        if (!has(current)) {
            if (structured) return currently('<span class="text-body-tertiary">Recommended state. Details in ⓘ.</span>');
            return currently(`Recommended <code>${formatValue(recommended)}</code>`);
        }
        const tick = '<i class="bi bi-check2 me-1"></i>';
        if (ok || sameValue(current, recommended)) {
            if (structured) return currently(`${tick}Matches recommended. Details in ⓘ.`);
            const value = `${tick}Currently <code>${formatValue(current)}</code>`;
            // Naming the same word twice says nothing, except for a switch, where it shows which way is advised.
            const isSwitch = typeof current === 'boolean' && typeof recommended === 'boolean';
            if (!isSwitch && formatValue(current) === formatValue(recommended)) return currently(value);
            return currently(`${value} <span class="text-body-tertiary">(recommended <code>${formatValue(recommended)}</code>)</span>`);
        }
        if (structured) {
            return currently('<span class="text-danger-emphasis">Doesn\'t match recommended.</span> Details in ⓘ.');
        }
        return '<div class="readiness-values d-flex flex-wrap gap-2 mt-1">'
            + `<div class="readiness-current px-2 py-1 rounded"><span class="readiness-label">Currently</span> <code>${formatValue(current)}</code></div>`
            + '<div class="readiness-arrow text-body-tertiary align-self-center">→</div>'
            + `<div class="readiness-recommended px-2 py-1 rounded"><span class="readiness-label">Recommended</span> <code>${formatValue(recommended)}</code></div></div>`;
    }

    // One check's row: title, badge, ⓘ, reason and values, with empty .rd-acts for the page's own buttons.
    // tone is 'ok', 'warn', 'bad' or ''; badge is the page's HTML.
    function checkRow(check, { tone, badge }) {
        const row = document.createElement('div');
        row.className = `rd-row${tone ? ` ${tone}` : ''}`;
        const reason = check.reason || '';
        // The reason is one clamped line in the row; its full text is also in the ⓘ.
        const explanation = (reason ? `<p>${escapeHtml(reason)}</p>` : '') + (check.explanation || '');
        const tooltip = check.tooltip || '';
        const info = (tooltip || explanation)
            ? `<button type="button" class="info-icon" data-bs-toggle="tooltip" data-bs-placement="top" title="${escapeHtml(tooltip || reason)}" data-explain-title="${escapeHtml(check.label || tooltip || 'About this check')}" aria-label="Explain ${escapeHtml(check.label || '')}"><i class="bi bi-info-circle"></i></button>`
            : '';
        const reasonLine = reason ? `<div class="rd-reason" title="${escapeHtml(reason)}">${escapeHtml(reason)}</div>` : '';
        row.innerHTML = '<span class="rd-sev" aria-hidden="true"></span>'
            + `<div class="rd-main"><div class="rd-title"><span>${escapeHtml(check.label || check.id || '')}</span>${badge || ''}${info}</div>${reasonLine}${valueDiff(check, check.ok !== false)}</div>`
            + '<div class="rd-acts"></div>';
        // Backend explanations are authored HTML, too long for a data attribute: app.js reads this property on click.
        const button = row.querySelector('.info-icon');
        if (button && explanation) button._explanationHtml = explanation;
        return row;
    }

    window.MPGShared = window.MPGShared || {};
    window.MPGShared.requestJson = requestJson;
    window.MPGShared.errorText = errorText;
    window.MPGShared.infoIcon = infoIcon;
    window.MPGShared.isServerType = isServerType;
    window.MPGShared.serverTypeName = serverTypeName;
    // A Plex server that nobody has named, in a list of servers to pick from.
    window.MPGShared.UNNAMED_PLEX = 'Unnamed Plex';
    window.MPGShared.thumbnailUrl = thumbnailUrl;
    window.MPGShared.health = { splitChecks, appendBuckets, checkRow, formatValue };
})();
