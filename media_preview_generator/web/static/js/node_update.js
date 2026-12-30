// The window that updates a node: it either asks the node to update itself or shows what to run on its machine, then
// waits for the node to come back. Everything from the server is put on the page as text.

(function () {
    'use strict';

    const { CONTAINERS, NO_MAC, answers, systemName, workerImage, element, kindPicker, commandBox, macCommand, statusLine } = window.NodeCommand;
    const { requestJson: api, errorText } = window.MPGShared;

    const POLL_MS = 3000;
    // The node is away for a minute or two; past this the window offers the command again.
    const SLOW_AFTER_MS = 600000;
    const RUNNING = ['waiting', 'downloading', 'installing'];
    const DOCKER_KINDS = { compose: 'Compose', run: 'docker run', unraid: 'Unraid' };
    const KEPT = 'Its name, folders and worker groups stay.';

    // What the window is open for; null while it is closed.
    let open = null;
    let timer = null;
    let wired = false;

    const modalEl = () => document.getElementById('nodeUpdateModal');

    // The port of a Plex database node added by its address, whose installers go back to their own without it. An https
    // address has a reverse proxy's port, not the node's.
    function otherPort(node) {
        if (node.connects === 'node' || !node.url) return '';
        try {
            const { port, protocol } = new URL(node.url);
            return protocol === 'http:' && port && Number(port) !== window.PlexDbNode.PORT ? port : '';
        } catch (_) {
            return '';
        }
    }

    function factsFor(node, app) {
        const worker = (node.roles || []).includes('worker');
        // "" for a node that says nothing about its machine: the person picks.
        const other = (node.platform || {}).os ? 'docker' : '';
        const kind = { macOS: 'mac', Windows: 'windows' }[systemName(node)] || other;
        const version = worker ? app.appVersion : window.PlexDbNode.VERSION;
        const released = app.appReleased;
        const image = worker ? workerImage({ version, released }) : window.PlexDbNode.IMAGE;
        return {
            worker,
            kind,
            version,
            released,
            commit: app.appCommit,
            image,
            container: worker ? CONTAINERS.worker : CONTAINERS.plexDb,
        };
    }

    // What to do on the node's machine: the instruction, the command ("" for none) and the lines under it.
    function steps(facts, node, choice) {
        if (!facts.kind) return {};
        const port = otherPort(node);
        if (facts.kind === 'mac' && facts.worker) {
            const command = macCommand(facts);
            if (!command) return { blocked: NO_MAC };
            return { title: 'Paste this into Terminal on that Mac.', command, hints: ['Add --no-icon to the end of the command if you installed the node with it.', KEPT] };
        }
        if (facts.kind === 'mac') {
            return {
                title: 'Paste this into Terminal on that Mac, as the user Plex runs as. It may ask for your password.',
                command: window.PlexDbNode.updates.mac(port),
                hints: [`Add ${port ? '' : '--port, '}--no-icon or --plex-config-dir if you installed it with them.`],
            };
        }
        if (facts.kind === 'windows') {
            return {
                title: 'Paste this into PowerShell on that PC, as the Windows user Plex runs as.',
                command: window.PlexDbNode.updates.windows(port),
                hints: [`Add ${port ? '' : '-Port, '}-AtStartup, -PlexConfigDir or -NoIcon if you installed it with them.`],
            };
        }
        const tag = facts.image.slice(facts.image.lastIndexOf(':') + 1);
        const kept = facts.worker ? KEPT : '';
        if (choice === 'unraid') {
            const other = tag === 'dev' ? `isn't ${facts.image}` : 'names a version';
            const change = `If its Repository ${other}, edit the container, set Repository to ${facts.image} and click Apply.`;
            return { title: "Update the node's container on the Docker tab.", command: '', hints: [change, kept] };
        }
        if (choice === 'run') {
            const { container, image } = facts;
            return {
                title: 'Have the docker run command you started it with ready, then run this on that machine.',
                command: `docker pull ${image} &&\n  docker stop ${container} &&\n  docker rm ${container}`,
                hints: [`Then run your docker run command with ${image}. The node's settings stay in its /config volume.`],
            };
        }
        const change = tag === 'dev'
            ? 'Set the image tag in that file to dev first.'
            : `If the file names a version, change it to ${tag} first.`;
        return {
            title: "In the folder with the node's compose file, run this.",
            command: 'docker compose pull && docker compose up -d',
            hints: [change, kept],
        };
    }

    function build() {
        const { node, facts, self } = open;
        const root = element('div', 'np');

        const now = element('button', 'btn btn-primary np-retry d-none', 'Update now');
        now.type = 'button';
        now.addEventListener('click', start);
        const allow = element('div', 'sm-hint d-none', 'macOS may ask on that Mac to let Python reach your network. Click Allow there.');

        const manual = element('div', 'np');
        // Only a Plex database node runs on Windows.
        const systems = facts.worker ? { docker: 'Docker', mac: 'Mac' } : { docker: 'Docker', mac: 'Mac', windows: 'Windows' };
        const runsOn = facts.kind ? null : kindPicker('nodeUpdateOn', 'Runs on', systems, '', render);
        const docker = !facts.kind || facts.kind === 'docker';
        const picker = docker ? kindPicker('nodeUpdate', 'Installed with', DOCKER_KINDS, 'compose', render) : null;
        const title = element('div', 'sm-lab d-none');
        const command = commandBox();
        const hints = element('div', 'np');
        const blocked = element('div', 'sm-warnline neutral d-none');
        if (runsOn) manual.append(runsOn.wrap);
        if (picker) manual.append(picker.wrap);
        manual.append(title, command.box, hints, blocked);

        let other = null;
        if (self) {
            other = element('details', 'np-other');
            other.append(element('summary', '', 'Update with a command instead'), manual);
            other.addEventListener('toggle', render);
        }

        const status = element('div', 'np-status');
        status.setAttribute('role', 'status');
        root.append(now, allow, other || manual, status);
        document.getElementById('nodeUpdateBody').replaceChildren(root);
        document.getElementById('nodeUpdateTitle').textContent = `Update ${node.name || node.id}`;
        open.refs = { now, allow, manual, other, runsOn, picker, title, command, hints, blocked, status, say: statusLine(status) };
    }

    // A failed update to another version than this app's says nothing about this one.
    function updateState() {
        const { state = '', version = '' } = open.node.update || {};
        return state === 'failed' && version !== open.facts.version ? '' : state;
    }

    function isSlow() {
        return open.started && Date.now() - open.startedAt >= SLOW_AFTER_MS;
    }

    function isBack() {
        return answers(open.node) && open.node.state !== 'update_needed';
    }

    function renderSteps() {
        const { refs, facts, node } = open;
        const kind = refs.runsOn ? refs.runsOn.chosen() : facts.kind;
        if (refs.picker) refs.picker.wrap.classList.toggle('d-none', kind !== 'docker');
        const what = steps({ ...facts, kind }, node, refs.picker ? refs.picker.chosen() : '');
        refs.blocked.textContent = what.blocked || '';
        refs.blocked.classList.toggle('d-none', !what.blocked);
        // An instruction with no command to head stands by itself.
        refs.title.textContent = what.command ? '' : what.title || '';
        refs.title.classList.toggle('d-none', Boolean(what.command) || !what.title);
        refs.command.show(what.command || '', what.title);
        const lines = (what.hints || []).filter(Boolean);
        const key = JSON.stringify(lines);
        if (refs.hints.dataset.key !== key) {
            refs.hints.dataset.key = key;
            refs.hints.replaceChildren(...lines.map((line) => element('div', 'sm-hint', line)));
        }
        return what;
    }

    function renderStatus(what) {
        const { refs, facts, node, self, error, starting, started } = open;
        const { say } = refs;
        const name = node.name || node.id;
        const state = updateState();
        const comingBack = () => say('', 'spin', `Waiting for ${name} to come back on ${facts.version}…`);
        const doing = self && started && answers(node) ? state : '';
        const failed = (what, why = []) => say('bad', 'bi-exclamation-triangle-fill', what, why);
        if (isBack()) say('ok', 'bi-check-circle-fill', `${name} is up to date`);
        else if (error) failed(error);
        else if (starting) say('', 'spin', 'Starting the update…');
        else if (self && state === 'failed') failed(`Couldn't update ${name}`, [node.update.message]);
        else if (isSlow()) say('', 'spin', `${name} isn't back on ${facts.version} yet`, ['If it stays away, run the command below on that Mac.']);
        else if (doing === 'waiting') say('', 'spin', 'Waiting for the files on it to finish…');
        else if (doing === 'downloading') say('', 'spin', `Downloading version ${node.update.version || facts.version}…`);
        else if (doing === 'installing') say('', 'spin', 'Installing. The node stops for a short time…');
        else if (started || (!what.blocked && (!self || refs.other.open))) comingBack();
        else say('');
    }

    function render() {
        if (!open) return;
        const { refs, self } = open;
        const back = isBack();
        const failed = Boolean(open.error) || updateState() === 'failed';
        const slow = isSlow();
        const idle = !back && !open.starting && !open.started;
        const offer = self && idle;
        // What is about to be hidden may hold the focus, which would fall to the page.
        const active = document.activeElement;
        refs.now.textContent = failed ? 'Try again' : 'Update now';
        refs.now.classList.toggle('d-none', !offer);
        refs.allow.classList.toggle('d-none', !offer);
        if (refs.other) {
            refs.other.classList.toggle('d-none', !(offer || (slow && !back)));
            if ((failed || slow) && !open.opened) {
                open.opened = true;
                refs.other.open = true;
            }
        }
        refs.manual.classList.toggle('d-none', back);
        // Why it failed is read before the two ways of trying again.
        refs.status.classList.toggle('np-first', (offer && failed) || slow);
        const what = renderSteps();
        renderStatus(what);
        if (modalEl().contains(active) && active !== modalEl() && !active.getClientRects().length) modalEl().focus();
    }

    function markStarted() {
        if (!open.started) open.startedAt = Date.now();
        open.started = true;
    }

    function apply(row) {
        open.node = row;
        const state = updateState();
        if (RUNNING.includes(state)) {
            markStarted();
            // While it says so it is working on it, however long its files or the install take; only its absence is timed.
            if (answers(row)) open.startedAt = Date.now();
            // It runs after all, for instance when another tab asked first.
            open.error = '';
        }
        if (state === 'failed') open.started = false;
        render();
    }

    function gone() {
        const { onRemoved } = open;
        window.hideModalSafely(modalEl());
        stop();
        onRemoved();
    }

    function schedule() {
        clearTimeout(timer);
        if (open && !document.hidden && !isBack()) timer = setTimeout(poll, POLL_MS);
    }

    // The app checks a node in the background, so a read right after may still show the check before.
    async function poll() {
        const mine = open;
        if (!mine) return;
        const id = String(mine.node.id);
        const check = await api('POST', `/api/nodes/${encodeURIComponent(id)}/check`);
        if (open !== mine) return;
        if (check.status === 404) {
            gone();
            return;
        }
        const sent = mine.sent;
        const list = await api('GET', '/api/nodes');
        if (open !== mine) return;
        // A read from before Update now was pressed says nothing about the update.
        if (list.ok && list.data && Array.isArray(list.data.nodes) && sent === mine.sent && !mine.starting) {
            const row = list.data.nodes.find((node) => String(node.id) === id);
            if (!row) {
                gone();
                return;
            }
            mine.onRow(row);
            apply(row);
        }
        schedule();
    }

    async function start() {
        const mine = open;
        mine.sent++;
        mine.starting = true;
        mine.error = '';
        mine.opened = false;
        mine.refs.other.open = false;
        modalEl().focus();
        render();
        const r = await api('POST', `/api/nodes/${encodeURIComponent(mine.node.id)}/update`);
        if (open !== mine) return;
        mine.starting = false;
        if (r.status === 404) {
            gone();
            return;
        }
        if (r.ok && r.data && r.data.id) {
            markStarted();
            mine.onRow(r.data);
            apply(r.data);
        } else {
            mine.error = errorText(r, `Couldn't update ${mine.node.name || mine.node.id}`);
            render();
        }
        schedule();
    }

    function stop() {
        clearTimeout(timer);
        open = null;
    }

    function wire() {
        if (wired) return;
        wired = true;
        const modal = modalEl();
        modal.addEventListener('shown.bs.modal', () => {
            if (!open) return;
            const { refs } = open;
            const copy = refs.command.box.querySelector('button');
            const first = [refs.now, copy].find((el) => el.getClientRects().length);
            if (first) first.focus();
            else if (refs.runsOn) refs.runsOn.focus();
            else if (refs.picker) refs.picker.focus();
        });
        modal.addEventListener('hidden.bs.modal', () => {
            if (!open) return;
            const { opener, node } = open;
            stop();
            const card = `#node-${CSS.escape(String(node.id))}`;
            // After the dialog underneath, if any, has taken the keyboard back.
            setTimeout(() => {
                const back = [opener, document.querySelector(`${card} [data-act="update"]`), document.querySelector('#nodeModal.show'),
                    document.querySelector(`${card} [data-act="edit"]`)].find((el) => el && el.isConnected && el.getClientRects().length);
                if (back) back.focus();
            }, 0);
        });
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) clearTimeout(timer);
            else if (open && !isBack()) poll();
        });
    }

    // app: {appVersion, appCommit, appReleased, onRow(row), onRemoved()}
    function show(node, app) {
        wire();
        stop();
        open = {
            node,
            facts: factsFor(node, app),
            // Only a node whose own answer has the block can update itself, and only to a build it can name.
            self: Boolean(node.update && app.appCommit),
            onRow: app.onRow,
            onRemoved: app.onRemoved,
            opener: document.activeElement,
            started: RUNNING.includes((node.update || {}).state),
            startedAt: Date.now(),
            starting: false,
            opened: false,
            error: '',
            sent: 0,
            refs: null,
        };
        build();
        render();
        window.openModal(modalEl());
        schedule();
    }

    window.NodeUpdate = { open: show };
})();
