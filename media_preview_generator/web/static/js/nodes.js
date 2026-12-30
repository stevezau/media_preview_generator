// Nodes page: the node list (polled while the page is visible), the Add node dialog and the node dialog (Overview,
// Media, Setup Health, Log, Settings). Everything goes through /api/nodes*; csrf_fetch.js adds the CSRF header.

(function () {
    'use strict';

    const POLL_MS = 10000;
    // While a card shows files running, so their percentages move.
    const RUNNING_POLL_MS = 3000;
    // Lines under one GPU or CPU; the rest are counted.
    const DEVICE_LINES_MAX = 8;
    // Check again: the server checks in the background, so the list is read again every second until no node is
    // still being checked (a node that doesn't answer takes up to ~40 s), giving up after a minute.
    const CHECK_POLL_MS = 1000;
    const CHECK_WAIT_MS = 60000;
    const LOG_LINES = 200;
    const DOCS_URL = 'https://mediapreviewgenerator.dev/remote-nodes/';
    const ROLE_WORKER = 'worker';
    const ROLE_PLEX_DB = 'plex_db';

    const $ = (sel, el) => (el || document).querySelector(sel);
    const $$ = (sel, el) => Array.from((el || document).querySelectorAll(sel));
    const esc = (value) => escapeHtml(value == null ? '' : String(value));

    const api = window.MPGShared.requestJson;
    const { errorText, infoIcon, health } = window.MPGShared;
    const { CONTAINERS, answers: factsAreCurrent, systemName } = window.NodeCommand;

    // Disabling the focused button drops focus to <body>, outside the dialog, where Esc and Tab no longer reach it;
    // focus goes back to the button once it works again.
    function enable(btn) {
        btn.disabled = false;
        if (!document.activeElement || document.activeElement === document.body) btn.focus();
    }

    // The first field in scope a user can type in: focus given there instead of falling to the page.
    function firstField(scope) {
        return $$('input, select, textarea', scope).find((el) => !el.disabled && el.getClientRects().length) || null;
    }

    function initTooltips(scope) {
        window._initBootstrapTooltips(scope);
    }

    // A tooltip open on an element that is about to be replaced would otherwise stay on screen.
    function disposeTooltips(scope) {
        if (scope) _disposeBootstrapTooltips(scope);
    }

    function pill(tone, text, extra) {
        const cls = tone && tone !== 'off' ? ` ${tone}` : '';
        const attrs = extra && extra.title ? ` title="${esc(extra.title)}"` : '';
        return `<span class="pill${cls}${extra && extra.mono ? ' mono' : ''}"${attrs}>${esc(text)}</span>`;
    }

    // ---------- facts about a node ---------------------------------------------------------------------------

    // In these the card says what is wrong, and its Fix opens the tab where the fix is.
    const FIX_TAB = {
        access_problem: 'media',
        key_refused: 'settings',
        update_needed: 'health',
        gpu_lost: 'health',
        no_ffmpeg: 'health',
        temp_problem: 'health',
        offline: 'health',
        // Its Remove button is there.
        duplicate: 'settings',
    };
    const NODE_TABS = ['overview', 'media', 'health', 'log', 'settings'];

    // [tone, chip text], from the names and colours every page uses (app.js NODE_STATES, read when used: this file
    // loads before app.js); here Ready gets a tick.
    function stateOf(node) {
        const state = (window.NODE_STATES || {})[node.state];
        if (!state) return ['off', node.state || 'Unknown'];
        return [state.tone, node.state === 'ready' ? `✓ ${state.label}` : state.label];
    }

    // Only these can have files running on them.
    const TAKES_FILES = ['ready', 'gpu_lost', 'access_problem'];
    // Only these give workers: in every other state the node gets no work at all, CPU work included.
    const GIVES_WORKERS = ['ready', 'gpu_lost'];

    // A linked node calls this app, which has no address for it.
    function isLinked(node) {
        return node.connects === 'node';
    }

    function connectionText(node) {
        if (factsAreCurrent(node)) return 'Connected';
        const called = ago(node.last_called);
        return called ? `Last called ${called}` : 'Not called yet';
    }

    // Where the node is: its address, or whether it is connected.
    function whereText(node) {
        return isLinked(node) ? connectionText(node) : (node.url || '');
    }

    function filesRunningText(node) {
        if (!isWorker(node) || !TAKES_FILES.includes(node.state)) return '';
        const files = work(node, 'running').length;
        return files ? `${files} ${files === 1 ? 'file' : 'files'} running` : 'idle';
    }

    function roles(node) {
        return Array.isArray(node.roles) ? node.roles : [];
    }

    function isWorker(node) {
        return roles(node).includes(ROLE_WORKER);
    }

    function isPlexDb(node) {
        return roles(node).includes(ROLE_PLEX_DB);
    }

    function gpus(node) {
        return Array.isArray(node.gpus) ? node.gpus : [];
    }

    function formatBytes(bytes) {
        const n = Number(bytes);
        if (!Number.isFinite(n) || n < 0) return '';
        const gb = n / 1e9;
        if (gb >= 10) return `${Math.round(gb)} GB`;
        if (gb >= 1) return `${gb.toFixed(1)} GB`;
        return `${Math.round(n / 1e6)} MB`;
    }

    // ``seconds`` is epoch seconds; nothing for a moment that never happened.
    function ago(seconds) {
        const t = Number(seconds);
        return t ? relativeTimeText(t * 1000) : '';
    }

    function nameOf(item) {
        return (item && (item.name || item.id)) || '';
    }

    // "Worker group: GPUs", "Worker groups: GPUs, CPU Workers"; '' without items.
    function named(kind, items, { separator = ': ', show = (name) => name } = {}) {
        const names = (items || []).map(nameOf).filter(Boolean).map(show);
        return names.length ? `${kind}${names.length > 1 ? 's' : ''}${separator}${names.join(', ')}` : '';
    }

    // Inside a sentence the quotes keep a name apart from its words: worker groups "GPUs", "Night".
    function quoted(kind, items) {
        return named(kind, items, { separator: ' ', show: (name) => `"${name}"` });
    }

    // Who uses the machine, from used_by ({groups: [{id, name}], servers: [{id, name}]}): "Worker groups: GPUs, CPU
    // Workers"; '' for nobody.
    function usedByText(usedBy) {
        const { groups, servers } = usedBy || {};
        return [named('Worker group', groups), named('Plex server', servers)].filter(Boolean).join(' · ');
    }

    function roleChips(node) {
        let html = '';
        if (isWorker(node)) html += pill('role', 'Worker');
        if (isPlexDb(node)) html += pill('role', 'Plex database');
        return html;
    }

    // ---------- list ---------------------------------------------------------------------------------------------

    const page = { nodes: [], thisApp: null, appVersion: '', appCommit: '', appReleased: false, loaded: false, timer: null, loading: false, checking: false, openId: null, writes: 0, pausing: new Set() };

    function nodeIcon(node) {
        const system = systemName(node);
        if (system) return system === 'Windows' ? 'bi-windows' : 'bi-apple';
        if (!isWorker(node) && isPlexDb(node)) return 'bi-database';
        return 'bi-pc-display-horizontal';
    }

    // A Ready card whose Setup Health still has rows to fix says how many, in the Servers page's words.
    function toFixButton(node) {
        const counts = node.to_fix || {};
        const mustFix = Number(counts.must_fix) || 0;
        const recommended = Number(counts.recommended) || 0;
        if (node.state !== 'ready' || (!mustFix && !recommended)) return '';
        const [tone, text] = mustFix ? ['bad', `${mustFix} must fix`] : ['warn', `${recommended} recommended`];
        return `<button type="button" class="pill ${tone} nd-to-fix" data-act="health" title="Open Setup Health" aria-label="${esc(node.name || node.id)}: ${text}">${text}</button>`;
    }

    // A list of the row that says what its workers do: "workers" or "running".
    function work(row, key) {
        return row && Array.isArray(row[key]) ? row[key] : [];
    }

    // lspci names (Intel/AMD on Linux) carry the marketing name in their last [brackets]:
    // "Intel Corporation Raptor Lake-S GT1 [UHD Graphics 770] (rev 04)" is a UHD Graphics 770.
    function gpuModel(fullName) {
        const brackets = fullName.match(/\[([^\]]+)\][^[]*$/);
        return brackets ? brackets[1] : fullName;
    }

    // Every GPU of a machine and its CPU (device null), each with its workers and the files they hold.
    function devicesOf(row) {
        const cores = Number((row.cpu || {}).cores) || 0;
        const devices = gpus(row).map((gpu) => {
            const fullName = gpu.name || gpu.device || gpu.type || 'GPU';
            const failed = gpu.status && gpu.status !== 'ok';
            return { device: gpu.device, icon: 'bi-gpu-card', name: gpuModel(fullName), fullName, failed, error: gpu.error || '' };
        });
        const cpu = cores ? `CPU, ${cores} ${cores === 1 ? 'core' : 'cores'}` : 'CPU';
        devices.push({ device: null, icon: 'bi-cpu', name: cpu, fullName: cpu });
        // A GPU that left the machine while its workers finish their files.
        work(row, 'running').forEach(({ device }) => {
            if (!devices.some((d) => d.device === device)) devices.push({ device, icon: 'bi-gpu-card', name: device, fullName: device });
        });
        return devices.map((d) => {
            const files = work(row, 'running').filter((file) => file.device === d.device);
            const workers = work(row, 'workers').find((entry) => entry.device === d.device);
            return { ...d, files, count: Math.max(files.length, workers ? Number(workers.count) || 0 : 0) };
        });
    }

    function fileLine(file) {
        const kind = window._jobKind(file.kind);
        const percent = Math.min(100, Math.max(0, Math.round(Number(file.percent) || 0)));
        return `<li class="nd-run" data-kind="${esc(kind.key)}"><i class="bi ${kind.icon}" title="${esc(kind.label)}" aria-hidden="true"></i>`
            + `<span class="nd-run-title" title="${esc(file.title)}">${esc(file.title)}<span class="visually-hidden">, ${esc(kind.label)}</span></span>`
            + `<span class="nd-run-pct"${file.on_cpu ? ' title="The GPU could not do this file, so the CPU does it"' : ''}>${file.on_cpu ? 'on CPU, ' : ''}${percent}%</span>`
            + `<span class="nd-run-bar" aria-hidden="true"><span style="width: ${percent}%"></span></span></li>`;
    }

    // One column: a line per worker, so a card keeps its height while its workers go from file to file.
    function deviceColumn({ icon, name, fullName, failed, error, files, count }) {
        const busy = files.length;
        const lines = files.slice(0, DEVICE_LINES_MAX).map(fileLine);
        const more = busy - lines.length;
        if (more) {
            lines.push(`<li class="nd-faint">and ${more} more</li>`);
        } else if (busy) {
            const free = Math.min(count, DEVICE_LINES_MAX) - busy;
            for (let i = 0; i < free; i++) lines.push('<li class="nd-run free"><span class="nd-run-title">Free</span><span class="nd-run-bar"></span></li>');
        }
        let use = 'No workers';
        if (busy) use = `${busy} of ${count} busy`;
        else if (failed) use = 'Not working';
        else if (count) use = `${count} ${count === 1 ? 'worker' : 'workers'}, idle`;
        return `<div class="nd-dev"><h3><i class="bi ${icon}" aria-hidden="true"></i><span class="nd-dev-name" title="${esc(fullName)}">${esc(name)}</span>`
            + `<span class="nd-dev-use${failed ? ' warn' : ''}"${error ? ` title="${esc(error)}"` : ''}>${use}</span></h3>`
            + `${lines.length ? `<ul>${lines.join('')}</ul>` : ''}</div>`;
    }

    // Every GPU and CPU of a machine that gives workers; of any other only those with files to finish.
    function deviceColumns(row, givesWorkers) {
        return devicesOf(row).filter((d) => givesWorkers || d.files.length).map(deviceColumn).join('');
    }

    function sentence(text) {
        return /[.!?…]$/.test(text) ? text : `${text}.`;
    }

    // What the workers of a machine do, in a sentence.
    function workText(row, idle) {
        const files = work(row, 'running').length;
        return files ? `${row.enabled === false ? 'Finishing' : 'Running'} ${files} ${files === 1 ? 'file' : 'files'}.` : idle;
    }

    function idleText(node) {
        // A paused node's line says what that means instead.
        if (!isWorker(node) || node.state === 'disabled') return '';
        if (!((node.used_by || {}).groups || []).length) return 'Not in a worker group yet.';
        return GIVES_WORKERS.includes(node.state) ? 'Nothing to do right now.' : 'Worker node.';
    }

    // The rest of the line under a node's name.
    function factsText(node) {
        const facts = [];
        if (isPlexDb(node)) {
            const servers = ((node.used_by || {}).servers || []).map(nameOf).filter(Boolean);
            facts.push(servers.length ? `Opens Plex's database for ${servers.join(', ')}` : 'Not used by a Plex server yet');
        }
        if (node.state === 'disabled') {
            facts.push(isWorker(node) ? 'Takes no new files until you resume it' : 'Not used until you resume it');
        } else if (node.reason && !FIX_TAB[node.state]) {
            // A problem's reason is in its strip.
            facts.push(node.reason);
        }
        if (!factsAreCurrent(node) && node.state !== 'disabled') {
            const seen = ago(node.last_seen);
            if (isLinked(node)) facts.push(connectionText(node));
            else if (seen) facts.push(`Last answered ${seen}`);
        }
        if (node.version) facts.push(`Version ${node.version}`);
        return facts.map(sentence).join(' ');
    }

    // Filled apart from its card: files and percentages change at every read, and replacing the card with them would
    // swap its buttons out from under a click.
    function fillWork(card, text, columns) {
        const line = $('.nd-work', card);
        const devices = $('.nd-devs', card);
        if (line.textContent !== text) line.textContent = text;
        if (devices._markup === columns) return;
        devices.innerHTML = columns;
        devices._markup = columns;
    }

    // The part every machine's card has: its icon, name, chips, the line under them and its buttons.
    function cardHead({ icon, system = '', name, badge = '', chips, facts, actions }) {
        return `
                <header class="nd-head">
                    <span class="nd-ico" aria-hidden="true"${system ? ` title="${system}"` : ''}><i class="bi ${icon}"></i></span>
                    <div class="nd-id">
                        <div class="nd-title"><h2 class="nd-name" title="${name}">${name}</h2>${badge}<div class="nd-status">${chips}</div></div>
                        <p class="nd-sub"><span class="nd-work" aria-live="off"></span> ${esc(facts)}</p>
                    </div>
                    <div class="nd-acts">${actions}</div>
                </header>`;
    }

    function pauseButton(node, name) {
        const paused = node.enabled === false;
        const word = paused ? 'Resume' : 'Pause';
        const busy = page.pausing.has(String(node.id)) ? ' aria-disabled="true"' : '';
        return `<button type="button" class="btn btn-sm btn-outline-secondary nd-pause" data-act="pause" aria-label="${word} ${name}"${busy}><i class="bi ${paused ? 'bi-play-fill' : 'bi-pause-fill'}" aria-hidden="true"></i>${word}</button>`;
    }

    // What is wrong with the node, on its own line under the card's facts, with what to do about it.
    function problemStrip(node) {
        if (!FIX_TAB[node.state]) return '';
        const [tone, text] = stateOf(node);
        const name = esc(node.name || node.id);
        // A node behind this app is updated from here; one ahead of it waits for the app's own update.
        const [act, label] = node.state === 'update_needed' && node.cause !== 'app_behind' ? ['update', 'Update'] : ['fix', 'Fix'];
        const checkText = node.checking ? 'Checking…' : 'Check again';
        // An offline node is checked less and less often: someone who just fixed it needn't wait. One that calls the
        // app is noticed when it calls. aria-disabled keeps the focus on the button while it checks.
        const check = node.state === 'offline' && !isLinked(node)
            ? `<button type="button" class="btn btn-sm btn-outline-secondary" data-act="check" aria-label="${checkText}: ${name}"${node.checking ? ' aria-disabled="true"' : ''}>${checkText}</button>`
            : '';
        return `
                <div class="nd-problem ${tone}">
                    <i class="bi bi-exclamation-circle-fill" aria-hidden="true"></i>
                    <span>${esc(node.reason || text)}</span>
                    ${check}
                    <button type="button" class="btn btn-sm btn-warning" data-act="${act}" aria-label="${label} ${name}">${label}</button>
                </div>`;
    }

    function nodeRow(node) {
        const [tone, text] = stateOf(node);
        const name = esc(node.name || node.id);
        const head = cardHead({
            icon: nodeIcon(node),
            system: systemName(node),
            name,
            chips: `${pill(tone, text)}${toFixButton(node)}`,
            facts: factsText(node),
            actions: `${pauseButton(node, name)}
                    <button type="button" class="btn btn-sm btn-outline-secondary" data-act="edit" aria-label="Edit ${name}"><i class="bi bi-pencil me-1" aria-hidden="true"></i>Edit</button>
                    <button type="button" class="ibtn danger" data-act="remove" aria-label="Remove ${name}" title="Remove"><i class="bi bi-trash" aria-hidden="true"></i></button>`,
        });
        return `
            <article class="card nd-row${node.enabled === false ? ' off' : ''}" id="node-${esc(node.id)}" data-id="${esc(node.id)}" data-state="${esc(node.state || '')}">${head}${problemStrip(node)}
                <div class="nd-devs" aria-live="off"></div>
            </article>`;
    }

    // This app's own machine, shown like a node so every machine with workers is on the page. It isn't one: it has
    // no id, never goes to a /api/nodes/<id> route, and has nothing to open, edit or remove here.
    function thisAppRow() {
        const mainTip = "The machine running this app. It keeps the queue and settings and runs its own workers. It can't be edited or removed here.";
        const head = cardHead({
            icon: 'bi-house-door',
            name: 'This app',
            badge: `<span class="pill role nd-main" tabindex="0" data-bs-toggle="tooltip" data-bs-placement="top" title="${esc(mainTip)}">Main <i class="bi bi-info-circle" aria-hidden="true"></i></span>`,
            chips: pill('ok', '✓ Running'),
            facts: page.appVersion ? `Version ${page.appVersion}.` : '',
            actions: '<a class="btn btn-sm btn-outline-secondary nd-workers" href="/settings#section-workers">Change workers</a>',
        });
        return `
            <article class="card nd-row nd-this-app" data-state="running">${head}
                <div class="nd-devs" aria-live="off"></div>
            </article>`;
    }

    function renderThisApp() {
        const host = $('#thisAppList');
        if (!host || !page.thisApp) return;
        const html = thisAppRow();
        if (host._markup !== html) {
            const hadFocus = host.contains(document.activeElement);
            disposeTooltips(host);
            host.innerHTML = html;
            host._markup = html;
            initTooltips(host);
            if (hadFocus) $('.nd-workers', host).focus();
        }
        fillWork(host, workText(page.thisApp, 'Nothing to do right now.'), deviceColumns(page.thisApp, true));
    }

    function emptyState() {
        return `
            <div class="nd-empty">
                <span class="nd-ico" aria-hidden="true"><i class="bi bi-pc-display-horizontal"></i></span>
                <strong>No nodes yet</strong>
                <p>A node is another machine running this app in node mode. It can lend its GPU or CPU to your workers, or open Plex's database on the machine where Plex runs.</p>
                <a href="${DOCS_URL}" target="_blank" rel="noopener">How to run a node <i class="bi bi-box-arrow-up-right"></i></a>
                <button type="button" class="btn btn-primary nd-add"><i class="bi bi-plus-lg me-1"></i>Add node</button>
            </div>`;
    }

    // A poll redraws only the rows that changed, and a redrawn row hands keyboard focus to the same button in it, or
    // to Edit when that one is gone: replacing every row every poll dropped a keyboard user's focus to the page.
    function renderRows(list) {
        const old = new Map($$(':scope > .nd-row', list).map((el) => [el.dataset.id, el]));
        $$(':scope > :not(.nd-row)', list).forEach((el) => el.remove());
        let before = list.firstElementChild;
        page.nodes.forEach((node) => {
            const html = nodeRow(node);
            let el = old.get(String(node.id));
            old.delete(String(node.id));
            if (!el || el._markup !== html) {
                const tpl = document.createElement('template');
                tpl.innerHTML = html.trim();
                const fresh = tpl.content.firstElementChild;
                fresh._markup = html;
                const held = el && el.contains(document.activeElement) ? document.activeElement.dataset.act : undefined;
                if (el) {
                    disposeTooltips(el);
                    if (before === el) before = fresh;
                    el.replaceWith(fresh);
                }
                initTooltips(fresh);
                if (held) ($(`[data-act="${held}"]`, fresh) || $('[data-act="edit"]', fresh)).focus();
                el = fresh;
            }
            fillWork(el, workText(node, idleText(node)), deviceColumns(node, isWorker(node) && GIVES_WORKERS.includes(node.state)));
            if (el !== before) list.insertBefore(el, before);
            before = el.nextElementSibling;
        });
        old.forEach((el) => {
            disposeTooltips(el);
            el.remove();
        });
    }

    function renderList() {
        const list = $('#nodeList');
        if (!list) return;
        renderThisApp();
        if (page.nodes.length) {
            renderRows(list);
        } else {
            disposeTooltips(list);
            list.innerHTML = emptyState();
        }
        const checkNow = $('#nodesCheckNow');
        // With no node there is nothing to check: the button is hidden, not left greyed out.
        if (checkNow) {
            checkNow.disabled = !page.nodes.length || page.checking;
            checkNow.classList.toggle('d-none', !page.nodes.length);
        }
    }

    // Answers the rows it showed, or null when it read nothing (a read already under way, or a failed one).
    async function loadNodes() {
        if (page.loading) return null;
        page.loading = true;
        let r;
        let writes;
        // An answer asked for before a save or removal here is the old list: it is read again.
        do {
            writes = page.writes;
            r = await api('GET', '/api/nodes');
        } while (r.ok && writes !== page.writes);
        page.loading = false;
        if (!r.ok) {
            // A failed poll keeps the list already on screen; only the first load shows the error.
            if (!page.loaded) {
                $('#nodeList').innerHTML = `<div class="nd-state"><div class="alert alert-danger mb-0">${esc(errorText(r, "Couldn't load nodes"))}</div></div>`;
            }
            return null;
        }
        page.nodes = Array.isArray(r.data && r.data.nodes) ? r.data.nodes : [];
        page.appVersion = (r.data && r.data.app_version) || '';
        page.appCommit = (r.data && r.data.app_commit) || '';
        page.appReleased = Boolean(r.data && r.data.app_released);
        page.thisApp = (r.data && r.data.this_app) || null;
        const first = !page.loaded;
        page.loaded = true;
        renderList();
        schedulePoll();
        if (page.openId) refreshOpenNode();
        if (first) openFromHash();
        return page.nodes;
    }

    function nodeById(id) {
        return page.nodes.find((n) => String(n.id) === String(id)) || null;
    }

    function replaceNode(row) {
        if (!row || !row.id) return;
        const at = page.nodes.findIndex((n) => String(n.id) === String(row.id));
        if (at >= 0) page.nodes[at] = row;
        else page.nodes.push(row);
        page.writes++;
        renderList();
    }

    function dropNode(id) {
        page.nodes = page.nodes.filter((n) => String(n.id) !== String(id));
        page.writes++;
        renderList();
    }

    // Reads the list until the nodes just asked for (their rows as the app answered) are checked. Only reads begun
    // after the request say so (a poll already under way doesn't).
    async function untilChecked(asked) {
        const ids = asked.map((n) => String(n.id));
        const until = Date.now() + CHECK_WAIT_MS;
        let rows = asked;
        while (rows.some((n) => n.checking && ids.includes(String(n.id))) && Date.now() < until) {
            await new Promise((resolve) => setTimeout(resolve, CHECK_POLL_MS));
            rows = (await loadNodes()) || rows;
        }
    }

    async function checkOne(node) {
        if (node.checking) return;
        const name = node.name || node.id;
        const r = await api('POST', `/api/nodes/${encodeURIComponent(node.id)}/check`);
        if (r.status === 404) {
            nodeRemoved(node.id, name);
            return;
        }
        if (!r.ok) {
            showFailure(`check ${name}`, errorText(r, 'The check did not start'));
            return;
        }
        replaceNode(r.data);
        await untilChecked([r.data]);
    }

    async function checkAll() {
        const btn = $('#nodesCheckNow');
        page.checking = true;
        btn.disabled = true;
        btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Checking…';
        const r = await api('POST', '/api/nodes/check');
        if (!r.ok) showFailure('check the nodes', errorText(r, 'The check did not start'));
        await untilChecked(r.ok && r.data && Array.isArray(r.data.nodes) ? r.data.nodes : []);
        page.checking = false;
        btn.innerHTML = '<i class="bi bi-arrow-repeat me-1"></i>Check again';
        if (page.nodes.length) enable(btn);
        else btn.disabled = true;
        await loadNodes();
    }

    // Set again after each read, at the pace what was read calls for; also before one, so a failed read is tried again.
    function schedulePoll() {
        clearTimeout(page.timer);
        const wait = [page.thisApp, ...page.nodes].some((row) => work(row, 'running').length) ? RUNNING_POLL_MS : POLL_MS;
        page.timer = setTimeout(() => {
            schedulePoll();
            if (!document.hidden) loadNodes();
        }, wait);
    }

    async function togglePause(node) {
        const id = String(node.id);
        if (page.pausing.has(id)) return;
        const pause = node.enabled !== false;
        const name = node.name || node.id;
        page.pausing.add(id);
        renderList();
        const r = await api('PUT', `/api/nodes/${encodeURIComponent(node.id)}`, { enabled: !pause });
        page.pausing.delete(id);
        if (r.status === 404) {
            nodeRemoved(node.id, name);
            return;
        }
        if (!r.ok) {
            renderList();
            showFailure(`${pause ? 'pause' : 'resume'} ${name}`, errorText(r, "The app didn't save it"));
            return;
        }
        replaceNode(r.data);
    }

    function openUpdate(node) {
        const id = node.id;
        const name = node.name || node.id;
        window.NodeUpdate.open(node, {
            appVersion: page.appVersion,
            appCommit: page.appCommit,
            appReleased: page.appReleased,
            onRow: replaceNode,
            onRemoved: () => nodeRemoved(id, name),
        });
    }

    function openFromHash() {
        const hash = decodeURIComponent((window.location.hash || '').slice(1));
        if (hash === 'add') {
            openAdd();
            return;
        }
        // The link on a Plex server's Connection tab names that server.
        const [toPlexDb, serverId] = /^add-plex-db(?:-(.+))?$/.exec(hash) || [];
        if (toPlexDb) {
            openAdd('plexdb', serverId);
            return;
        }
        if (!hash.startsWith('node-')) return;
        // "node-<id>", "node-<id>/<tab>", or "node-<id>/media/test" (the bell's Test access: open Media and run it).
        const [id, tab, action] = hash.slice('node-'.length).split('/');
        if (!nodeById(id)) return;
        const row = document.getElementById(`node-${id}`);
        if (row) row.scrollIntoView({ block: 'center' });
        openNode(id, NODE_TABS.includes(tab) ? tab : undefined);
        if (tab === 'media' && action === 'test' && isWorker(nodeById(id))) detail.editor.test();
    }

    // ---------- path mappings + Test access ------------------------------------------------------------------------

    // Why the node didn't see a file, from the access check's reason.
    const NOT_VISIBLE = {
        unmapped: 'no mapping covers this folder',
        outside_roots: 'it resolves to a folder no mapping covers. If it\'s a link, add a row for the folder it points into',
        missing: 'not found on the node',
        different_file: 'a different file is at that path (size or modified time differ)',
        unreadable: "the node can't read it",
    };

    // A mapping row's app folder as protocol.py app_folder reads it: no trailing separators, "/" stays "/".
    function appFolder(prefix) {
        const raw = String(prefix || '');
        return raw.replace(/[/\\]+$/, '') || (raw ? '/' : '');
    }

    function isUnder(path, prefix) {
        const p = String(path || '');
        const folder = appFolder(prefix);
        return !!folder && (p === folder || p.startsWith(folder === '/' ? '/' : `${folder}/`));
    }

    // What to do first when there is no library to map, from media_setup ({servers, libraries}).
    function noLibrariesHtml(setup) {
        const servers = setup && Number(setup.servers);
        if (servers) {
            return `No server has libraries loaded yet. <a href="/servers">Refresh libraries on Servers</a> first.`;
        }
        return 'No server yet. <a href="/servers">Add a server</a> first.';
    }

    // One editor for Add node step 2 and the node dialog's Media tab.
    function createMappingEditor(root, { getNodeId, onChange, onTested }) {
        root.innerHTML = `
            <div class="nd-map">
                <div class="nd-map-head">
                    <h3>Where <span class="nd-map-name"></span> sees your media</h3>
                    <button type="button" class="btn btn-sm btn-outline-secondary nd-test"><i class="bi bi-play-fill me-1"></i>Test access</button>
                    <button type="button" class="info-icon" tabindex="0" data-bs-toggle="tooltip" data-bs-placement="top" title="Checks real files from each library on the node." data-explain-title="Test access" data-explain-template="infoNodeTestAccessTpl" aria-label="About Test access"><i class="bi bi-info-circle"></i></button>
                </div>
                <div class="nd-map-cols">
                    <span>Path on this app ${infoIcon('Where this app sees a library folder, inside its own container.')}</span><span></span>
                    <span>Path on the node ${infoIcon('Where the node sees that same folder on its machine.')}</span><span></span>
                </div>
                <div class="nd-map-rows"></div>
                <div><button type="button" class="btn btn-sm btn-outline-secondary nd-add-row"><i class="bi bi-plus-lg me-1"></i>Add row</button></div>
                <div class="sm-warnline bad d-none nd-map-error" role="alert"></div>
                <div class="nd-map-results" aria-live="polite"></div>
            </div>`;
        // This script runs after app.js has set up the page's tooltips, so the ones just added need their own pass.
        initTooltips(root);
        const rows = $('.nd-map-rows', root);
        const results = $('.nd-map-results', root);
        const errorLine = $('.nd-map-error', root);
        let lastLibraries = [];
        // Bumped whenever the rows are replaced (another node, or another opening): a test still under way then
        // answers about rows that are gone.
        let generation = 0;

        function changed() {
            if (typeof onChange === 'function') onChange();
        }

        function addRow(mapping) {
            const m = mapping || {};
            const row = document.createElement('div');
            row.className = 'nd-map-row';
            // The mini labels stand in for the column headers on a phone, where the fields stack.
            row.innerHTML = `
                <span class="nd-mini-lab nd-mini-app" aria-hidden="true">Path on this app</span>
                <input type="text" class="form-control font-monospace nd-app" aria-label="Path on this app" placeholder="/data/Movies" value="${esc(m.app_prefix)}">
                <span class="nd-arrow" aria-hidden="true">→</span>
                <span class="nd-mini-lab nd-mini-node" aria-hidden="true">Path on the node</span>
                <input type="text" class="form-control font-monospace nd-node" aria-label="Path on the node" placeholder="/mnt/nas/Movies" value="${esc(m.node_prefix)}">
                <div class="nd-chip-slot"></div>
                <button type="button" class="btn btn-sm btn-outline-danger nd-remove" aria-label="Remove mapping" title="Remove mapping"><i class="bi bi-x-lg"></i></button>`;
            $('.nd-remove', row).addEventListener('click', () => {
                // The removed button took focus with it, to the page, where Esc no longer closes the dialog.
                const neighbour = row.nextElementSibling || row.previousElementSibling;
                row.remove();
                if (!rows.children.length) addRow();
                changed();
                (neighbour ? $('.nd-remove', neighbour) : $('.nd-add-row', root)).focus();
            });
            rows.appendChild(row);
            return row;
        }

        // Long paths share a prefix, so show each field's end (the folder that differs) and the whole path on hover.
        // Only works on a visible field: callers run it again once the editor is on screen.
        function revealEnds() {
            $$('.nd-map-row input', rows).forEach((input) => {
                input.title = input.value;
                input.scrollLeft = input.scrollWidth;
            });
        }

        function testButton(testing) {
            const btn = $('.nd-test', root);
            btn.disabled = testing;
            btn.innerHTML = testing
                ? '<span class="spinner-border spinner-border-sm me-1"></span>Testing…'
                : '<i class="bi bi-play-fill me-1"></i>Test access';
        }

        function set(mappings) {
            generation++;
            testButton(false);
            rows.innerHTML = '';
            results.innerHTML = '';
            errorLine.classList.add('d-none');
            lastLibraries = [];
            const list = Array.isArray(mappings) ? mappings.filter((m) => m && (m.app_prefix || m.node_prefix)) : [];
            if (list.length) list.forEach(addRow);
            else addRow();
            initTooltips(root);
            requestAnimationFrame(revealEnds);
        }

        // null (with the half-filled field marked) when a row has only one side.
        function read() {
            const out = [];
            let incomplete = null;
            $$('.nd-map-row', rows).forEach((row) => {
                const app = $('.nd-app', row);
                const node = $('.nd-node', row);
                app.classList.remove('is-invalid');
                node.classList.remove('is-invalid');
                const a = app.value.trim();
                const n = node.value.trim();
                if (!a && !n) return;
                if (!a || !n) {
                    (a ? node : app).classList.add('is-invalid');
                    incomplete = incomplete || (a ? node : app);
                    return;
                }
                out.push({ app_prefix: a, node_prefix: n });
            });
            if (incomplete) {
                showError('Fill in both paths, or remove the row.');
                incomplete.focus();
                return null;
            }
            errorLine.classList.add('d-none');
            return out;
        }

        function showError(text) {
            errorLine.textContent = text;
            errorLine.classList.toggle('d-none', !text);
        }

        function rowFor(appRoot) {
            let best = null;
            let bestLen = -1;
            $$('.nd-map-row', rows).forEach((row) => {
                const prefix = appFolder($('.nd-app', row).value.trim());
                if (isUnder(appRoot, prefix) && prefix.length > bestLen) {
                    best = row;
                    bestLen = prefix.length;
                }
            });
            return best;
        }

        // Library names more than one server uses (every Plex has its "Films"): those chips and cards name the server.
        let repeatedNames = new Set();

        function libraryLabel(lib) {
            return repeatedNames.has(lib.library) && lib.server ? `${lib.library} (${lib.server})` : lib.library;
        }

        function libraryChip(lib) {
            const files = Array.isArray(lib.files) ? lib.files : [];
            const checked = Number.isFinite(Number(lib.checked)) ? Number(lib.checked) : files.length;
            const seen = files.filter((f) => f.ok).length;
            const title = [lib.server, lib.app_root].filter(Boolean).join(' · ');
            const name = libraryLabel(lib);
            if (lib.outcome === 'empty') return pill('off', `${name}: no files to test`, { title });
            const ok = lib.outcome === 'ok';
            const count = checked ? ` ${seen}/${checked}` : '';
            return pill(ok ? 'ok' : 'bad', `${ok ? '✓' : '✗'} ${name}${count}`, { title });
        }

        function failureCard(lib, index) {
            const files = Array.isArray(lib.files) ? lib.files : [];
            const bad = files.find((f) => !f.ok) || {};
            // A library with no files sampled failed on this app's side, and one the node lacks entirely is said
            // so plainly; either way its error says why.
            // A link's own message names the folder it points into, which the user has to map.
            const why = lib.error || (bad.kind === 'outside_roots' && bad.message) || NOT_VISIBLE[bad.kind] || bad.message
                || 'not visible on the node';
            const tried = bad.node_path || bad.path || '';
            let html = `<div class="nd-fail" data-library="${esc(lib.library)}">`
                + `<div><span class="nd-fail-h">${esc(libraryLabel(lib))}: ${esc(String(why).replace(/\.$/, ''))}.</span>`
                + (tried ? ` <span class="text-muted">Tried</span> <span class="nd-mono">${esc(tried)}</span>` : '')
                + '</div>';
            const nearby = lib.nearby && typeof lib.nearby === 'object' ? lib.nearby : {};
            Object.keys(nearby).forEach((dir) => {
                const names = Array.isArray(nearby[dir]) ? nearby[dir] : [];
                html += `<div class="nd-found-row"><span class="nd-faint">Folders the node does see under <span class="nd-mono">${esc(dir)}</span>:</span>`
                    + (names.length ? names.slice(0, 12).map((n) => pill('off', n, { mono: true })).join('') : '<span class="nd-faint">none</span>')
                    + '</div>';
            });
            if (lib.suggestion && lib.suggestion.to) {
                html += '<div class="nd-found-row">'
                    + `<span class="nd-diff">${lib.suggestion.from ? `<s>${esc(lib.suggestion.from)}</s> → ` : ''}<b>${esc(lib.suggestion.to)}</b></span>`
                    + `<button type="button" class="btn btn-sm btn-primary nd-use" data-index="${index}">Use this</button></div>`;
            }
            return `${html}</div>`;
        }

        function skippedNote(skipped) {
            if (!skipped.length) return '';
            // A result is one folder: a library with two folders is still one library skipped.
            const byLibrary = new Map();
            skipped.forEach((lib) => {
                const name = [lib.server, lib.library].filter(Boolean).join(' · ');
                if (!byLibrary.has(name)) byLibrary.set(name, lib.error);
            });
            const count = byLibrary.size;
            const items = Array.from(byLibrary, ([name, error]) => `<li><b>${esc(name)}</b> <span class="nd-faint">${esc(error)}</span></li>`).join('');
            return `<details class="nd-note nd-skipped"><summary><i class="bi bi-info-circle" aria-hidden="true"></i>`
                + `${count} ${count === 1 ? 'library' : 'libraries'} skipped: this app can't open ${count === 1 ? 'it' : 'them'}.</summary>`
                + `<ul>${items}</ul><a href="/servers">Fix on Servers</a></details>`;
        }

        function unmappedNote(unmapped) {
            if (!unmapped.length) return '';
            const items = unmapped.map((lib) => `<li><b>${esc(libraryLabel(lib))}</b> <span class="nd-faint">${esc(lib.error)}</span></li>`).join('');
            return `<details class="nd-note nd-skipped"><summary><i class="bi bi-info-circle" aria-hidden="true"></i>`
                + `${unmapped.length} ${unmapped.length === 1 ? 'library is' : 'libraries are'} not mapped on this node.</summary><ul>${items}</ul></details>`;
        }

        function note(html) {
            results.innerHTML = html ? `<div class="sm-hint nd-map-note">${html}</div>` : '';
        }

        function renderResults(libraries, setup) {
            lastLibraries = libraries;
            const servers = {};
            libraries.forEach((lib) => { (servers[lib.library] = servers[lib.library] || new Set()).add(lib.server); });
            repeatedNames = new Set(Object.keys(servers).filter((name) => servers[name].size > 1));
            revealEnds();
            $$('.nd-chip-slot', rows).forEach((slot) => { slot.innerHTML = ''; });
            if (!libraries.length) {
                note(`No libraries to test yet. ${noLibrariesHtml(setup)}`);
                return;
            }
            // A library this app couldn't sample itself was never asked about: not the node's problem, so they all
            // share one collapsed note instead of a chip and a red card each.
            const unmapped = libraries.filter((lib) => lib.outcome === 'unmapped');
            const skipped = libraries.filter((lib) => lib.outcome === 'skipped');
            const loose = [];
            libraries.forEach((lib) => {
                if (skipped.includes(lib) || unmapped.includes(lib)) return;
                const row = rowFor(lib.app_root);
                if (row) $('.nd-chip-slot', row).insertAdjacentHTML('beforeend', libraryChip(lib));
                else loose.push(libraryChip(lib));
            });
            // A library with no video yet has nothing to test; its chip says so and it isn't a failure.
            const passed = (lib) => ['ok', 'empty', 'skipped', 'unmapped'].includes(lib.outcome);
            const failures = libraries.map((lib, i) => (passed(lib) ? '' : failureCard(lib, i))).join('');
            const allOk = libraries.every(passed) && skipped.length + unmapped.length < libraries.length;
            const okText = skipped.length ? 'The node sees every library it was asked about, same files.' : 'The node sees every library, same files.';
            results.innerHTML = (loose.length ? `<div class="nd-lib-chips">${loose.join('')}</div>` : '')
                + (allOk ? `<div class="sm-vmsg ok"><i class="bi bi-check-circle-fill"></i>${okText}</div>` : failures)
                + skippedNote(skipped) + unmappedNote(unmapped);
        }

        // The suggestion swaps the node-side path of the row covering the library (two rows may share a node path, so
        // it is found by the library's folder first); with no such row it becomes a new row.
        function applySuggestion(lib) {
            const { from, to } = lib.suggestion;
            const match = (lib.app_root && rowFor(lib.app_root))
                || $$('.nd-map-row', rows).find((row) => $('.nd-node', row).value.trim() === from);
            if (match) {
                $('.nd-node', match).value = to;
            } else {
                const empty = $$('.nd-map-row', rows).find((row) => !$('.nd-app', row).value.trim() && !$('.nd-node', row).value.trim());
                const row = empty || addRow();
                $('.nd-app', row).value = lib.app_root || '';
                $('.nd-node', row).value = to;
            }
            revealEnds();
            changed();
        }

        async function test() {
            const mappings = read();
            if (mappings === null) return;
            const asked = generation;
            testButton(true);
            results.innerHTML = '';
            const id = await getNodeId();
            const r = id
                ? await api('POST', `/api/nodes/${encodeURIComponent(id)}/test-access`, { path_mappings: mappings })
                : null;
            if (asked !== generation) return;
            testButton(false);
            enable($('.nd-test', root));
            if (!r) return;
            if (!r.ok) {
                showError(errorText(r, "Couldn't test access"));
                return;
            }
            showError('');
            renderResults(Array.isArray(r.data && r.data.libraries) ? r.data.libraries : [], r.data && r.data.media_setup);
            if (onTested) onTested();
        }

        $('.nd-add-row', root).addEventListener('click', () => { addRow(); changed(); });
        $('.nd-test', root).addEventListener('click', test);
        rows.addEventListener('input', changed);
        results.addEventListener('click', (event) => {
            const use = event.target.closest('.nd-use');
            if (!use) return;
            const lib = lastLibraries[Number(use.dataset.index)];
            if (!lib || !lib.suggestion) return;
            applySuggestion(lib);
            test();
        });

        return {
            set,
            read,
            test,
            note,
            revealEnds,
            showError,
            applySuggestion,
            setName(name) { $('.nd-map-name', root).textContent = name || 'the node'; },
        };
    }

    // ---------- Add node -----------------------------------------------------------------------------------------

    // finished: step 2 was saved with Finish; closing it any other way still keeps its rows. opening / probing: bumped
    // when the dialog opens or closes / when the address or key changes, so a late answer knows it is out of date.
    // finishing: Finish's save is under way, so closing the dialog must not send the same rows a second time.
    // view: what the dialog shows: "choice" (what the node is for), "worker" (its command), "plexdb" (its command, then
    // its address), "address" (any node that already runs) or "media" (a worker's folders). pairing: the NodePairing
    // that shows a worker's command. paired: the app's answer once a node that ran it has connected. plexDb: the panel
    // with a Plex database node's command. servers / forServer: the Plex servers one can be used for, and the one the
    // dialog was opened for.
    const add = {
        view: 'choice', probe: null, node: null, editor: null, pairing: null, paired: null, plexDb: null,
        servers: [], forServer: '', finished: false, finishing: false, opening: 0, probing: 0,
    };

    const CONNECT_FAILED = "Couldn't connect to the node.";

    function probeErrorText(error) {
        const kind = (error && error.kind) || '';
        switch (kind) {
            case 'auth':
                if (add.view === 'plexdb') {
                    return `Key refused: the node at this address was started with another key. Run the command above there again (in Docker, first remove the old one: docker rm -f ${CONTAINERS.plexDb}), or click Connect by address instead and enter its key.`;
                }
                return "Key refused. Copy the key again from the node's log (Docker) or node.json (Windows and macOS, where the installer also prints it), or use the NODE_KEY (or AGENT_TOKEN) you set.";
            case 'unreachable':
                // What to check, worded by the app by why nothing answered: the node's card says the same.
                return error.advice || error.message || CONNECT_FAILED;
            case 'protocol':
                // A node on another protocol says which version it runs; anything else isn't a node of this app.
                if (error.node_version) return error.message;
                if (error.reason === 'this_app') {
                    return "This address is this app itself, not a node. Use the address of the machine running the node, with the node's port (9494 unless the installer printed another or you set NODE_PORT).";
                }
                if (error.reason === 'other_app') {
                    return "This address is another copy of this app, not a node. Run that machine as a node (MODE=node) and use the node's port (9494 unless the installer printed another or you set NODE_PORT).";
                }
                if (error.reason === 'web_page') {
                    return "This address answers with a web page, not a node. Check the address and the port: a node uses 9494 unless the installer printed another or you set NODE_PORT.";
                }
                if (error.reason === 'not_a_node') {
                    return 'Something else answers at this address, not a node. Check the address and the port: a node uses 9494 unless the installer printed another or you set NODE_PORT.';
                }
                return `Something answered, but not as a node this app can use. Update the node to the same version as this app${page.appVersion ? ` (${page.appVersion})` : ''}.`;
            case 'request':
                return "The node didn't accept the request. Update the node and this app to the same version.";
            default:
                return (error && error.message) || CONNECT_FAILED;
        }
    }

    function addError(text) {
        const el = $('#addNodeError');
        el.textContent = text || '';
        el.classList.toggle('d-none', !text);
    }

    function infoRoles(info) {
        const node = (info && info.node) || {};
        return Array.isArray(node.roles) ? node.roles : [];
    }

    function renderProbe(info) {
        const card = $('#addNodeProbe');
        const node = info.node || {};
        const worker = info.worker || {};
        const version = node.version || '';
        // version_match is null for a node without the worker role: only a worker must match this app's version.
        const same = info.version_match !== false;
        const rows = [];
        rows.push(`<div class="nd-found-row">${pill('ok', '✓ Connected')}`
            + (same
                ? `<span class="nd-faint">version ${esc(version || 'unknown')}${info.version_match === true ? ' · same as this app' : ''}</span>`
                : `${pill('warn', 'Update needed')}<span class="nd-faint">version ${esc(version || 'unknown')}; this app is ${esc(page.appVersion || 'another version')}. Run the same version on both before it gets work.</span>`)
            + '</div>');
        let found = infoRoles(info).map((role) => pill('role', role === ROLE_PLEX_DB ? 'Plex database' : 'Worker')).join('');
        if (String((info.platform || {}).os || '').toLowerCase().startsWith('win')) found += pill('off', 'Windows');
        (Array.isArray(worker.gpus) ? worker.gpus : []).forEach((gpu) => {
            const okGpu = !gpu.status || gpu.status === 'ok';
            const label = [gpu.device, gpu.name].filter(Boolean).join(' · ');
            found += pill(okGpu ? 'off' : 'warn', `${label} · test decode ${okGpu ? '✓' : '✗'}`, gpu.error ? { title: gpu.error } : null);
        });
        const cores = worker.cpu && Number(worker.cpu.cores);
        if (cores) found += pill('off', `${cores} CPU cores`);
        const free = worker.temp && formatBytes(worker.temp.free_bytes);
        if (free) found += pill('off', `${free} free temp`);
        rows.push(`<div class="nd-found-row"><span class="nd-found-k">Found</span>${found || '<span class="nd-faint">no roles reported</span>'}</div>`);
        const plexDb = info.plex_db;
        if (plexDb && typeof plexDb === 'object') {
            rows.push(`<div class="nd-found-row"><span class="nd-found-k">Plex</span>`
                + (plexDb.db_present === false
                    ? `${pill('bad', 'Database not found')}<span class="nd-faint nd-mono">${esc(plexDb.config_dir || '')}</span>`
                    : `${pill('ok', '✓ Database found')}<span class="nd-faint nd-mono">${esc(plexDb.config_dir || '')}</span>`)
                + '</div>');
        }
        (Array.isArray(worker.notes) ? worker.notes : []).forEach((note) => {
            rows.push(`<div class="nd-found-row"><span class="nd-found-k">${esc(note.title || 'Note')}</span>`
                + `${note.chip ? pill('warn', note.chip) : ''}<span class="nd-faint">${esc(note.message || '')}</span></div>`);
        });
        card.innerHTML = `<div class="nd-found">${rows.join('')}</div>`;
        card.classList.remove('d-none');
        initTooltips(card);
    }

    // Shows one view of the dialog, or the current one again with what it knows now.
    function showAdd(view = add.view) {
        add.view = view;
        const connecting = view === 'plexdb' || view === 'address';
        const choosing = view === 'choice';
        const probed = connecting && add.probe !== null;
        // By address it can be either kind; until the node has said, it is taken for a worker.
        const worker = view === 'worker' || view === 'media' || (view === 'address' && !probed)
            || (probed && infoRoles(add.probe).includes(ROLE_WORKER));
        const show = (sel, on) => $(sel).classList.toggle('d-none', !on);
        show('#addNodeChoice', choosing);
        show('#addNodePair', view === 'worker');
        show('#addNodePlexDb', view === 'plexdb');
        show('#addNodeStep1', connecting);
        show('#addNodeStep2', view === 'media');
        $$('.nd-address-only', $('#addNodeStep1')).forEach((el) => el.classList.toggle('d-none', view !== 'address'));
        $$('.nd-plexdb-only', $('#addNodeStep1')).forEach((el) => el.classList.toggle('d-none', view !== 'plexdb'));
        show('#addNodeFor', probed && infoRoles(add.probe).includes(ROLE_PLEX_DB));
        show('#addNodeBack', (connecting || view === 'worker') && !add.paired);
        show('#addNodeByAddress', (choosing || view === 'worker' || view === 'plexdb') && !add.paired);
        // Once connected there is nothing to connect to until the address or key changes.
        show('#addNodeConnect', connecting && !probed);
        show('#addNodeNext', view === 'worker' || probed);
        $('#addNodeNext').disabled = view === 'worker' && !add.paired;
        $('#addNodeNext').textContent = worker ? 'Next: where it sees your media →' : 'Add node';
        show('#addNodeFinish', view === 'media');
        let step = '';
        if (worker) step = view === 'media' ? 'Step 2 of 2' : 'Step 1 of 2';
        $('#addNodeStepLabel').textContent = step;
        show('#addNodeCancel', view !== 'worker');
        $('#addNodeCancel').textContent = view === 'media' ? 'Finish later' : 'Cancel';
        $('#addNodeFootMsg').textContent = view === 'media' ? 'The node is saved. You can set this later on its Media tab.' : '';
    }

    // The dialog's fields and results as they are before anything was typed or asked.
    function clearAdd() {
        endProbe();
        add.probe = null;
        ['#addNodeName', '#addNodeUrl', '#addNodeKey'].forEach((sel) => {
            const el = $(sel);
            el.value = '';
            el.classList.remove('is-invalid');
        });
        addError('');
        $('#addNodeProbe').classList.add('d-none');
        $('#addNodeProbe').innerHTML = '';
        add.pairing.clear();
        add.plexDb.clear();
    }

    // Goes to a view the user picked, with nothing kept from the one before: an answer still on its way is for that one.
    function startAdd(view) {
        add.opening++;
        const name = add.view === 'worker' ? add.pairing.typedName() : '';
        clearAdd();
        if (view === 'worker') add.pairing.start();
        if (view === 'address') $('#addNodeName').value = name;
        if (view === 'plexdb') {
            add.plexDb.start();
            $('#addNodeKey').value = add.plexDb.key();
            fillPlexAddress();
        }
        showAdd(view);
    }

    function focusAdd() {
        if (add.view === 'choice') $('#addNodeChoice .nd-choice').focus();
        else if (add.view === 'worker') add.pairing.focus();
        else if (add.view === 'plexdb') add.plexDb.focus();
        else if (add.view === 'address') $('#addNodeUrl').focus();
    }

    // The node runs beside Plex, so its address is filled in from that of the Plex server it is most likely for.
    async function fillPlexAddress() {
        const opening = add.opening;
        const servers = await window.PlexDbNode.plexServers();
        if (opening !== add.opening || add.view !== 'plexdb') return;
        const server = window.PlexDbNode.firstChoice(servers, add.forServer);
        const urlEl = $('#addNodeUrl');
        if (!server || urlEl.value.trim()) return;
        urlEl.value = window.PlexDbNode.addressBeside(server);
    }

    // The Plex servers this node can be used for, the likeliest one picked.
    function offerServers(servers, info) {
        add.servers = servers;
        const first = window.PlexDbNode.firstChoice(servers, add.forServer, info);
        const select = $('#addNodeServer');
        select.replaceChildren(...servers.map((server) => new Option(
            `${server.name || server.id}${window.PlexDbNode.usesNode(server) ? ' (uses another node now)' : ''}`, server.id)),
        new Option('Choose later', ''));
        select.value = first ? first.id : '';
        select.classList.toggle('d-none', !servers.length);
        $('#addNodeServerHint').textContent = servers.length
            ? "This app opens that Plex's database through the node. You can change it in the server's Connection tab."
            : "No matching Plex server was found in this app. Check the Servers page, then choose this node in that server's Connection tab.";
    }

    function endProbe() {
        add.probing++;
        const btn = $('#addNodeConnect');
        btn.disabled = false;
        btn.innerHTML = '<i class="bi bi-plug me-1"></i>Connect';
    }

    // view: the kind of node, when the link that opened the dialog already says it. serverId: the Plex it is for.
    function openAdd(view = 'choice', serverId = '') {
        $('#addNodeFinish').disabled = false;
        add.paired = null;
        add.node = null;
        add.servers = [];
        add.forServer = serverId;
        add.finished = add.finishing = false;
        $('#addNodeSaveError').classList.add('d-none');
        add.view = 'choice';
        startAdd(view);
        openModal($('#addNodeModal'));
    }

    // The node as the app lists it now, put in the list; null when it couldn't be read.
    async function fetchNode(id) {
        const r = await api('GET', '/api/nodes');
        const row = r.ok && r.data && (r.data.nodes || []).find((n) => String(n.id) === String(id));
        if (row) replaceNode(row);
        return row || null;
    }

    function nodeConnected(state) {
        add.paired = state;
        showAdd();
        loadNodes();
    }

    // The app saved the node when it connected: step 2 only maps its folders.
    async function showPairedStep2() {
        const btn = $('#addNodeNext');
        btn.disabled = true;
        const opening = add.opening;
        const node = await fetchNode(add.paired.node_id);
        let suggested = node && node.path_mappings;
        let setup;
        if (node && !(suggested && suggested.length)) {
            const r = await api('GET', `/api/nodes/${encodeURIComponent(node.id)}/suggested-mappings`);
            suggested = (r.ok && r.data && r.data.path_mappings) || [];
            setup = r.ok && r.data && r.data.media_setup;
        }
        if (opening !== add.opening) return;
        enable(btn);
        if (!node) {
            showFailure('open the node', "This app couldn't list it. Set its folders on its Media tab.");
            return;
        }
        add.pairing.stop();
        showStep2(node, suggested, setup);
    }

    function showStep2(node, suggested, setup) {
        add.node = node;
        add.editor.setName(node.name || node.id);
        add.editor.set(suggested);
        if (!suggested.length && setup && !Number(setup.libraries)) add.editor.note(noLibrariesHtml(setup));
        showAdd('media');
        // Step 1's field or Next button had focus and is hidden now.
        (firstField($('#addNodeStep2')) || $('#addNodeModal')).focus();
    }

    // Editing the address or key after connecting means the result shown is no longer about these values.
    function forgetProbe() {
        endProbe();
        if (!add.probe) return;
        add.probe = null;
        $('#addNodeProbe').classList.add('d-none');
        showAdd();
    }

    // Asks the node at the address, and brings what came back into view: a command above it fills the dialog.
    async function connect() {
        await askNode();
        $('#addNodeStep1').scrollIntoView({ block: 'end' });
    }

    async function askNode() {
        const urlEl = $('#addNodeUrl');
        const keyEl = $('#addNodeKey');
        const url = urlEl.value.trim();
        const key = keyEl.value.trim();
        urlEl.classList.toggle('is-invalid', !url);
        keyEl.classList.toggle('is-invalid', !key);
        if (!url || !key) {
            addError(!url ? "Enter the node's address, for example http://host.lan:9494." : "Enter the node's key.");
            (!url ? urlEl : keyEl).focus();
            return;
        }
        addError('');
        const btn = $('#addNodeConnect');
        btn.disabled = true;
        btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Connecting…';
        const probing = add.probing;
        const r = await api('POST', '/api/nodes/probe', { url, key });
        const opensPlex = r.ok && r.data && infoRoles(r.data.info).includes(ROLE_PLEX_DB);
        const servers = opensPlex ? window.PlexDbNode.serversFor(await window.PlexDbNode.plexServers(), r.data.info) : [];
        if (probing !== add.probing) return;
        enable(btn);
        btn.innerHTML = '<i class="bi bi-plug me-1"></i>Connect';
        if (!r.ok || !r.data || r.data.ok === false || !r.data.info) {
            add.probe = null;
            $('#addNodeProbe').classList.add('d-none');
            const error = r.data && typeof r.data.error === 'object' ? r.data.error : { message: errorText(r, "Couldn't connect") };
            addError(probeErrorText(error));
            showAdd();
            return;
        }
        const twin = r.data.info.already_added;
        if (twin) {
            add.probe = null;
            $('#addNodeProbe').classList.add('d-none');
            // The command gave it the key made for a new node, so the saved node's key is the old one.
            addError(add.view === 'plexdb'
                ? `This node is already added as "${twin.name}", and the command gave it a new key. Copy NODE_KEY from the command into that node's Settings tab.`
                : alreadyAddedText(twin.name));
            showAdd();
            return;
        }
        add.probe = r.data.info;
        const nameEl = $('#addNodeName');
        if (!nameEl.value.trim()) nameEl.value = suggestedName(add.probe, url);
        renderProbe(add.probe);
        offerServers(servers, add.probe);
        const onConnect = document.activeElement === btn;
        showAdd();
        if (onConnect) $('#addNodeNext').focus();
    }

    function alreadyAddedText(name) {
        return `This node is already added${name ? ` as "${name}"` : ''}. Open it from the list instead.`;
    }

    // An older Plex helper reports no name of its own; its address's host stands in.
    function hostOf(url) {
        try { return new URL(url).hostname; } catch (_) { return ''; }
    }

    // The node's own name (NODE_NAME), else its address's host. A container started without NODE_NAME reports its
    // hostname, which Docker sets to the container id: hex digits nobody recognises.
    function suggestedName(info, url) {
        const own = ((info && info.node) || {}).name || '';
        return own && !/^[0-9a-f]{12,64}$/.test(own) ? own : hostOf(url);
    }

    // The name, or that name with "(Plex)" when another node has it: the Plex database screen has no Name field, and a
    // worker node on the same machine has the machine's name already.
    function freeName(name) {
        const taken = new Set(page.nodes.map((n) => String(n.name || '').toLowerCase()));
        let free = name;
        for (let n = 1; taken.has(free.toLowerCase()); n++) free = `${name} (Plex${n > 1 ? ` ${n}` : ''})`;
        return free;
    }

    async function saveNewNode() {
        const btn = $('#addNodeNext');
        if (btn.disabled) return;
        const url = $('#addNodeUrl').value.trim();
        const typed = $('#addNodeName').value.trim() || suggestedName(add.probe, url);
        const name = add.view === 'plexdb' ? freeName(typed) : typed;
        const body = { name, url, key: $('#addNodeKey').value.trim(), path_mappings: [] };
        btn.disabled = true;
        const opening = add.opening;
        const probe = add.probe;
        const server = add.servers.find((s) => String(s.id) === $('#addNodeServer').value);
        const r = await api('POST', '/api/nodes', body);
        const used = r.ok && server ? await useNodeFor(server, r.data) : '';
        const current = opening === add.opening;
        if (current) enable(btn);
        if (!r.ok) {
            const reason = r.status === 409 ? alreadyAddedText(r.data && r.data.name) : errorText(r, "Couldn't save the node");
            if (current) addError(reason);
            else showFailure(`add the node ${name}`, reason);
            return;
        }
        replaceNode(r.data);
        if (body.key === add.plexDb.key()) add.plexDb.used();
        // With the dialog closed there is no step 2: the node's Media tab suggests the folders.
        if (!current || !infoRoles(probe).includes(ROLE_WORKER)) {
            if (current) hideModalSafely($('#addNodeModal'));
            showToast('Node added', used || `${r.data.name || name} is set up.`, 'success');
            return;
        }
        const suggested = Array.isArray(r.data.path_mappings) && r.data.path_mappings.length
            ? r.data.path_mappings
            : (Array.isArray(probe.suggested_path_mappings) ? probe.suggested_path_mappings : []);
        showStep2(r.data, suggested, probe.media_setup);
    }

    // Opens the server's Plex database through this node from now on. Returns what to say when it worked.
    async function useNodeFor(server, node) {
        const r = await window.PlexDbNode.useFor(server.id, node.id);
        const name = server.name || server.id;
        if (!r.ok) {
            showFailure(`use the node for ${name}`,
                `${errorText(r, "The app didn't save it").replace(/\.$/, '')}. The node is added: choose it in that server's Connection tab, under Plex database.`);
            return '';
        }
        loadNodes();
        return `This app now opens ${name}'s database through ${node.name || node.id}.`;
    }

    async function finishAdd() {
        const mappings = add.editor.read();
        if (mappings === null) return;
        const btn = $('#addNodeFinish');
        btn.disabled = true;
        const node = add.node;
        const opening = add.opening;
        add.finishing = true;
        const r = await api('PUT', `/api/nodes/${encodeURIComponent(node.id)}`, { path_mappings: mappings, edit_tag: node.edit_tag });
        const current = opening === add.opening;
        if (current) {
            add.finishing = false;
            enable(btn);
        }
        const errorEl = $('#addNodeSaveError');
        if (!r.ok) {
            const reason = errorText(r, "Couldn't save the mappings");
            if (current) {
                errorEl.textContent = reason;
                errorEl.classList.remove('d-none');
            } else {
                showFailure(`save the folder mappings for ${node.name || node.id}`, reason);
            }
            return;
        }
        replaceNode(r.data);
        if (!current) return;
        errorEl.classList.add('d-none');
        add.finished = true;
        hideModalSafely($('#addNodeModal'));
        showToast('Node added', `${(r.data && r.data.name) || node.name} is set up.`, 'success');
    }

    // Finish later (or Esc) in step 2: the rows shown there, suggested or typed, are saved so the Media tab has them.
    async function keepStep2Rows() {
        if (add.finished || add.finishing || $('#addNodeStep2').classList.contains('d-none')) return;
        const rows = add.editor.read();
        if (!rows || !rows.length) return;
        const node = add.node;
        const r = await api('PUT', `/api/nodes/${encodeURIComponent(node.id)}`, { path_mappings: rows, edit_tag: node.edit_tag });
        if (r.ok) {
            replaceNode(r.data);
            return;
        }
        showFailure(`save the folder mappings for ${node.name || node.id}`,
            `${errorText(r, 'The save was refused').replace(/\.$/, '')}. The node is saved: add the folders on its Media tab.`);
    }

    // ---------- node dialog --------------------------------------------------------------------------------------

    // mapDirty / setDirty: the Media rows / the Settings fields were edited and not saved; discardOk lets one close
    // through after the user said Discard. editTag: the node's edit_tag as the dialog opened it (or as its own last
    // save left it); polls don't move it, so a save over another tab's change is refused, not applied on top.
    // rescanning: a Rescan GPUs is under way, so a poll leaves its button off. healthState: the node's state when
    // Setup Health was last read. editedField: the field last typed in, where Keep editing puts the cursor back.
    // opening: bumped each time the dialog opens a node.
    const detail = {
        editor: null, linking: null, opening: 0, healthSeq: 0, healthStartedAt: 0, mapDirty: false, setDirty: false, discardOk: false, editTag: undefined,
        rescanning: false, healthState: undefined, editedField: null,
    };

    function setMapDirty(dirty) {
        detail.mapDirty = dirty;
        if (!dirty && !detail.setDirty) hideDiscard();
    }

    function setSettingsDirty(dirty) {
        detail.setDirty = dirty;
        if (!dirty && !detail.mapDirty) hideDiscard();
    }

    function hideDiscard() {
        $('#nodeDiscardFoot').classList.add('d-none');
    }

    // Back to the field last edited (else the first field of the tab holding the edits): the hidden bar took focus
    // with it, to the page.
    function keepEditing() {
        hideDiscard();
        const pane = $(`#node-tab-${detail.mapDirty ? 'media' : 'settings'}`);
        const edited = detail.editedField;
        const field = edited && pane.contains(edited) && edited.getClientRects().length ? edited : firstField(pane);
        (field || $('#nodeModal')).focus();
    }

    // The Settings fields a Setup Health Fix names (its row's ``fix_field``).
    const FIX_FIELDS = { url: '#nodeSetUrl', key: '#nodeSetKey' };

    // A tab opened from a button on another tab: that button is hidden now, so focus goes to the field the button
    // names ("Change the key" to the key), else the tab's first field.
    function showTabFocused(tab, fieldName) {
        showTab(tab);
        const pane = $(`#node-tab-${tab}`);
        const named = FIX_FIELDS[fieldName] ? $(FIX_FIELDS[fieldName], pane) : null;
        const field = named && !named.disabled && named.getClientRects().length ? named : firstField(pane);
        (field || $('#nodeModal')).focus();
    }

    // Close, Esc and the backdrop all end in hide(): while there are edits, ask first, on the tab that holds them.
    function guardClose(event) {
        if (event.target !== $('#nodeModal') || detail.discardOk || !(detail.mapDirty || detail.setDirty)) return;
        event.preventDefault();
        showTab(detail.mapDirty ? 'media' : 'settings');
        $('#nodeDiscardText').textContent = detail.mapDirty && detail.setDirty
            ? 'Discard the unsaved mappings and settings?'
            : `Discard the unsaved ${detail.mapDirty ? 'mappings' : 'settings'}?`;
        $('#nodeDiscardFoot').classList.remove('d-none');
        $('#nodeKeepEditing').focus();
    }

    function openNodeObj() {
        return page.openId ? nodeById(page.openId) : null;
    }

    // Taken before a request, asked after it: whether the dialog is still the one the user started it from. When it
    // isn't, the answer changes only the list, and a failure is a toast.
    function thisOpening() {
        const opening = detail.opening;
        return () => opening === detail.opening && page.openId !== null;
    }

    function renderHeader(node) {
        const [tone, text] = stateOf(node);
        $('#nodeModalName').textContent = node.name || node.id;
        const state = $('#nodeModalState');
        state.className = `pill${tone !== 'off' ? ` ${tone}` : ''}`;
        state.textContent = text;
        $('#nodeModalUrl').textContent = whereText(node);
        $('#nodeModalIcon').innerHTML = `<i class="bi ${nodeIcon(node)}"></i>`;
    }

    function kv(label, valueHtml) {
        return `<div class="markers-kv-label">${esc(label)}</div><div>${valueHtml}</div>`;
    }

    // A node says where credits text detection runs once it has run a credits task. A GPU without Vulkan already has
    // that line, so this one is for a GPU that has Vulkan and still reads on the CPU.
    function creditTextOnCpuLine(gpu) {
        const credit = gpu.credit_text;
        if (!credit || credit.on_gpu || (gpu.vulkan && !gpu.vulkan.ok)) return '';
        return '<div class="w-100"><div class="vk-line"><span class="vk-bad" aria-hidden="true">✕</span> Credits text: CPU '
            + `<span class="vk-detail">${esc(credit.reason || '')}</span></div></div>`;
    }

    function renderOverview(node) {
        const [tone, text] = stateOf(node);
        const cpu = node.cpu || {};
        // A paused node's reason only repeats its chip: say what that means and how to undo it instead.
        const why = node.state === 'disabled'
            ? '<span class="text-muted">No new files go to it. To use it again, click <b>Resume</b> on its card.</span>'
            : (node.reason ? `<span class="text-muted">${esc(node.reason)}</span>` : '');
        const rows = [kv('State', `${pill(tone, text)}${why}`)];
        rows.push(kv('Roles', roleChips(node) || '<span class="text-muted">none reported yet</span>'));
        if (node.version) {
            const same = !page.appVersion || node.version === page.appVersion;
            // Only a worker runs this app's code; a Plex database node shows its Plex database role's own version.
            const compared = !isWorker(node) ? ''
                : (same ? '<span class="text-muted">same as this app</span>' : `<span class="text-muted">this app is ${esc(page.appVersion)}</span>`);
            rows.push(kv('Version', `<span class="nd-mono">${esc(node.version)}</span>${compared}`));
        }
        const seen = isLinked(node) ? '' : ago(node.last_seen);
        if (seen) rows.push(kv('Last answered', esc(seen)));
        const platform = node.platform || {};
        if (platform.os) rows.push(kv('System', esc([platform.os, platform.arch].filter(Boolean).join(' · '))));
        // Load and free memory are only worth showing from a node that just answered as itself.
        const current = factsAreCurrent(node);
        if (cpu.cores) {
            const load = current && Number.isFinite(Number(cpu.load1)) && cpu.load1 !== null ? ` · load ${Number(cpu.load1).toFixed(1)}` : '';
            rows.push(kv('CPU', `${esc(cpu.cores)} cores${esc(load)}${load ? infoIcon('Load is the average number of busy cores over the last minute.') : ''}`));
        }
        if (cpu.ram_total && current) {
            rows.push(kv('Memory', esc(`${formatBytes(cpu.ram_available)} free of ${formatBytes(cpu.ram_total)}`)));
        }
        const busy = filesRunningText(node);
        if (busy) rows.push(kv('Busy', esc(busy)));
        const used = usedByText(node.used_by);
        let useIt = '';
        if (isWorker(node)) useIt = ' · <a href="/settings#section-workers">Add it to a worker group</a>';
        else if (isPlexDb(node)) useIt = " · <a href=\"/servers\">Pick it on a Plex server's Connection tab</a>";
        rows.push(kv('Used by', used ? esc(used) : `<span class="text-muted">nothing yet</span>${useIt}`));
        redrawKeepingFocus($('#nodeOverview'), `<section class="sm-sec"><div class="sm-sec-h">Node</div><div class="markers-kv">${rows.join('')}</div></section>`);

        const gpuSection = $('#nodeGpuSection');
        gpuSection.classList.toggle('d-none', !isWorker(node));
        const list = $('#nodeGpuList');
        const items = gpus(node);
        // An old answer (or another machine's) says nothing about whether a GPU works now.
        redrawKeepingFocus(list, items.length
            ? items.map((gpu) => {
                const okGpu = !gpu.status || gpu.status === 'ok';
                const status = okGpu ? pill('ok', '✓ Working') : pill('bad', '✗ Not working');
                return `<div class="nd-gpu"><b>${esc(gpu.name || gpu.device || 'GPU')}</b>`
                    + pill('off', [gpu.type, gpu.device].filter(Boolean).join(' · '), { mono: true })
                    + (current ? status : '')
                    + (current && gpu.error ? `<span class="nd-faint">${esc(gpu.error)}</span>` : '')
                    + (current && gpu.vulkan ? `<div class="w-100">${window.MPGShared.vulkanLine(gpu.vulkan)}</div>` : '')
                    + (current ? creditTextOnCpuLine(gpu) : '')
                    + '</div>';
            }).join('')
            : `<div class="sm-hint">No GPU found.${GIVES_WORKERS.includes(node.state) ? ' CPU work still runs on this node.' : ''}</div>`);
        // A node that isn't answering as itself can't rescan its GPUs. Focus moves to the dialog first: disabling the
        // focused button would drop it to the page, where Esc no longer closes the dialog.
        const rescan = $('#nodeRescanGpus');
        if (!detail.rescanning) {
            if (!current && document.activeElement === rescan) $('#nodeModal').focus();
            rescan.disabled = !current;
        }
    }

    // Redrawn only when it changed, with focus given back to the same link or button: a poll rewrote it every 10 s
    // under the focus, which fell to the page, where Esc no longer closes the dialog.
    function redrawKeepingFocus(el, html) {
        if (el._markup === html) return;
        const key = (node) => `${node.tagName}|${node.className}|${node.textContent}`;
        const focused = el.contains(document.activeElement) ? key(document.activeElement) : null;
        disposeTooltips(el);
        el.innerHTML = html;
        el._markup = html;
        initTooltips(el);
        if (focused === null) return;
        const same = $$('a, button', el).find((node) => key(node) === focused);
        (same || el.closest('.modal')).focus();
    }

    function renderSettings(node) {
        $('#nodeSetName').value = node.name || '';
        $('#nodeSetUrl').value = node.url || '';
        // The API never returns the key; posting the mask keeps the stored one.
        $('#nodeSetKey').value = '****';
        renderConnection(node);
    }

    // A node that also opens Plex's database is always called by its address.
    function renderConnection(node) {
        const linked = isLinked(node);
        $('#nodeSetUrlFld').classList.toggle('d-none', linked);
        $('#nodeSetKeyFld').classList.toggle('d-none', linked);
        $('#nodeConnSec').classList.toggle('d-none', !linked && (!isWorker(node) || isPlexDb(node)));
        const state = $('#nodeConnState');
        state.classList.toggle('d-none', !linked);
        state.textContent = linked ? connectionText(node) : '';
        $('#nodeLinkBtn').textContent = linked ? 'Reconnect this node' : 'Let the node connect to this app';
        $('#nodeLinkHint').textContent = linked
            ? 'For a node that lost its settings or moved to another machine.'
            : 'The node then needs no open port, and its address can change.';
    }

    function showLinkPanel(show) {
        $('#nodeLinkBtn').classList.toggle('d-none', show);
        $('#nodeLinkHint').classList.toggle('d-none', show);
        if (!show) detail.linking.clear();
    }

    function openLinkPanel() {
        const node = openNodeObj();
        if (!node) return;
        showLinkPanel(true);
        detail.linking.start({ mode: isLinked(node) ? 'new' : 'move', node });
        detail.linking.focus();
    }

    async function nodeLinked(state) {
        const current = thisOpening();
        const node = await fetchNode(state.node_id);
        if (!node || !current()) return;
        // Connecting changed the node: a later Save is about the node as it is now.
        detail.editTag = node.edit_tag;
        renderHeader(node);
        renderConnection(node);
    }

    // Result lines and busy buttons left by the node opened before.
    function resetDialog() {
        ['#nodeMediaResult', '#nodeSettingsResult', '#nodeRescanResult'].forEach((sel) => { $(sel).textContent = ''; });
        $('#nodeRemoveResult').classList.add('d-none');
        ['#nodeSaveMappings', '#nodeSettingsSave', '#nodeRescanGpus'].forEach((sel) => { $(sel).disabled = false; });
        detail.rescanning = false;
    }

    function showTab(tab) {
        const trigger = $(`#nodeModal .sm-rail [data-tab="${tab}"]`);
        if (trigger && !trigger.closest('.d-none')) bootstrap.Tab.getOrCreateInstance(trigger).show();
    }

    function openNode(id, tab) {
        const node = nodeById(id);
        if (!node) return;
        page.openId = String(node.id);
        detail.opening++;
        resetDialog();
        detail.editTag = node.edit_tag;
        detail.mapDirty = detail.setDirty = detail.discardOk = false;
        detail.editedField = null;
        hideDiscard();
        renderHeader(node);
        renderOverview(node);
        showLinkPanel(false);
        renderSettings(node);
        $('#nodeTabMediaLi').classList.toggle('d-none', !isWorker(node));
        detail.editor.setName(node.name || node.id);
        detail.editor.set(node.path_mappings);
        if (isWorker(node) && !(Array.isArray(node.path_mappings) && node.path_mappings.length)) suggestMappings(node.id);
        $('#nodeLog').textContent = '';
        $('#nodeHealthBody').innerHTML = '';
        $('#nodeHealthSummary').innerHTML = '';
        setHealthBadge(null);
        const wanted = tab === 'media' && !isWorker(node) ? 'settings' : (tab || 'overview');
        showTab(wanted);
        // Loaded on open for the rail's count badge, whichever tab opens first.
        loadHealth();
        if (wanted === 'log') loadLog();
        if (window.location.hash !== `#node-${node.id}`) history.replaceState(null, '', `#node-${node.id}`);
        openModal($('#nodeModal'));
    }

    // Not marked as an edit: closing without saving loses nothing, the same rows come back next time.
    async function suggestMappings(id) {
        const current = thisOpening();
        const r = await api('GET', `/api/nodes/${encodeURIComponent(id)}/suggested-mappings`);
        if (!r.ok || !r.data || !current() || detail.mapDirty) return;
        const rows = Array.isArray(r.data.path_mappings) ? r.data.path_mappings : [];
        if (rows.length) {
            detail.editor.set(rows);
            const result = $('#nodeMediaResult');
            result.className = 'sm-tres warn';
            result.textContent = 'Suggested from your libraries. Not saved yet';
        } else if (r.data.media_setup && !Number(r.data.media_setup.libraries)) {
            detail.editor.note(noLibrariesHtml(r.data.media_setup));
        }
    }

    // A poll refreshes what the open dialog shows about the node, never the fields being edited. Setup Health is
    // read again when the node's state moved (or when asked): its badge said the old count until the dialog was
    // opened again.
    function refreshOpenNode(health) {
        const node = openNodeObj();
        if (!node) {
            closeRemovedNode();
            return;
        }
        renderHeader(node);
        renderOverview(node);
        renderConnection(node);
        if (health || node.state !== detail.healthState) loadHealth();
    }

    // A request found the node removed in another tab. If its dialog is open nothing in it can be saved any more,
    // so it closes.
    function nodeRemoved(id, name) {
        if (page.openId === String(id)) {
            page.openId = null;
            detail.discardOk = true;
            hideModalSafely($('#nodeModal'));
        }
        dropNode(id);
        showToast('Node removed', `${name} was removed in another tab.`, 'warning');
    }

    function closeRemovedNode() {
        const id = page.openId;
        if (id) nodeRemoved(id, $('#nodeModalName').textContent || id);
    }

    async function rescanGpus() {
        const node = openNodeObj();
        if (!node) return;
        const btn = $('#nodeRescanGpus');
        const result = $('#nodeRescanResult');
        const current = thisOpening();
        detail.rescanning = true;
        btn.disabled = true;
        result.className = 'sm-tres';
        result.innerHTML = '<span class="sm-spin"></span>Checking the GPUs…';
        const r = await api('POST', `/api/nodes/${encodeURIComponent(node.id)}/rescan-gpus`);
        const here = current();
        if (here) {
            detail.rescanning = false;
            enable(btn);
        }
        if (r.status === 404) {
            nodeRemoved(node.id, node.name || node.id);
            return;
        }
        if (!r.ok) {
            const reason = errorText(r, "Couldn't rescan the GPUs");
            if (!here) {
                showFailure(`rescan the GPUs of ${node.name || node.id}`, reason);
                return;
            }
            result.className = 'sm-tres bad';
            result.textContent = reason;
            // A poll during the rescan may have found the node gone: its button goes off again.
            refreshOpenNode();
            return;
        }
        replaceNode(r.data);
        if (!here) return;
        refreshOpenNode();
        // A GPU that failed its test can't take work, so it isn't counted as found.
        const all = gpus(r.data);
        const working = all.filter((gpu) => !gpu.status || gpu.status === 'ok').length;
        const broken = all.length - working;
        result.className = `sm-tres ${working ? 'ok' : 'warn'}`;
        result.textContent = (working ? `Found ${working} working ${working === 1 ? 'GPU' : 'GPUs'}` : 'No working GPU found')
            + (broken ? ` · ${broken} not working` : '');
    }

    async function saveMappings() {
        const node = openNodeObj();
        if (!node) return;
        const mappings = detail.editor.read();
        if (mappings === null) return;
        const result = $('#nodeMediaResult');
        const btn = $('#nodeSaveMappings');
        btn.disabled = true;
        const current = thisOpening();
        const r = await api('PUT', `/api/nodes/${encodeURIComponent(node.id)}`, { path_mappings: mappings, edit_tag: detail.editTag });
        const here = current();
        if (here) enable(btn);
        if (r.status === 404) {
            nodeRemoved(node.id, node.name || node.id);
            return;
        }
        if (!r.ok) {
            const reason = errorText(r, "Couldn't save the mappings");
            if (!here) {
                showFailure(`save the folder mappings for ${node.name || node.id}`, reason);
                return;
            }
            result.className = 'sm-tres bad';
            result.textContent = reason;
            return;
        }
        replaceNode(r.data);
        if (!here) return;
        detail.editTag = r.data.edit_tag;
        refreshOpenNode();
        setMapDirty(false);
        result.className = 'sm-tres ok';
        result.textContent = 'Saved';
        // What was just saved is what the node runs with now: check it sees the files there.
        detail.editor.test();
    }

    async function saveSettings() {
        const node = openNodeObj();
        if (!node) return;
        const nameEl = $('#nodeSetName');
        const urlEl = $('#nodeSetUrl');
        const keyEl = $('#nodeSetKey');
        const linked = isLinked(node);
        // A linked node has no address or key to fill in.
        const missing = [nameEl, ...(linked ? [] : [urlEl, keyEl])].filter((el) => !el.value.trim());
        [nameEl, urlEl, keyEl].forEach((el) => el.classList.toggle('is-invalid', missing.includes(el)));
        const result = $('#nodeSettingsResult');
        if (missing.length) {
            result.className = 'sm-tres bad';
            result.textContent = linked ? 'A name is needed.' : 'Name, address and key are all needed.';
            return;
        }
        const body = { name: nameEl.value.trim() };
        if (!linked) Object.assign(body, { url: urlEl.value.trim(), key: keyEl.value.trim() });
        const btn = $('#nodeSettingsSave');
        btn.disabled = true;
        // Both taken now: the dialog may show another node by the time the node has answered.
        const current = thisOpening();
        const editTag = detail.editTag;
        const finish = () => { if (current()) enable(btn); };
        const refuse = (reason) => {
            finish();
            if (!current()) {
                showFailure(`save the settings for ${node.name || node.id}`, reason);
                return;
            }
            result.className = 'sm-tres bad';
            result.textContent = reason;
        };
        // A new key or address is tried first: a key the node refuses is never saved (it used to show "Saved", then
        // "Key refused" on the next check). A node that doesn't answer may just be down, so that still saves.
        let unanswered = '';
        if (!linked && (body.key !== '****' || body.url !== (node.url || ''))) {
            result.className = 'sm-tres';
            result.innerHTML = '<span class="sm-spin"></span>Asking the node…';
            const probe = await api('POST', '/api/nodes/probe', { id: node.id, url: body.url, key: body.key });
            const error = probe.data && typeof probe.data.error === 'object' ? probe.data.error : null;
            if (probe.ok && probe.data && probe.data.ok === false && error && error.kind === 'auth') {
                if (current()) keyEl.classList.add('is-invalid');
                refuse(`${probeErrorText(error)} Nothing was saved.`);
                return;
            }
            if (!probe.ok) {
                refuse(errorText(probe, "Couldn't check the key"));
                return;
            }
            if (probe.data && probe.data.ok === false) unanswered = probeErrorText(error || {});
        }
        const r = await api('PUT', `/api/nodes/${encodeURIComponent(node.id)}`, { ...body, edit_tag: editTag });
        if (r.status === 404) {
            finish();
            nodeRemoved(node.id, node.name || node.id);
            return;
        }
        if (!r.ok) {
            refuse(errorText(r, "Couldn't save the settings"));
            return;
        }
        finish();
        replaceNode(r.data);
        if (!current()) {
            if (unanswered) showToast('Node saved', `${r.data.name || r.data.id}: ${unanswered}`, 'warning');
            return;
        }
        detail.editTag = r.data.edit_tag;
        // A new key or address ends or starts a Must fix.
        refreshOpenNode(true);
        detail.editor.setName(r.data.name || r.data.id);
        keyEl.value = '****';
        setSettingsDirty(false);
        result.className = unanswered ? 'sm-tres warn' : 'sm-tres ok';
        result.textContent = unanswered ? `Saved. ${unanswered}` : 'Saved';
    }

    function removeQuestion(node) {
        const groups = (node.used_by || {}).groups || [];
        const kept = quoted('worker group', groups.filter((g) => !g.only_node));
        const emptied = groups.filter((g) => g.only_node);
        const bits = [`This app stops using it${kept ? ` and takes it out of ${kept}` : ''}.`];
        if (emptied.length) {
            const [has, is] = emptied.length > 1 ? ['have', 'they are'] : ['has', 'it is'];
            bits.push(`${quoted('Worker group', emptied)} ${has} no other device, so ${is} removed too.`);
        }
        bits.push('The node itself keeps running.');
        return bits.join(' ');
    }

    // From a card's bin or the open dialog's Remove button. Why it can't be removed shows where it was asked: in the
    // dialog, else as a toast.
    async function removeNode(node) {
        const name = node.name || node.id;
        const current = thisOpening();
        const out = $('#nodeRemoveResult');
        out.classList.add('d-none');
        const refuse = (reason) => {
            if (!current()) {
                showFailure(`remove ${name}`, reason);
                return;
            }
            out.textContent = reason;
            out.classList.remove('d-none');
        };
        const inUse = (servers) => `It opens Plex's database for ${quoted('Plex server', servers)}. First choose something else under Plex database on the server's Connection tab.`;
        const servers = (node.used_by || {}).servers || [];
        if (servers.length) {
            refuse(inUse(servers));
            return;
        }
        if (!await window.appConfirm(removeQuestion(node), { title: `Remove ${name}?`, confirmText: 'Remove' })) return;
        const r = await api('DELETE', `/api/nodes/${encodeURIComponent(node.id)}`);
        if (r.status === 404) {
            nodeRemoved(node.id, name);
            return;
        }
        if (!r.ok) {
            const usedBy = r.status === 409 && r.data && Array.isArray(r.data.used_by) ? r.data.used_by : [];
            refuse(usedBy.length ? inUse(usedBy) : errorText(r, "Couldn't remove the node"));
            return;
        }
        if (current()) {
            // Cleared first: a poll landing while the dialog fades out would read this as removed in another tab.
            page.openId = null;
            hideModalSafely($('#nodeModal'));
        }
        dropNode(node.id);
        // The bin that had the focus went with its row.
        $('#nodesAddBtn').focus();
        const warning = (r.data && r.data.warning) || '';
        showToast('Node removed', [`${name} was removed.`, warning].filter(Boolean).join(' '), warning ? 'warning' : 'success');
    }

    async function loadLog() {
        const node = openNodeObj();
        if (!node) return;
        const pre = $('#nodeLog');
        pre.textContent = 'Loading…';
        const current = thisOpening();
        const r = await api('GET', `/api/nodes/${encodeURIComponent(node.id)}/log?lines=${LOG_LINES}`);
        if (!current()) return;
        if (!r.ok) {
            pre.textContent = errorText(r, "Couldn't read the node's log");
            return;
        }
        const lines = Array.isArray(r.data && r.data.lines) ? r.data.lines : [];
        // The API gives each time in this app's own zone (ISO 8601); shown as the app's own log shows its times.
        const shownTime = (time) => String(time || '').replace('T', ' ').replace(/(?:[+-]\d\d:\d\d|Z)$/, '');
        pre.textContent = lines.length
            ? lines.map((line) => [shownTime(line.time), line.level, line.message].filter(Boolean).join(' ')).join('\n')
            : String((r.data && r.data.message) || 'No log lines yet.');
        pre.scrollTop = pre.scrollHeight;
    }

    // ---------- node Setup Health --------------------------------------------------------------------------------

    function setHealthBadge(partition) {
        const badge = $('#nodeHealthTabBadge');
        if (!partition || (!partition.mustFix.length && !partition.recommended.length)) {
            badge.className = 'sm-nb d-none';
            badge.textContent = '';
            return;
        }
        const bad = partition.mustFix.length > 0;
        badge.className = `sm-nb ${bad ? 'bad' : 'warn'}`;
        badge.textContent = String(bad ? partition.mustFix.length : partition.recommended.length);
    }

    // The buckets are shared with server Setup Health. A failing informational row is a note about something other
    // than the node (libraries this app can't open): one neutral line above the buckets.
    function partitionChecks(sections) {
        const partition = health.splitChecks(sections);
        const isNote = (item) => item.check.ok === false && (item.check.severity || 'info') === 'info';
        return {
            ...partition,
            allGood: partition.allGood.filter((item) => !isNote(item)),
            notes: partition.allGood.filter(isNote),
        };
    }

    function noteLine(check) {
        const link = typeof check.help_url === 'string' && check.help_url.startsWith('/')
            ? ` <a href="${esc(check.help_url)}">${esc(check.help_label || 'Open')}</a>` : '';
        const title = check.reason ? ` title="${esc(check.reason)}"` : '';
        return `<div class="nd-note"${title}><i class="bi bi-info-circle" aria-hidden="true"></i><span>${esc(check.label)}.${link}</span></div>`;
    }

    function checkRow(check) {
        const ok = check.ok !== false;
        const sev = check.severity || 'info';
        let badge = '';
        if (!ok && check.fix_where === 'node' && check.fix_tab !== 'update') {
            badge = '<span class="badge bg-danger-subtle text-danger-emphasis border border-danger-subtle" title="This app can\'t change this for you: fix it on the node\'s machine.">Fix on the node</span>';
        } else if (ok && sev === 'critical') {
            badge = '<span class="badge bg-success-subtle text-success-emphasis border border-success-subtle" title="Required check, passing.">Required</span>';
        }
        const row = health.checkRow(check, { tone: ok ? 'ok' : (sev === 'critical' ? 'bad' : 'warn'), badge });
        const acts = $('.rd-acts', row);
        if (!ok && check.fix_tab === 'update') {
            const update = document.createElement('button');
            update.type = 'button';
            update.className = 'btn btn-sm btn-warning nd-health-fix';
            update.textContent = check.fix_label || 'Update';
            update.addEventListener('click', () => openUpdate(openNodeObj()));
            acts.appendChild(update);
        }
        if (!ok && ['media', 'settings', 'overview'].includes(check.fix_tab)) {
            const fix = document.createElement('button');
            fix.type = 'button';
            fix.className = 'btn btn-sm btn-warning nd-health-fix';
            fix.textContent = check.fix_label || 'Fix';
            fix.addEventListener('click', () => {
                showTabFocused(check.fix_tab, check.fix_field);
                if (check.fix_tab !== 'media') return;
                if (check.suggestion && check.suggestion.to) {
                    detail.editor.applySuggestion({ suggestion: check.suggestion, app_root: check.suggestion.app_root || '' });
                    detail.editor.test();
                } else if (check.fix_action === 'test_access') {
                    detail.editor.test();
                }
            });
            acts.appendChild(fix);
        }
        if (typeof check.help_url === 'string' && check.help_url.startsWith('/')) {
            const link = document.createElement('a');
            link.className = 'btn btn-sm btn-outline-secondary';
            link.href = check.help_url;
            link.textContent = check.help_label || 'Open';
            acts.appendChild(link);
        }
        if (!ok && typeof check.docs_url === 'string' && check.docs_url.startsWith('https://')) {
            const link = document.createElement('a');
            link.className = 'btn btn-sm btn-outline-secondary nd-health-docs';
            link.href = check.docs_url;
            link.target = '_blank';
            link.rel = 'noopener';
            link.innerHTML = `${esc(check.help_label || 'How to fix this')} <i class="bi bi-box-arrow-up-right" aria-hidden="true"></i>`;
            acts.appendChild(link);
        }
        return row;
    }

    function renderHealth(node, data) {
        const body = $('#nodeHealthBody');
        disposeTooltips(body);
        body.innerHTML = '';
        $('#nodeHealthTitle').textContent = `${node.name || node.id} · Setup Health`;
        const partition = partitionChecks(data.sections);
        setHealthBadge(partition);
        const summary = [];
        if (partition.mustFix.length) summary.push(pill('bad', `${partition.mustFix.length} must fix`));
        if (partition.recommended.length) summary.push(pill('warn', `${partition.recommended.length} recommended`));
        // Only notes (a turned-off node): no verdict, the note says it.
        if (!summary.length && partition.allGood.length) summary.push(pill('ok', '✓ All good'));
        $('#nodeHealthSummary').innerHTML = summary.join('');
        health.appendBuckets(body, partition, checkRow);
        if (partition.notes.length) body.insertAdjacentHTML('afterbegin', partition.notes.map((item) => noteLine(item.check)).join(''));
        if (!body.children.length) body.innerHTML = '<div class="sm-hint">No checks to show yet.</div>';
        const firstFix = $('.nd-health-fix', body);
        if (firstFix) firstFix.classList.add('rd-primary');
        initTooltips(body);
    }

    async function loadHealth() {
        const node = openNodeObj();
        if (!node) return;
        const seq = ++detail.healthSeq;
        detail.healthStartedAt = Date.now();
        detail.healthState = node.state;
        const body = $('#nodeHealthBody');
        // Its rows are about to be replaced: a focused Fix or Check again would drop focus to the page.
        if (body.contains(document.activeElement)) $('#nodeModal').focus();
        body.innerHTML = '<div class="text-muted small"><span class="spinner-border spinner-border-sm me-1"></span>Checking…</div>';
        const r = await api('GET', `/api/nodes/${encodeURIComponent(node.id)}/health`);
        if (seq !== detail.healthSeq || page.openId !== String(node.id)) return;
        if (!r.ok || !r.data) {
            body.innerHTML = `<div class="small text-muted"><i class="bi bi-exclamation-circle me-1"></i>${esc(errorText(r, "Couldn't check this node"))} · <a href="#" class="nd-health-retry">Check again</a></div>`;
            return;
        }
        renderHealth(node, r.data);
    }

    // ---------- wiring -------------------------------------------------------------------------------------------

    function wire() {
        // The Settings phone picker: every entry but Nodes is a section of the Settings page.
        const settingsPicker = $('#settingsMobileSection');
        if (settingsPicker) settingsPicker.addEventListener('change', () => { window.location.href = settingsPicker.value; });
        add.pairing = window.NodePairing.create($('#addNodePair'), { onConnected: nodeConnected });
        detail.linking = window.NodePairing.create($('#nodeLinkPanel'), { onConnected: nodeLinked });
        add.plexDb = window.PlexDbNode.create($('#addNodePlexDbCommand'));
        add.editor = createMappingEditor($('#addNodeMappings'), { getNodeId: async () => add.node && add.node.id });
        detail.editor = createMappingEditor($('#nodeMediaEditor'), {
            getNodeId: async () => page.openId,
            onChange: () => {
                setMapDirty(true);
                const result = $('#nodeMediaResult');
                result.className = 'sm-tres warn';
                result.textContent = 'Not saved yet';
            },
            // A Test access of the saved rows ends or starts an access problem: Setup Health and its badge said the
            // old count until the dialog was opened again.
            onTested: loadHealth,
        });

        $('#nodesAddBtn').addEventListener('click', () => openAdd());
        $('#nodesCheckNow').addEventListener('click', checkAll);
        const cardActs = {
            edit: (node) => openNode(node.id, 'settings'),
            health: (node) => openNode(node.id, 'health'),
            fix: (node) => openNode(node.id, FIX_TAB[node.state]),
            update: openUpdate,
            check: checkOne,
            pause: togglePause,
            remove: removeNode,
        };
        $('#nodeList').addEventListener('click', (event) => {
            const btn = event.target.closest('[data-act]');
            const node = btn && nodeById(btn.closest('.nd-row').dataset.id);
            if (node) cardActs[btn.dataset.act](node);
            else if (event.target.closest('.nd-add')) openAdd();
        });

        $('#addNodeConnect').addEventListener('click', connect);
        $('#addNodeNext').addEventListener('click', () => (add.view === 'worker' ? showPairedStep2() : saveNewNode()));
        const goTo = (view) => { startAdd(view); focusAdd(); };
        $$('#addNodeChoice .nd-choice').forEach((btn) => btn.addEventListener('click', () => goTo(btn.dataset.view)));
        $('#addNodeByAddress').addEventListener('click', () => goTo('address'));
        $('#addNodeBack').addEventListener('click', () => goTo('choice'));
        $('#nodeLinkBtn').addEventListener('click', openLinkPanel);
        $('#addNodeFinish').addEventListener('click', finishAdd);
        ['#addNodeUrl', '#addNodeKey'].forEach((sel) => $(sel).addEventListener('input', () => {
            $(sel).classList.remove('is-invalid');
            forgetProbe();
        }));
        $('#addNodeModal').addEventListener('keydown', (event) => {
            if (event.key === 'Enter' && add.paired && event.target.matches('#addNodePair input')) {
                event.preventDefault();
                showPairedStep2();
            } else if (event.key === 'Enter' && event.target.matches('#addNodeStep1 input')) {
                event.preventDefault();
                if (add.probe) saveNewNode();
                else connect();
            }
        });
        $('#addNodeModal').addEventListener('shown.bs.modal', focusAdd);
        // Finish later, Esc and the backdrop save the rows shown (keepStep2Rows). A row with one side filled in is
        // refused as Save refuses it ("Fill in both paths, or remove the row."): closing on it saved no row at all.
        $('#addNodeModal').addEventListener('hide.bs.modal', (event) => {
            if (event.target !== $('#addNodeModal') || add.finished || !add.node) return;
            if ($('#addNodeStep2').classList.contains('d-none')) return;
            if (add.editor.read() === null) event.preventDefault();
        });
        $('#addNodeModal').addEventListener('hidden.bs.modal', async () => {
            add.opening++;
            add.pairing.stop();
            if (/^#add(-plex-db.*)?$/.test(window.location.hash)) history.replaceState(null, '', window.location.pathname);
            // Opened from code, the dialog gives focus back to nothing: the page's Add node button takes it.
            $('#nodesAddBtn').focus();
            if (!add.node) return;
            await keepStep2Rows();
            loadNodes();
        });

        $('#nodeModal').addEventListener('hide.bs.modal', guardClose);
        $('#nodeKeepEditing').addEventListener('click', keepEditing);
        $('#nodeModal').addEventListener('input', (event) => { detail.editedField = event.target; });
        $('#nodeDiscardConfirm').addEventListener('click', () => {
            detail.discardOk = true;
            hideModalSafely($('#nodeModal'));
        });
        ['input', 'change'].forEach((type) => $('#node-tab-settings').addEventListener(type, (event) => {
            if (event.target.matches('#nodeSetName, #nodeSetUrl, #nodeSetKey')) setSettingsDirty(true);
        }));
        $('#nodeModal').addEventListener('hidden.bs.modal', () => {
            const closed = page.openId;
            detail.mapDirty = detail.setDirty = detail.discardOk = false;
            hideDiscard();
            page.openId = null;
            detail.linking.stop();
            if (window.location.hash.startsWith('#node-')) history.replaceState(null, '', window.location.pathname);
            // Opened from code, the dialog gives focus back to nothing: back to the node's own button (found by id, as
            // a poll may have redrawn its row), or Add node once the node was removed.
            const back = closed && document.querySelector(`#node-${CSS.escape(closed)} [data-act="edit"]`);
            (back || $('#nodesAddBtn')).focus();
        });
        $$('#nodeModal .sm-rail [data-bs-toggle="tab"]').forEach((trigger) => {
            trigger.addEventListener('shown.bs.tab', () => {
                // Opening the dialog already loaded it; switching to the tab later checks again.
                if (trigger.dataset.tab === 'health' && Date.now() - detail.healthStartedAt > 2000) loadHealth();
                if (trigger.dataset.tab === 'log') loadLog();
                if (trigger.dataset.tab === 'media') detail.editor.revealEnds();
            });
        });
        $('#nodeRescanGpus').addEventListener('click', rescanGpus);
        $('#nodeSaveMappings').addEventListener('click', saveMappings);
        $('#nodeSettingsSave').addEventListener('click', saveSettings);
        $('#nodeRemove').addEventListener('click', () => {
            const node = openNodeObj();
            if (node) removeNode(node);
        });
        $('#nodeLogRefresh').addEventListener('click', loadLog);
        $('#nodeHealthRefresh').addEventListener('click', loadHealth);
        $('#nodeHealthBody').addEventListener('click', (event) => {
            if (!event.target.closest('.nd-health-retry')) return;
            event.preventDefault();
            loadHealth();
        });
        window.addEventListener('hashchange', openFromHash);
        document.addEventListener('visibilitychange', () => { if (!document.hidden) loadNodes(); });
        loadNodes();
        schedulePoll();
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wire);
    else wire();
})();
