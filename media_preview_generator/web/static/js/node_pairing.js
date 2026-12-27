// The command that makes a worker node call this app, and the wait for that call. One panel, used by Add node and by
// a node's Settings tab. Everything from the server is put on the page as text.

(function () {
    'use strict';

    const POLL_MS = 2000;
    const QUIET_AFTER_MS = 120000;
    // The app names a new node's GPU after its first check, a moment after it says "connected".
    const GPU_WAIT_MS = 15000;
    const IMAGE = 'stevezzau/media_preview_generator';
    const MAC_FILES = 'install-worker.sh uninstall-worker.sh _common.sh micromamba.pins worker-env.lock';
    const MAC_RAW = 'https://raw.githubusercontent.com/stevezau/media_preview_generator';

    const KINDS = {
        nvidia: { label: 'Docker, NVIDIA', args: '--gpus all -e NVIDIA_DRIVER_CAPABILITIES=all' },
        'intel-amd': { label: 'Docker, Intel or AMD', args: '--device /dev/dri:/dev/dri' },
        cpu: { label: 'Docker, CPU only', args: '' },
        // For a node that already runs in Docker: this app doesn't know how its container was started.
        docker: { label: 'Docker' },
        mac: { label: 'Mac' },
    };
    const NEW_KINDS = ['nvidia', 'intel-amd', 'cpu', 'mac'];
    const MOVE_KINDS = ['docker', 'mac'];

    const LOCALHOST_HINT = "Enter this machine's address on your network: the node can't reach localhost.";
    const NO_MAC = "The Mac installer needs a released version, or a dev build that knows its commit. This app is neither, so it can't use a Mac node.";

    // One word of a shell command: quoted unless every character is plain to the shell.
    function shellWord(value) {
        const text = String(value);
        if (/^[A-Za-z0-9_@%+=:,./-]+$/.test(text)) return text;
        return `'${text.replace(/'/g, "'\\''")}'`;
    }

    function isLocal(address) {
        const host = (/^(?:[a-z]+:\/\/)?(\[[^\]]*\]|[^/:?#]*)/i.exec(address) || [])[1] || '';
        const name = host.toLowerCase();
        return name === 'localhost' || name.endsWith('.localhost') || name.startsWith('127.') || name === '[::1]' || name === '0.0.0.0';
    }

    // Where the browser reaches this app, which may be under a path; "" when only this machine could use it.
    function addressFrom(href) {
        const url = new URL(href);
        if (isLocal(url.host)) return '';
        return url.origin + url.pathname.replace(/\/nodes\/?$/, '').replace(/\/+$/, '');
    }

    // Why no command can be written for this address, or "".
    function addressProblem(address) {
        if (!address || isLocal(address)) return LOCALHOST_HINT;
        return /^https?:\/\//i.test(address) ? '' : 'Start the address with http:// or https://.';
    }

    function dockerCommand(v) {
        const lines = ['docker run -d --name media-preview-node --restart unless-stopped'];
        if (v.gpuArgs) lines.push(v.gpuArgs);
        // A container's own host name is its id, so the shell there is asked for the machine's.
        const name = v.name ? shellWord(v.name) : '"$(hostname)"';
        lines.push(`-e MODE=node -e APP_URL=${shellWord(v.app)} -e NODE_CODE=${shellWord(v.code)} -e NODE_NAME=${name}`);
        lines.push(`-e PUID=${shellWord(v.puid)} -e PGID=${shellWord(v.pgid)}`);
        lines.push(`-v ${shellWord(`${v.folder}:/media:ro`)} -v media-preview-node:/config`);
        lines.push(shellWord(`${IMAGE}:${v.released ? v.version : 'dev'}`));
        return lines.join(' \\\n  ');
    }

    // A dev build has no tag: its installer and its files come from the commit it was built from.
    function macCommand(v) {
        const name = v.name ? ` --name ${shellWord(v.name)}` : '';
        const commit = v.released ? '' : ` --commit ${shellWord(v.commit)}`;
        const ref = encodeURIComponent(v.released ? v.version : v.commit);
        return [
            'mkdir -p ~/mpg-node && cd ~/mpg-node',
            `for f in ${MAC_FILES}; do`,
            `  curl -fsSLO "${MAC_RAW}/${ref}/nodes/macos/$f"`,
            'done',
            'chmod +x *.sh',
            `./install-worker.sh --version ${shellWord(v.version)}${commit} --app ${shellWord(v.app)} --code ${shellWord(v.code)}${name}`,
        ].join('\n');
    }

    function element(tag, className, text) {
        const el = document.createElement(tag);
        if (className) el.className = className;
        if (text !== undefined) el.textContent = text;
        return el;
    }

    // ``seconds`` since the epoch, as the time on this machine's clock.
    function clockTime(seconds) {
        return new Date(seconds * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    }

    // The kind a node we already know would be started with again.
    function kindFor(node) {
        if (String((node.platform || {}).os || '').toLowerCase() === 'darwin') return 'mac';
        const types = (node.gpus || []).map((gpu) => String(gpu.type || '').toUpperCase());
        if (types.includes('NVIDIA')) return 'nvidia';
        return types.some((t) => t === 'INTEL' || t === 'AMD') ? 'intel-amd' : 'cpu';
    }

    // host: an empty element with an id, which becomes the panel. onConnected(state) gets the app's answer once.
    function create(host, { onConnected } = {}) {
        const id = host.id;
        // mode: "add" (a new node), "new" (New command for a linked node) or "move" (a node added by address).
        const panel = { mode: 'add', node: null, code: null, state: null, error: '', ranOut: false, askedAt: 0, connectedAt: 0 };
        // run: bumped on every start and stop, so a late answer knows it is out of date.
        let run = 0;
        let active = false;
        let asking = false;
        let timer = null;
        let shown = '';
        let refs = null;

        function field(key, label, hint, attrs) {
            const wrap = element('div', 'sm-fld');
            const lab = element('label', 'sm-lab', label);
            lab.htmlFor = `${id}-${key}`;
            const input = element('input', 'form-control');
            Object.assign(input, { type: 'text', id: `${id}-${key}`, autocomplete: 'off', spellcheck: false }, attrs);
            const note = element('div', 'sm-hint', hint);
            note.id = `${id}-${key}-hint`;
            input.setAttribute('aria-describedby', note.id);
            input.addEventListener('input', render);
            wrap.append(lab, input, note);
            return { wrap, input, note };
        }

        function kindPicker(kinds, chosen) {
            const wrap = element('div', 'sm-fld');
            const lab = element('span', 'sm-lab', 'Runs on');
            lab.id = `${id}-kindlab`;
            const group = element('div', 'np-kind');
            group.setAttribute('role', 'radiogroup');
            group.setAttribute('aria-labelledby', lab.id);
            kinds.forEach((kind) => {
                const input = element('input', 'btn-check');
                Object.assign(input, { type: 'radio', name: `${id}-kind`, id: `${id}-kind-${kind}`, value: kind, checked: kind === chosen });
                const label = element('label', 'btn btn-outline-secondary', KINDS[kind].label);
                label.htmlFor = input.id;
                input.addEventListener('change', render);
                group.append(input, label);
            });
            wrap.append(lab, group);
            return { wrap, group };
        }

        function build() {
            const { mode, node } = panel;
            const kinds = mode === 'move' ? MOVE_KINDS : NEW_KINDS;
            let chosen = 'nvidia';
            if (node) chosen = kindFor(node);
            if (mode === 'move') chosen = chosen === 'mac' ? 'mac' : 'docker';
            const picker = kindPicker(kinds, chosen);
            const fields = element('div', 'np-fields');
            const name = mode === 'add' ? field('name', 'Name', "Leave empty to use the machine's own name.", { placeholder: 'gaming-pc' }) : null;
            const folder = mode === 'move' ? null
                : field('media', 'Media folder', 'Where that machine has your media.', { value: '/mnt/media', placeholder: '/mnt/media' });
            const app = field('app', 'This app is at', '', { value: addressFrom(window.location.href), inputMode: 'url' });
            [name, folder, app].forEach((f) => { if (f) fields.append(f.wrap); });

            const box = element('div', 'np-cmd');
            const head = element('div', 'np-cmd-head');
            const label = element('span');
            const copy = element('button', 'btn btn-sm btn-primary', 'Copy');
            copy.type = 'button';
            const text = element('pre', 'np-cmd-text');
            text.tabIndex = 0;
            text.setAttribute('aria-label', 'Command');
            copy.addEventListener('click', () => copyToClipboard(text.textContent, 'The command is on your clipboard.'));
            head.append(label, copy);
            box.append(head, text);

            const noMac = element('div', 'sm-warnline neutral d-none', NO_MAC);
            const status = element('div', 'np-status');
            status.setAttribute('role', 'status');
            const retry = element('button', 'btn btn-sm btn-outline-secondary np-retry d-none', 'Try again');
            retry.type = 'button';
            retry.addEventListener('click', () => {
                $checked(picker.group).focus();
                begin();
            });

            const root = element('div', 'np');
            root.append(picker.wrap, fields, box, noMac, status, retry);
            host.replaceChildren(root);
            shown = '';
            refs = { group: picker.group, name, folder, app, box, label, text, noMac, status, retry };
        }

        function $checked(group) {
            return group.querySelector('input:checked');
        }

        function values() {
            const { code } = panel;
            const kind = $checked(refs.group).value;
            return {
                kind,
                gpuArgs: KINDS[kind].args,
                app: refs.app.input.value.trim().replace(/\/+$/, ''),
                name: refs.name ? refs.name.input.value.trim() : '',
                folder: refs.folder ? refs.folder.input.value.trim() || '/mnt/media' : '',
                code: code && code.code,
                version: code && code.version,
                released: code && code.released,
                commit: code && code.commit,
                puid: code && code.puid,
                pgid: code && code.pgid,
            };
        }

        function commandText(v) {
            if (v.kind === 'mac') return macCommand(v);
            if (v.kind === 'docker') return `APP_URL=${shellWord(v.app)}\nNODE_CODE=${shellWord(v.code)}`;
            return dockerCommand(v);
        }

        // Rebuilt only when it says something new: a screen reader reads a status each time it changes.
        function say(tone, icon, title, detail) {
            const key = JSON.stringify([tone, icon, title, detail]);
            if (key === shown) return;
            shown = key;
            refs.status.replaceChildren();
            if (!title) return;
            const line = element('div', `np-state ${tone}`);
            const mark = element('i', icon === 'spin' ? 'sm-spin' : `bi ${icon}`);
            mark.setAttribute('aria-hidden', 'true');
            const words = element('div', 'np-words');
            words.append(element('div', 'np-title', title));
            detail.filter(Boolean).forEach((part) => words.append(element('div', 'sm-hint', part)));
            line.append(mark, words);
            refs.status.append(line);
        }

        function renderState(v) {
            const { state, code, mode, node, error } = panel;
            refs.retry.classList.toggle('d-none', !error);
            if (error) {
                say('bad', 'bi-exclamation-triangle-fill', `Couldn't make a command: ${error}`, []);
                return;
            }
            if (!code) {
                say('', 'spin', 'Making the command…', []);
                return;
            }
            if (state && state.state === 'connected') {
                say('ok', 'bi-check-circle-fill', `${state.name} connected`, [
                    state.gpu,
                    mode === 'add' && state.was_here ? 'It was already set up. Its folders and worker groups stay.' : '',
                ]);
                return;
            }
            const until = clockTime(code.expires_at);
            if (state && state.state === 'refused') {
                say('bad', 'bi-exclamation-triangle-fill', state.message, [`The code still works once, until ${until}.`]);
                return;
            }
            if (Date.now() - panel.askedAt >= QUIET_AFTER_MS) {
                let where = 'docker logs media-preview-node';
                // This app doesn't know what a container it didn't write the command for is called.
                if (v.kind === 'docker') where = 'docker logs, with its container name';
                if (v.kind === 'mac') where = 'the Terminal window';
                say('', 'spin', `Nothing yet. Look at the node's output: ${where}`, [`The app keeps waiting. The code works once, until ${until}.`]);
                return;
            }
            let detail = `The code works once, until ${until}.`;
            if (mode === 'move') detail = `The code is only for ${node.name} and works once, until ${until}.`;
            if (panel.ranOut) detail = `The last code ran out, so the command has a new one. It works once, until ${until}.`;
            say('', 'spin', `Waiting for ${node ? node.name : 'the node'}…`, [detail]);
        }

        function render() {
            const v = values();
            const mac = v.kind === 'mac';
            if (refs.folder) refs.folder.wrap.classList.toggle('d-none', mac);
            const problem = addressProblem(v.app);
            refs.app.note.textContent = problem || 'Filled in from your browser.';
            const macBlocked = mac && panel.code !== null && !panel.code.released && !panel.code.commit;
            refs.noMac.classList.toggle('d-none', !macBlocked);
            refs.status.classList.toggle('d-none', macBlocked);
            const ready = !problem && !macBlocked && panel.code !== null && !panel.error;
            refs.box.classList.toggle('d-none', !ready);
            refs.label.textContent = v.kind === 'docker'
                ? "Add these two variables to the container's environment, then recreate the container"
                : 'Run this on the other machine';
            const command = ready ? commandText(v) : '';
            if (refs.text.textContent !== command) refs.text.textContent = command;
            renderState(v);
        }

        function connected() {
            return panel.state !== null && panel.state.state === 'connected';
        }

        function waiting() {
            if (!active || panel.code === null) return false;
            return !connected() || (!panel.state.gpu && Date.now() - panel.connectedAt < GPU_WAIT_MS);
        }

        function schedule(delay) {
            clearTimeout(timer);
            if (waiting() && !document.hidden) timer = setTimeout(ask, delay);
        }

        async function ask() {
            if (asking) return;
            const mine = run;
            asking = true;
            const r = await window.MPGShared.requestJson('GET', `/api/nodes/pairing/${encodeURIComponent(panel.code.id)}`);
            if (mine !== run) return;
            asking = false;
            const state = r.ok && r.data ? r.data : null;
            const before = connected();
            // An app restart forgets its codes; asking about one it forgot is the same as one that ran out.
            if (!before && ((state && state.state === 'expired') || r.status === 404)) {
                panel.ranOut = true;
                makeCode();
                return;
            }
            // Once connected, only the GPU's name is still to come.
            if (state && (!before || state.state === 'connected')) panel.state = state;
            render();
            if (!before && connected()) {
                panel.connectedAt = Date.now();
                if (onConnected) onConnected(panel.state);
            }
            schedule(POLL_MS);
        }

        async function makeCode() {
            const mine = ++run;
            asking = false;
            clearTimeout(timer);
            const r = await window.MPGShared.requestJson('POST', '/api/nodes/pairing', panel.node ? { node_id: panel.node.id } : {});
            if (mine !== run) return;
            panel.state = null;
            if (r.ok && r.data && r.data.code) {
                panel.code = r.data;
                panel.askedAt = Date.now();
            } else {
                panel.code = null;
                const error = r.data && r.data.error;
                panel.error = (error && (error.message || error)) || `HTTP ${r.status}`;
            }
            render();
            schedule(POLL_MS);
        }

        function begin() {
            panel.code = panel.state = null;
            panel.error = '';
            panel.ranOut = false;
            render();
            makeCode();
        }

        function stop() {
            run++;
            active = false;
            asking = false;
            clearTimeout(timer);
        }

        document.addEventListener('visibilitychange', () => {
            if (document.hidden) clearTimeout(timer);
            else schedule(0);
        });

        return {
            start({ mode = 'add', node = null } = {}) {
                stop();
                active = true;
                Object.assign(panel, { mode, node });
                build();
                begin();
            },
            stop,
            clear() {
                stop();
                refs = null;
                host.replaceChildren();
            },
            focus() {
                if (refs) $checked(refs.group).focus();
            },
            typedName: () => (refs && refs.name ? refs.name.input.value.trim() : ''),
        };
    }

    window.NodePairing = { create, addressFrom };
})();
