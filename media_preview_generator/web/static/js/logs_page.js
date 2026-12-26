/* Logs page: the live log viewer (history, streaming, filters). */
(function() {
    const MAX_LINES = 2000;
    // Nothing is removed from under a reader until this many lines, so a page left open still stays bounded.
    const MAX_LINES_AWAY = 5000;
    const HISTORY_LIMIT = 500;
    const LS_KEY = 'logViewerLevel';

    const container = document.getElementById('logContainer');
    const countEl = document.getElementById('logCount');
    const connBadge = document.getElementById('logConnStatus');
    const clearBtn = document.getElementById('logClearBtn');
    const searchInput = document.getElementById('logSearch');
    const regexBtn = document.getElementById('logSearchRegex');
    const searchClearBtn = document.getElementById('logSearchClear');
    const loadOlderBtn = document.getElementById('loadOlderBtn');
    const oldestNote = document.getElementById('logOldestNote');
    const copyBtn = document.getElementById('logCopyBtn');
    const followPill = document.getElementById('followPill');
    const liveIndicator = document.getElementById('liveIndicator');
    const serverLevelBadge = document.getElementById('serverLevelBadge');
    const placeholder = document.getElementById('logPlaceholder');
    const sourceSelect = document.getElementById('logSource');
    const feedback = document.getElementById('logFeedback');
    const feedbackText = document.getElementById('logFeedbackText');
    const feedbackRetry = document.getElementById('logFeedbackRetry');
    const noMatch = document.getElementById('logNoMatch');
    const connPill = document.getElementById('logConnPill');
    let historyRetry = null;

    // Retry is only offered for history load failures, not for e.g. an invalid regex.
    function showFeedback(message) {
        feedbackText.textContent = message;
        feedback.classList.toggle('d-none', !message);
        feedbackRetry.classList.toggle('d-none', !(message && message === historyError && historyRetry));
    }
    feedbackRetry.addEventListener('click', () => { if (historyRetry) historyRetry(); });
    document.getElementById('logResetFilters').addEventListener('click', () => {
        searchInput.value = '';
        sourceSelect.value = '';
        regexMode = false;
        regexBtn.classList.remove('active');
        applySearch();
    });
    document.getElementById('logView').addEventListener('change', event => container.classList.toggle('log-raw-view', event.target.value === 'raw'));
    document.getElementById('logWrap').addEventListener('change', event => container.classList.toggle('log-no-wrap', !event.target.checked));
    sourceSelect.addEventListener('change', applySearch);
    document.getElementById('logGroupSource').addEventListener('change', () => { regroupLogs(); applySearch(); });

    function regroupLogs() {
        const grouped = document.getElementById('logGroupSource').checked;
        if (!grouped && !container.querySelector('.log-source-group')) return;
        const lines = Array.from(container.querySelectorAll('.log-line')).sort((a, b) => a.dataset.ts.localeCompare(b.dataset.ts));
        const fragment = document.createDocumentFragment();
        const groups = new Map();
        lines.forEach(line => {
            if (!grouped) { fragment.appendChild(line); return; }
            const source = line.dataset.source || 'Unknown source';
            if (!groups.has(source)) {
                const group = document.createElement('section');
                group.className = 'log-source-group';
                const heading = document.createElement('h2');
                heading.className = 'log-source-heading';
                heading.textContent = source;
                group.appendChild(heading);
                groups.set(source, group);
                fragment.appendChild(group);
            }
            groups.get(source).appendChild(line);
        });
        container.querySelectorAll('.log-source-group').forEach(group => group.remove());
        container.appendChild(fragment);
    }

    let following = true;   // auto-scroll active
    let lineCount = 0;
    let newWhileAway = 0;   // live messages that arrived while not following
    let regexMode = false;
    let currentLevel = 'INFO';
    let serverLevel = null;   // the app's log level; null while the settings can't be read
    let socket = null;
    let oldestTs = '';
    let hasMore = false;
    let loadingOlder = false;
    let suppressScroll = 0;
    let historyError = '';
    let viewSeq = 0;          // goes up with every new view; history answers for an older one are dropped
    let held = null;          // live lines that arrive while history is being drawn
    let historyLoad = null;
    let newestTs = '';
    let linkState = 'Connecting';

    const LEVEL_RANK = { DEBUG: 0, INFO: 1, WARNING: 2, ERROR: 3, CRITICAL: 4 };

    function applyServerLevel(level) {
        serverLevel = level;
        serverLevelBadge.innerHTML = '<i class="bi bi-sliders"></i>App log level: ' + escapeHtml(level);
        const minRank = LEVEL_RANK[level] ?? 0;
        document.querySelectorAll('.log-level-btn').forEach(btn => {
            const rank = LEVEL_RANK[btn.dataset.level] ?? 0;
            btn.disabled = rank < minRank;
            if (rank < minRank) btn.title = 'Not available. The app log level is set to ' + level + '. Lower it in Settings to see these lines.';
            else btn.title = '';
        });
    }

    async function fetchServerLevel() {
        try {
            const resp = await fetch('/api/settings');
            if (resp.ok) {
                const data = await resp.json();
                const level = (data.log_level || 'INFO').toUpperCase();
                if (['DEBUG','INFO','WARNING','ERROR','CRITICAL'].includes(level)) {
                    applyServerLevel(level);
                    return level;
                }
            }
        } catch {}
        serverLevelBadge.innerHTML = '<i class="bi bi-sliders"></i>App log level: unknown';
        return null;
    }

    // --- Smart level default ---
    // Honour the user's localStorage override, but only if the server level
    // hasn't changed since they set it.  This way, changing the level in
    // Settings immediately takes effect in the log viewer on next visit.
    // Storage can throw (private windows, blocked site data); the viewer then just uses the server level.
    function storageGet(key) {
        try { return localStorage.getItem(key); } catch (e) { return null; }
    }
    function storageSet(key, value) {
        try { localStorage.setItem(key, value); } catch (e) { /* storage unavailable */ }
    }
    function storageRemove(key) {
        try { localStorage.removeItem(key); } catch (e) { /* storage unavailable */ }
    }

    async function resolveDefaultLevel() {
        const level = await fetchServerLevel();
        const stored = storageGet(LS_KEY);
        const usable = ['DEBUG','INFO','WARNING','ERROR'].includes(stored);
        // Without the app's level there is nothing to compare the choice against, so it is kept as it is.
        if (!level) return usable ? stored : 'INFO';
        if (usable && storageGet(LS_KEY + '_server') === level) return stored;
        storageRemove(LS_KEY);
        storageRemove(LS_KEY + '_server');
        return level;
    }

    function setLevelUI(level) {
        currentLevel = level;
        document.querySelectorAll('.log-level-btn').forEach(b => {
            b.classList.toggle('active', b.dataset.level === level);
            b.setAttribute('aria-pressed', String(b.dataset.level === level));
        });
    }

    // --- Follow / scroll helpers ---
    function isAtBottom() {
        return container.scrollHeight - container.scrollTop - container.clientHeight < 40;
    }

    function scrollToBottom() {
        suppressScroll = Date.now() + 300;
        container.scrollTop = container.scrollHeight;
    }

    function drawLiveState() {
        if (socket && socket.connected) liveIndicator.innerHTML = following ? '<span class="dot live-dot"></span>Live' : 'Follow paused';
        else liveIndicator.textContent = linkState;
    }

    function startFollowing() {
        following = true;
        newWhileAway = 0;
        followPill.style.display = 'none';
        drawLiveState();
        if (trimToCap()) refreshView();
        scrollToBottom();
    }

    function stopFollowing() {
        if (!following) return;
        following = false;
        drawLiveState();
    }

    function showFollowPill() {
        followPill.style.display = 'inline-flex';
        followPill.innerHTML = '<i class="bi bi-arrow-down-short"></i> ' +
            (newWhileAway > 0 ? newWhileAway + ' new. Click to follow.' : 'Click to follow');
    }

    container.addEventListener('scroll', () => {
        if (Date.now() < suppressScroll) return;
        if (isAtBottom()) {
            if (!following) startFollowing();
        } else {
            stopFollowing();
            if (newWhileAway > 0) showFollowPill();
        }
    });

    followPill.addEventListener('click', startFollowing);

    // --- Build a log line DOM element ---
    // History and live lines are the same records, so these fields tell whether a line is already on screen.
    const lineKey = data => [data.ts, data.level || 'INFO', data.mod, data.msg].join('\n');

    function buildLogLine(data) {
        const level = data.level || 'INFO';
        const span = document.createElement('span');
        span.className = 'log-line ' + (LOG_LEVEL_CLASS[level] || '');
        span.dataset.source = data.mod || '';
        span.dataset.ts = data.ts || '';
        span.dataset.key = lineKey(data);
        span.dataset.raw = (data.ts || '') + ' ' + level + ' ' + (data.mod || '') + '.' + (data.func || '') + ':' + (data.line || '') + ' ' + (data.msg || '');
        span.tabIndex = 0;
        span.setAttribute('role', 'button');
        span.setAttribute('aria-expanded', 'false');
        if (data.mod && !Array.from(sourceSelect.options).some(option => option.value === data.mod)) sourceSelect.add(new Option(data.mod, data.mod));

        const ts = '<span class="log-ts">' + escapeHtml(data.ts || '') + '</span>';
        const lvl = '<span class="log-lvl">' + escapeHtml(level) + '</span>';
        const mod = data.mod ? '<span class="log-mod">[' + escapeHtml(data.mod) + ']</span>' : '';
        const msg = '<span class="log-msg">' + escapeHtml(data.msg || '') + '</span>';
        const detail = '<span class="log-detail">' + escapeHtml(data.mod || '') + '.' + escapeHtml(data.func || '') + ':' + escapeHtml(String(data.line || '')) + '</span>';

        span.innerHTML = ts + lvl + mod + msg + detail + '<span class="log-raw">' + escapeHtml(span.dataset.raw) + '</span>';
        const toggleDetail = () => { span.classList.toggle('expanded'); span.setAttribute('aria-expanded', String(span.classList.contains('expanded'))); };
        span.addEventListener('click', toggleDetail);
        span.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); toggleDetail(); } });

        const q = searchInput.value;
        if (!matchesSearch(span.dataset.raw, q) || (sourceSelect.value && sourceSelect.value !== span.dataset.source)) {
            span.classList.add('log-line-hidden');
        }
        return span;
    }

    // --- Load history from the API ---
    async function loadHistory(before) {
        const params = new URLSearchParams({ limit: HISTORY_LIMIT, level: currentLevel });
        if (before) params.set('before', before);
        try {
            const resp = await fetch('/api/logs/history?' + params.toString());
            if (!resp.ok) throw new Error('History request failed');
            const data = await resp.json();
            return { ...data, lines: data.lines || [] };
        } catch {
            return { lines: [], has_more: false, oldest_ts: '', error: true };
        }
    }

    function refreshView() {
        countEl.textContent = lineCount.toLocaleString() + ' log lines';
        regroupLogs();
        applySearch();
    }

    // Removes the oldest lines over the limit, in one pass; "Load older" can fetch them again.
    function trimToCap() {
        const excess = lineCount - (following ? MAX_LINES : MAX_LINES_AWAY);
        if (excess <= 0) return false;
        const lines = Array.from(container.querySelectorAll('.log-line'));
        // Grouped lines sit by source, so page order isn't time order there.
        if (document.getElementById('logGroupSource').checked) lines.sort((a, b) => a.dataset.ts.localeCompare(b.dataset.ts));
        let cut = excess;
        // "Load older" asks for lines before oldestTs, so lines sharing a timestamp stay or go together.
        while (cut > 0 && lines[cut - 1].dataset.ts === lines[cut].dataset.ts) cut--;
        if (!cut) return false;
        lines.slice(0, cut).forEach(line => line.remove());
        lineCount -= cut;
        oldestTs = lines[cut].dataset.ts;
        hasMore = true;
        loadOlderBtn.style.display = 'block';
        oldestNote.hidden = true;
        return true;
    }

    // Adds lines below the ones on screen.
    function appendLines(entries) {
        if (!entries.length) return;
        document.getElementById('logEmpty')?.remove();
        const frag = document.createDocumentFragment();
        entries.forEach(entry => {
            frag.appendChild(buildLogLine(entry));
            lineCount++;
            if ((entry.ts || '') > newestTs) newestTs = entry.ts;
        });
        container.appendChild(frag);
        trimToCap();
        refreshView();
        if (following) {
            scrollToBottom();
        } else {
            newWhileAway += entries.length;
            showFollowPill();
        }
    }

    function unseen(entries) {
        const shown = new Set(Array.from(container.querySelectorAll('.log-line'), line => line.dataset.key));
        return entries.filter(entry => !shown.has(lineKey(entry)));
    }

    function drawHeld() {
        const waiting = held || [];
        held = null;
        appendLines(unseen(waiting));
    }

    async function loadInitialHistory() {
        const view = ++viewSeq;
        held = [];
        const data = await loadHistory();
        if (view !== viewSeq) return;
        if (placeholder) placeholder.remove();
        if (data.error) {
            historyError = 'Couldn\'t load log history. Retry or choose a level again. Live messages reconnect automatically.';
            historyRetry = () => { clearLogContent(); startFollowing(); showHistory(); };
            showFeedback(historyError);
            drawHeld();
            return;
        }
        historyError = '';
        showFeedback('');
        if (data.lines.length > 0) {
            oldestTs = data.oldest_ts || '';
            hasMore = data.has_more;
            loadOlderBtn.style.display = hasMore ? 'block' : 'none';
            appendLines(data.lines);
        } else {
            container.insertAdjacentHTML('beforeend', '<div id="logEmpty" class="log-state"><span class="log-tile"><i class="bi bi-terminal"></i></span><b>Waiting for log lines</b><p>Messages appear here as the app writes them.</p></div>');
        }
        drawHeld();
    }

    function showHistory() {
        historyLoad = loadInitialHistory();
    }

    // What was written while this page wasn't connected: the newest page, minus what is already shown.
    async function catchUp() {
        const view = viewSeq;
        held = [];
        const data = await loadHistory();
        if (view !== viewSeq) return;
        appendLines(unseen(data.lines).filter(entry => (entry.ts || '') >= newestTs));
        drawHeld();
    }

    function resetLoadOlderBtn() {
        loadingOlder = false;
        loadOlderBtn.disabled = false;
        loadOlderBtn.innerHTML = '<i class="bi bi-clock-history"></i>Load older';
    }

    loadOlderBtn.addEventListener('click', async () => {
        if (loadingOlder || !hasMore) return;
        const view = viewSeq;
        loadingOlder = true;
        loadOlderBtn.disabled = true;
        loadOlderBtn.innerHTML = '<span class="spinner-border spinner-border-sm"></span>Loading...';

        const scrollBefore = container.scrollHeight;
        const data = await loadHistory(oldestTs);
        if (view !== viewSeq) return;
        historyError = data.error ? 'Couldn\'t load older messages. Try Load older again.' : '';
        historyRetry = () => loadOlderBtn.click();

        if (data.lines.length > 0) {
            const frag = document.createDocumentFragment();
            data.lines.forEach(entry => {
                frag.appendChild(buildLogLine(entry));
                lineCount++;
            });
            container.insertBefore(frag, oldestNote.nextSibling);
            oldestTs = data.oldest_ts || oldestTs;
            // Following would trim these off again at the next live line.
            if (lineCount > MAX_LINES) stopFollowing();
            suppressScroll = Date.now() + 300;
            container.scrollTop += container.scrollHeight - scrollBefore;
        }
        if (!data.error) hasMore = data.has_more;

        loadOlderBtn.style.display = hasMore ? 'block' : 'none';
        oldestNote.hidden = hasMore || !!data.error;
        resetLoadOlderBtn();
        refreshView();
    });

    // --- SocketIO connection ---
    // Polling-only — matches allow_upgrades=False on the server (see app.py).
    function connectSocket() {
        socket = io('/logs', {
            transports: ['polling'],
            reconnection: true,
            reconnectionAttempts: Infinity,
            reconnectionDelay: 2000,
        });

        socket.on('connect', async () => {
            connBadge.textContent = 'connected';
            connPill.className = 'pill ok';
            drawLiveState();
            socket.emit('set_level', { level: currentLevel });
            await historyLoad;
            // A view still loading asks after this connection was made, so it misses nothing.
            if (!held) await catchUp();
        });

        socket.on('disconnect', () => {
            connBadge.textContent = 'disconnected';
            connPill.className = 'pill bad';
            linkState = 'Reconnecting';
            drawLiveState();
        });

        socket.on('connect_error', () => {
            connBadge.textContent = 'error';
            connPill.className = 'pill bad';
            linkState = 'Waiting for connection';
            drawLiveState();
        });

        socket.on('log_message', onLogMessage);
    }

    // --- Live log message ---
    function onLogMessage(data) {
        if (held) held.push(data);
        else appendLines([data]);
    }

    function clearLogContent() {
        container.querySelectorAll('.log-line, #logEmpty').forEach(el => el.remove());
        noMatch.hidden = true;
        container.querySelectorAll('.log-source-group').forEach(group => group.remove());
        lineCount = 0;
        oldestTs = '';
        hasMore = false;
        newWhileAway = 0;
        followPill.style.display = 'none';
        loadOlderBtn.style.display = 'none';
        oldestNote.hidden = true;
        resetLoadOlderBtn();
        countEl.textContent = '0 lines';
    }

    // --- Search ---
    function matchesSearch(raw, query) {
        if (!query) return true;
        if (regexMode) {
            try { return new RegExp(query, 'i').test(raw); }
            catch { return true; }
        }
        return raw.toLowerCase().includes(query.toLowerCase());
    }

    function applySearch() {
        const q = searchInput.value;
        if (regexMode && q) {
            try { new RegExp(q, 'i'); }
            catch { showFeedback('That regular expression is invalid. Fix it or turn off regex mode.'); return; }
        }
        let visible = 0;
        for (const line of container.querySelectorAll('.log-line')) {
            const raw = line.dataset.raw || '';
            if (matchesSearch(raw, q) && (!sourceSelect.value || sourceSelect.value === line.dataset.source)) {
                line.classList.remove('log-line-hidden');
                visible++;
            } else {
                line.classList.add('log-line-hidden');
            }
        }
        countEl.textContent = `${visible.toLocaleString()} of ${lineCount.toLocaleString()} lines`;
        container.querySelectorAll('.log-source-group').forEach(group => { group.hidden = !group.querySelector('.log-line:not(.log-line-hidden)'); });
        noMatch.hidden = !(lineCount && !visible);
        showFeedback(historyError);
    }

    let searchDebounce = null;
    searchInput.addEventListener('input', () => {
        clearTimeout(searchDebounce);
        searchDebounce = setTimeout(applySearch, 150);
    });

    regexBtn.addEventListener('click', () => {
        regexMode = !regexMode;
        regexBtn.classList.toggle('active', regexMode);
        applySearch();
    });

    searchClearBtn.addEventListener('click', () => {
        searchInput.value = '';
        applySearch();
    });

    // --- Level buttons ---
    document.querySelectorAll('.log-level-btn').forEach(btn => {
        btn.addEventListener('click', () => {
            const level = btn.dataset.level;
            setLevelUI(level);
            storageSet(LS_KEY, level);
            if (serverLevel) storageSet(LS_KEY + '_server', serverLevel);
            if (socket && socket.connected) {
                socket.emit('set_level', { level: level });
            }
            clearLogContent();
            newestTs = '';
            startFollowing();
            showHistory();
        });
    });

    // --- Scroll nav buttons ---
    document.getElementById('logScrollTop').addEventListener('click', () => {
        suppressScroll = Date.now() + 600;
        stopFollowing();
        container.scrollTo({ top: 0, behavior: scrollBehavior() });
    });
    document.getElementById('logScrollBottom').addEventListener('click', startFollowing);

    // --- Clear ---
    clearBtn.addEventListener('click', () => {
        viewSeq++;
        held = null;
        placeholder?.remove();
        clearLogContent();
        startFollowing();
    });

    // --- Copy visible logs to clipboard ---
    function visibleLogText() {
        return Array.from(container.querySelectorAll('.log-line:not(.log-line-hidden)')).map(line => line.dataset.raw).join('\n');
    }
    document.getElementById('logDownloadBtn').addEventListener('click', () => {
        const url = URL.createObjectURL(new Blob([visibleLogText()], { type: 'text/plain;charset=utf-8' }));
        const link = document.createElement('a');
        link.href = url;
        link.download = 'media-preview-generator-logs.txt';
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
    function markCopied() {
        copyBtn.innerHTML = '<i class="bi bi-check2 me-1" aria-hidden="true"></i>Copied';
        copyBtn.title = 'Copied';
        setTimeout(() => {
            copyBtn.innerHTML = '<i class="bi bi-clipboard me-1" aria-hidden="true"></i>Copy';
            copyBtn.title = 'Copy visible logs to clipboard';
        }, 2000);
    }
    copyBtn.addEventListener('click', async () => {
        if (!container.querySelector('.log-line:not(.log-line-hidden)')) return;
        if (await copyToClipboard('```\n' + visibleLogText() + '\n```', 'Logs copied to clipboard.', 'Use Download logs instead.')) markCopied();
    });

    // --- Boot ---
    (async function boot() {
        currentLevel = await resolveDefaultLevel();
        setLevelUI(currentLevel);
        showHistory();
        connectSocket();
    })();
})();
