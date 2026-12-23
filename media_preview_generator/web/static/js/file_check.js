/* File check page: pages through GET /api/integrity/files and starts file check jobs. */
(function () {
    'use strict';

    const PAGE = 100;
    const TONE = { ok: 'ok', suspect: 'warn', few_errors: 'warn', skipped: 'none', '': 'none' };
    const EMPTY = {
        problems: 'No damaged files found so far.',
        suspect: 'No files with possible damage found so far.',
        all: 'No file has been checked yet. Select Check new files to start.',
    };
    const state = { show: 'problems', query: '', rows: [], total: 0, seq: 0, timer: null };
    const $ = (id) => document.getElementById(id);
    const n = (value) => Number(value || 0).toLocaleString();

    async function request(method, url, body) {
        const options = { method, headers: {} };
        if (body !== undefined) {
            options.headers['Content-Type'] = 'application/json';
            options.body = JSON.stringify(body);
        }
        const resp = await fetch(url, options);
        if (resp.status === 401) {
            window.location.href = '/login';
            throw new Error('Authentication required');
        }
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
        return data;
    }

    function sizeText(bytes) {
        return bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(bytes / 1e6))} MB`;
    }

    function cell(label, part) {
        return `<td data-label="${label}"><span class="fc-state is-${TONE[part.state] || 'bad'}">${escapeHtml(part.label)}</span>`
            + (part.reason ? `<small>${escapeHtml(part.reason)}</small>` : '') + '</td>';
    }

    function rowHtml(row, index) {
        const folder = row.path.slice(0, row.path.length - row.name.length);
        return `<tr><td class="fc-name">${escapeHtml(row.name)}<small>${escapeHtml(folder)}</small></td>`
            + cell('File', row.file) + cell('Video', row.video)
            + `<td class="fc-num" data-label="Size">${sizeText(row.size)}</td>`
            + `<td class="fc-num" data-label="Checked">${escapeHtml(new Date(row.checked_at * 1000).toLocaleDateString())}</td>`
            + `<td><button type="button" class="btn btn-sm btn-outline-secondary text-nowrap" data-again="${index}" aria-label="Check ${escapeHtml(row.name)} again">Check again</button></td></tr>`;
    }

    function render(summary) {
        $('fcRows').innerHTML = state.rows.map(rowHtml).join('');
        $('fcEmpty').hidden = state.rows.length > 0;
        $('fcEmpty').textContent = state.query ? 'No file matches.' : EMPTY[state.show];
        $('fcMore').hidden = state.rows.length >= state.total;
        $('fcSummary').textContent = summary.files
            ? `${n(summary.files)} files read, ${n(summary.played)} of them played through. `
                + `${n(summary.problems)} damaged, ${n(summary.suspect)} with possible damage.`
            : '';
    }

    async function load(more) {
        const seq = ++state.seq;
        const params = new URLSearchParams({ show: state.show, q: state.query, offset: more ? state.rows.length : 0, limit: PAGE });
        try {
            const data = await request('GET', `/api/integrity/files?${params}`);
            if (seq !== state.seq) return;
            state.rows = more ? state.rows.concat(data.files) : data.files;
            state.total = data.total;
            $('fcNoWorkers').hidden = data.has_workers;
            render(data.summary);
        } catch (error) {
            if (seq === state.seq) showFailure('load the file check results', error);
        }
    }

    async function start(button, body, message) {
        button.disabled = true;
        try {
            await request('POST', '/api/integrity/jobs', { priority: 'low', ...body });
            showToast('Job started', message, 'success');
        } catch (error) {
            showFailure('start the file check', error);
        } finally {
            button.disabled = false;
        }
    }

    document.querySelectorAll('[data-show]').forEach((button) => button.addEventListener('click', () => {
        state.show = button.dataset.show;
        document.querySelectorAll('[data-show]').forEach((other) => {
            other.classList.toggle('active', other === button);
            other.setAttribute('aria-pressed', String(other === button));
        });
        load(false);
    }));
    $('fcQuery').addEventListener('input', () => {
        clearTimeout(state.timer);
        state.timer = setTimeout(() => { state.query = $('fcQuery').value.trim(); load(false); }, 250);
    });
    $('fcMore').addEventListener('click', () => load(true));
    $('fcStart').addEventListener('click', (event) => start(event.currentTarget, {}, 'Files without a result are checked, newest first. Follow the job on the Dashboard.'));
    $('fcRows').addEventListener('click', (event) => {
        const button = event.target.closest('[data-again]');
        if (button) start(button, { file_paths: [state.rows[Number(button.dataset.again)].path], again: true }, 'Follow it on the Dashboard.');
    });
    load(false);
})();
