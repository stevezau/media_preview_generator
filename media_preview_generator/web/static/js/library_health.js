/* Library Health: what's done and what's left in each library, per server.
 * Draws GET /api/library-health, polls it (2 s while a check runs, 60 s otherwise, paused while the tab is hidden)
 * and starts the existing job endpoints from the to-do file list. */
(function () {
    'use strict';

    const POLL_RUNNING_MS = 2000;
    const POLL_IDLE_MS = 60000;
    const PAGE_SIZE = 100;
    const PATH_PAGE_SIZE = 500;
    const FILTER_DEBOUNCE_MS = 300;

    const FEATURES = ['previews', 'chapters', 'loudness', 'voice', 'intro', 'credits'];
    const FEATURE_LABEL = { previews: 'Previews', chapters: 'Chapters', loudness: 'Loudness', voice: 'Voice', intro: 'Intro', credits: 'Credits' };
    const JOB_LABEL = { previews: 'preview', chapters: 'chapter thumbnail', loudness: 'loudness', voice: 'voice activity', intro: 'Intro & Credits', credits: 'Intro & Credits' };
    const HEADER_TIP = {
        previews: 'A preview counts as made when its file is in the server\'s preview folder for that video.',
        chapters: 'Counts Plex\'s chapter thumbnails, from this app or Plex. Striped: no chapters, or a chapter that can\'t get a thumbnail (for example one that starts after the video ends).',
        loudness: 'Counts loudness from this app or Plex, not files without audio. Files with incomplete Plex loudness data stay to do: only Plex\'s own analysis fixes them.',
        voice: 'Counts files with voice activity from this app or Plex. Files with no audio aren\'t counted.',
        intro: 'Counts intros from the server\'s own detection and from this app. "To do" means nobody has looked yet. Striped: looked, and there is no intro.',
        credits: 'Counts credits from the server\'s own detection and from this app. "To do" means nobody has looked yet. Striped: looked, and there are no credits.',
    };
    const DONE_TEXT = { previews: 'All made', chapters: 'All made', loudness: 'All measured', voice: 'All analysed', intro: 'All checked', credits: 'All checked' };
    // [for one file, for any other count]
    const HAVE_TEXT = { intro: ['has an intro', 'have an intro'], credits: ['has credits', 'have credits'] };
    const NONE_TEXT = { intro: 'looked, no intro', credits: 'looked, no credits' };

    const state = {
        data: null,
        timer: null,
        inFlight: false,
        again: false,
        files: null,
        // The check last announced: its server's name, or null when none is running.
        announced: null,
        filesSeq: 0,
        filterTimer: null,
        // Libraries whose redo is being asked for; their Redo buttons stay disabled until the answer is drawn.
        redoPosting: new Set(),
        // The dashboard's "Review & fix" links here with ?fix=<server_id>; open that dialog once the data arrives.
        pendingFix: new URLSearchParams(window.location.search).get('fix'),
    };
    const rendered = {};

    function $(id) { return document.getElementById(id); }
    function n(value) { return Number(value || 0).toLocaleString(); }

    function tip(text, subject) {
        return `<button type="button" class="info-icon" tabindex="0" data-bs-toggle="tooltip" data-bs-placement="top" aria-label="About ${escapeHtml(subject)}" title="${escapeHtml(text)}"><i class="bi bi-info-circle"></i></button>`;
    }

    // Replace an element's HTML only when it changed, so a 2 s poll doesn't close open tooltips or drop focus.
    function setHtml(id, html) {
        if (rendered[id] === html) return;
        rendered[id] = html;
        const el = $(id);
        _disposeBootstrapTooltips(el);
        el.innerHTML = html;
        _initBootstrapTooltips(el);
    }

    // ---------------------------------------------------------------- time

    function clock(date) {
        return date.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    }

    function whenText(epochSeconds) {
        const date = new Date(epochSeconds * 1000);
        const now = new Date();
        const ageSeconds = (now - date) / 1000;
        if (ageSeconds < 60) return 'just now';
        const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate());
        if (date >= midnight) return `today ${clock(date)}`;
        const yesterday = new Date(midnight.getTime() - 86400000);
        if (date >= yesterday) return `yesterday ${clock(date)}`;
        return `${date.toLocaleDateString([], { day: 'numeric', month: 'short' })} ${clock(date)}`;
    }

    // ---------------------------------------------------------------- render

    function servers() { return (state.data && state.data.servers) || []; }

    function renderSide() {
        const data = state.data;
        const running = !!(data && data.running);
        const checked = servers().filter(function (s) { return s.checked_at; });
        let html = '';
        const button = `<button type="button" class="btn btn-primary" data-action="check"${running ? ' disabled' : ''}>`
            + (running
                ? '<span class="spinner-border spinner-border-sm me-1" aria-hidden="true"></span>Checking…'
                : '<i class="bi bi-arrow-repeat me-1" aria-hidden="true"></i>' + (checked.length ? 'Check again' : 'Check now'))
            + '</button>';
        if (checked.length) {
            const newest = checked.reduce(function (a, b) { return b.checked_at > a.checked_at ? b : a; });
            html += `<span class="lh-when">Last checked <b>${escapeHtml(whenText(newest.checked_at))}</b> · took ${newest.duration_s < 1 ? 'under 1' : n(Math.round(newest.duration_s))} s</span>`;
        }
        if (data && data.nightly_enabled === false) {
            html += '<span class="lh-when">The nightly check is off. '
                + '<a href="/automation?tab=schedules#section-schedules-builtin">Turn it on in Schedules</a></span>';
        } else if (data && data.next_nightly_at) {
            const next = new Date(data.next_nightly_at);
            if (!isNaN(next)) {
                html += `<span class="lh-when">Checks every night at ${escapeHtml(clock(next))}`
                    + tip('Change the time in Automation → Schedules → Built-in jobs.', 'the nightly check time') + '</span>';
            }
        }
        setHtml('lhSide', html + button);
    }

    // The progress block is built once and updated in place, so a focused Cancel button stays focused.
    function renderProgress() {
        const host = $('lhProgress');
        const running = state.data && state.data.running;
        if (!running) { host.replaceChildren(); return; }
        const reread = running.kind === 'reread';
        const name = running.server_name ? `${running.server_name}: ` : '';
        const step = running.step || (reread ? 'Asking Plex to re-read' : 'Checking');
        const count = running.total ? ` · ${n(running.done)} of ${n(running.total)}` : '';
        const pct = running.total ? Math.min(100, Math.round((running.done / running.total) * 100)) : 0;
        if (!host.firstElementChild) {
            host.innerHTML = `<div class="lh-progress">
                <div class="lh-progress-text"><span class="spinner-border spinner-border-sm" aria-hidden="true"></span><span class="lh-progress-label"></span>
                    <button type="button" class="btn btn-link btn-sm p-0 ms-auto" data-action="cancel">Cancel</button></div>
                <div class="lh-bar lh-bar-run" role="progressbar" aria-label="Check progress" aria-valuemin="0" aria-valuemax="100"><i class="lh-fill"></i></div>
            </div>`;
        }
        host.querySelector('.lh-progress-label').textContent = running.cancelled ? 'Cancelling…' : `${name}${step}${count}`;
        host.querySelector('[data-action="cancel"]').disabled = !!running.cancelled;
        const bar = host.querySelector('.lh-bar');
        bar.setAttribute('aria-valuenow', String(pct));
        bar.firstElementChild.style.width = `${pct}%`;
    }

    // The progress and the tables repaint too often to be read out: screen readers hear a check start, move to
    // another server and finish.
    function announceCheck() {
        const running = state.data && state.data.running;
        const now = running ? running.server_name || '' : null;
        if (now === state.announced) return;
        const reread = !!running && running.kind === 'reread';
        if (running) {
            $('lhStatus').textContent = reread ? `Asking ${now || 'Plex'} to re-read videos` : `Checking ${now || 'your servers'}`;
        } else {
            $('lhStatus').textContent = 'Check finished';
        }
        state.announced = now;
    }

    function renderError() {
        const message = state.data && state.data.last_error;
        setHtml('lhError', message
            ? `<div class="alert alert-danger" role="alert"><i class="bi bi-exclamation-triangle me-2" aria-hidden="true"></i>${escapeHtml(message)}</div>`
            : '');
    }

    function notShowingByLibrary(server) {
        const rows = [];
        server.libraries.forEach(function (lib) {
            const cell = lib.cells && lib.cells.previews;
            if (cell && cell.state === 'counted' && cell.not_showing > 0) rows.push({ name: lib.name, count: cell.not_showing });
        });
        return rows;
    }

    function plexServersWithProblems() {
        return servers()
            .filter(function (s) { return s.type === 'plex'; })
            .map(function (s) { return { server: s, rows: notShowingByLibrary(s) }; })
            .filter(function (entry) { return entry.rows.length > 0; });
    }

    function renderAttention() {
        const entries = plexServersWithProblems();
        const busy = !!(state.data && state.data.running);
        const several = servers().filter(function (s) { return s.type === 'plex'; }).length > 1;
        const html = entries.map(function (entry) {
            const total = entry.rows.reduce(function (sum, row) { return sum + row.count; }, 0);
            const owner = several ? ` <span class="lh-attn-server">(${escapeHtml(entry.server.name)})</span>` : '';
            const split = entry.rows.map(function (row) { return `${escapeHtml(row.name)} ${n(row.count)}`; }).join(' · ');
            const headline = total === 1
                ? "1 preview is made but Plex isn't showing it"
                : `${n(total)} previews are made but Plex isn't showing them`;
            const detail = total === 1
                ? 'Plex needs to re-read this video to show it.'
                : 'Plex needs to re-read these videos to show them.';
            return `<div class="lh-attn" role="status">
                <div><b>${headline}</b>${owner}
                <span class="lh-attn-detail">${detail} ${split}.</span></div>
                <button type="button" class="btn btn-sm btn-outline-warning" data-action="fix" data-server="${escapeHtml(entry.server.server_id)}"${busy ? ' disabled' : ''}>Review &amp; fix</button>
            </div>`;
        }).join('');
        setHtml('lhAttention', html);
    }

    function renderLegend() {
        setHtml('lhLegend', servers().length
            ? '<div class="lh-legend"><span>Numbers in bold are files still to do; click one to list them.</span><span><i class="lh-sw lh-sw-none" aria-hidden="true"></i>Striped: nothing to do (looked and none found, no chapters in the file, or can\'t be made)</span></div>'
            : '');
    }

    function cellButton(server, lib, feature, label, notShowing, extraClass) {
        return `<button type="button" class="${extraClass}" data-action="files" data-server="${escapeHtml(server.server_id)}" data-library="${escapeHtml(lib.library_id)}" data-feature="${feature}"${notShowing ? ' data-not-showing="1"' : ''}>${label}</button>`;
    }

    function redoKey(serverId, libraryId) { return JSON.stringify([serverId, libraryId]); }

    // The results an earlier version made. They work, so they are never part of "to do".
    function olderLine(server, lib, cell) {
        if (!cell.older) return '';
        // The dot wraps only together with what follows it.
        const line = function (action) {
            return `<span class="lh-older">${n(cell.older)} from an earlier version <span class="lh-older-act">· ${action}</span></span>`;
        };
        if (cell.redo_running) return line('Redoing');
        // The same name in both columns: one job redoes both.
        const label = `Redo older Intro & Credits results in ${lib.name}`;
        const disabled = state.redoPosting.has(redoKey(server.server_id, lib.library_id)) ? ' disabled' : '';
        return line(`<button type="button" class="lh-redo" data-action="redo" data-server="${escapeHtml(server.server_id)}" data-library="${escapeHtml(lib.library_id)}" aria-label="${escapeHtml(label)}"${disabled}>Redo</button>`);
    }

    // Files the jobs skip because the app's saved library folders don't hold them, so they are never "to do".
    function notCoveredLine(cell) {
        if (!cell.not_covered) return '';
        const one = cell.not_covered === 1;
        const folders = cell.not_covered_folders || [];
        const named = cell.not_covered_more_folders ? `${folders.join(', ')} and other folders`
            : folders.length > 1 ? `${folders.slice(0, -1).join(', ')} and ${folders[folders.length - 1]}`
                : folders.join('');
        const where = folders.length ? `${one ? 'It is' : 'They are'} in ${named}. ` : '';
        const them = one ? 'it' : 'them';
        // Only a folder named here is known to be safe to exclude.
        const which = folders.length === 1 && !cell.not_covered_more_folders ? 'that folder' : 'the folders named here';
        const leaveOut = folders.length ? `To leave ${them} out, add ${which} under Edit → Exclude paths. ` : '';
        const text = `Jobs skip ${one ? 'this file' : 'these files'}. ${where}`
            + `To include ${them}, click Refresh libraries on the server's card on Servers. `
            + `${leaveOut}Then click Check again.`;
        return `<span class="lh-new">${n(cell.not_covered)} in ${one ? 'a new folder' : 'new folders'} ${tip(text, 'files in new folders')} <a class="lh-link" href="/servers">Change in Servers</a></span>`;
    }

    function renderCell(server, lib, feature) {
        const cell = lib.cells && lib.cells[feature];
        // A column the last check didn't count yet (a feature turned on since): say so instead of a bare dash.
        if (!cell) return '<span class="lh-na">Not checked yet</span>';
        const reason = escapeHtml(cell.reason || '');
        if (cell.state === 'off') {
            return `<span class="pill wrap lh-chip-muted">${reason || 'Off for this library'}</span> <a class="lh-link" href="/servers">Change in Servers</a>`;
        }
        if (cell.state === 'not_applicable') return `<span class="lh-na">${reason || 'Not used here'}</span>`;
        if (cell.state === 'unavailable') return `<span class="lh-na">${reason || 'Not available'}</span>`;
        if (cell.state === 'error') {
            const failure = `<span class="lh-err"><i class="bi bi-exclamation-circle me-1" aria-hidden="true"></i>${reason || "Couldn't check"}</span>`;
            if (!cell.total) return failure;
            // The runner keeps the last good numbers on a failed cell, so the to-do count stays usable.
            const lastKnown = cell.todo > 0
                ? `<span class="lh-big">${cellButton(server, lib, feature, `<span class="lh-num">${n(cell.todo)}</span> <small>to do</small>`, false, 'lh-todo')}</span>`
                : `<span class="lh-na">${n(cell.done)} done</span>`;
            return `${lastKnown}${olderLine(server, lib, cell)}${notCoveredLine(cell)}${failure}<span class="lh-note">Numbers from the last check that worked</span>`;
        }

        const total = cell.total || 0;
        if (!total) return '<span class="lh-na">—</span>';
        const donePct = (cell.done / total) * 100;
        const nonePct = ((cell.nothing_found + (cell.cant_do || 0)) / total) * 100;
        const extra = olderLine(server, lib, cell) + notCoveredLine(cell);
        // With nothing to do, these lines stand where "All checked" would.
        const head = cell.todo > 0
            ? `<span class="lh-big">${cellButton(server, lib, feature, `<span class="lh-num">${n(cell.todo)}</span> <small>to do</small>`, false, 'lh-todo')}</span>${extra}`
            : (extra || `<span class="lh-done"><i class="bi bi-check2" aria-hidden="true"></i> ${DONE_TEXT[feature]}</span>`);
        const bar = `<div class="lh-bar" data-kind="${feature}" aria-hidden="true"><i class="lh-fill" style="width:${donePct.toFixed(2)}%"></i><i class="lh-hatch" style="width:${nonePct.toFixed(2)}%"></i></div>`;
        let note = '';
        const cantRead = cell.cant_do ? ` · ${n(cell.cant_do)} can't be read` : '';
        if (feature === 'chapters') {
            note = `${n(cell.done)} done`
                + (cell.nothing_found ? ` · ${n(cell.nothing_found)} ${cell.nothing_found === 1 ? 'has' : 'have'} no chapters in the file` : '')
                + (cell.cant_do ? ` · ${n(cell.cant_do)} can't get thumbnails` : '');
        } else if (HAVE_TEXT[feature]) {
            note = `${n(cell.done)} ${HAVE_TEXT[feature][cell.done === 1 ? 0 : 1]}` + (cell.nothing_found ? ` · ${n(cell.nothing_found)} ${NONE_TEXT[feature]}` : '') + cantRead;
        } else if (cell.todo > 0) {
            const pct = Math.min(99, Math.round(donePct));
            note = `${n(cell.done)} of ${n(total)} done · ${pct}%${cantRead}`;
        } else {
            // Keeps a done cell as tall as a to-do one, so "not showing in Plex" sits on the same line in every row.
            note = `${n(cell.done)} done${cantRead}`;
        }
        const noteHtml = note ? `<span class="lh-note">${note}</span>` : '';
        const warn = feature === 'previews' && server.type === 'plex' && cell.not_showing > 0
            ? cellButton(server, lib, feature, `${n(cell.not_showing)} not showing in Plex`, true, 'lh-warn-note')
            : '';
        const waiting = feature === 'previews' && server.type === 'plex' && cell.waiting > 0
            ? `<span class="lh-note" title="These previews are made. Plex shows them once it reads the files, which can wait for its maintenance window. Nothing to fix."><i class="bi bi-hourglass-split"></i> ${n(cell.waiting)} waiting to show in Plex</span>`
            : '';
        return `${head}${bar}${noteHtml}${waiting}${warn}`;
    }

    function bothMarkersOff(lib) {
        const intro = lib.cells && lib.cells.intro;
        const credits = lib.cells && lib.cells.credits;
        return !!(intro && credits && intro.state === 'off' && credits.state === 'off' && intro.reason === credits.reason);
    }

    // Chapter thumbnails are Plex-only, and results saved before the column existed have no cell for it.
    function serverFeatures(server) {
        return FEATURES.filter(function (f) {
            return f !== 'chapters' || (server.libraries || []).some(function (lib) {
                const cell = lib.cells && lib.cells.chapters;
                return cell && cell.state !== 'not_applicable';
            });
        });
    }

    // Intro and credits are switched off together, so one notice spans both columns instead of repeating.
    function rowCells(server, lib, features) {
        const merge = bothMarkersOff(lib);
        return features.map(function (f) {
            if (merge && f === 'credits') return '';
            const span = merge && f === 'intro' ? ' colspan="2"' : '';
            const label = merge && f === 'intro' ? 'Intro &amp; Credits' : FEATURE_LABEL[f];
            return `<td data-label="${label}"${span}><div class="lh-cell">${renderCell(server, lib, f)}</div></td>`;
        }).join('');
    }

    function renderServer(server) {
        const libs = server.libraries || [];
        const files = libs.reduce(function (sum, lib) { return sum + (lib.total || 0); }, 0);
        const chips = (server.access ? `<span class="pill ok lh-chip-ok">${escapeHtml(server.access)}</span>` : '')
            + (server.error ? `<span class="pill bad wrap lh-chip-bad" role="status"><i class="bi bi-exclamation-circle me-1" aria-hidden="true"></i>${escapeHtml(server.error)}</span>` : '');
        const features = serverFeatures(server);
        const head = features.map(function (f) {
            return `<th scope="col"><span class="lh-sw" data-kind="${f}"></span>${FEATURE_LABEL[f]}${tip(HEADER_TIP[f], FEATURE_LABEL[f])}</th>`;
        }).join('');
        const rows = libs.map(function (lib) {
            const counted = features.some(function (f) { return lib.cells && lib.cells[f] && lib.cells[f].state === 'counted'; });
            const fileLine = lib.total > 0
                ? `<div class="lh-sub">${countNoun(lib.total, 'file')}</div>`
                : (counted ? '<div class="lh-sub">No files</div>' : '');
            const cells = rowCells(server, lib, features);
            return `<tr><th scope="row" class="lh-lib"><b>${escapeHtml(lib.name)}</b>${fileLine}</th>${cells}</tr>`;
        }).join('');
        return `<section class="card lh-server" aria-label="${escapeHtml(server.name)}">
            <div class="lh-server-h">
                <img class="lh-logo" src="/static/images/vendors/${escapeHtml(server.type)}.svg" alt="" width="24" height="24">
                <h2>${escapeHtml(server.name)}</h2>
                ${libs.length ? `<span class="lh-meta">${countNoun(files, 'file')} · ${countNoun(libs.length, 'library', 'libraries')}</span>` : ''}
                <div class="lh-server-chips">${chips}</div>
            </div>
            ${libs.length
                ? `<div class="table-responsive"><table class="lh-table"><thead><tr><th scope="col">Library</th>${head}</tr></thead><tbody>${rows}</tbody></table></div>`
                : '<p class="lh-sub p-3 mb-0">Nothing counted for this server yet.</p>'}
        </section>`;
    }

    function renderServers() {
        const list = servers();
        if (!state.data) { setHtml('lhServers', ''); return; }
        if (!list.length && state.data.servers_configured === 0) {
            setHtml('lhServers', `<div class="lh-empty"><h2>No media servers set up yet</h2>
                <p>Add a Plex, Emby or Jellyfin server to see what's done and what's left in each library.</p>
                <a class="btn btn-primary" href="/servers">Set up a server</a></div>`);
        } else if (!list.length) {
            const running = !!state.data.running;
            setHtml('lhServers', `<div class="lh-empty"><h2>Not checked yet</h2>
                <p>Run a check to count what's done and what's left in each library.</p>
                <button type="button" class="btn btn-primary" data-action="check"${running ? ' disabled' : ''}>Check now</button></div>`);
        } else {
            setHtml('lhServers', list.map(renderServer).join(''));
        }
        $('lhFoot').hidden = !list.length;
    }

    function render() {
        renderSide();
        renderProgress();
        announceCheck();
        renderError();
        renderAttention();
        renderLegend();
        renderServers();
    }

    // ---------------------------------------------------------------- polling

    async function refresh() {
        if (state.inFlight) { state.again = true; return; }
        state.inFlight = true;
        clearTimeout(state.timer);
        try {
            state.data = await apiGet('/api/library-health');
            render();
            openPendingFix();
            setHtml('lhPollNote', '');
        } catch (err) {
            console.error('Library Health refresh failed', err);
            setHtml('lhPollNote', '<p class="lh-note mb-0" role="status">Couldn\'t refresh. Retrying.</p>');
        } finally {
            state.inFlight = false;
        }
        if (state.again) { state.again = false; refresh(); return; }
        schedule();
    }

    function schedule() {
        clearTimeout(state.timer);
        if (document.hidden) return;
        const running = !!(state.data && state.data.running);
        state.timer = setTimeout(refresh, running ? POLL_RUNNING_MS : POLL_IDLE_MS);
    }

    // ---------------------------------------------------------------- actions

    async function startCheck() {
        try {
            await apiPost('/api/library-health/check');
        } catch (err) {
            showFailure('start the check', err);
        }
        refresh();
    }

    async function cancelCheck() {
        try {
            await apiPost('/api/library-health/cancel');
        } catch (err) {
            showFailure('cancel the check', err);
        }
        refresh();
    }

    function findServer(id) { return servers().find(function (s) { return s.server_id === id; }); }
    function findLibrary(server, id) { return (server.libraries || []).find(function (l) { return l.library_id === id; }); }

    // False once the dialog a request started in was closed, even if it has been opened again since: its footer now
    // belongs to someone else's choice.
    function sameOpening(dialog, opening) {
        const now = modalOpening(dialog);
        return !!now && !!opening && now.count === opening.count;
    }

    function openFix(serverId) {
        const server = findServer(serverId);
        if (!server) return;
        const rows = notShowingByLibrary(server);
        const total = rows.reduce(function (sum, row) { return sum + row.count; }, 0);
        const one = total === 1;
        $('lhFixTitle').textContent = `Ask Plex to show ${countNoun(total, 'preview')}`;
        $('lhFixBody').innerHTML = `<p>${one ? 'This preview is' : 'These previews are'} already made. Plex shows a preview only after it re-reads the video. This asks Plex to re-read ${one ? 'it' : 'each one'}. No previews are made again. Plex will also start any of its jobs set to "As a scheduled task" (like intro detection or loudness) on ${one ? 'this file' : 'these files'} now. A re-read clears chapter thumbnails, so if those are on, a preview job adds them back afterwards.</p>
            <dl class="lh-kv">${rows.map(function (row) { return `<dt>${escapeHtml(row.name)}</dt><dd>${n(row.count)}</dd>`; }).join('')}</dl>
            <p class="mb-0">${one ? 'It takes a few seconds.' : 'Plex re-reads one video at a time, a few seconds each, so thousands take hours.'} It runs in the background. Cancel it on this page.</p>`;
        const start = $('lhFixStart');
        start.dataset.server = serverId;
        start.disabled = false;
        openModal($('lhFixModal'));
    }

    function openPendingFix() {
        const serverId = state.pendingFix;
        if (!serverId) return;
        state.pendingFix = null;
        const url = new URL(window.location.href);
        url.searchParams.delete('fix');
        window.history.replaceState(null, '', url.pathname + url.search + url.hash);
        const server = findServer(serverId);
        if (server && !state.data.running && notShowingByLibrary(server).length) openFix(serverId);
    }

    async function startReread() {
        const start = $('lhFixStart');
        const dialog = $('lhFixModal');
        const opening = modalOpening(dialog);
        start.disabled = true;
        try {
            await apiPost('/api/library-health/plex-reread', { server_id: start.dataset.server });
            hideModalSafely(dialog, opening);
            showToast('Started', 'Asking Plex to re-read those videos. Progress shows on this page.', 'success');
            refresh();
        } catch (err) {
            if (sameOpening(dialog, opening)) start.disabled = false;
            showFailure('start the re-read', err);
        }
    }

    async function startRedo(button) {
        const serverId = button.dataset.server;
        const libraryId = button.dataset.library;
        const key = redoKey(serverId, libraryId);
        state.redoPosting.add(key);
        renderServers();
        try {
            await apiPost('/api/results-versions/intro_credits/redo', { server_id: serverId, library_id: libraryId });
            showToast('Job started', 'See the Dashboard for progress.', 'success');
            await refresh();
        } catch (err) {
            showFailure('start the redo', err);
        }
        state.redoPosting.delete(key);
        renderServers();
    }

    // ---------------------------------------------------------------- file list

    function splitPath(path) {
        const cut = Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\'));
        return cut < 0 ? { name: path, folder: '' } : { name: path.slice(cut + 1), folder: path.slice(0, cut) };
    }

    function fileRow(file) {
        const parts = splitPath(file.path || '');
        return `<div class="lh-file"><div class="lh-file-text"><span class="lh-file-name" title="${escapeHtml(file.title || parts.name)}">${escapeHtml(parts.name)}</span>
            <span class="lh-file-folder">${escapeHtml(parts.folder)}</span></div>
            <a class="lh-link" href="/inspector?path=${encodeURIComponent(file.path)}" aria-label="Open in the Inspector: ${escapeHtml(parts.name)}">Open in the Inspector →</a></div>`;
    }

    function filesQuery(f, offset, limit, q) {
        const params = new URLSearchParams({
            server_id: f.serverId, library_id: f.libraryId, feature: f.feature, q: q,
            offset: String(offset), limit: String(limit), not_showing: f.notShowing ? '1' : '0',
        });
        return `/api/library-health/files?${params.toString()}`;
    }

    async function loadFiles(append) {
        const f = state.files;
        const seq = ++state.filesSeq;
        const offset = append ? f.shown : 0;
        try {
            const res = await apiGet(filesQuery(f, offset, PAGE_SIZE, f.q));
            if (seq !== state.filesSeq) return;
            f.total = res.total;
            f.shown = offset + res.files.length;
            const html = res.files.map(fileRow).join('');
            if (append) $('lhFilesList').insertAdjacentHTML('beforeend', html);
            else $('lhFilesList').innerHTML = html || '<p class="lh-note mb-0">No files match.</p>';
            $('lhFilesCount').textContent = countNoun(res.total, 'file');
            $('lhFilesMore').hidden = f.shown >= res.total;
        } catch (err) {
            if (seq === state.filesSeq) showFailure('read the file list', err);
        }
    }

    // Chapter jobs always go by file: each file needs its Plex item id, which a library job doesn't carry.
    function jobTarget(f) {
        return f.feature !== 'chapters' && f.todo > state.data.path_job_limit ? 'library' : 'paths';
    }

    function resetFilesFooter() {
        const f = state.files;
        $('lhFilesConfirmText').hidden = true;
        $('lhFilesBack').hidden = true;
        const start = $('lhFilesStart');
        start.disabled = false;
        start.hidden = f.notShowing;
        const target = jobTarget(f) === 'library' ? f.libraryName : (f.todo === 1 ? 'this file' : `these ${countNoun(f.todo, 'file')}`);
        start.textContent = `Start ${JOB_LABEL[f.feature]} job for ${target}`;
        f.confirming = false;
    }

    function openFiles(button) {
        const server = findServer(button.dataset.server);
        const lib = server && findLibrary(server, button.dataset.library);
        if (!lib) return;
        const feature = button.dataset.feature;
        const notShowing = button.dataset.notShowing === '1';
        clearTimeout(state.filterTimer);
        const cell = lib.cells[feature];
        state.files = {
            serverId: server.server_id, libraryId: lib.library_id, libraryName: lib.name, feature: feature,
            notShowing: notShowing, todo: cell.todo, q: '', shown: 0, total: 0, confirming: false,
        };
        $('lhFilesTitle').textContent = `${lib.name} · ${FEATURE_LABEL[feature]}`;
        $('lhFilesCount').textContent = countNoun(notShowing ? cell.not_showing : cell.todo, 'file');
        $('lhFilesQuery').value = '';
        $('lhFilesList').innerHTML = '';
        $('lhFilesMore').hidden = true;
        $('lhFilesNote').textContent = notShowing
            ? 'Plex is not showing these previews yet. Use Review & fix on the page to ask Plex to re-read them.'
            : 'The list comes from the last check. The job skips files that are already done.';
        resetFilesFooter();
        openModal($('lhFilesModal'));
        loadFiles(false);
    }

    function askConfirm() {
        const f = state.files;
        const what = jobTarget(f) === 'library' ? f.libraryName : `${countNoun(f.todo, 'file')} in ${f.libraryName}`;
        const markers = f.feature === 'intro' || f.feature === 'credits';
        $('lhFilesConfirmText').textContent = markers
            ? `Start an Intro & Credits job for ${what}?`
            : `Start a ${JOB_LABEL[f.feature]} job for ${what}?`;
        $('lhFilesConfirmText').hidden = false;
        $('lhFilesBack').hidden = false;
        $('lhFilesStart').textContent = 'Start';
        f.confirming = true;
    }

    async function allPaths(f) {
        const paths = [];
        let total = Infinity;
        while (paths.length < total) {
            const res = await apiGet(filesQuery(f, paths.length, PATH_PAGE_SIZE, ''));
            total = res.total;
            if (!res.files.length) break;
            res.files.forEach(function (file) { paths.push(file.path); });
        }
        return paths;
    }

    async function startJob() {
        const f = state.files;
        const start = $('lhFilesStart');
        const dialog = $('lhFilesModal');
        const opening = modalOpening(dialog);
        start.disabled = true;
        try {
            if (f.feature === 'chapters') {
                await apiPost('/api/library-health/chapters-job', { server_id: f.serverId, library_id: f.libraryId });
                hideModalSafely(dialog, opening);
                showToast('Job started', 'See the Dashboard for progress.', 'success');
                return;
            }
            const libraries = [{ server_id: f.serverId, library_id: f.libraryId }];
            const byLibrary = jobTarget(f) === 'library';
            const paths = byLibrary ? [] : await allPaths(f);
            // An empty file_paths list means "every enabled library" to the job endpoints, so never send one.
            if (!byLibrary && !paths.length) {
                if (sameOpening(dialog, opening)) resetFilesFooter();
                showToast('Nothing to start', 'Nothing left to do. Run Check again to refresh.', 'warning');
                refresh();
                return;
            }
            let url;
            let body;
            if (f.feature === 'previews') {
                url = byLibrary ? '/api/jobs' : '/api/jobs/manual';
                body = byLibrary ? { libraries: libraries } : { file_paths: paths, server_id: f.serverId };
            } else {
                url = f.feature === 'loudness' ? '/api/loudness/jobs'
                    : f.feature === 'voice' ? '/api/voice/jobs' : '/api/markers/jobs';
                body = byLibrary ? { libraries: libraries } : { file_paths: paths };
            }
            await apiPost(url, body);
            hideModalSafely(dialog, opening);
            showToast('Job started', 'See the Dashboard for progress.', 'success');
        } catch (err) {
            if (sameOpening(dialog, opening)) start.disabled = false;
            showFailure('start the job', err);
        }
    }

    // ---------------------------------------------------------------- wiring

    function onClick(event) {
        const button = event.target.closest('[data-action]');
        if (!button || button.disabled) return;
        const action = button.dataset.action;
        if (action === 'check') startCheck();
        else if (action === 'cancel') cancelCheck();
        else if (action === 'fix') openFix(button.dataset.server);
        else if (action === 'files') openFiles(button);
        else if (action === 'redo') startRedo(button);
    }

    function init() {
        $('lhApp').addEventListener('click', onClick);
        $('lhFixStart').addEventListener('click', startReread);
        $('lhFilesMore').addEventListener('click', function () { loadFiles(true); });
        $('lhFilesBack').addEventListener('click', resetFilesFooter);
        $('lhFilesStart').addEventListener('click', function () {
            if (state.files.confirming) startJob();
            else askConfirm();
        });
        $('lhFilesModal').addEventListener('hidden.bs.modal', function () { clearTimeout(state.filterTimer); });
        $('lhFilesQuery').addEventListener('input', function (event) {
            clearTimeout(state.filterTimer);
            const value = event.target.value.trim();
            state.filterTimer = setTimeout(function () {
                if (!state.files) return;
                state.files.q = value;
                loadFiles(false);
            }, FILTER_DEBOUNCE_MS);
        });
        document.addEventListener('visibilitychange', function () {
            if (document.hidden) clearTimeout(state.timer);
            else refresh();
        });
        refresh();
    }

    init();
})();
