// =========================================================================
// Inspector: one page for a file's preview frames and its intro & credits (the approved design, boards 1-6).
//
// Search: GET /api/media/search (every enabled server, merged), then POST /api/inspector/status for each row's
// preview and Intro & Credits state, and POST /api/inspector/show for a show's seasons and episodes. A path starting
// with "/" opens that file. Choosing a file folds the results away and sets ?path= so the page can be linked.
//
// A file: GET /api/inspector/file (where each server keeps its preview, what it holds, a job working on the file,
// other versions) and GET /api/markers/item (what was decided, the evidence, what each server shows). The Timeline is
// one strip of every preview frame (GET /api/bif/frame, /api/bif/trickplay/frame), drawn only near the viewport, with
// a row per server underneath on the same scale. Adjust reads exact frames one second apart from the video
// (GET /api/inspector/frames). Saving is POST /api/markers/item/markers (save = lock = publish to every
// owner); "Back to automatic" is DELETE on the same route. Regenerate preview is POST /api/jobs/manual, Re-detect
// POST /api/markers/item/redetect. A job on the /jobs socket that works on the open file shows as a live banner, and
// the file is read again when it ends.
//
// Every piece of text goes in through textContent. base.html loads app.js (the shared helpers and job kinds),
// Bootstrap and Socket.IO before this file.
// =========================================================================
(function () {
    'use strict';

    const END_OF_FILE_MS = 2000;
    // markers.decide's INTRO_END_TOLERANCE_MS and CREDITS_START_TOLERANCE_MS.
    const INTRO_END_TOLERANCE_MS = 5000;
    const CREDITS_START_TOLERANCE_MS = 10000;
    const TYPES = ['intro', 'credits', 'recap', 'preview'];
    const START_TYPES = ['intro', 'recap'];
    const TO_END_TYPES = ['credits', 'preview'];
    const TYPE_LABELS = { intro: 'Intro', credits: 'Credits', recap: 'Recap', preview: 'Preview' };
    const TYPE_WORDS = { intro: 'intro', credits: 'credits', recap: 'recap', preview: 'preview' };
    const TYPE_PLURALS = { intro: 'intros', credits: 'credits', recap: 'recaps', preview: 'previews' };
    const TYPE_NOUNS = { intro: 'an intro', credits: 'credits', recap: 'a recap', preview: 'a preview' };
    const VENDOR_TILES = { plex: 'P', jellyfin: 'J', emby: 'E' };
    const VENDOR_NAMES = { plex: 'Plex', jellyfin: 'Jellyfin', emby: 'Emby' };
    // Each source's name and what it is, in the words of the "How it was decided" card. The third entry is how a
    // sentence names it, where lower-casing the name after "the" wouldn't read.
    const SOURCES = {
        season_audio: ['Season audio', 'The theme music heard across the season'],
        season_audio_previous: ['Previous season audio', 'The theme music of the season before'],
        chapters: ['Chapters', 'Chapter names inside the file'],
        credits_text: ['Credit text', 'On-screen credits read from the video'],
        theintrodb: ['TheIntroDB', 'Online database of intros and credits'],
        introdb: ['IntroDB', 'Online database of intros'],
        skipdb: ['SkipDB', 'Online database of intros and credits'],
        server_markers: ['Server markers', 'Markers a server made itself'],
        server_markers_imported: ['Imported markers', 'Markers a server plugin copied from an online database'],
        user: ['Your times', 'Times you set by hand', 'your times'],
        // Not a source that answers: a marker kept from the file this one replaced (markers.carry_over).
        carried_over: ['Replaced file', 'Markers kept from the file this one replaced', 'the file it replaced'],
    };
    const SOURCE_ORDER = ['season_audio', 'season_audio_previous', 'chapters', 'credits_text', 'theintrodb', 'introdb',
        'skipdb', 'server_markers', 'server_markers_imported', 'user'];
    const SEARCH_DEBOUNCE_MS = 300;
    // Job events close together (one job ending as another starts) read the file once, not once each.
    const RELOAD_AFTER_JOB_MS = 500;
    const STATUS_BATCH = 5;
    const EXACT_COUNT = 7;
    const ADJUST_COUNT = 8;
    const ADJUST_BEFORE = 3;
    const ADD_HEAD_MS = 30000;
    const ADD_TAIL_MS = 60000;
    // A new credits section starts this long after the last one ends and runs this long. MAX_CREDITS_SECTIONS is the
    // server's cap (markers.models.MAX_CREDITS_SPANS): change both together.
    const NEW_SECTION_GAP_MS = 10000;
    const NEW_SECTION_MS = 30000;
    const MAX_CREDITS_SECTIONS = 8;
    const ATTENTION_PLANS = ['unknown', 'will_add', 'will_replace', 'will_remove'];

    // Timeline geometry, in pixels: a tile every PITCH, lanes under the frames on the same scale.
    const PITCH = 152;
    const TILE_W = 144;
    const LANE_TOP = 118;
    const LANE_PITCH = 24;
    const LANE_H = 18;
    const STRIP_BARE_H = 106;
    const STEP_FRAMES = 10;
    // A file with no preview still gets a strip (its tiles say "No preview"), one place every this long.
    const NO_PREVIEW_STEP_MS = 10000;
    // Tiles are kept this many viewport widths past each side; images load once the strip stops for this long.
    const WINDOW_EXTRA = 0.75;
    const IMAGE_SETTLE_MS = 120;
    const GLIDE_SCREENS = 3;
    // Two edges closer than this are one line on the strip: a server's own marker that matches ours isn't drawn twice.
    const SAME_EDGE_MS = 2000;

    const TIPS = {
        regenerate: 'Rebuilds this file\'s preview on every server that has it and replaces the one there now. Runs as a Dashboard job.',
        redetect: 'Looks this file up again and asks every source afresh. Runs as a Dashboard job.',
        adjust: 'Move the intro and credits one second at a time on the video\'s frames. Saving sends them to your servers and keeps them.',
        lock: 'Keep these times exactly as they are. Later checks won\'t change them, and your servers get them now.',
        unlockHeader: 'Let later checks set these times again. Your servers keep what they show until the next Intro & Credits job.',
        scope: 'Click an episode to open it.',
        publish: 'Sends decided episodes to every server that doesn\'t show them yet and checks the rest again. Runs as a Dashboard job.',
        versions: 'The server keeps these files under one item. Each has its own preview. Plex shows one set of markers for all of them.',
    };

    const state = {
        servers: [],
        query: '',
        searchSeq: 0,
        results: [],
        statuses: {},
        openShow: -1,
        showSeasons: {},
        showSeason: {},
        path: '',
        titleHint: '',
        bifOnly: '',
        file: null,
        item: null,
        itemError: '',
        loadSeq: 0,
        adjust: null,
        // What screen readers have been told: the job's id, and whether the file being opened is still to be named.
        announcedJob: null,
        announceFile: false,
        confirmUnlock: false,
        confirmLock: false,
        locking: false,
        scope: 'episode',
        season: null,
        seasonError: '',
        seasonSeq: 0,
        // The action in flight on the open file, and the season publish: an object of its own for each, so a finished
        // one clears only itself (the same file can be left and opened again meanwhile).
        publishing: null,
        busy: null,
        job: null,
    };
    const exactCache = new Map();
    const exactDone = new Map();
    let timeline = null;
    let big = null;
    let jobsSocket = null;
    let searchTimer = null;
    let reloadTimer = null;
    let resizeTimer = null;

    const $ = function (id) { return document.getElementById(id); };

    // ---------------------------------------------------------------- helpers

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = text;
        return node;
    }

    function cardTitle(className, text, iconName) {
        const node = el('div', className);
        node.append(icon(iconName), document.createTextNode(text));
        return node;
    }

    function icon(name) {
        const i = el('i', 'bi bi-' + name);
        i.setAttribute('aria-hidden', 'true');
        return i;
    }

    function button(text, className, onClick) {
        const b = el('button', className || 'btn insp-btn', text);
        b.type = 'button';
        if (onClick) b.addEventListener('click', onClick);
        return b;
    }

    function iconButton(iconName, text, className, onClick) {
        const b = button('', className, onClick);
        b.append(icon(iconName), document.createTextNode(text));
        return b;
    }

    // `detailHtml` (authored literal HTML, never file or server data) makes a click open it in the info modal;
    // app.js's _applyInfoIconAffordance then adds "Click for more." and the pointer, as for every other ⓘ.
    function infoIcon(title, detailHtml) {
        const b = el('button', 'info-icon ms-1');
        b.type = 'button';
        b.tabIndex = 0;
        b.setAttribute('data-bs-toggle', 'tooltip');
        b.setAttribute('data-bs-placement', 'top');
        b.title = title;
        b.setAttribute('aria-label', title);
        b.appendChild(el('i', 'bi bi-info-circle'));
        if (detailHtml) b._explanationHtml = detailHtml;
        if (typeof window._applyInfoIconAffordance === 'function') window._applyInfoIconAffordance(b);
        return b;
    }

    function withInfo(node, tip) {
        const wrap = el('span', 'd-inline-flex align-items-center');
        wrap.append(node, infoIcon(tip));
        return wrap;
    }

    function dot(kind) {
        const d = el('span', 'insp-dot is-' + kind);
        d.setAttribute('aria-hidden', 'true');
        return d;
    }

    function clock(ms) {
        const total = Math.max(0, Math.round(ms / 1000));
        const h = Math.floor(total / 3600);
        const m = Math.floor((total % 3600) / 60);
        const s = String(total % 60).padStart(2, '0');
        return h ? `${h}:${String(m).padStart(2, '0')}:${s}` : `${m}:${s}`;
    }

    function seconds(ms) {
        const s = ms / 1000;
        return Number.isInteger(s) ? `${s} s` : `${s.toFixed(1)} s`;
    }

    function parseClock(text) {
        const match = /^(\d{1,3})(?::(\d{1,2}))?(?::(\d{1,2}))?$/.exec(String(text || '').trim());
        if (!match) return null;
        const parts = [match[1], match[2], match[3]].filter(function (p) { return p !== undefined; }).map(Number);
        if (parts.slice(1).some(function (n) { return n > 59; })) return null;
        return parts.reduce(function (total, n) { return total * 60 + n; }, 0) * 1000;
    }

    function bytes(n) {
        if (!n && n !== 0) return '';
        if (n < 1024) return `${n} B`;
        if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
        return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    }

    function day(iso) {
        if (!iso) return '';
        const d = new Date(iso);
        if (Number.isNaN(d.getTime())) return '';
        return d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
    }

    function when(iso) {
        const date = day(iso);
        if (!date) return '';
        const time = new Date(iso).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
        return `${date}, ${time}`;
    }

    function joinWith(items, word) {
        if (items.length <= 1) return items.join('');
        return `${items.slice(0, -1).join(', ')} ${word} ${items[items.length - 1]}`;
    }

    function capitalise(text) {
        return text ? text.charAt(0).toUpperCase() + text.slice(1) : text;
    }

    function serverName(server) {
        return server.server_name || VENDOR_NAMES[String(server.server_type || '').toLowerCase()] || 'Server';
    }

    function segmentEnd(seg, duration) {
        return seg.end_ms === null || seg.end_ms === undefined ? duration : seg.end_ms;
    }

    function toEnd(seg, duration) {
        if (seg.end_ms === null || seg.end_ms === undefined) return true;
        return !!duration && seg.end_ms >= duration - END_OF_FILE_MS;
    }

    function rangeText(seg, duration) {
        return toEnd(seg, duration) ? `${clock(seg.start_ms)} → end` : `${clock(seg.start_ms)}-${clock(segmentEnd(seg, duration))}`;
    }

    function pct(ms, duration) {
        return Math.max(0, Math.min(100, (ms / duration) * 100));
    }

    function clamp(n, lo, hi) {
        return Math.max(lo, Math.min(hi, n));
    }

    // Intro and recap are drawn blue, credits and preview amber.
    function tone(type) {
        return START_TYPES.indexOf(type) !== -1 ? 'intro' : 'credits';
    }

    async function getJson(url) {
        const resp = await fetch(url);
        if (resp.status === 401) {
            window.location.href = '/login';
            throw new Error('Authentication required');
        }
        const data = await resp.json().catch(function () { return {}; });
        return { ok: resp.ok, status: resp.status, data: data };
    }

    async function sendJson(method, url, body) {
        const resp = await fetch(url, {
            method: method,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body || {}),
        });
        if (resp.status === 401) {
            window.location.href = '/login';
            throw new Error('Authentication required');
        }
        const data = await resp.json().catch(function () { return {}; });
        if (!resp.ok) throw new Error((data && data.error) || `HTTP ${resp.status}`);
        return data;
    }

    function toast(title, message, kind) {
        if (typeof showToast === 'function') showToast(title, message, kind || 'info');
    }

    function tooltips(root) {
        if (typeof window._initBootstrapTooltips === 'function') window._initBootstrapTooltips(root);
    }

    function untooltip(root) {
        if (typeof window._disposeBootstrapTooltips === 'function') window._disposeBootstrapTooltips(root);
    }

    // ------------------------------------------------------------------ focus

    const FOCUSABLE = 'a[href], button, input, select, [tabindex]';
    // The parts of the page that name what a control without an id belongs to.
    const FOCUS_PARTS = '[data-index], [data-show], [data-path], [data-edge], [data-section], [data-adjust], [data-suggest], [data-add], [data-jump], [data-server-id], [data-source], [data-tile]';

    // What a control is, whichever redraw made it: its id, else its tag and name within the nearest such part. A
    // control that is such a part itself (a result row) is named by that alone, since its words change.
    function focusKey(node) {
        if (node.id) return node.id;
        const part = node.closest(FOCUS_PARTS);
        const name = node.getAttribute('aria-label') || (part === node ? '' : node.textContent);
        return JSON.stringify([part ? Object.assign({}, part.dataset) : null, node.tagName, name]);
    }

    // Runs a redraw that replaces what is inside ``root`` and puts the focus back on the same control.
    function keepingFocus(root, redraw) {
        const held = document.activeElement;
        if (!held || held === root || !root.contains(held)) {
            redraw();
            return;
        }
        const key = focusKey(held);
        const same = function () {
            return Array.from(root.querySelectorAll(FOCUSABLE)).filter(function (n) { return focusKey(n) === key; });
        };
        const at = same().indexOf(held);
        redraw();
        const again = same()[at];
        if (again) again.focus({ preventScroll: true });
    }

    // ----------------------------------------------------------------- search

    async function loadServers() {
        try {
            const res = await getJson('/api/servers');
            state.servers = ((res.data && res.data.servers) || []).filter(function (s) { return s.enabled !== false; });
        } catch (e) {
            state.servers = [];
        }
        const scope = $('inspScope');
        state.servers.forEach(function (s) {
            const opt = el('option', '', s.name || VENDOR_NAMES[s.type] || s.id);
            opt.value = s.id;
            scope.appendChild(opt);
        });
    }

    function queryChanged() {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(runSearch, SEARCH_DEBOUNCE_MS);
    }

    function resultsBox() {
        return $('inspResults');
    }

    // The results and the file view repaint too often to be live regions: screen readers hear these instead.
    function announce(text) {
        $('inspStatus').textContent = text;
    }

    function showMessage(text, className) {
        const box = resultsBox();
        box.hidden = false;
        box.replaceChildren(el('div', 'insp-row ' + (className || 'insp-state-muted'), text));
    }

    async function runSearch() {
        const query = $('inspQuery').value.trim();
        state.query = query;
        const seq = ++state.searchSeq;
        if (query.startsWith('/')) {
            renderPathRow(query);
            return;
        }
        if (query.length < 2) {
            resultsBox().hidden = true;
            resultsBox().replaceChildren();
            return;
        }
        showMessage('Searching…');
        const params = new URLSearchParams({ q: query });
        if ($('inspScope').value) params.set('server_id', $('inspScope').value);
        let res;
        try {
            res = await getJson('/api/media/search?' + params.toString());
        } catch (e) {
            if (seq !== state.searchSeq) return;
            showMessage(`Couldn't search: ${e.message}`, 'text-danger');
            announce(`Couldn't search: ${e.message}`);
            return;
        }
        if (seq !== state.searchSeq) return;
        if (!res.ok) {
            const reason = (res.data && res.data.error) || `Search failed (HTTP ${res.status})`;
            showMessage(reason, 'text-danger');
            announce(reason);
            return;
        }
        state.results = (res.data.results || []).filter(function (r) { return (r.paths || []).length; });
        state.statuses = {};
        state.openShow = -1;
        // Seasons are kept by result row, so they belong to the results they were read for.
        state.showSeasons = {};
        state.showSeason = {};
        renderResults();
        announce(state.results.length ? countNoun(state.results.length, 'result') : `Nothing found for “${state.query}”.`);
        fetchStatuses(seq);
    }

    const RESULT_ICONS = { show: 'tv', file: 'file-earmark-play', clip: 'camera-video' };

    function resultIcon(kind) {
        const tile = el('div', 'insp-row-ico');
        tile.appendChild(icon(RESULT_ICONS[kind] || 'film'));
        return tile;
    }

    function renderPathRow(path) {
        const box = resultsBox();
        box.hidden = false;
        const row = el('button', 'insp-row');
        row.type = 'button';
        row.dataset.path = path;
        const cell = el('div');
        cell.append(el('div', 'insp-row-title', 'Open this file'), el('div', 'insp-row-meta insp-mono text-break', path));
        row.append(resultIcon('file'), cell, el('div'), el('div'), el('i', 'bi bi-chevron-right'));
        row.addEventListener('click', function () { openFile(path, {}); });
        box.replaceChildren(row);
    }

    function titleWithYear(r) {
        const title = r.title || '';
        if (r.year && title.indexOf(`(${r.year})`) === -1 && r.kind !== 'episode') return `${title} (${r.year})`;
        return title;
    }

    function serverNames(r) {
        return (r.servers || []).map(function (s) { return s.name || VENDOR_NAMES[s.type] || s.id; });
    }

    function kindWord(kind) {
        return { episode: 'Episode', clip: 'Video' }[kind] || 'Film';
    }

    function metaLine(r, status) {
        const parts = [];
        if (r.kind === 'show') {
            parts.push('TV show');
            if (r.child_count) parts.push(countNoun(r.child_count, 'episode'));
        } else {
            parts.push(kindWord(r.kind));
            // Phones reuse names like IMG_0001, so the folder says which clip this is.
            if (r.kind === 'clip') parts.push(r.paths[0].split('/').slice(-2)[0]);
            if (status && status.quality) parts.push(status.quality);
        }
        const names = status && status.servers && status.servers.length ? status.servers : serverNames(r);
        if (names.length) parts.push(names.join(', '));
        return parts.join(' · ');
    }

    function previewText(status) {
        if (!status) return ['…', 'insp-state-muted'];
        if (status.error) return ['Couldn\'t check', 'insp-state-muted'];
        if (!status.in_library) return ['Not in a library', 'insp-state-muted'];
        const p = status.preview || {};
        if (p.state === 'ready') return [p.frames ? `Ready · ${Number(p.frames).toLocaleString()} frames` : 'Ready', ''];
        if (p.state === 'missing') return ['Missing', 'insp-state-muted'];
        return ['Couldn\'t check', 'insp-state-muted'];
    }

    function markersText(status) {
        if (!status) return ['…', 'insp-state-muted'];
        if (status.error || !status.in_library || !status.markers) return ['—', 'insp-state-muted'];
        const m = status.markers;
        if (m.state === 'not_checked' || m.state === 'none') return [m.label, 'insp-state-muted'];
        return [m.label, ''];
    }

    function renderResults() {
        keepingFocus(resultsBox(), drawResults);
    }

    function drawResults() {
        const box = resultsBox();
        untooltip(box);
        box.hidden = false;
        if (!state.results.length) {
            box.replaceChildren(el('div', 'insp-row insp-state-muted', `Nothing found for “${state.query}”.`));
            return;
        }
        const head = el('div', 'insp-row insp-row-head');
        head.append(el('div'), el('div', '', 'Title'), el('div', 'insp-cell-preview', 'Preview'), el('div', 'insp-cell-markers', 'Intro & Credits'), el('div'));
        const nodes = [head];
        state.results.forEach(function (r, index) {
            const row = el('button', 'insp-row' + (state.openShow === index ? ' is-open' : ''));
            row.type = 'button';
            row.dataset.index = String(index);
            row.dataset.kind = r.kind;
            const status = r.kind === 'show' ? null : state.statuses[r.paths[0]];
            const titleCell = el('div');
            titleCell.style.minWidth = '0';
            titleCell.append(el('div', 'insp-row-title', titleWithYear(r)), el('div', 'insp-row-meta', metaLine(r, status)));
            let previewCell;
            let markers;
            if (r.kind === 'show') {
                previewCell = ['', ''];
                markers = [state.openShow === index ? 'Pick an episode below' : 'Pick an episode', 'insp-state-muted'];
            } else {
                previewCell = previewText(status);
                markers = markersText(status);
            }
            row.append(
                resultIcon(r.kind),
                titleCell,
                el('div', 'insp-cell-preview ' + previewCell[1], previewCell[0]),
                el('div', 'insp-cell-markers ' + markers[1], markers[0]),
                el('i', 'bi ' + (r.kind === 'show' && state.openShow === index ? 'bi-chevron-down' : 'bi-chevron-right'))
            );
            row.addEventListener('click', function () { chooseResult(index); });
            nodes.push(row);
            if (r.kind === 'show' && state.openShow === index) nodes.push(renderShowPanel(r, index));
        });
        box.replaceChildren.apply(box, nodes);
        tooltips(box);
    }

    async function fetchStatuses(seq) {
        const paths = state.results.filter(function (r) { return r.kind !== 'show'; }).map(function (r) { return r.paths[0]; });
        const batches = [];
        for (let i = 0; i < paths.length; i += STATUS_BATCH) batches.push(paths.slice(i, i + STATUS_BATCH));
        await Promise.all(batches.map(async function (batch) {
            try {
                const data = await sendJson('POST', '/api/inspector/status', { paths: batch });
                if (seq !== state.searchSeq) return;
                Object.assign(state.statuses, data.items || {});
            } catch (e) {
                if (seq !== state.searchSeq) return;
                batch.forEach(function (p) { state.statuses[p] = { in_library: true, error: e.message }; });
            }
            renderResults();
        }));
    }

    function chooseResult(index) {
        const r = state.results[index];
        if (!r) return;
        if (r.kind === 'show') {
            state.openShow = state.openShow === index ? -1 : index;
            renderResults();
            if (state.openShow === index && !state.showSeasons[index]) loadShow(index);
            return;
        }
        openFile(r.paths[0], { title: titleWithYear(r) });
    }

    async function loadShow(index) {
        const results = state.results;
        const seq = state.searchSeq;
        state.showSeasons[index] = { loading: true };
        let answer;
        try {
            const data = await sendJson('POST', '/api/inspector/show', { paths: results[index].paths.slice(0, 10) });
            answer = { seasons: data.seasons || [] };
        } catch (e) {
            answer = { error: e.message };
        }
        // Another search's results have replaced the row this was read for.
        if (state.results !== results) return;
        state.showSeasons[index] = answer;
        const first = (answer.seasons || [])[0];
        state.showSeason[index] = first ? first.season : null;
        if (seq === state.searchSeq && state.openShow === index) renderResults();
    }

    function renderShowPanel(r, index) {
        const panel = el('div', 'insp-show');
        panel.dataset.show = String(index);
        const data = state.showSeasons[index];
        if (!data || data.loading) {
            panel.appendChild(el('div', 'insp-state-muted small', 'Reading the show\'s folders…'));
            return panel;
        }
        if (data.error) {
            panel.appendChild(el('div', 'text-danger small', `Couldn't read this show's episodes: ${data.error}`));
            return panel;
        }
        if (!data.seasons.length) {
            panel.appendChild(el('div', 'insp-state-muted small', 'No episodes found in this show\'s folders.'));
            return panel;
        }
        const seasons = el('div', 'insp-seasons');
        seasons.setAttribute('role', 'group');
        seasons.setAttribute('aria-label', 'Seasons');
        data.seasons.forEach(function (season) {
            const active = season.season === state.showSeason[index];
            const b = button(season.label, 'btn insp-btn' + (active ? ' active' : ''), function () {
                state.showSeason[index] = season.season;
                renderResults();
            });
            b.setAttribute('aria-pressed', active ? 'true' : 'false');
            seasons.appendChild(b);
        });
        panel.appendChild(seasons);
        const season = data.seasons.find(function (s) { return s.season === state.showSeason[index]; }) || data.seasons[0];
        const grid = el('div', 'insp-episodes');
        season.episodes.forEach(function (ep) {
            const card = el('button', 'insp-episode');
            card.type = 'button';
            card.dataset.path = ep.path;
            const stateText = (ep.markers && ep.markers.label) || '';
            card.append(el('div', 'insp-episode-code', ep.code), el('div', 'insp-episode-state', stateText));
            card.addEventListener('click', function () {
                const code = ep.episode !== null && ep.episode !== undefined && season.season !== null
                    ? `S${String(season.season).padStart(2, '0')}E${String(ep.episode).padStart(2, '0')}` : ep.code;
                openFile(ep.path, { title: `${titleWithYear(r)} · ${code}` });
            });
            grid.appendChild(card);
        });
        panel.appendChild(grid);
        return panel;
    }

    // ------------------------------------------------------------- navigation

    function setUrl(params, replace) {
        const url = window.location.pathname + (params ? '?' + params.toString() : '');
        if (replace) window.history.replaceState(null, '', url);
        else window.history.pushState(null, '', url);
    }

    function fold(folded) {
        $('inspSearch').hidden = folded;
        $('inspFolded').hidden = !folded;
        $('inspSectionNav').hidden = !folded;
        $('inspFile').hidden = !folded;
        $('inspShowResultsText').textContent = state.query && !state.query.startsWith('/')
            ? `Results for “${state.query}”` : 'New search';
    }

    function syncSectionNav() {
        const nav = $('inspSectionNav');
        let available = 0;
        nav.querySelectorAll('a[href^="#"]').forEach(function (link) {
            const target = document.querySelector(link.getAttribute('href'));
            link.hidden = !target;
            if (target) available += 1;
        });
        nav.hidden = !available || !$('inspSearch').hidden;
    }

    const RECENT_KEY = 'inspector.recent';
    const RECENT_MAX = 5;

    function readRecent() {
        try {
            const list = JSON.parse(window.localStorage.getItem(RECENT_KEY) || '[]');
            return Array.isArray(list) ? list.filter(function (r) { return r && typeof r.path === 'string'; }) : [];
        } catch (e) {
            return [];
        }
    }

    function rememberRecent(path, title) {
        const list = readRecent().filter(function (r) { return r.path !== path; });
        list.unshift({ path: path, title: title || path.split('/').pop() });
        try {
            window.localStorage.setItem(RECENT_KEY, JSON.stringify(list.slice(0, RECENT_MAX)));
        } catch (e) {
            // Private browsing or a full quota: the list is a convenience, so losing it is harmless.
        }
    }

    function renderRecent() {
        const list = readRecent();
        $('inspRecent').hidden = !list.length;
        $('inspRecentList').replaceChildren.apply($('inspRecentList'), list.map(function (r) {
            const row = el('button', 'insp-recent-row');
            row.type = 'button';
            row.title = r.path;
            row.append(icon('clock-history'), el('span', 'insp-recent-name', r.title));
            row.addEventListener('click', function () { openFile(r.path, { title: r.title }); });
            return row;
        }));
    }

    function showSearch(push) {
        closeBig();
        state.path = '';
        state.bifOnly = '';
        state.file = null;
        state.item = null;
        state.adjust = null;
        fold(false);
        renderRecent();
        if (push) setUrl(null, false);
        $('inspQuery').focus();
    }

    function resetFileState() {
        closeBig();
        state.file = null;
        state.item = null;
        state.itemError = '';
        state.adjust = null;
        state.confirmUnlock = false;
        state.confirmLock = false;
        state.locking = false;
        state.season = null;
        state.seasonError = '';
        state.job = null;
        state.announcedJob = null;
        state.announceFile = true;
        state.busy = null;
        state.publishing = null;
        timeline = null;
        dropWaitingFrames();
        exactCache.clear();
        exactDone.clear();
    }

    function openFile(path, options) {
        const opts = options || {};
        resetFileState();
        state.path = path;
        state.bifOnly = '';
        state.titleHint = opts.title || '';
        state.scope = opts.scope === 'season' ? 'season' : 'episode';
        fold(true);
        announce('Reading this file');
        if (!opts.fromHistory) setUrl(fileParams(), !!opts.replace);
        watchJobs();
        loadFile();
        if (state.scope === 'season') loadSeason();
    }

    function fileParams() {
        const params = new URLSearchParams({ path: state.path });
        if (state.scope === 'season') params.set('view', 'season');
        return params;
    }

    async function loadFile() {
        const seq = ++state.loadSeq;
        const path = state.path;
        render();
        const q = 'path=' + encodeURIComponent(path);
        const [fileRes, itemRes] = await Promise.all([
            getJson('/api/inspector/file?' + q).catch(function (e) { return { ok: false, status: 0, data: { error: e.message } }; }),
            getJson('/api/markers/item?' + q).catch(function (e) { return { ok: false, status: 0, data: { error: e.message } }; }),
        ]);
        if (seq !== state.loadSeq) return;
        if (fileRes.ok) {
            state.file = fileRes.data;
            state.job = fileRes.data.job || null;
            if (fileRes.data.exists !== false && fileRes.data.in_library) rememberRecent(path, state.titleHint || fileRes.data.title);
        } else {
            state.file = { error: (fileRes.data && fileRes.data.error) || `HTTP ${fileRes.status}`, canonical_path: path };
        }
        if (itemRes.ok) {
            state.item = itemRes.data;
            state.itemError = '';
        } else {
            state.item = null;
            state.itemError = (itemRes.data && itemRes.data.error) || `HTTP ${itemRes.status}`;
        }
        render();
        announceFile();
    }

    // Once per opening: a re-read after a job says nothing.
    function announceFile() {
        if (!state.announceFile) return;
        state.announceFile = false;
        const file = state.file || {};
        const name = file.error || state.titleHint || file.title || (state.path || state.bifOnly).split('/').pop();
        announce(state.job ? `${name}. ${jobSentence(state.job)}` : name);
    }

    async function openBif(path, options) {
        resetFileState();
        state.path = '';
        state.bifOnly = path;
        fold(true);
        announce('Reading this file');
        if (!(options && options.fromHistory)) setUrl(new URLSearchParams({ bif: path }), !!(options && options.replace));
        const seq = ++state.loadSeq;
        render();
        const res = await getJson('/api/bif/info?path=' + encodeURIComponent(path)).catch(function (e) {
            return { ok: false, data: { error: e.message } };
        });
        if (seq !== state.loadSeq) return;
        if (!res.ok) {
            state.file = { error: (res.data && res.data.error) || 'Couldn\'t read this preview file', canonical_path: path };
        } else {
            const d = res.data;
            state.file = {
                bif_only: true,
                canonical_path: path,
                exists: true,
                in_library: true,
                title: path.split('/').pop(),
                kind: 'movie',
                duration_ms: d.frame_count * d.frame_interval_ms || null,
                previews: [],
                versions: [],
                job: null,
                preview: {
                    kind: 'bif', path: d.path, exists: true, frame_count: d.frame_count,
                    interval_ms: d.frame_interval_ms, file_size: d.file_size, created_at: d.created_at,
                },
            };
        }
        render();
        announceFile();
    }

    // ------------------------------------------------------------------ model

    function duration() {
        const f = state.file || {};
        if (f.duration_ms) return f.duration_ms;
        if (state.item && state.item.duration_ms) return state.item.duration_ms;
        const fromServer = ((state.item && state.item.servers) || []).map(function (s) { return s.duration_ms; }).filter(Boolean);
        return fromServer.length ? fromServer[0] : 0;
    }

    function preview() {
        return (state.file && state.file.preview) || null;
    }

    function interval() {
        const p = preview();
        return p ? (p.interval_ms || (duration() && p.frame_count ? Math.round(duration() / p.frame_count) : 0)) : 0;
    }

    function stripStep() {
        return interval() || NO_PREVIEW_STEP_MS;
    }

    // A preview whose file length isn't known has no times (e.g. Jellyfin trickplay with no stated interval on a file
    // no server gave a length for): its frames are still shown, by number.
    function lengthUnknown() {
        const p = preview();
        return !duration() && !!(p && p.frame_count);
    }

    function frameLabel(index) {
        return lengthUnknown() ? `Frame ${(index + 1).toLocaleString()}` : clock(index * stripStep());
    }

    function frameUrl(index) {
        const p = preview();
        if (!p) return '';
        const i = Math.max(0, Math.min(index, p.frame_count - 1));
        if (p.kind === 'trickplay') {
            const params = new URLSearchParams({
                server_id: p.server_id || '', sheets_dir: p.sheets_dir || p.path || '', index: String(i),
                tile_width: String(p.tile_width || 10), tile_height: String(p.tile_height || 10),
            });
            return '/api/bif/trickplay/frame?' + params.toString();
        }
        return `/api/bif/frame?path=${encodeURIComponent(p.path)}&index=${i}`;
    }

    function fileWord() {
        return kindWord(state.file && state.file.kind).toLowerCase();
    }

    function decision(type) {
        return ((state.item && state.item.decisions) || {})[type] || {};
    }

    // Every span of a decided type, in start order (a type has one span except credits, which can have several).
    function spans(type) {
        const d = decision(type);
        return d.status === 'decided' && Array.isArray(d.markers) ? d.markers : [];
    }

    // The first span: what the single-time views show and the editor edits.
    function decided(type) {
        return spans(type)[0] || null;
    }

    function rangesText(type, dur) {
        return spans(type).map(function (m) { return rangeText(m, dur); }).join(', ');
    }

    // The key a span's band, edge lines and chip share on the timeline: the type for its first span.
    function spanKey(type, i) {
        return i ? `${type}-${i}` : type;
    }

    // The span of a type whose start is nearest to a time.
    function spanNear(type, start) {
        return spans(type).slice().sort(function (a, b) { return Math.abs(a.start_ms - start) - Math.abs(b.start_ms - start); })[0] || null;
    }

    // The key of the decided span a marker this app sent belongs to; its type when nothing is decided for it.
    function decidedKey(marker) {
        const near = spanNear(marker.type, marker.start_ms);
        return near ? spanKey(marker.type, spans(marker.type).indexOf(near)) : marker.type;
    }

    function decidedTypes() {
        return TYPES.filter(function (t) { return decided(t); });
    }

    function lockedTypes() {
        return TYPES.filter(function (t) { const m = decided(t); return m && m.locked; });
    }

    function servers() {
        return (state.item && state.item.servers) || [];
    }

    function enabledOwners(type) {
        return servers().filter(function (s) {
            return s.markers_enabled && (!type || (s.can_show || []).indexOf(type) !== -1);
        });
    }

    function isChecked() {
        return !!(state.item && state.item.known && Object.values(state.item.decisions || {}).some(function (d) { return d && d.status; }));
    }

    function sortedCurrent(server) {
        return (Array.isArray(server.current) ? server.current : []).slice().sort(function (a, b) { return a.start_ms - b.start_ms; });
    }

    function serverMarkers() {
        const out = [];
        servers().forEach(function (s) {
            (Array.isArray(s.current) ? s.current : []).forEach(function (m) { out.push({ server: s, marker: m }); });
        });
        return out.sort(function (a, b) { return a.marker.start_ms - b.marker.start_ms; });
    }

    // Every marker a server made itself (not one this app sent), each with the key its band, line and chip share.
    function ownMarkers() {
        const out = [];
        servers().forEach(function (s) {
            sortedCurrent(s).forEach(function (m, i) {
                if (!m.ours) out.push({ server: s, marker: m, key: `own-${s.server_id}-${i}` });
            });
        });
        return out.sort(function (a, b) { return a.marker.start_ms - b.marker.start_ms; });
    }

    function attention() {
        if (!isChecked()) return [];
        return servers().filter(function (s) { return s.error || ATTENTION_PLANS.indexOf(s.plan) !== -1; });
    }

    function serverDot(s) {
        if (s.error || !Array.isArray(s.current) || s.plan === 'unknown') return 'bad';
        if (!isChecked()) return (s.current || []).some(function (m) { return !m.ours; }) ? 'own' : 'none';
        if (s.plan === 'up_to_date') return 'ok';
        if (s.plan && s.plan.indexOf('keeps_') === 0) return 'own';
        if (ATTENTION_PLANS.indexOf(s.plan) !== -1) return 'wait';
        return 'none';
    }

    // What a server that shows nothing gives viewers, in the words its row on the strip and its row on the card share.
    function emptyText(s) {
        if (!s.markers_enabled) return 'Intro & Credits is off';
        if (!isChecked()) return `Nothing here yet · check this ${fileWord()} first`;
        const dur = duration();
        const wanted = decidedTypes().filter(function (t) { return (s.can_show || []).indexOf(t) !== -1; });
        if (wanted.length && s.plan === 'will_add') {
            return `Nothing yet · the next job adds ${joinWith(wanted.map(function (t) { return `${TYPE_WORDS[t]} ${rangesText(t, dur)}`; }), 'and')}`;
        }
        return 'Nothing yet';
    }

    function splitTitle(title) {
        const match = /^(.*?)\s*\((\d{4})\)\s*(?:·\s*(.+))?$/.exec(title || '');
        if (!match || !match[1]) return { main: title || '', sub: '' };
        return { main: match[1], sub: [match[2], match[3]].filter(Boolean).join(' · ') };
    }

    // ------------------------------------------------------------------ render

    function render() {
        keepingFocus($('inspFile'), drawFile);
    }

    function drawFile() {
        const root = $('inspFile');
        if (timeline) timeline.keepScroll();
        untooltip(root);
        const parts = [];
        if (state.bifOnly) {
            parts.push(header(state.file ? state.file.title : state.bifOnly.split('/').pop(), state.bifOnly, [], state.file && !state.file.error ? ['Preview file'] : []));
        } else {
            const f = state.file || {};
            const title = state.titleHint || f.title || state.path.split('/').pop();
            const ready = state.file && !state.file.error && f.exists !== false && f.in_library;
            if (ready) {
                const banner = el('div');
                banner.id = 'inspJobBanner';
                parts.push(banner);
                renderJobBanner(banner);
            }
            parts.push(header(title, state.path, ready ? actions() : [], ready ? headChips() : []));
        }
        if (!state.file) {
            parts.push(loadingCard());
        } else if (state.file.error) {
            parts.push(openErrorCard(state.file.error));
        } else if (state.bifOnly) {
            parts.push(statTiles([previewStat()]));
            parts.push(timelineCard());
        } else if (state.file.exists === false) {
            parts.push(goneCard());
        } else if (!state.file.in_library || state.file.exists === null) {
            parts.push(messageCard('Not in any library',
                'No server has a library for this path. Check the path, or the libraries on the Servers page.', 'muted'));
        } else {
            if (state.confirmLock && lockableTypes().length) parts.push(lockConfirmRow());
            if (state.confirmUnlock && lockedTypes().length) parts.push(unlockConfirmRow());
            if (state.file.versions && state.file.versions.length > 1) parts.push(versionsBar());
            if (state.file.kind === 'episode') parts.push(scopeToggle());
            if (state.scope === 'season') {
                parts.push(seasonCard());
            } else {
                parts.push(statTiles([serversStat(), foundStat(), previewStat(), checkedStat()]));
                parts.push(timelineCard());
                if ((state.file.loudness || []).length) parts.push(loudnessCard());
                if ((state.file.voice || []).length) parts.push(voiceCard());
                const lower = el('div', 'insp-grid-2');
                let left;
                if (!state.item) left = itemErrorCard();
                else if (!isChecked()) left = notCheckedCard();
                else left = evidenceCard();
                lower.append(left, serversCard());
                parts.push(lower);
            }
        }
        root.replaceChildren.apply(root, parts);
        syncSectionNav();
        if (timeline && timeline.node.isConnected) timeline.mount();
        tidyAxes(root);
        tooltips(root);
    }

    function header(title, path, buttons, chips) {
        const head = el('div', 'insp-head');
        const text = el('div', 'insp-head-text');
        const parts = splitTitle(title);
        const titleRow = el('div', 'insp-titlerow');
        const heading = el('h2', 'insp-title', parts.main);
        heading.id = 'inspTitle';
        titleRow.appendChild(heading);
        if (parts.sub) {
            const sub = el('div', 'insp-title-sub', parts.sub);
            sub.id = 'inspTitleSub';
            titleRow.appendChild(sub);
        }
        text.appendChild(titleRow);
        if (chips.length) {
            const row = el('div', 'insp-head-chips');
            row.id = 'inspChips';
            chips.forEach(function (c) { row.appendChild(typeof c === 'string' ? el('span', 'insp-chip', c) : c); });
            text.appendChild(row);
        }
        if (path) {
            const pathRow = el('div', 'insp-pathrow');
            const p = el('div', 'insp-path', path);
            p.id = 'inspPath';
            p.title = path;
            const copy = button('', 'insp-icon-btn', function () { copyPath(path); });
            copy.setAttribute('aria-label', 'Copy file path');
            copy.title = 'Copy file path';
            copy.appendChild(icon('copy'));
            pathRow.append(p, copy);
            text.appendChild(pathRow);
        }
        head.appendChild(text);
        if (buttons.length) {
            const bar = el('div', 'insp-actions');
            buttons.forEach(function (b) { bar.appendChild(b); });
            head.appendChild(bar);
        }
        return head;
    }

    function headChips() {
        const chips = [kindWord(state.file.kind)];
        const dur = duration();
        if (dur) {
            const c = el('span', 'insp-chip insp-mono', clock(dur));
            c.title = 'Length';
            chips.push(c);
        }
        if (state.file.quality) chips.push(state.file.quality);
        if (lockedTypes().length) {
            const lock = el('span', 'insp-chip is-locked');
            lock.id = 'inspLockedChip';
            lock.append(icon('lock-fill'), document.createTextNode('Locked by you'));
            chips.push(lock);
        }
        return chips;
    }

    function copyPath(path) {
        copyToClipboard(path, 'Copied to the clipboard.', 'Select the path and copy it by hand.');
    }

    function actionButton(iconName, text, className, handler, tip, id) {
        const wrap = el('span', 'd-inline-flex align-items-center');
        const b = iconName ? iconButton(iconName, text, className, handler) : button(text, className, handler);
        b.id = id;
        if (state.busy) b.disabled = true;
        wrap.append(b, infoIcon(tip));
        return wrap;
    }

    function actions() {
        const list = [];
        list.push(actionButton('arrow-clockwise', 'Regenerate preview', 'btn insp-btn', regenerate, TIPS.regenerate, 'inspRegenerate'));
        const analysed = !!(state.item && state.item.known && state.item.duration_ms);
        if (!isChecked()) {
            list.push(actionButton('', 'Check Intro & Credits now', 'btn insp-btn-primary', redetect, TIPS.redetect, 'inspRedetect'));
            if (state.scope !== 'season') pushResetMenu(list);
            return list;
        }
        list.push(actionButton('search', 'Re-detect Intro & Credits', 'btn insp-btn', redetect, TIPS.redetect, 'inspRedetect'));
        if (state.scope === 'season') return list;
        if (analysed && lockedTypes().length) {
            const b = actionButton('unlock', 'Back to automatic', 'btn insp-btn', askUnlock, TIPS.unlockHeader, 'inspUnlock');
            if (state.adjust || state.locking) b.querySelector('button').disabled = true;
            list.push(b);
        } else if (analysed && lockableTypes().length) {
            const b = actionButton('lock', state.locking ? 'Locking…' : 'Lock', 'btn insp-btn', askLock, TIPS.lock, 'inspLock');
            if (state.adjust || state.locking) b.querySelector('button').disabled = true;
            list.push(b);
        }
        if (analysed) {
            const label = state.adjust ? 'Adjusting…' : 'Adjust';
            const b = actionButton('', label, 'btn insp-btn-primary', startAdjust, TIPS.adjust, 'inspAdjust');
            if (state.adjust || state.locking) b.querySelector('button').disabled = true;
            list.push(b);
        }
        pushResetMenu(list);
        return list;
    }

    // ---------------------------------------------------------------- reset menu

    function pushResetMenu(list) {
        const menu = resetMenu();
        if (menu) list.push(menu);
    }

    // The Plex servers showing markers this app didn't send, and the preview rows that exist.
    function ownMarkerServers() {
        return servers().filter(function (s) {
            return s.server_type === 'plex' && Array.isArray(s.current) && s.current.some(function (m) { return m.ours === false; });
        });
    }

    function existingPreviews() {
        return ((state.file && state.file.previews) || []).filter(function (p) { return p.exists; });
    }

    function resetEntry(id, text, handler) {
        const li = el('li');
        const b = el('button', 'dropdown-item', text);
        b.type = 'button';
        b.id = id;
        b.addEventListener('click', handler);
        li.appendChild(b);
        return li;
    }

    // One Bootstrap dropdown. Each entry asks first, then runs; null when no entry applies to this file.
    function resetMenu() {
        if (!state.item) return null;
        const entries = [];
        if (isChecked()) {
            const on = !!state.item.use_ours;
            entries.push(resetEntry('inspResetUseOurs', on ? 'Keep the server\'s markers for this file' : 'Use this app\'s markers for this file', function () { askUseOurs(!on); }));
        }
        ownMarkerServers().forEach(function (s) {
            entries.push(resetEntry('inspResetRemove-' + s.server_id, `Remove ${s.server_name}'s markers`, function () { askRemoveMarkers(s); }));
        });
        if (isChecked()) entries.push(resetEntry('inspResetForget', 'Clear what this app found', askForget));
        if (existingPreviews().length) entries.push(resetEntry('inspResetDelete', 'Delete preview', askDeletePreview));
        if (!entries.length) return null;
        const wrap = el('div', 'dropdown d-inline-flex');
        const toggle = el('button', 'btn insp-btn dropdown-toggle', 'Reset');
        toggle.type = 'button';
        toggle.id = 'inspReset';
        toggle.setAttribute('data-bs-toggle', 'dropdown');
        toggle.setAttribute('aria-expanded', 'false');
        if (state.busy || state.adjust || state.locking) toggle.disabled = true;
        const menu = el('ul', 'dropdown-menu');
        entries.forEach(function (e) { menu.appendChild(e); });
        wrap.append(toggle, menu);
        return wrap;
    }

    function askUseOurs(on) {
        const text = on
            ? 'Send this app\'s Intro & Credits markers for this file to its servers, replacing the ones they detected themselves? The file is read again as a job. You can switch back from this menu.'
            : 'Go back to each server\'s setting for this file? Markers already sent stay until the next job.';
        return confirmReset(text, on ? 'Use this app\'s markers' : 'Keep the server\'s markers', function () {
            return runReset('/api/markers/item/use-ours', { path: state.path, on: on }, 'change which markers this file uses', function () {
                toast('Intro & Credits', on ? 'Pending. This page updates when the job finishes.' : 'Each server\'s own setting applies to this file again.', 'success');
            });
        });
    }

    function askRemoveMarkers(server) {
        const name = server.server_name;
        const text = `Delete ${name}'s own Intro & Credits markers for this file? Markers this app sent stay. The file is read again as a job. ${name} may detect its own again the next time it analyses the file.`;
        return confirmReset(text, 'Remove markers', function () {
            return runReset('/api/markers/item/remove-server-markers', { path: state.path, server_id: server.server_id }, `remove ${name}'s markers`, function (data) {
                (data.results || []).forEach(function (r) { toast(r.server_name, r.message, r.removed && r.removed.length ? 'success' : 'warning'); });
            });
        });
    }

    function askForget() {
        const text = 'Clear everything this app found for this file, including markers you adjusted or locked? Servers keep their current markers until the file is read again, which starts now as a job.';
        return confirmReset(text, 'Clear', function () {
            return runReset('/api/markers/item/forget', { path: state.path }, 'clear what this app found', function () {
                toast('Intro & Credits', 'Pending. This page updates when the job finishes.', 'success');
            });
        });
    }

    function askDeletePreview() {
        const names = existingPreviews().map(function (p) { return p.server_name; });
        const text = `Delete this file's preview on ${joinWith(names, 'and')}? Only previews made by this app are removed. Nothing is made again until the next job.`;
        return confirmReset(text, 'Delete preview', function () {
            return runReset('/api/inspector/delete-preview', { path: state.path }, 'delete the preview', function (data) {
                (data.results || []).forEach(function (r) { toast(r.server_name, r.message, r.status === 'failed' ? 'danger' : (r.status === 'deleted' ? 'success' : 'warning')); });
            });
        });
    }

    async function confirmReset(message, confirmText, run) {
        const title = confirmText;
        const yes = await appConfirm(message, { title: title, confirmText: confirmText, cancelText: 'Cancel' });
        if (yes) await run();
    }

    // The redetect() pattern: busy while the request runs, a job banner from its job_id, then the file is read again.
    async function runReset(url, body, failure, onDone) {
        const path = state.path;
        const action = {};
        state.busy = action;
        render();
        let jobId = null;
        try {
            const data = await sendJson('POST', url, body);
            jobId = data.job_id || null;
            onDone(data);
        } catch (e) {
            showFailure(failure, e);
        }
        if (state.busy === action) state.busy = null;
        if (state.path !== path) return;
        await loadFile();
        if (jobId && state.path === path && !state.job) {
            state.job = { id: jobId, kind: JOB_KIND_INTRO_CREDITS, status: 'pending', name: 'Intro & Credits', percent: 0 };
            render();
        }
    }

    // What Lock can send: the decided types a server with Intro & Credits on can show (the save route refuses the whole
    // request over one no owner can show).
    function lockableTypes() {
        return decidedTypes().filter(function (t) { return enabledOwners(t).length > 0; });
    }

    function askLock() {
        state.confirmLock = true;
        state.confirmUnlock = false;
        render();
        const row = $('inspLockConfirmRow');
        if (row) row.scrollIntoView({ block: 'nearest' });
    }

    function askUnlock() {
        state.confirmUnlock = true;
        state.confirmLock = false;
        render();
        const row = $('inspUnlockConfirmRow');
        if (row) row.scrollIntoView({ block: 'nearest' });
    }

    // Lock changes no time: the decided times go through the same save as Adjust (the same lock, the same publish to
    // every owner) exactly as they are.
    async function lockNow() {
        const dur = duration();
        const types = lockableTypes();
        const markers = [];
        types.forEach(function (t) {
            spans(t).forEach(function (m) {
                const runsToEnd = TO_END_TYPES.indexOf(t) !== -1 && toEnd(m, dur);
                markers.push({ type: t, start_ms: m.start_ms, end_ms: runsToEnd ? null : segmentEnd(m, dur) });
            });
        });
        const path = state.path;
        state.locking = true;
        state.confirmLock = false;
        render();
        try {
            const answer = await saveMarkers(markers, path);
            toast('Locked', savedMessage(answer), 'success');
            if (state.path !== path) return;
            state.locking = false;
            await loadFile();
        } catch (e) {
            showFailure('lock these times', e);
            if (state.path !== path) return;
            state.locking = false;
            render();
        }
    }

    function confirmBar(id, title, text, buttons) {
        const row = el('div', 'insp-confirm-bar');
        row.id = id;
        const words = el('div');
        words.append(el('div', 'insp-confirm-title', title), el('div', 'insp-small', text));
        const acts = el('div', 'insp-confirm-actions');
        buttons.forEach(function (b) { acts.appendChild(b); });
        row.append(words, acts);
        return row;
    }

    function lockConfirmRow() {
        const types = lockableTypes();
        const dur = duration();
        const names = receivers(types);
        const listed = types.map(function (t) { return `${TYPE_LABELS[t]} ${rangesText(t, dur)}`; }).join(' · ');
        const to = names.length ? joinWith(names, 'and') : 'your servers';
        const yes = button(`Lock and send to ${to}`, 'btn insp-btn-primary', lockNow);
        yes.id = 'inspLockConfirm';
        const no = button('Leave them as they are', 'btn insp-btn', function () { state.confirmLock = false; render(); });
        return confirmBar('inspLockConfirmRow', `Lock these times? ${listed}`,
            `Later checks won't change them. They go to ${to} now.`, [no, yes]);
    }

    function unlockConfirmRow() {
        const yes = button('Go back to automatic', 'btn insp-btn-danger', unlock);
        yes.id = 'inspUnlockConfirm';
        const no = button('Keep them locked', 'btn insp-btn', function () { state.confirmUnlock = false; render(); });
        return confirmBar('inspUnlockConfirmRow', 'Back to automatic?',
            'Your times stay on your servers until the next check decides again and may move them.', [no, yes]);
    }

    function loadingCard() {
        const card = el('div', 'insp-card insp-loading');
        card.id = 'inspLoading';
        card.append(el('span', 'spinner-border spinner-border-sm'), el('span', '', 'Reading this file…'));
        return card;
    }

    function messageCard(title, text, tone) {
        const card = el('div', `insp-card insp-message is-${tone || 'muted'}`);
        card.dataset.state = title;
        const glyph = { bad: 'exclamation-circle', warn: 'exclamation-triangle' }[tone] || 'info-circle';
        card.append(icon(glyph), el('div', 'insp-message-title', title), el('div', 'insp-message-text', text));
        return card;
    }

    function openErrorCard(message) {
        const card = messageCard('Couldn\'t open this file', message, 'bad');
        const path = state.bifOnly || state.path;
        const actions = el('div', 'insp-message-actions');
        const retry = iconButton('arrow-clockwise', 'Retry', 'btn insp-btn btn-sm', function () {
            if (state.bifOnly) openBif(state.bifOnly, { replace: true });
            else {
                state.file = null;
                state.item = null;
                loadFile();
            }
        });
        retry.id = 'inspRetry';
        actions.appendChild(retry);
        if (path) {
            const copy = iconButton('copy', 'Copy path', 'btn insp-btn btn-sm', function () { copyPath(path); });
            copy.id = 'inspErrorCopyPath';
            actions.appendChild(copy);
        }
        card.appendChild(actions);
        return card;
    }

    function goneCard() {
        const known = state.file && state.file.known;
        const card = messageCard('Gone from disk',
            'This file isn\'t on disk. '
            + (known ? 'Intro & Credits still has what it found at this path. ' : '')
            + 'Search for the title to find the file it has now.', 'warn');
        card.id = 'inspGone';
        const back = button('Search for it', 'btn insp-btn mt-3', function () {
            const t = (state.file && state.file.title) || '';
            $('inspQuery').value = t.split(' · ')[0].replace(/\s*\(\d{4}\)\s*$/, '');
            showSearch(true);
            runSearch();
        });
        card.appendChild(back);
        return card;
    }

    function versionsBar() {
        const bar = el('div', 'insp-versions');
        bar.id = 'inspVersions';
        bar.appendChild(el('span', 'insp-versions-text', `This ${fileWord()} has ${state.file.versions.length} files`));
        const seg = el('div', 'insp-seg');
        seg.setAttribute('role', 'group');
        seg.setAttribute('aria-label', 'Files of this item');
        state.file.versions.forEach(function (v) {
            const b = button(v.current ? `${v.label} · this one` : v.label, 'insp-seg-btn' + (v.current ? ' active' : ''), function () {
                if (!v.current) openFile(v.path, {});
            });
            b.title = v.path;
            b.setAttribute('aria-pressed', v.current ? 'true' : 'false');
            seg.appendChild(b);
        });
        bar.appendChild(withInfo(seg, TIPS.versions));
        return bar;
    }

    function jobSentence(job) {
        const what = job.kind === JOB_KIND_PREVIEWS ? 'Preview' : (JOB_KIND_LABELS[job.kind] || 'Processing');
        const when = job.status === 'running' ? 'Working on this file' : 'Pending for this file';
        return `${when}: ${what} job “${job.name || job.id}”`;
    }

    // The banner is rebuilt on every progress event, so only a job's start and end are read out. The file's own
    // announcement carries a job that was already there when it opened.
    function announceJob(job) {
        const id = job ? job.id : null;
        if (id === state.announcedJob) return;
        state.announcedJob = id;
        if (!state.announceFile) announce(job ? jobSentence(job) : 'The job on this file ended.');
    }

    function renderJobBanner(node) {
        const target = node || $('inspJobBanner');
        if (!target) return;
        const job = state.job;
        announceJob(job);
        if (!job) {
            target.replaceChildren();
            target.hidden = true;
            return;
        }
        target.hidden = false;
        const box = el('div', 'insp-banner');
        const running = job.status === 'running';
        box.appendChild(running ? el('span', 'spinner-border spinner-border-sm insp-banner-icon') : icon('hourglass-split'));
        const pctText = running && job.percent ? ` · ${Math.round(job.percent)}%` : '';
        box.appendChild(el('span', 'insp-banner-text', jobSentence(job) + pctText));
        const link = el('a', 'insp-banner-link', 'Open on the Dashboard');
        link.href = '/?job=' + encodeURIComponent(job.id);
        box.appendChild(link);
        target.replaceChildren(box);
    }

    // ------------------------------------------------------------------ tiles

    function statTiles(tiles) {
        const grid = el('div', 'insp-stats');
        grid.id = 'inspTiles';
        tiles.forEach(function (t) { grid.appendChild(t); });
        return grid;
    }

    function stat(key, label, title, sub, tone) {
        const tile = el('div', 'insp-stat');
        tile.dataset.tile = key;
        const head = el('div', 'insp-stat-title' + (tone ? ' is-' + tone : ''));
        if (typeof title === 'string') head.textContent = title;
        else head.appendChild(title);
        tile.append(el('div', 'insp-stat-label', label), head, el('div', 'insp-stat-sub', sub));
        return tile;
    }

    function typePhrase(types) {
        const words = types.map(function (t) { return TYPE_WORDS[t]; });
        if (words.length === 2 && words.indexOf('intro') !== -1 && words.indexOf('credits') !== -1) return 'intro and credits';
        return joinWith(words, 'and');
    }

    function serverSentences() {
        // Servers in the same state share one sentence: each phrase is [said of one server, said of several].
        const groups = {};
        const order = [];
        const add = function (one, many, name) {
            if (!groups[one]) { groups[one] = { many: many, names: [] }; order.push(one); }
            groups[one].names.push(name);
        };
        const shown = decidedTypes();
        servers().forEach(function (s) {
            const name = serverName(s);
            const mine = shown.filter(function (t) { return (s.can_show || []).indexOf(t) !== -1; });
            const them = mine.length === 2 ? 'both' : (mine.length === 1 ? 'it' : 'them');
            const onNext = `${mine.length === 1 ? 'it' : 'them'} on the next job`;
            if (s.error || s.plan === 'unknown') add('couldn\'t be read just now', 'couldn\'t be read just now', name);
            else if (s.plan === 'up_to_date') add(`has ${them}`, `have ${them}`, name);
            else if (s.plan === 'will_add') add(`gets ${onNext}`, `get ${onNext}`, name);
            else if (s.plan === 'will_replace') add('shows other times; the next job replaces them', 'show other times; the next job replaces them', name);
            else if (s.plan === 'will_remove') add('loses the markers this app sent, on the next job', 'lose the markers this app sent, on the next job', name);
            else if (s.plan === 'keeps_plex' || s.plan === 'keeps_emby') add('keeps its own markers', 'keep their own markers', name);
            else if (s.plan === 'not_enabled') add('has Intro & Credits off', 'have Intro & Credits off', name);
        });
        return order.map(function (one) {
            const group = groups[one];
            return `${joinWith(group.names, 'and')} ${group.names.length > 1 ? group.many : one}.`;
        });
    }

    function serversStat() {
        const label = 'On your servers';
        const list = servers();
        if (!state.item) return stat('servers', label, 'Couldn\'t read', 'Couldn\'t read what your servers show', 'warn');
        if (!list.length) return stat('servers', label, 'No server', 'No server has this file in a library', 'muted');
        if (!isChecked()) {
            const own = list.filter(function (s) { return (s.current || []).some(function (m) { return !m.ours; }); });
            const rest = list.filter(function (s) { return own.indexOf(s) === -1; }).map(serverName);
            const later = rest.length ? `${joinWith(rest, 'and')} ${rest.length === 1 ? 'gets' : 'get'} this app's markers once this ${fileWord()} is checked`
                : `Checking this ${fileWord()} decides this app's markers`;
            if (own.length === 1) return stat('servers', label, `${serverName(own[0])}'s own only`, later);
            if (own.length > 1) return stat('servers', label, 'Their own markers only', later);
            return stat('servers', label, 'Nothing shown yet', `Your servers get this app's markers once this ${fileWord()} is checked`, 'muted');
        }
        if (!decidedTypes().length) {
            return stat('servers', label, 'Nothing to send yet', 'Nothing was decided for this file', 'muted');
        }
        const sentences = serverSentences().join(' ');
        const need = attention();
        if (need.length) {
            const tile = stat('servers', label, `${need.length} need${need.length === 1 ? 's' : ''} attention`, sentences, 'warn');
            tile.tabIndex = 0;
            tile.setAttribute('role', 'link');
            tile.setAttribute('aria-label', `${need.length} server${need.length === 1 ? '' : 's'} need attention. Go to server details.`);
            const goToServers = function () {
                const target = document.getElementById('inspServers');
                if (!target) return;
                target.tabIndex = -1;
                target.scrollIntoView({ behavior: 'smooth' });
                target.focus({ preventScroll: true });
            };
            tile.addEventListener('click', goToServers);
            tile.addEventListener('keydown', function (event) {
                if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); goToServers(); }
            });
            return tile;
        }
        const ours = list.filter(function (s) { return s.plan === 'up_to_date'; }).length;
        return stat('servers', label, `${ours} of ${list.length} ${ours === 1 ? 'shows' : 'show'} this app's markers`, sentences);
    }

    function timeSpan(type, ms) {
        return el('span', 'insp-mono insp-t-' + tone(type), clock(ms));
    }

    function foundStat() {
        const label = 'Found by this app';
        if (!state.item) return stat('found', label, 'Couldn\'t read', state.itemError || 'Couldn\'t read Intro & Credits for this file', 'warn');
        if (!isChecked()) return stat('found', label, 'Not checked yet', `Check this ${fileWord()} first`, 'muted');
        const types = decidedTypes();
        if (!types.length) {
            return stat('found', label, 'Nothing found', 'No intro or credits were found. Adjust adds them by hand.', 'muted');
        }
        const dur = duration();
        const lines = el('div', 'insp-stat-lines');
        types.forEach(function (t) {
            const line = el('div');
            line.dataset.type = t;
            line.append(`${TYPE_LABELS[t]} `);
            spans(t).forEach(function (m, i) {
                if (i) line.append(', ');
                line.append(timeSpan(t, m.start_ms));
                if (toEnd(m, dur)) line.append(' → end');
                else line.append('-', timeSpan(t, segmentEnd(m, dur)));
            });
            lines.appendChild(line);
        });
        const locked = lockedTypes();
        let sub;
        if (locked.length === types.length) {
            sub = 'Set by you · later checks keep it';
        } else {
            const names = [];
            types.filter(function (t) { return locked.indexOf(t) === -1; }).forEach(function (t) {
                spans(t).forEach(function (m) {
                    (m.decided_by || []).forEach(function (s) {
                        const name = (SOURCES[s] || [s])[0];
                        if (names.indexOf(name) === -1) names.push(name);
                    });
                });
            });
            sub = names.length ? `From ${joinWith(names, 'and')}` : '';
            if (locked.length) sub += `${sub ? ' · ' : ''}${capitalise(typePhrase(locked))} set by you`;
        }
        return stat('found', label, lines, sub);
    }

    function timelineSlots(step) {
        const dur = duration();
        return dur ? Math.floor((dur - 1) / step) + 1 : 0;
    }

    function previewPartial() {
        const p = preview();
        const step = interval();
        return !!(p && step && duration() && p.frame_count < timelineSlots(step) - 2);
    }

    function previewStat() {
        const label = 'Preview';
        const p = preview();
        const dur = duration();
        if (!p) return stat('preview', label, 'No preview yet', 'Regenerate preview to make one', 'warn');
        const step = interval();
        const covers = step ? p.frame_count * step : 0;
        if (previewPartial()) {
            return stat('preview', label, `Stops at ${clock(covers)}`, `Covers ${clock(covers)} of ${clock(dur)} · Regenerate preview to finish it`, 'warn');
        }
        const title = `${Number(p.frame_count).toLocaleString()} frames${step ? ` · every ${seconds(step)}` : ''}`;
        const sub = [p.created_at ? `Made ${day(p.created_at)}` : '', bytes(p.file_size), covers ? `covers ${clock(covers)}` : '']
            .filter(Boolean).join(' · ');
        return stat('preview', label, title, sub);
    }

    function checkedStat() {
        const label = 'Intro & Credits checked';
        if (!state.item) return stat('checked', label, 'Unknown', 'Couldn\'t read Intro & Credits', 'muted');
        if (!isChecked()) {
            const own = servers().filter(function (s) { return (s.current || []).some(function (m) { return !m.ours; }); }).map(serverName);
            return stat('checked', label, 'Never', own.length
                ? `${joinWith(own, 'and')} show${own.length === 1 ? 's its' : ' their'} own markers meanwhile` : 'Nothing is shown meanwhile', 'muted');
        }
        const evidence = (state.item && state.item.evidence) || [];
        const checkedAt = evidence.map(function (e) { return e.fetched_at; }).filter(Boolean).sort().pop();
        return stat('checked', label, checkedAt ? when(checkedAt) : 'Checked', checkedSources(evidence));
    }

    // Whether the check read the video itself or only asked other sources: a file can be decided from its chapters
    // or an online database without a frame or a second of audio being read.
    const VIDEO_SOURCES = ['season_audio', 'season_audio_previous', 'credits_text'];

    function checkedSources(evidence) {
        const asked = SOURCE_ORDER.filter(function (s) {
            return s !== 'user' && evidence.some(function (e) { return e.source === s; });
        });
        const names = function (list) { return joinWith(list.map(function (s) { return SOURCES[s][0]; }), 'and'); };
        const read = asked.filter(function (s) { return VIDEO_SOURCES.indexOf(s) !== -1; });
        if (read.length) return `Video read: ${names(read)}`;
        return asked.length ? `Video not read · used ${names(asked)}` : 'Video not read';
    }

    // --------------------------------------------------------------- timeline

    function niceStep(total) {
        const steps = [60e3, 120e3, 300e3, 600e3, 900e3, 1800e3, 3600e3];
        return steps.find(function (s) { return total / s <= 6; }) || 3600e3;
    }

    function axis(end, className) {
        const node = el('div', className || 'insp-axis');
        const step = niceStep(end);
        const add = function (ms, alignRight) {
            const s = el('span', '', clock(ms));
            if (alignRight) s.style.right = '0';
            else s.style.left = `${pct(ms, end)}%`;
            node.appendChild(s);
        };
        add(0, false);
        for (let t = step; t < end - step * 0.6; t += step) add(t, false);
        add(end, true);
        return node;
    }

    // The last tick before the end label is left out when the two would touch (it depends on the width drawn at).
    function tidyAxes(root) {
        root.querySelectorAll('.insp-axis').forEach(function (node) {
            const spans = node.children;
            if (spans.length < 3) return;
            const end = spans[spans.length - 1];
            const before = spans[spans.length - 2];
            before.hidden = false;
            if (before.getBoundingClientRect().right + 8 > end.getBoundingClientRect().left) before.hidden = true;
        });
    }

    function timelineKey() {
        const p = preview();
        return JSON.stringify({
            path: state.path || state.bifOnly,
            dur: duration(),
            p: p ? [p.path, p.kind, p.frame_count, p.interval_ms, p.server_id] : null,
            item: !!state.item,
            checked: isChecked(),
            d: TYPES.map(function (t) { const m = decided(t); return m ? spans(t).map(function (x) { return [x.start_ms, x.end_ms]; }) : null; }),
            s: servers().map(function (s) { return [s.server_id, s.server_name, s.error, s.markers_enabled, s.plan, s.can_show, s.current]; }),
        });
    }

    function timelineCard() {
        const card = el('div', 'insp-card insp-timeline-card');
        card.id = 'inspTimeline';
        if (!duration() && !lengthUnknown()) {
            const head = el('div', 'insp-tl-head');
            head.appendChild(cardTitle('insp-card-title', 'Timeline', 'bar-chart-steps'));
            card.append(head, el('div', 'insp-empty-strip', 'This file\'s length isn\'t known yet, so there is no timeline. Checking Intro & Credits reads it.'));
            return card;
        }
        const key = timelineKey();
        if (!timeline || timeline.key !== key) {
            const same = timeline && timeline.path === (state.path || state.bifOnly) && timeline.numbered === lengthUnknown();
            const keepT = same ? timeline.nowT() : null;
            timeline = makeTimeline(key, keepT);
        }
        card.appendChild(timeline.node);
        if (state.adjust) card.appendChild(adjustPanel());
        return card;
    }

    function foundLane(dur) {
        const lane = { key: 'found', name: 'This app', dot: 'ours', strong: true, bands: [], note: null };
        if (!state.item) {
            lane.dot = 'bad';
            lane.note = { text: 'Couldn\'t read Intro & Credits for this file', cls: 'is-bad' };
        } else if (!isChecked()) {
            lane.dot = 'none';
            lane.note = { text: 'Not checked yet', cls: 'is-muted' };
        } else if (!decidedTypes().length) {
            lane.note = { text: 'Nothing found', cls: 'is-muted' };
        } else {
            lane.bands = [];
            decidedTypes().forEach(function (t) {
                spans(t).forEach(function (m, i) {
                    const text = `${TYPE_LABELS[t]} ${rangeText(m, dur)}`;
                    lane.bands.push({ start: m.start_ms, end: segmentEnd(m, dur), text: text, aria: `Found by this app: ${text}`, cls: `is-ours is-${tone(t)}`, key: spanKey(t, i) });
                });
            });
        }
        return lane;
    }

    function serverLane(s, dur) {
        const name = serverName(s);
        const lane = { key: s.server_id, serverId: s.server_id, name: name, dot: serverDot(s), strong: false, bands: [], note: null };
        const current = Array.isArray(s.current) ? s.current : null;
        if (s.error || current === null) {
            lane.note = { text: 'Couldn\'t read what this server shows', cls: 'is-bad' };
            return lane;
        }
        if (!current.length) {
            lane.note = { text: emptyText(s), cls: 'is-muted' };
            return lane;
        }
        lane.bands = sortedCurrent(s).map(function (m, i) {
            // Whose marker it is, on the band itself: the tint and the grey alone need the legend.
            const whose = m.ours ? 'This app' : `${name}'s own`;
            const text = `${whose} · ${TYPE_LABELS[m.type] || m.type} ${rangeText(m, dur)}${m.stale ? ' (made for an earlier file)' : ''}`;
            return {
                start: m.start_ms,
                end: segmentEnd(m, dur),
                text: text,
                aria: m.ours ? `${name}: ${text}` : text,
                cls: m.ours ? `is-tint is-${tone(m.type)}` : 'is-own',
                key: m.ours ? decidedKey(m) : `own-${s.server_id}-${i}`,
            };
        });
        return lane;
    }

    function edgeLines(dur) {
        const lines = [];
        if (isChecked()) {
            decidedTypes().forEach(function (t) {
                spans(t).forEach(function (m, i) {
                    const cls = `is-ours is-${tone(t)}`;
                    const key = spanKey(t, i);
                    lines.push({ t: m.start_ms, label: `${TYPE_LABELS[t]} start · ${clock(m.start_ms)}`, cls: cls, key: key });
                    if (!toEnd(m, dur)) lines.push({ t: m.end_ms, label: `${TYPE_LABELS[t]} end · ${clock(m.end_ms)}`, cls: cls, key: key });
                });
            });
        }
        const ours = lines.slice();
        const near = function (t) { return ours.some(function (l) { return Math.abs(l.t - t) < SAME_EDGE_MS; }); };
        ownMarkers().forEach(function (x) {
            const name = serverName(x.server);
            const word = TYPE_WORDS[x.marker.type] || x.marker.type;
            if (!near(x.marker.start_ms)) lines.push({ t: x.marker.start_ms, label: `${name} ${word} · ${clock(x.marker.start_ms)}`, cls: 'is-own', key: x.key });
            if (!toEnd(x.marker, dur) && !near(x.marker.end_ms)) {
                lines.push({ t: x.marker.end_ms, label: `${name} ${word} end · ${clock(x.marker.end_ms)}`, cls: 'is-own', key: x.key });
            }
        });
        return lines.sort(function (a, b) { return a.t - b.t; });
    }

    function jumpChips(dur) {
        const chips = [];
        if (isChecked()) {
            ['intro', 'credits'].forEach(function (t) {
                if (!decided(t)) {
                    chips.push({ disabled: true, label: `No ${TYPE_WORDS[t]}`, dot: tone(t), title: `No ${TYPE_WORDS[t]} in this ${fileWord()}` });
                }
            });
            const found = [];
            decidedTypes().forEach(function (t) {
                spans(t).forEach(function (m, i) { found.push({ key: spanKey(t, i), type: t, start: m.start_ms }); });
            });
            found.sort(function (a, b) { return a.start - b.start; }).forEach(function (x) {
                chips.push({ key: x.key, label: TYPE_LABELS[x.type], time: x.start, dot: tone(x.type) });
            });
        }
        ownMarkers().forEach(function (x) {
            chips.push({ key: x.key, label: serverName(x.server), time: x.marker.start_ms, dot: 'own', title: `${serverName(x.server)}'s own ${TYPE_WORDS[x.marker.type] || x.marker.type} ${rangeText(x.marker, dur)}` });
        });
        return chips;
    }

    function ownTagAt(t, dur) {
        const own = ownMarkers().find(function (x) { return t >= x.marker.start_ms && t < segmentEnd(x.marker, dur); });
        return own ? `${serverName(own.server)}'s own ${TYPE_WORDS[own.marker.type] || own.marker.type} here` : '';
    }

    // The words under the strip for the time at its centre line: ours, a server's own, or the story in between.
    function tagAt(t) {
        if (state.bifOnly || !state.item) return ['', ''];
        const dur = duration();
        if (isChecked()) {
            const type = decidedTypes().find(function (ty) { return spans(ty).some(function (m) { return t >= m.start_ms && t < segmentEnd(m, dur); }); });
            if (type) return [oursTag(type, t, dur), 'is-' + tone(type)];
        }
        const own = ownTagAt(t, dur);
        if (own) return [own, 'is-own'];
        return isChecked() ? ['Story', 'is-muted'] : ['Not checked yet', 'is-muted'];
    }

    function oursTag(type, t, dur) {
        const label = TYPE_LABELS[type];
        const able = enabledOwners(type);
        if (!able.length) return label;
        const covers = function (s) {
            return (s.current || []).some(function (m) { return m.type === type && t >= m.start_ms && t < segmentEnd(m, dur); });
        };
        const missing = able.filter(function (s) { return !covers(s); });
        if (!missing.length) return `${label} on every server`;
        for (const s of missing) {
            const own = sortedCurrent(s).find(function (m) { return m.type === type && !m.ours && m.start_ms > t; });
            if (own) return `${label} · ${serverName(s)} starts at ${clock(own.start_ms)}`;
        }
        return label;
    }

    // The hover says what the strip is; how to move around it is the ⓘ's detail.
    const TIMELINE_HOW_TO = '<p>Drag the bar or the strip to jump. Click a thumbnail to enlarge it.</p>';

    function timelineTip(step, numbered) {
        if (numbered) return 'Every thumbnail in the preview, in order, by number.';
        const head = preview() ? `Every thumbnail in the preview, in order, one every ${seconds(step)}.` : 'This file has no preview yet, so each tile is a place a thumbnail will go.';
        const rows = state.bifOnly ? '' : ' Each row below shows what that server gives viewers.';
        return `${head}${rows}`;
    }

    // One strip of every preview frame, windowed: only the tiles near the viewport exist, and their images load once
    // the strip stops. Lanes, bands and edge lines are few, so they are drawn once in strip coordinates.
    function makeTimeline(key, keepT) {
        const p = preview();
        const frames = p ? p.frame_count : 0;
        // With no length the strip counts in frames: one unit a frame, and the "duration" is the frame count.
        const numbered = lengthUnknown();
        const dur = numbered ? frames : duration();
        const step = numbered ? 1 : stripStep();
        let count = numbered ? frames : timelineSlots(step);
        // A preview a frame or two off the file's length is a whole preview, not a partial one.
        if (frames && (Math.abs(frames - count) <= 2 || frames > count)) count = frames;
        const width = count * PITCH - (PITCH - TILE_W);
        const xOf = function (t) { return (t / step) * PITCH + TILE_W / 2; };
        const plain = state.bifOnly || numbered;
        const lanes = plain ? [] : [foundLane(dur)].concat(servers().map(function (s) { return serverLane(s, dur); }));
        const height = lanes.length ? LANE_TOP + (lanes.length - 1) * LANE_PITCH + LANE_H : STRIP_BARE_H;
        const lines = plain ? [] : edgeLines(dur);
        const chips = plain ? [] : jumpChips(dur);

        const tl = {
            key: key,
            path: state.path || state.bifOnly,
            numbered: numbered,
            step: step,
            frames: frames,
            count: count,
            pad: 0,
            vw: 0,
            mounted: false,
            saved: null,
            active: '',
            nowIndex: -1,
            // Where a smooth scroll is heading, so steps pressed during it add up.
            target: null,
            tiles: new Map(),
        };

        const node = el('div', 'insp-tl');
        tl.node = node;

        // Head: title, range, legend, jump chips.
        const head = el('div', 'insp-tl-head');
        const titleRow = el('div', 'insp-tl-title');
        const range = numbered ? `${frames.toLocaleString()} frames` : `0:00-${clock(dur)}`;
        titleRow.append(cardTitle('insp-card-title', 'Timeline', 'bar-chart-steps'), el('div', 'insp-tl-range insp-mono', range), infoIcon(timelineTip(step, numbered), TIMELINE_HOW_TO));
        if (!plain) {
            const legend = el('div', 'insp-legend');
            const oursKey = el('span', 'insp-legend-item');
            const tones = lanes[0].bands.map(function (b) { return b.cls.indexOf('is-intro') !== -1 ? 'intro' : 'credits'; })
                .filter(function (v, i, all) { return all.indexOf(v) === i; });
            (tones.length ? tones : ['credits']).forEach(function (t) { oursKey.appendChild(el('span', 'insp-swatch is-' + t)); });
            oursKey.append('this app');
            const ownKey = el('span', 'insp-legend-item');
            ownKey.append(el('span', 'insp-swatch is-own'), 'a server\'s own');
            legend.append(oursKey, ownKey);
            titleRow.appendChild(legend);
        }
        head.appendChild(titleRow);
        const jumps = el('div', 'insp-jumps');
        jumps.id = 'inspJumps';
        if (chips.length) {
            jumps.appendChild(el('span', 'insp-jumps-label', 'Jump to'));
            chips.forEach(function (c) {
                const b = el('button', 'insp-jump' + (c.disabled ? ' is-off' : ''));
                b.type = 'button';
                b.appendChild(el('span', 'insp-jump-dot is-' + c.dot));
                b.append(c.label);
                if (c.title) b.title = c.title;
                if (c.disabled) {
                    b.disabled = true;
                } else {
                    b.dataset.jump = c.key;
                    b.appendChild(el('span', 'insp-mono insp-jump-time', clock(c.time)));
                    b.addEventListener('click', function () { tl.goTo(c.time, c.key, true); });
                }
                jumps.appendChild(b);
            });
        }
        head.appendChild(jumps);
        node.appendChild(head);
        if (numbered) {
            const note = el('div', 'insp-tl-note', 'This file\'s length isn\'t known yet, so frames are shown by number.');
            note.id = 'inspLengthNote';
            node.appendChild(note);
        }

        // Overview bar: thumbnails, our bands, the viewport box, the "now" bubble, and the axis.
        const ovRow = el('div', 'insp-tl-row');
        ovRow.appendChild(el('div', 'insp-tl-gutter'));
        const ovCol = el('div', 'insp-ov');
        const bubbleRow = el('div', 'insp-ov-bubble-row');
        const bubble = el('div', 'insp-ov-bubble insp-mono');
        bubble.id = 'inspOvNow';
        bubbleRow.appendChild(bubble);
        const bar = el('button', 'insp-ov-bar');
        bar.type = 'button';
        bar.id = 'inspOverview';
        // A mouse and touch shortcut: the strip, its step buttons and the Jump to chips do the same from the keyboard.
        // It never takes the focus, since Enter on a focused button clicks it at position 0.
        bar.tabIndex = -1;
        bar.setAttribute('aria-hidden', 'true');
        bar.addEventListener('mousedown', function (e) { e.preventDefault(); });
        const thumbs = el('span', 'insp-ov-thumbs');
        bar.appendChild(thumbs);
        if (!numbered && isChecked()) {
            decidedTypes().forEach(function (t) {
                spans(t).forEach(function (m) {
                    const band = el('span', 'insp-ov-band is-' + tone(t));
                    band.style.left = `${pct(m.start_ms, dur)}%`;
                    band.style.width = `${Math.max(0.3, pct(segmentEnd(m, dur), dur) - pct(m.start_ms, dur))}%`;
                    bar.appendChild(band);
                });
            });
        }
        const box = el('span', 'insp-ov-box');
        bar.appendChild(box);
        // A click jumps; a press and drag along the bar (mouse or touch) scrubs the strip with it. As on the strip, a
        // drag never also counts as a click where it ends.
        const barTime = function (clientX) {
            const r = bar.getBoundingClientRect();
            return clamp((clientX - r.left) / r.width, 0, 1) * dur;
        };
        let scrub = null;
        let swallowBarClick = false;
        const onScrubMove = function (e) {
            if (!scrub || e.pointerId !== scrub.id) return;
            if (!scrub.moved && Math.abs(e.clientX - scrub.x) > 4) {
                scrub.moved = true;
                bar.classList.add('is-scrubbing');
            }
            if (scrub.moved) tl.goTo(barTime(e.clientX), null, false);
        };
        const onScrubEnd = function (e) {
            if (!scrub || e.pointerId !== scrub.id) return;
            window.removeEventListener('pointermove', onScrubMove);
            window.removeEventListener('pointerup', onScrubEnd);
            window.removeEventListener('pointercancel', onScrubEnd);
            if (scrub.moved) {
                swallowBarClick = true;
                bar.classList.remove('is-scrubbing');
                setTimeout(function () { swallowBarClick = false; }, 0);
            }
            scrub = null;
        };
        bar.addEventListener('pointerdown', function (e) {
            if (e.pointerType === 'mouse' && e.button !== 0) return;
            scrub = { id: e.pointerId, x: e.clientX, moved: false };
            window.addEventListener('pointermove', onScrubMove);
            window.addEventListener('pointerup', onScrubEnd);
            window.addEventListener('pointercancel', onScrubEnd);
        });
        bar.addEventListener('click', function (e) {
            if (swallowBarClick) {
                e.preventDefault();
                return;
            }
            tl.goTo(barTime(e.clientX), null, true);
        });
        ovCol.append(bubbleRow, bar);
        if (!numbered) ovCol.appendChild(axis(dur, 'insp-axis insp-ov-axis'));
        ovRow.appendChild(ovCol);
        node.appendChild(ovRow);

        // Readout: the time at the centre line, which preview frame it is, and what is there.
        const readRow = el('div', 'insp-tl-row insp-readout-row');
        readRow.appendChild(el('div', 'insp-tl-gutter'));
        const readout = el('div', 'insp-readout');
        const now = el('div', 'insp-readout-left');
        const nowTime = el('div', 'insp-readout-time insp-mono');
        nowTime.id = 'inspNow';
        const frameText = el('div', 'insp-readout-frame');
        frameText.id = 'inspFrameText';
        const tag = el('div', 'insp-readout-tag');
        tag.id = 'inspNowTag';
        now.append(nowTime, frameText, tag);
        const nav = el('div', 'insp-readout-nav');
        const back = button('', 'insp-round-btn', function () { tl.stepBy(-STEP_FRAMES); });
        back.appendChild(icon('chevron-left'));
        back.setAttribute('aria-label', `Back ${STEP_FRAMES} frames`);
        back.title = `Back ${STEP_FRAMES} frames`;
        const fwd = button('', 'insp-round-btn', function () { tl.stepBy(STEP_FRAMES); });
        fwd.appendChild(icon('chevron-right'));
        fwd.setAttribute('aria-label', `Forward ${STEP_FRAMES} frames`);
        fwd.title = `Forward ${STEP_FRAMES} frames`;
        nav.append(el('span', 'insp-readout-hint', frames ? 'Click a thumbnail to enlarge it' : ''), back, fwd);
        readout.append(now, nav);
        readRow.appendChild(readout);
        node.appendChild(readRow);

        // The strip, with the lane names beside it.
        const stripRow = el('div', 'insp-tl-row insp-strip-row');
        const names = el('div', 'insp-tl-gutter insp-lane-names');
        names.style.height = `${height + 12}px`;
        lanes.forEach(function (lane, k) {
            const n = el('div', 'insp-lane-name' + (lane.strong ? ' is-strong' : ''));
            n.style.top = `${LANE_TOP + k * LANE_PITCH}px`;
            n.dataset.lane = lane.key;
            n.append(dot(lane.dot), el('span', '', lane.name));
            n.title = lane.name;
            names.appendChild(n);
        });
        stripRow.appendChild(names);
        const wrap = el('div', 'insp-strip-wrap');
        wrap.style.height = `${height + 12}px`;
        const scroller = el('div', 'insp-strip');
        scroller.id = 'inspStrip';
        scroller.tabIndex = 0;
        scroller.setAttribute('aria-label', 'Preview thumbnails, in order');
        const content = el('div', 'insp-strip-content');
        content.style.height = `${height}px`;
        const inner = el('div', 'insp-strip-inner');
        inner.style.width = `${width}px`;
        inner.style.height = `${height}px`;

        const bandNodes = [];
        lanes.forEach(function (lane, k) {
            const laneNode = el('div', 'insp-lane');
            laneNode.style.top = `${LANE_TOP + k * LANE_PITCH}px`;
            laneNode.dataset.lane = lane.key;
            if (lane.serverId) laneNode.dataset.serverId = lane.serverId;
            if (lane.note) {
                const note = el('div', 'insp-lane-note ' + lane.note.cls);
                note.appendChild(el('span', '', lane.note.text));
                laneNode.appendChild(note);
            }
            lane.bands.forEach(function (b) {
                const left = xOf(b.start);
                const right = Math.min(width, xOf(b.end));
                const band = el('button', 'insp-band ' + b.cls);
                band.type = 'button';
                band.style.left = `${left}px`;
                band.style.width = `${Math.max(6, right - left)}px`;
                band.title = b.aria;
                band.setAttribute('aria-label', b.aria);
                band.dataset.key = b.key;
                band.appendChild(el('span', 'insp-band-text', b.text));
                band.addEventListener('click', function () { tl.goTo(b.start, b.key, true); });
                bandNodes.push(band);
                laneNode.appendChild(band);
            });
            inner.appendChild(laneNode);
        });

        const tilesLayer = el('div', 'insp-tiles');
        inner.appendChild(tilesLayer);
        tilesLayer.addEventListener('click', function (e) {
            const hit = e.target.closest('.insp-tl-img');
            if (hit) openBig(Number(hit.parentNode.dataset.index));
        });

        const lineNodes = [];
        lines.forEach(function (line) {
            const n = el('div', 'insp-edge ' + line.cls);
            n.style.left = `${xOf(line.t)}px`;
            n.style.height = `${height}px`;
            n.dataset.key = line.key;
            n.appendChild(el('div', 'insp-edge-rule'));
            const flag = el('div', 'insp-edge-flag', line.label);
            n.appendChild(flag);
            n.title = line.label;
            lineNodes.push(n);
            inner.appendChild(n);
        });

        content.appendChild(inner);
        scroller.appendChild(content);
        const centre = el('div', 'insp-centre');
        centre.setAttribute('aria-hidden', 'true');
        wrap.append(scroller, centre);
        stripRow.appendChild(wrap);
        node.appendChild(stripRow);

        tl.nowT = function () {
            return tl.nowIndex >= 0 ? tl.nowIndex * step : (keepT !== null && keepT !== undefined ? keepT : 0);
        };

        tl.keepScroll = function () {
            if (node.isConnected) tl.saved = scroller.scrollLeft;
        };

        function centreIndex() {
            const x = scroller.scrollLeft + tl.vw / 2 - tl.pad - TILE_W / 2;
            return clamp(Math.round(x / PITCH), 0, count - 1);
        }

        function layout(t) {
            tl.vw = scroller.clientWidth || 1152;
            tl.pad = Math.max(0, Math.round(tl.vw / 2 - PITCH / 2));
            content.style.width = `${width + tl.pad * 2}px`;
            inner.style.left = `${tl.pad}px`;
            scroller.scrollLeft = Math.max(0, tl.pad + xOf(t) - tl.vw / 2);
        }

        // Flags on the strip never cover each other: one that would is left out (its line stays, named by its title).
        function layoutFlags() {
            let right = -Infinity;
            lineNodes.forEach(function (n) {
                const flag = n.querySelector('.insp-edge-flag');
                flag.hidden = false;
                const left = parseFloat(n.style.left) + 6;
                if (left < right + 6) flag.hidden = true;
                else right = left + flag.offsetWidth;
            });
        }

        // Each thumbnail is the frame at its own place on the bar; past the end of a short preview there is none.
        function buildThumbs() {
            if (!frames || thumbs.childElementCount) return;
            const k = clamp(Math.round(tl.vw / 56), 8, 24);
            for (let i = 0; i < k; i++) {
                const index = Math.floor((((i + 0.5) / k) * dur) / step);
                if (index >= frames) {
                    thumbs.appendChild(el('span', 'insp-ov-gap'));
                    continue;
                }
                const img = el('img');
                img.alt = '';
                img.draggable = false;
                img.src = frameUrl(index);
                thumbs.appendChild(img);
            }
        }

        function makeTile(i) {
            const t = i * step;
            const wrapTile = el('div', 'insp-tl-frame');
            wrapTile.style.left = `${i * PITCH}px`;
            wrapTile.dataset.index = String(i);
            if (i < frames) {
                const b = el('button', 'insp-tl-img');
                b.type = 'button';
                b.setAttribute('aria-label', `Enlarge thumbnail ${numbered ? i + 1 : clock(t)}`);
                const img = el('img');
                img.alt = '';
                img.draggable = false;
                img.dataset.src = frameUrl(i);
                b.appendChild(img);
                wrapTile.appendChild(b);
            } else {
                wrapTile.appendChild(el('div', 'insp-tl-none', 'No preview'));
            }
            wrapTile.appendChild(el('div', 'insp-tl-time insp-mono', frameLabel(i)));
            return wrapTile;
        }

        function windowTiles() {
            const left = scroller.scrollLeft - tl.pad;
            const extra = tl.vw * WINDOW_EXTRA;
            const first = Math.max(0, Math.floor((left - extra) / PITCH));
            const last = Math.min(count - 1, Math.ceil((left + tl.vw + extra) / PITCH));
            tl.tiles.forEach(function (n, i) {
                if (i < first || i > last) {
                    n.remove();
                    tl.tiles.delete(i);
                }
            });
            for (let i = first; i <= last; i++) {
                if (!tl.tiles.has(i)) {
                    const n = makeTile(i);
                    tilesLayer.appendChild(n);
                    tl.tiles.set(i, n);
                }
            }
        }

        function loadImages() {
            tl.tiles.forEach(function (n) {
                const img = n.querySelector('img');
                if (img && !img.getAttribute('src')) img.src = img.dataset.src;
            });
        }

        let settleTimer = null;
        let frameRequested = false;

        function update() {
            frameRequested = false;
            if (!node.isConnected) return;
            windowTiles();
            const idx = centreIndex();
            if (idx !== tl.nowIndex) {
                const old = tl.tiles.get(tl.nowIndex);
                if (old) old.classList.remove('is-now');
                tl.nowIndex = idx;
            }
            const cur = tl.tiles.get(idx);
            if (cur) cur.classList.add('is-now');
            const t = idx * step;
            nowTime.textContent = frameLabel(idx);
            bubble.textContent = frameLabel(idx);
            const every = numbered ? '' : ` · one every ${seconds(step)}`;
            frameText.textContent = idx < frames
                ? `thumbnail ${(idx + 1).toLocaleString()} of ${frames.toLocaleString()}${every}`
                : 'no thumbnail here';
            const tg = numbered ? ['', ''] : tagAt(t);
            tag.textContent = tg[0];
            tag.className = 'insp-readout-tag ' + tg[1];
            // The overview: the bubble over the centre time, the box over what the strip shows.
            const barW = bar.clientWidth || 1;
            bubble.style.left = `${clamp((t / dur) * barW, 32, Math.max(32, barW - 32))}px`;
            const from = Math.max(0, ((scroller.scrollLeft - tl.pad - TILE_W / 2) / PITCH) * step);
            const to = Math.min(dur, ((scroller.scrollLeft + tl.vw - tl.pad - TILE_W / 2) / PITCH) * step);
            box.style.left = `${pct(from, dur)}%`;
            box.style.width = `${Math.max(0, pct(to, dur) - pct(from, dur))}%`;
            clearTimeout(settleTimer);
            settleTimer = setTimeout(function () {
                tl.target = null;
                loadImages();
            }, IMAGE_SETTLE_MS);
        }

        function schedule() {
            if (frameRequested) return;
            frameRequested = true;
            requestAnimationFrame(update);
        }

        function setActive(k) {
            tl.active = k || '';
            node.querySelectorAll('[data-jump]').forEach(function (b) { b.classList.toggle('is-active', !!k && b.dataset.jump === k); });
            bandNodes.concat(lineNodes).forEach(function (n) { n.classList.toggle('is-active', !!k && n.dataset.key === k); });
        }

        // A move of a few screens glides; a far jump (the overview bar, a chip across the film) lands at once, since
        // gliding past thousands of frames shows nothing and takes seconds.
        tl.goTo = function (t, k, smooth) {
            const left = Math.max(0, tl.pad + xOf(t) - tl.vw / 2);
            const glide = smooth && Math.abs(left - scroller.scrollLeft) <= tl.vw * GLIDE_SCREENS;
            tl.target = glide ? clamp(Math.round(t / step), 0, count - 1) : null;
            if (glide) scroller.scrollTo({ left: left, behavior: 'smooth' });
            else scroller.scrollLeft = left;
            if (k !== null && k !== undefined) setActive(k);
            schedule();
        };

        tl.showFrame = function (i) {
            tl.goTo(i * step, null, true);
        };

        tl.stepBy = function (n) {
            const from = tl.target !== null ? tl.target : centreIndex();
            tl.goTo(clamp(from + n, 0, count - 1) * step, null, true);
        };

        tl.relayout = function () {
            if (!node.isConnected || !tl.mounted) return;
            const t = centreIndex() * step;
            layout(t);
            layoutFlags();
            update();
        };

        tl.mount = function () {
            if (!tl.mounted) {
                let t = keepT;
                let k = null;
                if (t === null || t === undefined) {
                    const first = lines.find(function (l) { return l.cls.indexOf('is-ours') !== -1; }) || lines[0];
                    t = first ? first.t : 0;
                    k = first ? first.key : null;
                }
                layout(t);
                buildThumbs();
                layoutFlags();
                if (k) setActive(k);
                tl.mounted = true;
                update();
                loadImages();
                return;
            }
            if (scroller.clientWidth && scroller.clientWidth !== tl.vw) {
                tl.relayout();
                return;
            }
            if (tl.saved !== null) scroller.scrollLeft = tl.saved;
            layoutFlags();
            update();
        };

        scroller.addEventListener('scroll', schedule, { passive: true });

        // A vertical wheel moves the strip sideways; at either end it scrolls the page as usual.
        scroller.addEventListener('wheel', function (e) {
            if (e.shiftKey || Math.abs(e.deltaX) >= Math.abs(e.deltaY)) return;
            const unit = e.deltaMode === 1 ? 40 : (e.deltaMode === 2 ? tl.vw : 1);
            const delta = e.deltaY * unit;
            const max = scroller.scrollWidth - scroller.clientWidth;
            if ((delta < 0 && scroller.scrollLeft <= 0) || (delta > 0 && scroller.scrollLeft >= max - 1)) return;
            scroller.scrollLeft += delta;
            e.preventDefault();
        }, { passive: false });

        // Click and drag moves the strip; a drag never counts as a click on the frame or band under the pointer.
        let drag = null;
        let swallowClick = false;
        const onMove = function (e) {
            if (!drag) return;
            const dx = e.clientX - drag.x;
            if (!drag.moved && Math.abs(dx) > 4) {
                drag.moved = true;
                scroller.classList.add('is-dragging');
            }
            if (drag.moved) scroller.scrollLeft = drag.left - dx;
        };
        const onUp = function () {
            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', onUp);
            if (drag && drag.moved) {
                swallowClick = true;
                scroller.classList.remove('is-dragging');
                setTimeout(function () { swallowClick = false; }, 0);
            }
            drag = null;
        };
        scroller.addEventListener('pointerdown', function (e) {
            if (e.button !== 0 || e.pointerType !== 'mouse') return;
            drag = { x: e.clientX, left: scroller.scrollLeft, moved: false };
            window.addEventListener('pointermove', onMove);
            window.addEventListener('pointerup', onUp);
        });
        scroller.addEventListener('click', function (e) {
            if (!swallowClick) return;
            e.stopPropagation();
            e.preventDefault();
        }, true);
        scroller.addEventListener('keydown', function (e) {
            if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
                e.preventDefault();
                tl.goTo((centreIndex() + (e.key === 'ArrowLeft' ? -1 : 1)) * step, null, false);
            }
        });

        return tl;
    }

    // ------------------------------------------------------------ frame dialog

    function frameDialog() {
        let d = $('inspFrameDialog');
        if (d) return d;
        d = el('dialog', 'insp-dialog');
        d.id = 'inspFrameDialog';
        d.setAttribute('aria-labelledby', 'inspBigTime');
        const head = el('div', 'insp-dialog-head');
        const title = el('div', 'insp-dialog-title');
        const time = el('div', 'insp-mono insp-dialog-time');
        time.id = 'inspBigTime';
        const text = el('div', 'insp-dialog-text');
        text.id = 'inspBigText';
        const tag = el('div', 'insp-readout-tag');
        tag.id = 'inspBigTag';
        title.append(time, text, tag);
        const close = button('', 'insp-round-btn is-plain', closeBig);
        close.setAttribute('aria-label', 'Close');
        close.appendChild(icon('x-lg'));
        head.append(title, close);
        const img = el('img', 'insp-dialog-img');
        img.id = 'inspBigImg';
        img.alt = '';
        const foot = el('div', 'insp-dialog-foot');
        const prev = iconButton('chevron-left', 'Previous', 'btn insp-btn', function () { stepBig(-1); });
        prev.id = 'inspBigPrev';
        const next = button('Next', 'btn insp-btn', function () { stepBig(1); });
        next.appendChild(icon('chevron-right'));
        next.id = 'inspBigNext';
        foot.append(prev, el('div', 'insp-dialog-hint', '← → step · Esc closes'), next);
        d.append(head, img, foot);
        d.addEventListener('keydown', function (e) {
            if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
                e.preventDefault();
                stepBig(e.key === 'ArrowLeft' ? -1 : 1);
            }
        });
        d.addEventListener('click', function (e) { if (e.target === d) closeBig(); });
        d.addEventListener('close', function () { big = null; });
        $('inspector').appendChild(d);
        return d;
    }

    function openBig(index) {
        const p = preview();
        if (!p || !p.frame_count) return;
        big = clamp(index, 0, p.frame_count - 1);
        const d = frameDialog();
        updateBig();
        if (!d.open) d.showModal();
    }

    function stepBig(delta) {
        const p = preview();
        if (big === null || !p) return;
        const next = clamp(big + delta, 0, p.frame_count - 1);
        if (next === big) return;
        big = next;
        updateBig();
        if (timeline) timeline.showFrame(big);
    }

    function updateBig() {
        const p = preview();
        const step = stripStep();
        const t = big * step;
        const numbered = lengthUnknown();
        const img = $('inspBigImg');
        img.src = frameUrl(big);
        img.alt = numbered ? `Preview thumbnail ${big + 1}` : `Preview thumbnail at ${clock(t)}`;
        $('inspBigTime').textContent = frameLabel(big);
        $('inspBigText').textContent = `thumbnail ${(big + 1).toLocaleString()} of ${Number(p.frame_count).toLocaleString()}`;
        const tg = numbered ? ['', ''] : tagAt(t);
        const tag = $('inspBigTag');
        tag.textContent = tg[0];
        tag.className = 'insp-readout-tag ' + tg[1];
        $('inspBigPrev').disabled = big <= 0;
        $('inspBigNext').disabled = big >= p.frame_count - 1;
    }

    function closeBig() {
        const d = $('inspFrameDialog');
        if (d && d.open) d.close();
        big = null;
    }

    // ------------------------------------------------------------------ season

    const CHIP_NAMES = {
        chapters: 'Chapters', theintrodb: 'TheIntroDB', introdb: 'IntroDB', skipdb: 'SkipDB', season_audio: 'Season audio',
        season_audio_previous: 'Previous season', credits_text: 'Credit text', user: 'Your marker',
    };
    const DOT_WORDS = {
        ok: 'shows this app\'s markers', waiting: 'waiting', failed: 'failed', skipped: 'skipped', none: 'nothing sent yet',
        off: 'Intro & Credits is off',
    };
    // Matches markers.audio.season.MAX_GROUP_EPISODES: a folder with more episodes is capped to the nearest this many.
    const MAX_GROUP_EPISODES = 40;

    function scopeToggle() {
        const row = el('div', 'insp-scope');
        const seg = el('div', 'insp-seg');
        seg.setAttribute('role', 'group');
        seg.setAttribute('aria-label', 'Show this episode or the whole season');
        [['episode', 'This episode', 'inspScopeEpisode'], ['season', 'Whole season', 'inspScopeSeason']].forEach(function (opt) {
            const on = state.scope === opt[0];
            const b = button(opt[1], 'insp-seg-btn' + (on ? ' active' : ''), function () { setScope(opt[0]); });
            b.id = opt[2];
            b.setAttribute('aria-pressed', on ? 'true' : 'false');
            seg.appendChild(b);
        });
        row.appendChild(withInfo(seg, TIPS.scope));
        return row;
    }

    function setScope(scope) {
        if (state.scope === scope) return;
        state.scope = scope;
        state.adjust = null;
        state.confirmLock = false;
        state.confirmUnlock = false;
        closeBig();
        setUrl(fileParams(), false);
        if (scope === 'season') loadSeason();
        render();
    }

    async function loadSeason() {
        const seq = ++state.seasonSeq;
        const path = state.path;
        state.season = null;
        state.seasonError = '';
        render();
        const res = await getJson('/api/markers/season?path=' + encodeURIComponent(path)).catch(function (e) {
            return { ok: false, status: 0, data: { error: e.message } };
        });
        if (seq !== state.seasonSeq || state.path !== path) return;
        if (res.ok) state.season = res.data;
        else state.seasonError = (res.data && res.data.error) || `HTTP ${res.status}`;
        if (state.scope === 'season') render();
    }

    function seasonCell(ep, type) {
        const d = ep[type] || {};
        if (d.status === 'decided' && (d.markers || []).length) {
            const cell = el('div', 'insp-season-time');
            d.markers.forEach(function (m) {
                cell.appendChild(el('div', `insp-mono insp-t-${tone(type)}`, rangeText(m, ep.duration_ms)));
            });
            return cell;
        }
        const cell = el('div', 'insp-season-time insp-state-muted', '—');
        if (d.reason) cell.title = d.reason;
        return cell;
    }

    function seasonLane(ep, scale) {
        const lane = el('div', 'insp-season-lane');
        if (!ep.duration_ms || !scale) {
            lane.appendChild(el('div', 'insp-season-unknown', ep.known ? 'Length not known yet' : ''));
            return lane;
        }
        const track = el('div', 'insp-season-track');
        track.style.width = `${pct(ep.duration_ms, scale)}%`;
        lane.appendChild(track);
        ['intro', 'credits'].forEach(function (t) {
            const d = ep[t] || {};
            if (d.status !== 'decided') return;
            (d.markers || []).forEach(function (m) {
                const bar = el('div', 'insp-bar insp-bar-' + t);
                bar.style.left = `${pct(m.start_ms, scale)}%`;
                bar.style.width = `${Math.max(0.4, pct(segmentEnd(m, ep.duration_ms) - m.start_ms, scale))}%`;
                bar.title = `${TYPE_LABELS[t]} ${rangeText(m, ep.duration_ms)}`;
                lane.appendChild(bar);
            });
        });
        return lane;
    }

    function seasonFrom(ep) {
        const chips = el('div', 'insp-season-chips');
        const decidedAny = ['intro', 'credits'].some(function (t) { return ep[t] && ep[t].status === 'decided'; });
        if (!ep.known) {
            chips.appendChild(el('span', 'insp-mini-chip is-muted', 'Not checked yet'));
        } else if ((ep.evidence || []).length) {
            const names = ep.evidence.map(function (c) {
                const name = CHIP_NAMES[c.source] || c.source;
                return c.label ? `${name} ${c.label}` : name;
            });
            const chip = el('span', 'insp-mini-chip' + (/^season_audio/.test(ep.evidence[0].source) ? ' is-audio' : ''), names[0]);
            if (names.length > 1) {
                chip.appendChild(el('span', 'insp-mini-more', ` +${names.length - 1}`));
                chip.title = names.join(' · ');
            }
            chips.appendChild(chip);
        } else if (!decidedAny) {
            chips.appendChild(el('span', 'insp-mini-chip is-muted', 'Nothing found'));
        }
        if (['intro', 'credits'].some(function (t) { return ep[t] && (ep[t].markers || []).some(function (m) { return m.locked; }); })) {
            const lock = el('span', 'insp-mini-chip is-locked');
            lock.append(icon('lock-fill'), document.createTextNode('Locked by you'));
            chips.appendChild(lock);
        }
        return chips;
    }

    function seasonDots(ep, list) {
        const dots = el('div', 'insp-dots');
        list.forEach(function (server) {
            const st = (ep.servers || {})[server.server_id] || { state: 'none', message: '' };
            const item = el('span', 'insp-dot-item');
            const d = el('span', 'insp-dot insp-dot-' + st.state);
            d.title = `${server.server_name}: ${st.message || DOT_WORDS[st.state] || st.state}`;
            d.setAttribute('role', 'img');
            d.setAttribute('aria-label', d.title);
            item.append(d, el('span', 'insp-dot-letter', VENDOR_TILES[String(server.server_type || '').toLowerCase()] || server.server_name.charAt(0)));
            dots.appendChild(item);
        });
        return dots;
    }

    function seasonSummary(episodes, list) {
        const node = el('div', 'insp-season-sub');
        node.id = 'inspSeasonSub';
        const has = function (t) { return episodes.filter(function (e) { return e[t] && e[t].status === 'decided'; }).length; };
        const intro = has('intro');
        const credits = has('credits');
        node.append(`${intro} ${intro === 1 ? 'has' : 'have'} an intro · ${credits} ${credits === 1 ? 'has' : 'have'} credits`);
        const on = list.filter(function (s) { return s.markers_enabled; });
        let serversText;
        if (!on.length) {
            serversText = 'Intro & Credits is off on every server';
        } else {
            const behind = episodes.filter(function (e) {
                const any = ['intro', 'credits'].some(function (t) { return e[t] && e[t].status === 'decided'; });
                return any && on.some(function (s) { return ((e.servers || {})[s.server_id] || {}).state !== 'ok'; });
            }).length;
            serversText = behind ? `${behind} not on every server yet` : 'every server up to date';
        }
        node.append(` · ${serversText}`);
        return node;
    }

    function seasonCard() {
        const card = el('div', 'insp-card insp-season-card');
        card.id = 'inspSeason';
        if (state.seasonError) {
            card.append(el('div', 'insp-message-title', 'Couldn\'t read this season'), el('div', 'insp-small', state.seasonError));
            return card;
        }
        const payload = state.season;
        if (!payload) {
            card.classList.add('insp-loading');
            card.append(el('span', 'spinner-border spinner-border-sm'), el('span', '', 'Loading the season…'));
            return card;
        }
        const list = payload.servers || [];
        const episodes = payload.episodes || [];
        const counts = payload.counts || {};
        const on = list.filter(function (s) { return s.markers_enabled; }).length;
        const head = el('div', 'insp-season-headrow');
        const titles = el('div', 'insp-season-titles');
        const total = counts.total_episodes || counts.episodes || 0;
        const title = el('div', 'insp-season-title', `${payload.season || ''} · ${total > MAX_GROUP_EPISODES
            ? `${total} episodes (showing the ${MAX_GROUP_EPISODES} nearest)` : `${total} episode${total === 1 ? '' : 's'}`}`);
        titles.append(title, seasonSummary(episodes, list));
        const acts = el('div', 'insp-season-acts');
        const legend = el('div', 'insp-legend');
        ['intro', 'credits'].forEach(function (t) {
            const item = el('span', 'insp-legend-item');
            item.append(el('span', 'insp-swatch is-' + t), TYPE_LABELS[t]);
            legend.appendChild(item);
        });
        acts.appendChild(legend);
        const publish = button(state.publishing ? 'Publishing…' : `Publish ${counts.ready || 0} to ${on} server${on === 1 ? '' : 's'}`,
            'btn insp-btn is-strong', publishSeason);
        publish.id = 'inspPublishSeason';
        publish.disabled = !!state.publishing || !counts.ready || !on;
        acts.appendChild(withInfo(publish, TIPS.publish));
        head.append(titles, acts);
        card.appendChild(head);

        const scale = Math.max.apply(null, [0].concat(episodes.map(function (e) { return e.duration_ms || 0; })));
        const grid = el('div', 'insp-season');
        const top = el('div', 'insp-season-row insp-season-head');
        top.append(el('div', '', 'Ep'), scale ? axis(scale, 'insp-axis insp-season-axis') : el('div', '', 'Intro & Credits'),
            el('div', '', 'Intro'), el('div', '', 'Credits'), el('div', '', 'From'), el('div', '', 'Servers'));
        grid.appendChild(top);
        episodes.forEach(function (ep) {
            const row = el('button', 'insp-season-row' + (ep.path === state.path ? ' is-current' : ''));
            row.type = 'button';
            row.dataset.path = ep.path;
            row.dataset.episode = ep.episode || ep.name;
            row.setAttribute('aria-label', `Open ${ep.episode || ep.name}`);
            row.append(el('div', 'insp-season-ep insp-mono', ep.episode || ep.name), seasonLane(ep, scale),
                seasonCell(ep, 'intro'), seasonCell(ep, 'credits'), seasonFrom(ep), seasonDots(ep, list));
            row.addEventListener('click', function () { openFile(ep.path, { scope: 'episode' }); });
            grid.appendChild(row);
        });
        card.appendChild(grid);
        card.appendChild(el('div', 'insp-small mt-2', 'Dots: green = the server shows this app\'s markers, amber = waiting, red = failed, grey = off, skipped or nothing sent yet. Choose an episode to open it.'));
        return card;
    }

    async function publishSeason() {
        const path = state.path;
        const action = {};
        state.publishing = action;
        render();
        try {
            const data = await sendJson('POST', '/api/markers/season/publish', { path: path });
            toast('Publish season', 'Pending on the Dashboard.', 'success');
            if (state.path === path) {
                state.job = { id: data.job_id, kind: JOB_KIND_INTRO_CREDITS, status: 'pending', name: 'Publish season', percent: 0 };
            }
        } catch (e) {
            showFailure('publish the season', e);
        }
        if (state.publishing === action) state.publishing = null;
        if (state.path === path) render();
    }

    // ------------------------------------------------------------ exact frames

    function exactKey(start, count) {
        return `${state.path}|${start}|${count}`;
    }

    // At most two frame reads in flight from this page (the server reads two at a time and turns the rest away), and a
    // read the server was too busy for is asked again a little later.
    const FRAME_FETCHES = 2;
    const FRAME_RETRIES = 6;
    let framesRunning = 0;
    const framesWaiting = [];

    // Whether a strip on the page still shows these frames. Every redraw makes new rows, so they are matched by what
    // they ask for, not by the row that asked first.
    function framesWanted(key) {
        return Array.from(document.querySelectorAll('.insp-frames')).some(function (row) { return row.dataset.key === key; });
    }

    // Forgets a read that never ran, so that its frames are asked for afresh the next time.
    function dropFrames(read) {
        exactCache.delete(read.key);
        read.reject(new Error('Frames no longer shown'));
    }

    function dropWaitingFrames() {
        framesWaiting.splice(0).forEach(dropFrames);
    }

    function runFrames(read) {
        framesRunning++;
        read.task().then(read.resolve, read.reject).finally(function () {
            framesRunning--;
            // Nudging an edge queues a strip per step: only the ones still on the page are worth decoding.
            while (framesWaiting.length) {
                const next = framesWaiting.shift();
                if (framesWanted(next.key)) {
                    runFrames(next);
                    return;
                }
                dropFrames(next);
            }
        });
    }

    function limited(key, task) {
        return new Promise(function (resolve, reject) {
            const read = { key: key, task: task, resolve: resolve, reject: reject };
            if (framesRunning < FRAME_FETCHES) runFrames(read);
            else framesWaiting.push(read);
        });
    }

    async function fetchFrames(key, url) {
        for (let attempt = 1; ; attempt++) {
            const res = await getJson(url);
            if (res.ok) return res.data.frames || [];
            if (res.status !== 503 || attempt >= FRAME_RETRIES) throw new Error((res.data && res.data.error) || `HTTP ${res.status}`);
            await new Promise(function (r) { setTimeout(r, 700 * attempt); });
            if (!framesWanted(key)) throw new Error('Frames no longer shown');
        }
    }

    function exactFrames(start, count) {
        const key = exactKey(start, count);
        if (!exactCache.has(key)) {
            const params = new URLSearchParams({ path: state.path, start_ms: String(start), count: String(count), width: '320' });
            const promise = limited(key, function () { return fetchFrames(key, '/api/inspector/frames?' + params.toString()); });
            promise.then(function (frames) { exactDone.set(key, frames); }, function () {
                // A dropped read is already gone, and a newer one may stand in its place.
                if (exactCache.get(key) === promise) exactCache.delete(key);
            });
            exactCache.set(key, promise);
        }
        return exactCache.get(key);
    }

    function edgeRounded(ms) {
        return Math.round(ms / 1000) * 1000;
    }

    function frameTile(src, t, opts) {
        const tile = el(opts.onPick ? 'button' : 'div', 'insp-frame' + (opts.ringed ? ' is-ringed' : '') + (opts.inside ? ' is-inside is-' + opts.inside : ''));
        if (opts.onPick) {
            tile.type = 'button';
            tile.setAttribute('aria-label', `Frame at ${clock(t)}${opts.pickLabel ? ': ' + opts.pickLabel : ''}`);
            tile.addEventListener('click', function () { opts.onPick(t); });
        }
        tile.dataset.t = String(t);
        if (src) {
            const img = el('img');
            img.alt = `Frame at ${clock(t)}`;
            img.src = src;
            tile.appendChild(img);
        } else {
            tile.appendChild(el('div', 'insp-frame-missing'));
        }
        tile.appendChild(el('span', 'insp-frame-time insp-mono', clock(t)));
        return tile;
    }

    // A line near the right end of the row puts its flag on its left, so the flag stays inside the row.
    function markLine(tile, line, after, flip) {
        const n = el('div', 'insp-adj-line ' + line.cls + (after ? ' is-after' : '') + (flip ? ' is-flip' : ''));
        n.title = line.label;
        if (line.label && !line.quiet) n.appendChild(el('div', 'insp-adj-flag', line.label));
        tile.appendChild(n);
    }

    // Exact frames one second apart from ``edge - before`` s. ``opts``: count, before, onPick (frames become buttons),
    // ring (the frame ringed), inside (whether a frame is inside the segment, for its colour), tone, and lines: edges
    // to draw ({t, label, cls}), each on the frame at its time, as a line before that frame.
    function exactFramesAround(edge, opts) {
        const count = opts.count || EXACT_COUNT;
        const before = opts.before === undefined ? ADJUST_BEFORE : opts.before;
        const start = Math.max(0, edgeRounded(edge) - before * 1000);
        const row = el('div', 'insp-frames' + (opts.lines ? ' has-lines' : ''));
        row.dataset.exact = String(start);
        row.style.setProperty('--insp-frames', String(count));
        const draw = function (frames, loading) {
            const nodes = frames.map(function (f) {
                return frameTile(loading ? '' : f.src, f.t_ms, {
                    onPick: loading ? null : opts.onPick,
                    ringed: opts.ring !== undefined && f.t_ms === edgeRounded(opts.ring),
                    pickLabel: opts.pickLabel,
                    inside: opts.inside && opts.inside(f.t_ms) ? opts.tone : '',
                });
            });
            (opts.lines || []).forEach(function (line) {
                const at = edgeRounded(line.t);
                const i = frames.findIndex(function (f) { return f.t_ms === at; });
                const last = frames[frames.length - 1];
                if (i !== -1) markLine(nodes[i], line, false, i >= nodes.length - 2);
                else if (last && at > last.t_ms && at <= last.t_ms + 1000) markLine(nodes[nodes.length - 1], line, true, true);
            });
            row.replaceChildren.apply(row, nodes);
        };
        const key = exactKey(start, count);
        row.dataset.key = key;
        if (exactDone.has(key)) {
            draw(exactDone.get(key), false);
            return row;
        }
        const placeholders = [];
        for (let i = 0; i < count; i++) placeholders.push({ t_ms: start + i * 1000, src: '' });
        draw(placeholders, true);
        exactFrames(start, count).then(function (frames) {
            if (!row.isConnected) return;
            draw(frames, false);
        }).catch(function (e) {
            // A read is dropped only once no row shows it.
            if (!row.isConnected) return;
            row.replaceChildren(el('div', 'insp-frames-error', `Couldn't read frames here: ${e.message}`));
        });
        return row;
    }

    // ------------------------------------------------------------------ adjust

    function adjustTypes() {
        return TYPES.filter(function (t) { return !!state.adjust.model[t]; });
    }

    function addableTypes() {
        return ['intro', 'credits'].filter(function (t) {
            if (state.adjust.model[t]) return false;
            if (t === 'intro' && state.item && state.item.is_movie) return false;
            return enabledOwners(t).length > 0;
        });
    }

    // A decided type no server with Intro & Credits on (for this file) can show: saving it would refuse the whole save,
    // so Adjust leaves it out and says why.
    function unadjustableTypes() {
        return decidedTypes().filter(function (t) { return !enabledOwners(t).length; });
    }

    function startAdjust() {
        const dur = duration();
        const model = {};
        decidedTypes().filter(function (t) { return enabledOwners(t).length > 0; }).forEach(function (t) {
            const m = decided(t);
            if (t === 'credits') {
                model[t] = {
                    sections: spans(t).map(function (x) { return { start: x.start_ms, end: segmentEnd(x, dur), toEnd: toEnd(x, dur) }; }),
                    sel: 0,
                    changed: false,
                };
                return;
            }
            // The spans after the first are shown as they are and sent back untouched: this editor changes the first.
            model[t] = {
                start: m.start_ms,
                end: segmentEnd(m, dur),
                toEnd: TO_END_TYPES.indexOf(t) !== -1 && toEnd(m, dur),
                changed: false,
                rest: spans(t).slice(1).map(function (x) { return { start_ms: x.start_ms, end_ms: x.end_ms }; }),
            };
        });
        state.adjust = { model: model, saving: false, error: '', suggest: null };
        state.confirmLock = false;
        state.confirmUnlock = false;
        render();
        const first = adjustTypes()[0];
        if (first && timeline) timeline.goTo(spanOf(first).start, first, true);
        const panel = $('inspAdjustPanel');
        if (panel) panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }

    function cancelAdjust() {
        state.adjust = null;
        render();
    }

    // The span the editor's frame strips edit: the type's own, or the selected credits section.
    function spanOf(type) {
        const m = state.adjust.model[type];
        return m.sections ? m.sections[m.sel] : m;
    }

    function setEdge(type, edge, ms, span) {
        const dur = duration();
        const m = span || spanOf(type);
        const value = Math.max(0, Math.min(dur, edgeRounded(ms)));
        if (edge === 'start') m.start = value;
        else m.end = value;
        state.adjust.model[type].changed = true;
        state.adjust.error = '';
        render();
    }

    function adjustRange(m) {
        return `${clock(m.start)} → ${m.toEnd ? 'end of file' : clock(m.end)}`;
    }

    // Where a server's own markers of this type put the same edge, drawn as dashed lines in the same frames.
    function ownEdges(type, edge, value) {
        const dur = duration();
        const out = [];
        ownMarkers().forEach(function (x) {
            if (x.marker.type !== type) return;
            if (edge === 'end' && toEnd(x.marker, dur)) return;
            const t = edge === 'start' ? x.marker.start_ms : x.marker.end_ms;
            if (Math.abs(edgeRounded(t) - value) < 1000) return;
            out.push({ t: t, label: `${serverName(x.server)} · ${clock(t)}`, cls: 'is-own', quiet: Math.abs(edgeRounded(t) - value) <= 2000 });
        });
        return out;
    }

    // A start or end time field. ``onSet`` gets the milliseconds when the text is a valid time.
    function timeField(edge, value, ariaLabel, onSet, invalid) {
        const label = el('label', 'insp-adjust-input');
        label.append(edge === 'start' ? 'Start time' : 'End time');
        const input = el('input', 'insp-mono' + (invalid ? ' is-invalid' : ''));
        input.type = 'text';
        input.value = clock(value);
        input.setAttribute('aria-label', ariaLabel);
        label.appendChild(input);
        const apply = function () {
            const ms = parseClock(input.value);
            if (ms === null) {
                input.classList.add('is-invalid');
                input.title = 'Use m:ss, like 1:23.';
                return;
            }
            if (ms !== value) onSet(ms);
        };
        // Tab fires ``change`` before the next control has the focus, so the redraw runs in the task after it.
        input.addEventListener('change', function () { setTimeout(apply, 0); });
        input.addEventListener('keydown', function (e) {
            if (e.key === 'Enter') {
                e.preventDefault();
                apply();
            }
        });
        return label;
    }

    function edgeRow(type, edge) {
        const m = spanOf(type);
        const value = edge === 'start' ? m.start : m.end;
        const word = TYPE_WORDS[type];
        const row = el('div', 'insp-adjust-edge');
        row.dataset.edge = `${type}-${edge}`;
        const lines = [{ t: value, label: `${TYPE_LABELS[type]} ${edge} · ${clock(value)}`, cls: 'is-ours is-' + tone(type) }]
            .concat(ownEdges(type, edge, value));
        row.appendChild(exactFramesAround(value, {
            count: ADJUST_COUNT,
            before: ADJUST_BEFORE,
            onPick: function (t) { setEdge(type, edge, t); },
            pickLabel: `set the ${word} ${edge} here`,
            inside: edge === 'start' ? function (t) { return t >= value; } : function (t) { return t < value; },
            tone: tone(type),
            lines: lines,
        }));
        const field = el('div', 'insp-adjust-field');
        const label = timeField(edge, value, `${TYPE_LABELS[type]} ${edge} time`, function (ms) { setEdge(type, edge, ms); });
        const nudge = el('div', 'insp-nudge');
        const earlier = button('‹ 1s', 'insp-nudge-btn', function () { setEdge(type, edge, value - 1000); });
        earlier.setAttribute('aria-label', `Move the ${word} ${edge} one second earlier`);
        const later = button('1s ›', 'insp-nudge-btn', function () { setEdge(type, edge, value + 1000); });
        later.setAttribute('aria-label', `Move the ${word} ${edge} one second later`);
        nudge.append(earlier, later);
        field.append(label, nudge);
        row.appendChild(field);
        return row;
    }

    function toEndSwitch(type, span, dur) {
        const sw = el('label', 'insp-toend');
        const input = el('input');
        input.type = 'checkbox';
        input.id = `inspToEnd-${type}`;
        input.checked = span.toEnd;
        input.addEventListener('change', function () {
            span.toEnd = input.checked;
            if (!span.toEnd && span.end >= dur - END_OF_FILE_MS) span.end = Math.max(span.start + 1000, dur - 10000);
            state.adjust.model[type].changed = true;
            render();
        });
        sw.append(input, `Runs to the end of the file (${clock(dur)})`);
        return sw;
    }

    function startsLine(type) {
        const starts = el('div', 'insp-adjust-line');
        starts.append(el('div', 'insp-adjust-label', 'Starts'), edgeRow(type, 'start'));
        return starts;
    }

    // ``sw`` is the end-of-file switch shown above the end strip, or null when the type has none there.
    function endsLine(type, span, sw) {
        const ends = el('div', 'insp-adjust-line');
        const endBody = el('div', 'insp-adjust-ends');
        if (sw) endBody.appendChild(sw);
        if (!span.toEnd) endBody.appendChild(edgeRow(type, 'end'));
        ends.append(el('div', 'insp-adjust-label', 'Ends'), endBody);
        return ends;
    }

    // Indexes of the sections that overlap another (touching is fine, as on the server).
    function overlappingSections(sections) {
        const dur = duration();
        const sorted = sections.map(function (s, i) { return { s: s, i: i }; })
            .sort(function (a, b) { return a.s.start - b.s.start; });
        const bad = new Set();
        for (let k = 1; k < sorted.length; k++) {
            const before = sorted[k - 1].s;
            if (sorted[k].s.start < (before.toEnd ? dur : before.end)) {
                bad.add(sorted[k - 1].i);
                bad.add(sorted[k].i);
            }
        }
        return bad;
    }

    function selectSection(i) {
        state.adjust.model.credits.sel = i;
        render();
    }

    function removeSection(i) {
        const m = state.adjust.model.credits;
        m.sections.splice(i, 1);
        if (i < m.sel) m.sel -= 1;
        m.sel = Math.min(m.sel, m.sections.length - 1);
        m.changed = true;
        state.adjust.error = '';
        render();
    }

    function addSection() {
        const dur = duration();
        const m = state.adjust.model.credits;
        const last = m.sections[m.sections.length - 1];
        const start = Math.min(dur, edgeRounded((last.toEnd ? dur : last.end) + NEW_SECTION_GAP_MS));
        m.sections.push({ start: start, end: Math.min(dur, start + NEW_SECTION_MS), toEnd: false });
        m.sel = m.sections.length - 1;
        m.changed = true;
        state.adjust.error = '';
        render();
    }

    function sectionRow(i, dur, overlaps) {
        const m = state.adjust.model.credits;
        const s = m.sections[i];
        const row = el('div', 'insp-sec' + (i === m.sel ? ' is-selected' : ''));
        row.dataset.section = String(i + 1);
        const top = el('div', 'insp-sec-head');
        const name = button(`Section ${i + 1}`, 'insp-sec-name', function () { selectSection(i); });
        name.setAttribute('aria-pressed', String(i === m.sel));
        top.appendChild(name);
        const bad = overlaps.has(i);
        const set = function (edge) { return function (ms) { m.sel = i; setEdge('credits', edge, ms, s); }; };
        top.appendChild(timeField('start', s.start, `Credits section ${i + 1} start time`, set('start'), bad));
        if (!s.toEnd) top.appendChild(timeField('end', s.end, `Credits section ${i + 1} end time`, set('end'), bad));
        const sugg = suggestionsControl('credits', i, `credits-${i}`);
        if (sugg) top.appendChild(sugg);
        if (i === m.sections.length - 1) top.appendChild(toEndSwitch('credits', s, dur));
        const remove = button('Remove', 'btn insp-btn btn-sm insp-sec-remove', function () { removeSection(i); });
        remove.prepend(el('i', 'bi bi-x-lg'));
        remove.setAttribute('aria-label', `Remove credits section ${i + 1}`);
        // A file keeps at least one section: the editor has no way to say "no credits".
        remove.disabled = m.sections.length === 1;
        top.appendChild(remove);
        row.appendChild(top);
        if (i === m.sel) {
            const body = el('div', 'insp-sec-body');
            body.append(startsLine('credits'), endsLine('credits', s, null));
            row.appendChild(body);
        }
        return row;
    }

    function creditsSections(sec, dur) {
        const m = state.adjust.model.credits;
        const overlaps = overlappingSections(m.sections);
        const list = el('div', 'insp-secs');
        m.sections.forEach(function (_, i) { list.appendChild(sectionRow(i, dur, overlaps)); });
        sec.appendChild(list);
        const last = m.sections[m.sections.length - 1];
        const add = button('Add a credits section', 'btn insp-btn btn-sm insp-sec-add', addSection);
        add.prepend(el('i', 'bi bi-plus-lg'));
        add.id = 'inspAddSection';
        add.disabled = m.sections.length >= MAX_CREDITS_SECTIONS || last.toEnd || last.end + NEW_SECTION_GAP_MS >= dur;
        sec.appendChild(add);
    }

    function adjustSection(type, dur) {
        const m = state.adjust.model[type];
        const sec = el('div', 'insp-adjust-type');
        sec.dataset.adjust = type;
        const head = el('div', 'insp-adjust-type-head');
        const range = m.sections ? m.sections.map(adjustRange).join(', ') : adjustRange(m);
        head.append(dot(tone(type)), el('span', '', TYPE_LABELS[type]), el('span', 'insp-mono insp-adjust-range insp-t-' + tone(type), range));
        const introSugg = m.sections ? null : suggestionsControl(type, 0, type);
        if (introSugg) head.appendChild(introSugg);
        sec.appendChild(head);
        if (m.sections) {
            creditsSections(sec, dur);
            return sec;
        }
        sec.appendChild(startsLine(type));
        sec.appendChild(endsLine(type, m, TO_END_TYPES.indexOf(type) !== -1 ? toEndSwitch(type, m, dur) : null));
        if (m.rest && m.rest.length) {
            sec.appendChild(el('div', 'insp-small insp-adjust-rest',
                `Other ${TYPE_WORDS[type]} kept as they are: ${m.rest.map(function (x) { return rangeText(x, dur); }).join(', ')}`));
        }
        return sec;
    }

    function addRow(type) {
        const row = el('div', 'insp-adjust-note');
        row.dataset.add = type;
        const text = el('div');
        const title = el('div', 'insp-adjust-note-title');
        title.append(dot(tone(type)), `${TYPE_LABELS[type]} · not found`);
        text.append(title, el('div', 'insp-small', `No ${TYPE_WORDS[type]} ${type === 'credits' ? 'were' : 'was'} found. Add one and move its edges to where it is.`));
        const b = button(`Add ${TYPE_WORDS[type]}`, 'btn insp-btn', function () {
            const dur = duration();
            // Round starting times, never something a source would answer, so they can't be read as a finding
            // (tests/markers/test_api_markers_edit.py keeps a copy of them: change both together).
            if (type === 'intro') state.adjust.model.intro = { start: 0, end: ADD_HEAD_MS, toEnd: false, changed: true };
            else state.adjust.model.credits = { sections: [{ start: Math.max(0, dur - ADD_TAIL_MS), end: dur, toEnd: true }], sel: 0, changed: true };
            render();
            if (timeline) timeline.goTo(spanOf(type).start, null, true);
        });
        b.id = `inspAdd-${type}`;
        row.append(text, b);
        return row;
    }

    function cantRow(type) {
        const row = el('div', 'insp-adjust-note');
        row.dataset.cantAdjust = type;
        const text = el('div');
        const title = el('div', 'insp-adjust-note-title');
        title.append(dot(tone(type)), `${TYPE_LABELS[type]} · ${rangesText(type, duration())}`);
        text.append(title, el('div', 'insp-small', `No server with Intro & Credits on for this file shows ${TYPE_PLURALS[type]}. Nothing to adjust.`));
        row.appendChild(text);
        return row;
    }

    function receivers(types) {
        const names = [];
        enabledOwners().forEach(function (s) {
            if (types.some(function (t) { return (s.can_show || []).indexOf(t) !== -1; }) && names.indexOf(serverName(s)) === -1) names.push(serverName(s));
        });
        return names;
    }

    function adjustProblem() {
        const dur = duration();
        for (const type of adjustTypes()) {
            const m = state.adjust.model[type];
            const plural = type === 'credits';
            for (const span of (m.sections || [m])) {
                const end = span.toEnd ? dur : span.end;
                if (end <= span.start) return `The ${TYPE_WORDS[type]} ${plural ? 'have' : 'has'} to end after ${plural ? 'they start' : 'it starts'}.`;
                if (span.start >= dur) return `The ${TYPE_WORDS[type]} ${plural ? 'have' : 'has'} to start inside the file.`;
            }
            if (m.sections && overlappingSections(m.sections).size) return "Couldn't save the markers: credits sections overlap";
        }
        return '';
    }

    function adjustPanel() {
        const dur = duration();
        const types = adjustTypes();
        const panel = el('div', 'insp-adjust');
        panel.id = 'inspAdjustPanel';
        const head = el('div', 'insp-adjust-head');
        const title = el('div', 'insp-adjust-title');
        types.forEach(function (t) { title.appendChild(dot(tone(t))); });
        title.appendChild(el('span', '', types.length ? `Adjust ${typePhrase(types)}` : 'Adjust'));
        head.append(title, el('div', 'insp-small', 'Frames from the video, one per second. Click a frame to put the edge there.'));
        panel.appendChild(head);
        types.forEach(function (t) { panel.appendChild(adjustSection(t, dur)); });
        addableTypes().forEach(function (t) { panel.appendChild(addRow(t)); });
        unadjustableTypes().forEach(function (t) { panel.appendChild(cantRow(t)); });

        const foot = el('div', 'insp-adjust-foot');
        const text = el('div');
        const names = receivers(types);
        text.appendChild(el('div', 'insp-adjust-summary', types.length
            ? 'Saving sends your times now and locks them, so later checks keep them. You can go back to automatic any time.'
            : 'Nothing to save yet'));
        const problem = state.adjust.error || adjustProblem();
        if (problem) {
            const p = el('div', 'insp-adjust-problem', problem);
            p.setAttribute('role', 'alert');
            text.appendChild(p);
        }
        const buttons = el('div', 'insp-confirm-actions');
        const cancel = button('Cancel', 'btn insp-btn', cancelAdjust);
        cancel.id = 'inspAdjustCancel';
        const save = button(state.adjust.saving ? 'Sending…' : `Save and send to ${names.length ? joinWith(names, 'and') : 'your servers'}`, 'btn insp-btn-primary', saveAdjust);
        save.id = 'inspAdjustSave';
        save.disabled = state.adjust.saving || !types.length || !!adjustProblem();
        buttons.append(cancel, save);
        foot.append(text, buttons);
        panel.appendChild(foot);
        return panel;
    }

    async function saveMarkers(markers, path) {
        return sendJson('POST', '/api/markers/item/markers', { path: path, markers: markers });
    }

    // What the save did on each server, in one toast. The "Replaced …'s own marker" sentence is
    // markers.outcomes.replaced_own_note's (the save route hands over only the types) — change both together.
    function savedMessage(answer) {
        const rows = (answer && answer.servers) || [];
        const took = rows.filter(function (r) { return r.result === 'written' || r.result === 'unchanged'; }).map(function (r) { return r.server_name; });
        const later = rows.filter(function (r) { return r.result === 'waiting' || r.result === 'failed'; }).map(function (r) { return r.server_name; });
        const parts = [];
        if (took.length) parts.push(`${joinWith(took, 'and')} ${took.length === 1 ? 'has' : 'have'} them now.`);
        if (later.length) parts.push(`Your times are saved. ${capitalise(joinWith(later, 'and'))} ${later.length === 1 ? 'gets' : 'get'} them on the next job.`);
        rows.forEach(function (r) {
            const vendor = VENDOR_NAMES[String(r.server_type || '').toLowerCase()] || r.server_type;
            if ((r.replaced_own || []).length) {
                parts.push(`Replaced ${vendor}'s own marker. This server is set to keep ${vendor}'s, but a marker you adjust always wins.`);
            }
            (r.notes || []).forEach(function (note) {
                if (note.type === 'credits' && note.field === 'end' && note.note) parts.push(`Your credits end wasn't sent to ${r.server_name}. ${note.note}, past any scene after the credits.`);
            });
        });
        return parts.join(' ') || 'Saved.';
    }

    async function saveAdjust() {
        const dur = duration();
        const markers = [];
        adjustTypes().forEach(function (t) {
            const m = state.adjust.model[t];
            (m.sections || [m]).forEach(function (x) {
                markers.push({ type: t, start_ms: x.start, end_ms: x.toEnd ? null : Math.min(x.end, dur) });
            });
            (m.rest || []).forEach(function (x) { markers.push({ type: t, start_ms: x.start_ms, end_ms: x.end_ms }); });
        });
        // Another file may be open by the time the answer arrives: only this edit's own state is touched then.
        const adj = state.adjust;
        const path = state.path;
        adj.saving = true;
        render();
        try {
            const answer = await saveMarkers(markers, path);
            toast('Saved', savedMessage(answer), 'success');
            if (state.adjust !== adj) return;
            state.adjust = null;
            await loadFile();
        } catch (e) {
            if (state.adjust !== adj) {
                showFailure('save these times', e);
                return;
            }
            adj.saving = false;
            // The server's own text already reads "Couldn't save the markers: <reason>".
            adj.error = /^Couldn't /.test(e.message) ? e.message : `Couldn't save these times: ${e.message}`;
            render();
        }
    }

    async function unlock() {
        const path = state.path;
        try {
            await sendJson('DELETE', '/api/markers/item/markers', { path: path, types: lockedTypes() });
            toast('Back to automatic', 'The next check decides these times again.', 'success');
            if (state.path !== path) return;
            state.confirmUnlock = false;
            await loadFile();
        } catch (e) {
            showFailure('go back to automatic', e);
        }
    }

    // ---------------------------------------------------------------- suggestions

    const SUGGEST_TYPES = ['intro', 'credits'];

    function sourceName(row) {
        if (row.source === 'server_markers') return `${originName(row)}'s own`;
        if (row.source === 'server_markers_imported') return `${originName(row)}'s imported`;
        return (SOURCES[row.source] || [row.source])[0];
    }

    // Whether a source's answer agrees with a decided span, judged on the edge the decision judges it on: the end of
    // an intro or recap, the start of credits or a preview, with markers.decide's tolerance for each (change both).
    function agreement(row, m, dur) {
        const byEnd = START_TYPES.indexOf(row.type) !== -1;
        const gap = Math.abs(byEnd ? segmentEnd(row, dur) - segmentEnd(m, dur) : row.start_ms - m.start_ms);
        return { agrees: gap <= (byEnd ? INTRO_END_TOLERANCE_MS : CREDITS_START_TOLERANCE_MS), gap: gap };
    }

    // What the decision did with a candidate, in the words of the "How it was decided" card.
    function suggestionStatus(row, dur) {
        if (/earlier file/i.test(row.detail || '')) return 'Not used';
        const m = spanNear(row.type, row.start_ms);
        if (!m) return 'Not used';
        if ((m.decided_by || []).indexOf(row.source) !== -1) {
            if (row.type !== 'credits') return 'Used';
            const start = Math.abs(m.start_ms - row.start_ms) <= SAME_EDGE_MS;
            const end = row.end_ms === null || row.end_ms === undefined ? toEnd(m, dur) : Math.abs(segmentEnd(m, dur) - row.end_ms) <= SAME_EDGE_MS;
            if (start && end) return 'Used for the credits start and end';
            return start ? 'Used for the credits start' : end ? 'Used for the credits end' : 'Used';
        }
        const match = agreement(row, m, dur);
        return match.agrees ? 'Agrees with the decision' : `Not used: ${Math.round(match.gap / 1000)} s from the decision`;
    }

    // The stored evidence of one marker type that carries times, in the order of the "How it was decided" card.
    function suggestions(type) {
        const dur = duration();
        const rows = ((state.item && state.item.evidence) || []).filter(function (r) {
            return r.type === type && r.start_ms !== null && r.start_ms !== undefined;
        });
        rows.sort(function (a, b) {
            const ia = SOURCE_ORDER.indexOf(a.source);
            const ib = SOURCE_ORDER.indexOf(b.source);
            return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib) || a.start_ms - b.start_ms;
        });
        return rows.map(function (r) {
            const open = r.end_ms === null || r.end_ms === undefined;
            return {
                name: sourceName(r),
                start: r.start_ms,
                end: open ? null : r.end_ms,
                times: `${clock(r.start_ms)} → ${open ? 'end of file' : clock(r.end_ms)}`,
                status: suggestionStatus(r, dur),
                earlier: /earlier file/i.test(r.detail || ''),
            };
        });
    }

    // Puts a candidate's times in one span through the same path as typing them. A candidate with no end runs to the
    // end of the file.
    function pickSuggestion(type, index, cand) {
        const dur = duration();
        const m = state.adjust.model[type];
        const span = m.sections ? m.sections[index] : m;
        state.adjust.suggest = null;
        if (m.sections) m.sel = index;
        const end = cand.end === null ? dur : cand.end;
        const lastSpan = !m.sections || index === m.sections.length - 1;
        span.toEnd = TO_END_TYPES.indexOf(type) !== -1 && lastSpan && end >= dur - END_OF_FILE_MS;
        if (!span.toEnd) setEdge(type, 'end', end, span);
        setEdge(type, 'start', cand.start, span);
        if (!span.toEnd && span.end <= span.start) setEdge(type, 'end', dur, span);
    }

    function suggestionRow(cand, onPick) {
        const row = button('', 'insp-sugg-row', onPick);
        row.append(el('span', 'insp-sugg-source', cand.name), el('span', 'insp-mono insp-sugg-times', cand.times));
        const status = el('span', 'insp-sugg-status', cand.status);
        if (cand.earlier) status.appendChild(el('span', 'insp-small insp-sugg-earlier', 'From an earlier version of this file'));
        row.appendChild(status);
        return row;
    }

    // The "Suggestions (N)" button of one span and, while open, the popover of its candidates. ``key`` names the span.
    function suggestionsControl(type, index, key) {
        const found = SUGGEST_TYPES.indexOf(type) !== -1 ? suggestions(type) : [];
        if (!found.length) return null;
        const open = state.adjust.suggest === key;
        const wrap = el('div', 'insp-sugg');
        const toggle = button(`Suggestions (${found.length})`, 'btn insp-btn btn-sm insp-sugg-btn', function () {
            state.adjust.suggest = open ? null : key;
            render();
        });
        toggle.setAttribute('aria-expanded', String(open));
        wrap.dataset.suggest = key;
        wrap.appendChild(toggle);
        if (open) {
            const pop = el('div', 'insp-sugg-pop');
            pop.setAttribute('role', 'dialog');
            pop.setAttribute('aria-label', `${TYPE_LABELS[type]} times found for this file`);
            const where = type === 'credits' ? `Section ${index + 1}` : 'the intro';
            pop.append(el('div', 'insp-sugg-title', `${TYPE_LABELS[type]} times found for this file`),
                el('div', 'insp-small insp-sugg-hint', `Pick one to put its times in ${where}. Nothing is sent until you save.`));
            found.forEach(function (cand) { pop.appendChild(suggestionRow(cand, function () { pickSuggestion(type, index, cand); })); });
            wrap.appendChild(pop);
        }
        return wrap;
    }

    function closeSuggestions() {
        if (!state.adjust || !state.adjust.suggest) return false;
        state.adjust.suggest = null;
        render();
        return true;
    }

    // ---------------------------------------------------------------- evidence

    function originName(row) {
        const s = servers().find(function (x) { return x.server_id === row.origin; });
        return s ? serverName(s) : (row.origin || 'A server');
    }

    function evidenceFound(row, dur) {
        if (row.type === null || row.type === undefined || row.start_ms === null || row.start_ms === undefined) return 'No entry';
        const label = TYPE_LABELS[row.type] || row.type;
        if (row.source === 'chapters' && row.label) return `“${row.label}” chapter at ${clock(row.start_ms)}`;
        if (TO_END_TYPES.indexOf(row.type) !== -1) return `${label} at ${clock(row.start_ms)}`;
        return `${label} ${clock(row.start_ms)}-${clock(segmentEnd(row, dur))}`;
    }

    function evidenceNote(row, dur) {
        if (row.type === null || row.type === undefined) {
            const asked = row.fetched_at ? `Asked ${when(row.fetched_at)}` : '';
            return { icon: 'none', text: [row.detail, asked].filter(Boolean).join(' · ') };
        }
        if (/earlier file/i.test(row.detail || '')) return { icon: 'warn', text: 'Made for an earlier version of this file, so not used' };
        const d = decision(row.type);
        const m = spanNear(row.type, row.start_ms);
        const extra = [];
        if (row.source === 'season_audio' || row.source === 'season_audio_previous') {
            const match = /^(\d+)\s*\/\s*(\d+)$/.exec(row.label || '');
            if (match) extra.push(`Same theme in ${match[1]} of ${match[2]} episodes`);
        }
        if (row.detail) extra.push(row.detail);
        if (m && (m.decided_by || []).indexOf(row.source) !== -1) {
            return { icon: 'used', text: extra.concat([`Used for the ${TYPE_WORDS[row.type]}`]).join(' · ') };
        }
        if (m) {
            const match = agreement(row, m, dur);
            const agrees = match.agrees;
            // "the season audio", "the chapters", but "SkipDB" for a database and "your times" for the user's own.
            const who = (m.decided_by || []).map(function (s) {
                const info = SOURCES[s] || [s];
                if (info[2]) return info[2];
                return /DB$/.test(info[0]) ? info[0] : `the ${info[0].toLowerCase()}`;
            });
            return {
                icon: agrees ? 'used' : 'warn',
                text: extra.concat([agrees
                    ? `Agrees with ${joinWith(who, 'and') || 'the decision'}, so ${who.length === 1 ? 'that answer is' : 'those answers are'} kept`
                    : `${Math.round(match.gap / 1000)} s from the decision, so not used`]).join(' · '),
            };
        }
        return { icon: 'none', text: extra.concat(['Not used']).join(' · ') };
    }

    function evidenceRow(source, iconKind, iconName, name, explains, found, note) {
        const line = el('div', 'insp-ev');
        line.dataset.source = source;
        const badge = el('div', 'insp-ev-icon is-' + iconKind);
        badge.appendChild(el('i', 'bi ' + iconName));
        const who = el('div');
        who.append(el('div', 'insp-ev-name', name), el('div', 'insp-small', explains));
        const what = el('div');
        what.append(found, el('div', 'insp-small insp-ev-note', note));
        line.append(badge, who, what);
        return line;
    }

    function lockedRow() {
        const dur = duration();
        const locked = lockedTypes();
        const at = locked.map(function (t) { return decided(t).locked_at; }).filter(Boolean).sort().pop();
        const found = el('div', 'insp-ev-found');
        locked.forEach(function (t, i) {
            if (i) found.append(' · ');
            found.append(`${TYPE_LABELS[t]} `, el('span', 'insp-mono insp-t-' + tone(t), rangesText(t, dur)));
        });
        const row = evidenceRow('you', 'locked', 'bi-lock-fill', 'You', at ? `Set by you on ${day(at)}` : 'Set by you', found,
            `Locked · later checks keep ${locked.length === 1 && locked[0] !== 'credits' ? 'it' : 'them'}`);
        row.id = 'inspLocked';
        return row;
    }

    const SHARE_MAX = { intro: '5 min', recap: '20 min', credits: '30 min', preview: '30 min' };

    function shareText(type, share) {
        const word = TYPE_WORDS[type] || type;
        const article = word === 'intro' ? 'an' : 'a';
        const detail = share.detail || '';
        switch (share.status) {
            case 'waiting': {
                if (detail === 'daily_limit') {
                    return share.resets_at
                        ? `TheIntroDB: daily limit reached, sends after ${when(share.resets_at)}`
                        : 'TheIntroDB: daily limit reached, sends after the limit resets';
                }
                const at = new Date(share.at);
                if (!Number.isNaN(at.getTime()) && at.getTime() > Date.now()) {
                    return `TheIntroDB: sends ${when(share.at)}, so you can check it first.`;
                }
                return 'TheIntroDB: sends with the next Intro & Credits job.';
            }
            case 'sent':
                if (detail === 'changed') return `Sent earlier times to TheIntroDB on ${day(share.at)}. The new times aren't sent.`;
                return `Sent to TheIntroDB ${when(share.at)}`.trim();
            case 'already_there':
                if (detail === 'no_segment') return `Not sent: TheIntroDB has this ${fileWord()} marked as having no ${word}.`;
                return `Not sent: TheIntroDB already has ${article} ${word} for this ${fileWord()}`;
            case 'from_source':
            case 'copied': return `Not sent: these times came from ${detail || 'another source'}`;
            case 'not_sure': return 'Not sent: no chapter in the file marks it. Set the times yourself to send them.';
            case 'mine_only': return 'Not sent: you chose to send only times you set.';
            case 'episode_mismatch':
                if (detail === 'different_title') return 'Not sent: TheIntroDB answered for a different title';
                return 'Not sent: TheIntroDB matches these episode numbers to a different episode than your server.';
            case 'refused':
                if (detail === 'own_overlap') return 'Not sent: it overlaps times you sent to TheIntroDB before.';
                if (detail === 'episode_not_found') return "Not sent: TheIntroDB can't find this episode with your server's numbers.";
                if (detail === 'media_not_found') return "Not sent: TheIntroDB can't find this title.";
                return `Not sent: TheIntroDB turned it down (${detail || 'no reason given'})`;
            case 'overlaps': return `Not sent: it overlaps the ${TYPE_WORDS[detail] || detail}, and TheIntroDB takes no overlapping sections.`;
            case 'out_of_range':
                if (detail === 'start') return `Not sent: TheIntroDB reads ${word} that start at 0:00 as none.`;
                return `Not sent: TheIntroDB takes ${TYPE_NOUNS[type] || word} of 5 s to ${SHARE_MAX[type] || '30 min'}.`;
            case 'several_spans': return 'Not sent: this app sends one section of each type.';
            default: return '';
        }
    }

    function shareLines() {
        const sharing = state.item && state.item.sharing;
        if (!sharing) return null;
        const box = el('div', 'insp-share');
        box.id = 'inspSharing';
        Object.keys(TYPE_WORDS).forEach(function (type) {
            const share = sharing[type];
            const text = share ? shareText(type, share) : '';
            if (!text) return;
            const line = el('div', 'insp-small insp-share-line');
            line.append(el('span', 'insp-share-type', `${capitalise(TYPE_WORDS[type])} · `), el('span', 'insp-share-text', text));
            line.dataset.type = type;
            line.dataset.status = share.status;
            box.appendChild(line);
        });
        return box.children.length ? box : null;
    }

    function evidenceCard() {
        const card = el('div', 'insp-card');
        card.id = 'inspEvidence';
        card.appendChild(cardTitle('insp-card-heading', 'How it was decided', 'search-heart'));
        if (lockedTypes().length) card.appendChild(lockedRow());
        const shares = shareLines();
        if (shares) card.appendChild(shares);
        const rows = (state.item && state.item.evidence) || [];
        if (!rows.length) {
            card.appendChild(el('div', 'insp-small insp-empty-note', 'No source answered for this file.'));
            return card;
        }
        const dur = duration();
        const sorted = rows.slice().sort(function (a, b) {
            const ia = SOURCE_ORDER.indexOf(a.source);
            const ib = SOURCE_ORDER.indexOf(b.source);
            return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib) || (a.start_ms || 0) - (b.start_ms || 0);
        });
        sorted.forEach(function (row) {
            const info = SOURCES[row.source] || [row.source, ''];
            const note = evidenceNote(row, dur);
            let name = info[0];
            let explains = info[1];
            const own = row.source === 'server_markers' || row.source === 'server_markers_imported';
            if (row.source === 'server_markers') {
                name = `${originName(row)}'s own`;
                explains = `Markers ${originName(row)} made itself`;
            } else if (row.source === 'server_markers_imported') {
                name = `${originName(row)}'s imported`;
            }
            const iconName = note.icon === 'used' ? 'bi-check-lg' : note.icon === 'warn' ? 'bi-exclamation-triangle' : 'bi-dash-lg';
            const kind = own && note.icon === 'none' ? 'own' : note.icon;
            card.appendChild(evidenceRow(row.source, kind, iconName, name, explains, el('div', 'insp-ev-found', evidenceFound(row, dur)), note.text));
        });
        return card;
    }

    function notCheckedText() {
        const shown = serverMarkers();
        const keep = servers().filter(function (s) { return s.keeps_server_markers && s.markers_enabled && (s.current || []).length; });
        const parts = [];
        if (shown.length) {
            const byServer = {};
            shown.forEach(function (x) {
                const n = serverName(x.server);
                byServer[n] = byServer[n] || [];
                byServer[n].push(x.marker);
            });
            const allOwn = shown.every(function (x) { return !x.marker.ours; });
            const said = Object.keys(byServer).map(function (n) {
                const ms = byServer[n];
                const types = ms.map(function (m) { return m.type; }).filter(function (t, i, all) { return all.indexOf(t) === i; });
                const own = ms.every(function (m) { return !m.ours; });
                return `${n} shows ${ms.length} ${typePhrase(types)} marker${ms.length === 1 ? '' : 's'}${own ? ' of its own' : ''} today`;
            });
            // With no length there are no rows under the strip to draw them in.
            const drawn = duration() ? `, drawn ${allOwn ? 'in grey ' : ''}on the timeline` : '';
            parts.push(`${joinWith(said, 'and')}${drawn}.`);
        } else if (servers().every(function (s) { return Array.isArray(s.current); })) {
            parts.push('No server shows intro or credits markers for this file yet.');
        }
        parts.push(`Checking the ${fileWord()} decides this app's markers.`);
        keep.forEach(function (s) {
            const vendor = VENDOR_NAMES[s.server_type] || serverName(s);
            const others = servers().filter(function (o) { return o !== s && o.markers_enabled; }).map(serverName);
            parts.push(`With “Keep ${vendor}'s markers” on, ${serverName(s)} keeps its own either way${others.length ? `; ${joinWith(others, 'and')} ${others.length === 1 ? 'gets' : 'get'} this app's markers` : ''}.`);
        });
        return parts.join(' ');
    }

    function notCheckedCard() {
        const card = el('div', 'insp-card insp-notchecked');
        card.id = 'inspNotChecked';
        const b = button('Check Intro & Credits now', 'btn insp-btn-primary align-self-start', redetect);
        b.id = 'inspCheckNow';
        if (state.busy) b.disabled = true;
        card.append(cardTitle('insp-card-heading', 'Not checked yet', 'search-heart'), el('div', 'insp-notchecked-text', notCheckedText()), b);
        return card;
    }

    function itemErrorCard() {
        const card = el('div', 'insp-card');
        card.id = 'inspItemError';
        card.append(cardTitle('insp-card-heading', 'Couldn\'t read Intro & Credits for this file', 'exclamation-triangle'), el('div', 'insp-small insp-item-error', state.itemError));
        return card;
    }

    // ----------------------------------------------------------------- servers

    const PLAN_WORDS = {
        up_to_date: 'Intro & Credits up to date',
        will_add: 'Intro & Credits: the next job adds them',
        will_replace: 'Intro & Credits: the next job replaces what it shows',
        will_remove: 'Intro & Credits: the next job removes the ones this app sent',
        keeps_plex: 'Intro & Credits: keeps Plex\'s own',
        keeps_emby: 'Intro & Credits: keeps Emby\'s own',
        not_enabled: 'Intro & Credits is off',
        nothing_to_publish: 'Intro & Credits: nothing to send yet',
        unknown: 'Couldn\'t read what this server shows',
    };

    function previewLine(p) {
        if (!p) return 'Preview: not looked up';
        if (p.error) return `Preview: ${p.error}`;
        if (!p.path) return `No preview yet${p.note ? ' · ' + p.note : ''}`;
        if (!p.exists) return 'No preview yet';
        if (p.kind === 'trickplay') return `Preview in place · trickplay${p.frame_count ? ' · ' + Number(p.frame_count).toLocaleString() + ' frames' : ''}`;
        return `Preview in place${p.frame_count ? ' · ' + Number(p.frame_count).toLocaleString() + ' frames' : ''}`;
    }

    // What a server shows viewers now, one phrase per kind: "This app · intro 2:45-2:59 and credits 24:59 → end".
    function markerPhrase(ms, dur) {
        const byType = [];
        ms.forEach(function (m) {
            let g = byType.find(function (x) { return x.type === m.type; });
            if (!g) { g = { type: m.type, ranges: [] }; byType.push(g); }
            g.ranges.push(rangeText(m, dur) + (m.stale ? ' (made for an earlier file)' : ''));
        });
        return joinWith(byType.map(function (g) { return `${TYPE_WORDS[g.type] || g.type} ${g.ranges.join(', and ')}`; }), 'and');
    }

    function showsLine(s) {
        const dur = duration();
        if (s.error || !Array.isArray(s.current)) return { dot: 'bad', text: 'Couldn\'t read what this server shows', cls: 'is-bad' };
        const sorted = sortedCurrent(s);
        if (!sorted.length) return { dot: s.plan === 'will_add' ? 'wait' : 'none', text: emptyText(s), cls: 'is-muted' };
        const ours = sorted.filter(function (m) { return m.ours; });
        const own = sorted.filter(function (m) { return !m.ours; });
        const parts = [];
        if (ours.length) parts.push(`This app · ${markerPhrase(ours, dur)}`);
        if (own.length) parts.push(`${serverName(s)}'s own · ${markerPhrase(own, dur)}`);
        return { dot: own.length ? 'own' : 'ours', text: parts.join(' · '), cls: '' };
    }

    function serversCard() {
        const card = el('div', 'insp-card');
        card.id = 'inspServers';
        const head = el('div', 'insp-servers-head');
        head.appendChild(cardTitle('insp-card-heading', 'On your servers', 'hdd-network'));
        if (state.item && servers().length) {
            const need = attention();
            let pill;
            if (!isChecked()) pill = el('span', 'insp-pill is-muted', 'Not checked yet');
            else if (need.length) pill = el('span', 'insp-pill is-warn', `${need.length} need${need.length === 1 ? 's' : ''} attention`);
            else pill = el('span', 'insp-pill is-ok', 'All up to date');
            pill.id = 'inspServersPill';
            head.appendChild(pill);
        }
        card.appendChild(head);
        const previews = (state.file && state.file.previews) || [];
        const ids = [];
        servers().forEach(function (s) { ids.push(s.server_id); });
        previews.forEach(function (p) { if (ids.indexOf(p.server_id) === -1) ids.push(p.server_id); });
        if (!ids.length) {
            card.appendChild(el('div', 'insp-small insp-empty-note', 'No server has this file in a library.'));
            return card;
        }
        const locations = [];
        ids.forEach(function (id) {
            const s = servers().find(function (x) { return x.server_id === id; });
            const p = previews.find(function (x) { return x.server_id === id; });
            const type = String((s && s.server_type) || (p && p.server_type) || '').toLowerCase();
            const name = (s && serverName(s)) || (p && p.server_name) || id;
            const row = el('div', 'insp-server');
            row.dataset.serverId = id;
            row.append(el('div', 'insp-letter insp-letter-' + type, VENDOR_TILES[type] || '?'), el('div', 'insp-server-name', name));
            const lines = el('div', 'insp-server-body');
            if (s) {
                const shows = showsLine(s);
                const line = el('div', 'insp-server-shows ' + shows.cls);
                line.append(dot(shows.dot), el('span', '', shows.text));
                lines.appendChild(line);
                let words = PLAN_WORDS[s.plan] || PLAN_WORDS.unknown;
                if (s.plan === 'up_to_date' && s.publish_status === 'written') words += ' · sent by this app';
                lines.appendChild(el('div', 'insp-server-plan', words));
                if (s.plan_reason) lines.appendChild(el('div', 'insp-server-note', s.plan_reason));
                if (s.error) lines.appendChild(el('div', 'insp-server-note is-bad', s.error));
                if (['failed', 'waiting', 'skipped'].indexOf(s.publish_status) !== -1 && s.publish_message) {
                    lines.appendChild(el('div', 'insp-server-note', s.publish_message));
                }
                if (s.server_type === 'plex' && s.version_count > 1) lines.appendChild(el('div', 'insp-server-note', 'All versions of this item share one set of markers'));
            }
            lines.appendChild(el('div', 'insp-server-preview' + (p && p.error ? ' is-bad' : ''), previewLine(p)));
            if (p && p.path) {
                const what = p.kind === 'trickplay' ? 'Trickplay folder' : (type === 'emby' ? 'Preview (next to the video)' : 'Preview');
                locations.push({ id: id, text: `${name} · ${what}: ${p.path}` });
            }
            row.appendChild(lines);
            card.appendChild(row);
        });
        if (locations.length) {
            const det = el('details', 'insp-locations');
            det.appendChild(el('summary', '', 'File locations'));
            locations.forEach(function (loc) {
                const line = el('div', 'insp-mono', loc.text);
                line.dataset.serverId = loc.id;
                det.appendChild(line);
            });
            card.appendChild(det);
        }
        return card;
    }

    function loudnessValue(value, unit) {
        if (value === '-inf') return '−∞ ' + unit;
        if (value === 'inf') return '∞ ' + unit;
        if (typeof value !== 'number' || !Number.isFinite(value)) return 'Not reported';
        return value.toLocaleString(undefined, { maximumFractionDigits: 2 }) + ' ' + unit;
    }

    function loudnessCard() {
        const card = el('section', 'insp-card insp-loudness');
        card.id = 'inspLoudness';
        card.setAttribute('aria-labelledby', 'inspLoudnessTitle');
        const heading = el('h2', 'insp-card-heading');
        heading.append(icon('soundwave'), document.createTextNode('Loudness'));
        heading.id = 'inspLoudnessTitle';
        card.append(heading, el('p', 'insp-loudness-note',
            'Measurements reported by Plex for this file’s audio tracks.'));
        const labels = {
            available: 'Available in Plex', not_analysed: 'Not analyzed', partial: 'Partial measurements',
            unavailable: 'Couldn’t read loudness', unsupported: 'Unsupported',
        };
        const fields = [
            ['integrated_lufs', 'Integrated loudness', 'LUFS'], ['true_peak_dbtp', 'True peak', 'dBTP'],
            ['lra_lu', 'Loudness range', 'LU'], ['threshold_lufs', 'Threshold', 'LUFS'],
            ['gain_offset_db', 'Gain offset', 'dB'],
        ];
        state.file.loudness.forEach(function (server) {
            const row = el('div', 'insp-loudness-server');
            row.dataset.serverId = server.server_id;
            const head = el('div', 'insp-loudness-head');
            head.append(el('h3', 'insp-loudness-name', server.server_name || server.server_id),
                el('span', 'insp-loudness-status', labels[server.state] || labels.unavailable));
            row.appendChild(head);
            if (server.server_type === 'plex' && server.enabled === false) {
                row.appendChild(el('p', 'insp-loudness-note', 'Loudness analysis by this app is off for this file. Existing Plex measurements are still shown.'));
            }
            if (server.note) row.appendChild(el('p', 'insp-loudness-note', server.note));
            const streams = server.streams || [];
            const parts = new Set(streams.map(function (s) { return String(s.item_id) + ':' + String(s.part_id); }));
            streams.forEach(function (stream, index) {
                const track = el('div', 'insp-loudness-track');
                track.dataset.streamId = stream.stream_id;
                const description = [stream.title, stream.language, stream.codec && String(stream.codec).toUpperCase(),
                    stream.channels ? stream.channels + ' channels' : '', stream.default ? 'Default' : ''].filter(Boolean);
                const trackHead = el('div', 'insp-loudness-head');
                trackHead.append(el('h4', 'insp-loudness-track-name', 'Audio track ' + (index + 1)
                    + (description.length ? ' · ' + description.join(' · ') : '')),
                    el('span', 'insp-loudness-status', labels[stream.state] || labels.unavailable));
                track.appendChild(trackHead);
                if (parts.size > 1) track.appendChild(el('p', 'insp-loudness-note',
                    [stream.part_file, 'Plex item ' + stream.item_id, 'Part ' + stream.part_id].filter(Boolean).join(' · ')));
                if (stream.note) track.appendChild(el('p', 'insp-loudness-note', stream.note));
                if (fields.some(function (f) { return stream[f[0]] !== null && stream[f[0]] !== undefined; })) {
                    const values = el('dl', 'insp-loudness-values');
                    fields.forEach(function (field) {
                        const metric = el('div');
                        metric.append(el('dt', '', field[1]), el('dd', 'insp-mono', loudnessValue(stream[field[0]], field[2])));
                        values.appendChild(metric);
                    });
                    track.appendChild(values);
                }
                const details = [];
                if (stream.analysis_version !== null && stream.analysis_version !== undefined) details.push('Analysis version ' + stream.analysis_version);
                if (stream.normalization_available === true) details.push('Normalization available');
                else if (stream.normalization_available === false) details.push('Normalization unavailable');
                else details.push('Normalization not reported');
                track.appendChild(el('p', 'insp-loudness-note', details.join(' · ')));
                row.appendChild(track);
            });
            card.appendChild(row);
        });
        return card;
    }

    // Voice activity per Plex server and file part: Plex's own flags and, where the database is readable, the track
    // this app would use and whether a speech map is stored. Reuses the loudness card's classes.
    function voiceCard() {
        const card = el('section', 'insp-card insp-loudness insp-voice');
        card.id = 'inspVoice';
        card.setAttribute('aria-labelledby', 'inspVoiceTitle');
        const heading = el('h2', 'insp-card-heading');
        heading.append(icon('chat-quote'), document.createTextNode('Voice activity'));
        heading.id = 'inspVoiceTitle';
        card.append(heading, el('p', 'insp-loudness-note',
            'Where people speak in this file, as stored in Plex. Subtitle auto-sync uses it.'));
        const whyTrack = { selected: 'the one picked in Plex', language: 'first in the default language', first: 'first audio track' };
        const yesNo = function (value) { return value === true ? 'Yes' : value === false ? 'No' : 'Not reported'; };
        state.file.voice.forEach(function (server) {
            const row = el('div', 'insp-loudness-server');
            row.dataset.serverId = server.server_id;
            const head = el('div', 'insp-loudness-head');
            head.append(el('h3', 'insp-loudness-name', server.server_name || server.server_id),
                el('span', 'insp-loudness-status', server.state === 'ok' ? 'Read from Plex' : 'Couldn’t read voice activity'));
            row.appendChild(head);
            if (server.state === 'ok' && server.enabled === false) {
                row.appendChild(el('p', 'insp-loudness-note', 'Voice activity by this app is off for this file. Existing Plex data is still shown.'));
            }
            if (server.note) row.appendChild(el('p', 'insp-loudness-note', server.note));
            if (server.database_note) row.appendChild(el('p', 'insp-loudness-note', server.database_note));
            (server.parts || []).forEach(function (part) {
                const track = el('div', 'insp-loudness-track');
                track.dataset.partId = part.part_id;
                const trackHead = el('div', 'insp-loudness-head');
                trackHead.append(el('h4', 'insp-loudness-track-name', part.part_file || ('Part ' + part.part_id)),
                    el('span', 'insp-loudness-status', 'Plex has voice activity: ' + yesNo(part.has_voice_activity)));
                track.appendChild(trackHead);
                const db = part.database;
                if (db) {
                    const t = db.track;
                    const details = [
                        t ? 'Audio stream ' + t.index + (t.language ? ' (' + t.language + ')' : '') + ' used: ' + (whyTrack[t.why] || t.why || '') : 'No audio track to use',
                        db.mark_done ? 'Done' : 'Not done',
                        db.blob_present ? 'Speech map stored' : 'No speech map stored',
                        db.written_by_app ? 'Written by this app' + (db.written_by_app.version ? ' (version ' + db.written_by_app.version + ')' : '') : 'Not written by this app',
                    ];
                    track.appendChild(el('p', 'insp-loudness-note', details.join(' · ')));
                }
                const subs = part.subtitles || [];
                if (subs.length) {
                    track.appendChild(el('p', 'insp-loudness-note', 'Subtitles that can auto-sync: '
                        + subs.filter(function (sub) { return sub.can_auto_sync === true; }).length + ' of ' + subs.length));
                }
                row.appendChild(track);
            });
            card.appendChild(row);
        });
        return card;
    }

    // ---------------------------------------------------------------- actions

    // Both answer after an await: the job banner is only set when the file it was asked for is still the one open.
    async function regenerate() {
        const path = state.path;
        const action = {};
        state.busy = action;
        render();
        try {
            const job = await sendJson('POST', '/api/jobs/manual', { file_paths: [path], force_regenerate: true, priority: 1 });
            if (state.path === path) {
                state.job = { id: job.id, kind: job.kind || 'previews', status: job.status || 'pending', name: job.library_name || 'Regenerate preview', percent: 0 };
            }
            toast('Regenerate preview', 'Pending. The preview is rebuilt as a Dashboard job.', 'success');
        } catch (e) {
            showFailure('regenerate the preview', e);
        }
        if (state.busy === action) state.busy = null;
        render();
    }

    async function redetect() {
        const path = state.path;
        const action = {};
        state.busy = action;
        render();
        try {
            const data = await sendJson('POST', '/api/markers/item/redetect', { path: path });
            if (state.path === path) {
                state.job = { id: data.job_id, kind: JOB_KIND_INTRO_CREDITS, status: 'pending', name: 'Intro & Credits', percent: 0 };
            }
            toast('Intro & Credits', 'Pending. This page updates when the job finishes.', 'success');
        } catch (e) {
            showFailure('check Intro & Credits', e);
        }
        if (state.busy === action) state.busy = null;
        render();
    }

    // -------------------------------------------------------------------- jobs

    function jobTouches(job) {
        if (!job || !state.path) return false;
        const cfg = job.config || {};
        if ((cfg.file_paths || []).indexOf(state.path) !== -1 || (cfg.webhook_paths || []).indexOf(state.path) !== -1) return true;
        const progress = job.progress || {};
        if (progress.current_file === state.path) return true;
        if ((progress.current_files || []).indexOf(state.path) !== -1) return true;
        return (progress.workers || []).some(function (w) { return w && w.current_file === state.path; });
    }

    const compactJobRefreshes = new Set();

    function onJobEvent(job, ended, eventName) {
        if (!job || !state.path) return;
        const tracked = state.job && state.job.id === job.id;
        if (!tracked && !jobTouches(job)) {
            // Large selections stay on the server. Refresh membership once when
            // pending/started and once when ended, never on per-file updates.
            if (job.config?.file_paths_ref && (ended || eventName === 'job_created' || eventName === 'job_started')) {
                const key = [state.path, job.id, job.config.file_paths_ref, ended].join('\n');
                if (compactJobRefreshes.has(key)) return;
                compactJobRefreshes.add(key);
                if (compactJobRefreshes.size > 256) compactJobRefreshes.delete(compactJobRefreshes.values().next().value);
                clearTimeout(reloadTimer);
                reloadTimer = setTimeout(function () { if (!state.adjust) loadFile(); }, RELOAD_AFTER_JOB_MS);
            }
            return;
        }
        if (ended) {
            state.job = null;
            renderJobBanner();
            clearTimeout(reloadTimer);
            // Refresh measurements as well as markers and preview frames after any job finishes.
            reloadTimer = setTimeout(function () {
                if (state.adjust) return;
                loadFile();
                if (state.scope === 'season') loadSeason();
            }, RELOAD_AFTER_JOB_MS);
            return;
        }
        state.job = {
            id: job.id,
            kind: job.kind || (state.job && state.job.kind),
            status: job.status || (state.job && state.job.status) || 'running',
            name: job.library_name || (state.job && state.job.name) || '',
            percent: job.progress ? job.progress.percent : (state.job && state.job.percent) || 0,
        };
        renderJobBanner();
    }

    function onJobProgress(data) {
        if (!data || !state.path) return;
        const tracked = state.job && state.job.id === data.job_id;
        const progress = data.progress || {};
        const touches = progress.current_file === state.path || (progress.current_files || []).indexOf(state.path) !== -1
            || (progress.workers || []).some(function (w) { return w && w.current_file === state.path; });
        if (!tracked && !touches) return;
        state.job = Object.assign({}, tracked ? state.job : { id: data.job_id, kind: data.kind || '', name: '' }, { status: 'running', percent: progress.percent || 0 });
        renderJobBanner();
        if (!state.job.kind && !state.job.detailsRequested) {
            state.job.detailsRequested = true;
            const path = state.path;
            getJson('/api/jobs/' + encodeURIComponent(data.job_id)).then(function (res) {
                if (!res.ok || state.path !== path || !state.job || state.job.id !== data.job_id) return;
                if (['completed', 'failed', 'cancelled'].includes(res.data.status)) {
                    onJobEvent(res.data, true);
                    return;
                }
                state.job.kind = res.data.kind;
                state.job.name = res.data.library_name || '';
                renderJobBanner();
            }).catch(function () { /* Keep the neutral label when job details cannot be read. */ });
        }
    }

    function watchJobs() {
        if (jobsSocket || typeof window.io !== 'function') return;
        // Polling only, as app.js connects: a websocket pins a gunicorn thread for every open tab.
        jobsSocket = window.io('/jobs', { transports: ['polling'], reconnection: true });
        ['job_created', 'job_started', 'job_updated'].forEach(function (name) {
            jobsSocket.on(name, function (job) { onJobEvent(job, false, name); });
        });
        ['job_completed', 'job_failed', 'job_cancelled'].forEach(function (name) {
            jobsSocket.on(name, function (job) { onJobEvent(job, true); });
        });
        jobsSocket.on('job_progress', onJobProgress);
        // The Socket.IO manager reports a connection that dropped and came back; the first one isn't a "reconnect".
        jobsSocket.io?.on('reconnect', catchUp);
    }

    // A job that ended while the socket was down sent its event to nobody, so the file is read again.
    async function catchUp() {
        const path = state.path;
        if (!path) return;
        if (!state.adjust) {
            loadFile();
            if (state.scope === 'season') loadSeason();
            return;
        }
        // An edit is open: only the job banner is brought up to date.
        const res = await getJson('/api/inspector/file?path=' + encodeURIComponent(path)).catch(function () { return { ok: false }; });
        if (!res.ok || state.path !== path) return;
        state.job = res.data.job || null;
        renderJobBanner();
    }

    // -------------------------------------------------------------------- init

    function openFromUrl(replace) {
        const params = new URLSearchParams(window.location.search);
        const path = (params.get('path') || params.get('file') || '').trim();
        const bif = (params.get('bif') || '').trim();
        if (path.startsWith('/')) {
            openFile(path, { replace: replace, fromHistory: !replace, scope: params.get('view') === 'season' ? 'season' : 'episode' });
            return true;
        }
        if (bif) {
            openBif(bif, { replace: replace, fromHistory: !replace });
            return true;
        }
        const q = (params.get('q') || '').trim();
        if (q) {
            $('inspQuery').value = q;
            runSearch();
        }
        return false;
    }

    function init() {
        $('inspSectionNav').addEventListener('click', function (event) {
            const link = event.target.closest('a[href^="#"]');
            if (!link || link.hidden) return;
            const target = document.querySelector(link.getAttribute('href'));
            if (!target) return;
            event.preventDefault();
            target.scrollIntoView({ behavior: 'instant', block: 'start' });
            history.replaceState(history.state, '', link.getAttribute('href'));
        });
        const phone = window.matchMedia('(max-width: 575.98px)');
        const fitPlaceholder = function () {
            const input = $('inspQuery');
            if (!input.dataset.longPlaceholder) input.dataset.longPlaceholder = input.placeholder;
            input.placeholder = phone.matches ? input.dataset.shortPlaceholder : input.dataset.longPlaceholder;
        };
        fitPlaceholder();
        phone.addEventListener('change', fitPlaceholder);
        $('inspChipPath').addEventListener('click', function () {
            const input = $('inspQuery');
            if (!input.value.startsWith('/')) input.value = '/';
            input.focus();
        });
        $('inspChipSearch').addEventListener('click', function () { $('inspQuery').focus(); });
        renderRecent();
        $('inspQuery').addEventListener('input', queryChanged);
        $('inspQuery').addEventListener('keydown', function (e) {
            if (e.key !== 'Enter') return;
            const q = $('inspQuery').value.trim();
            if (q.startsWith('/')) {
                e.preventDefault();
                openFile(q, {});
            } else {
                clearTimeout(searchTimer);
                runSearch();
            }
        });
        $('inspScope').addEventListener('change', function () { if (state.query.length >= 2) runSearch(); });
        $('inspShowResults').addEventListener('click', function () { showSearch(true); });
        window.addEventListener('popstate', function () {
            if (!openFromUrl(false)) showSearch(false);
        });
        window.addEventListener('resize', function () {
            clearTimeout(resizeTimer);
            resizeTimer = setTimeout(function () {
                if (timeline) timeline.relayout();
                tidyAxes($('inspFile'));
            }, 150);
        });
        // mousedown, not click: a click that re-renders has already replaced its target when it reaches here.
        document.addEventListener('mousedown', function (e) {
            if (state.adjust && state.adjust.suggest && !e.target.closest('.insp-sugg')) closeSuggestions();
        });
        document.addEventListener('keydown', function (e) {
            if (e.key === 'Escape' && closeSuggestions()) e.preventDefault();
        });
        tooltips(document.getElementById('inspSearch'));
        loadServers();
        openFromUrl(true);
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
