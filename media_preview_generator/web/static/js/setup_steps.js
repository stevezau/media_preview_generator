// What the setup wizard's last steps show: whether this app can open a server's files, and the first preview it makes.
// setup_page.js moves between the steps and owns the fields; it calls these through window.SetupSteps.
(function () {
    'use strict';

    const { serverTypeName, thumbnailUrl, health } = window.MPGShared;
    const $ = (id) => document.getElementById(id);

    const ICONS = {
        ok: 'bi-check-circle-fill',
        bad: 'bi-exclamation-triangle-fill',
        none: 'bi-dash-circle',
        todo: 'bi-circle',
        busy: 'bi-hourglass-split',
    };

    // One line of a .setup-checks list. `title` is text, `detail` HTML, `action` a button or link for its right side.
    function row({ tone, title, detail = '', action = null }) {
        const li = document.createElement('li');
        li.dataset.tone = tone;
        li.innerHTML = `<i class="bi ${ICONS[tone]}" aria-hidden="true"></i>`
            + `<div class="setup-check-main"><b>${escapeHtml(title)}</b>${detail ? `<small>${detail}</small>` : ''}</div>`;
        if (action) li.append(action);
        return li;
    }

    function button(label, onClick) {
        const el = document.createElement('button');
        el.type = 'button';
        el.className = 'btn btn-outline-secondary btn-sm';
        el.textContent = label;
        el.addEventListener('click', () => onClick(el));
        return el;
    }

    function link(label, href) {
        const el = document.createElement('a');
        el.className = 'btn btn-outline-secondary btn-sm';
        el.href = href;
        el.textContent = label;
        return el;
    }

    // ---------- Files: one video from each library ----------------------------------------------------------------

    const code = (text) => `<code>${escapeHtml(text)}</code>`;
    // An empty library is no problem: its videos are found when they arrive.
    const isUsable = (file) => file.status === 'ok' || file.status === 'empty';

    function fileRow(file, serverType) {
        const library = file.library;
        const server = serverTypeName(serverType);
        switch (file.status) {
            case 'ok':
                return row({
                    tone: 'ok', title: library,
                    detail: `This app can open ${code(file.local_path)}${serverType === 'plex' ? '' : ' and save its preview beside it'}.`,
                });
            case 'empty':
                return row({ tone: 'none', title: library, detail: 'No videos in this library yet.' });
            case 'not_found':
                return row({
                    tone: 'bad', title: `${library}: file not found`,
                    detail: file.local_path === file.server_path
                        ? `Nothing is at ${code(file.local_path)} in this app's container.`
                        : `${escapeHtml(server)} says ${code(file.server_path)}. This app looked for ${code(file.local_path)}.`,
                });
            case 'read_only':
                return row({ tone: 'bad', title: `${library}: can't save previews`, detail: escapeHtml(file.reason) });
            case 'unreadable':
                return row({ tone: 'bad', title: `${library}: can't open its files`, detail: escapeHtml(file.reason) });
            default:
                return row({ tone: 'bad', title: `${library}: couldn't list its files`, detail: escapeHtml(file.reason) });
        }
    }

    // The latest check: `files` is null until it has answered, `error` says why it couldn't.
    let check = { files: null, error: '', finished: Promise.resolve() };

    function drawFiles(answer, { serverType, onUseMapping }) {
        $('fileCheckRows').replaceChildren(...answer.files.map((file) => fileRow(file, serverType)));
        const server = serverTypeName(serverType);
        const mappings = answer.suggested_mappings;
        const fix = $('fileCheckFix');
        fix.replaceChildren();
        if (mappings.length) {
            const copies = new Set(mappings.map((m) => m.remote_prefix)).size < mappings.length;
            // Copies of a library are offered one by one: only the user knows which one the server plays.
            for (const offer of copies ? mappings.map((mapping) => [mapping]) : [mappings]) {
                const pairs = offer.map((m) => `${escapeHtml(server)}: ${code(m.remote_prefix)}<br>This app: ${code(m.local_prefix)}`);
                const use = button(offer.length === 1 ? 'Use this mapping' : 'Use these mappings', () => onUseMapping(offer, answer.files));
                use.className = 'btn btn-primary btn-sm';
                fix.append(row({
                    tone: 'bad',
                    title: copies ? `Is this the folder ${server} uses?` : `${server} and this app use different folders`,
                    detail: pairs.join('<br>'), action: use,
                }));
            }
        } else if (answer.files.some((file) => file.status === 'not_found')) {
            fix.append(row({
                tone: 'bad', title: 'This app can\'t see your media',
                detail: `Mount your media folder into this app's container at the path ${escapeHtml(server)} uses, recreate the container, then choose Check again. `
                    + '<a href="https://mediapreviewgenerator.dev/reference/#path-mappings" target="_blank" rel="noopener">How paths work</a>',
            }));
        }
        fix.hidden = !fix.children.length;
    }

    // Asks the app to look for one video of each library, and draws the answer. `body` is what check-files takes;
    // `onUseMapping` puts the suggested mappings into the wizard's rows; it also gets the checked files. A later call
    // replaces this one.
    function checkFiles({ serverId, serverType, body = {}, onUseMapping }) {
        const mine = { files: null, error: '' };
        const status = $('fileCheckStatus');
        status.className = 'setup-helper';
        status.innerHTML = '<span class="spinner-border spinner-border-sm me-2" aria-hidden="true"></span>Looking for one video from each library…';
        mine.finished = (async () => {
            try {
                const answer = await apiPost(`/api/servers/${encodeURIComponent(serverId)}/check-files`, body);
                if (check !== mine) return;
                mine.files = answer.files;
                drawFiles(answer, { serverType, onUseMapping });
                status.textContent = answer.files.length ? '' : 'There is no library to check.';
            } catch (error) {
                if (check !== mine) return;
                mine.error = `Couldn't check your files: ${error.message}`;
                status.className = 'small text-danger';
                status.textContent = mine.error;
            }
        })();
        check = mine;
        return mine.finished;
    }

    // Why the files of the latest check can't be used, once it has finished; '' when they can.
    async function filesProblem() {
        let waitedFor;
        do {
            waitedFor = check;
            await waitedFor.finished;
        } while (waitedFor !== check);
        if (check.error) return `${check.error.replace(/\.$/, '')}.`;
        if (!check.files || !check.files.length) return 'This server has no libraries to make previews for yet.';
        const libraries = [...new Set(check.files.filter((file) => !isUsable(file)).map((file) => file.library))];
        return libraries.length ? `This app can't use the files of ${libraries.join(', ')} yet, so they get no previews.` : '';
    }

    // The quickest file for a first preview, or null when none can be used.
    function smallestFile() {
        const usable = (check.files || []).filter((file) => file.status === 'ok');
        return usable.reduce((best, file) => (best && best.size <= file.size ? best : file), null);
    }

    const nameOf = (file) => file.title || file.local_path.split('/').pop();

    // ---------- Try it: one preview, then what to do next ---------------------------------------------------------

    const SHOWN_THUMBNAILS = 4;
    const POLL_MS = 1000;
    const wait = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });

    // Resolves to the job once it has ended. A failed read is tried again: the app may be busy with the job itself.
    async function followJob(jobId, onProgress) {
        let failures = 0;
        for (;;) {
            await wait(POLL_MS);
            try {
                const job = await apiGet(`/api/jobs/${encodeURIComponent(jobId)}`);
                failures = 0;
                if (['completed', 'failed', 'cancelled'].includes(job.status)) return job;
                onProgress(job);
            } catch (error) {
                failures += 1;
                if (failures === 10) throw error;
            }
        }
    }

    const MADE = ['generated', 'skipped_bif_exists'];

    // The preview the job made for `path`; null when it was made but the server knows an older copy of the video, so
    // looks for its preview elsewhere. Throws the reason when the job made none.
    async function previewFrom(job, path) {
        if (job.status === 'cancelled') throw new Error('the job was cancelled.');
        const [{ files }, details] = await Promise.all([
            apiGet(`/api/jobs/${encodeURIComponent(job.id)}/files`),
            apiGet(`/api/inspector/file?path=${encodeURIComponent(path)}`),
        ]);
        const result = files[0] || {};
        const { preview } = details;
        // A made file can carry a reason too: it says why the CPU took over from the GPU.
        if (!MADE.includes(result.outcome)) {
            throw new Error(result.reason || job.error || 'the job made no preview. The Dashboard has its log.');
        }
        return preview && preview.frame_count ? preview : null;
    }

    function drawThumbnails(preview) {
        const count = Math.min(SHOWN_THUMBNAILS, preview.frame_count);
        $('tryThumbnails').replaceChildren(...Array.from({ length: count }, (_, i) => {
            const image = document.createElement('img');
            image.src = thumbnailUrl(preview, Math.floor(((i + 0.5) / count) * preview.frame_count));
            image.alt = `Thumbnail ${i + 1} of ${count}`;
            return image;
        }));
        $('tryThumbnails').hidden = false;
    }

    function showProgress(job) {
        const running = job.status === 'running';
        const percent = Math.round((job.progress && job.progress.percent) || 0);
        $('tryBar').style.width = `${running ? percent : 0}%`;
        $('tryStatus').textContent = running ? `Making previews: ${percent}%` : 'Waiting for a worker…';
    }

    async function tryFile(server, file) {
        const start = $('tryStart');
        start.disabled = true;
        $('tryError').hidden = true;
        $('tryProgress').hidden = false;
        showProgress({ status: 'pending' });
        const failed = (message) => {
            $('tryError').textContent = message;
            $('tryError').hidden = false;
            start.disabled = false;
            start.textContent = 'Try again';
        };
        try {
            const job = await apiPost('/api/jobs/manual', { file_paths: [file.local_path], server_id: server.id });
            const preview = await previewFrom(await followJob(job.id, showProgress), file.local_path);
            if (preview) {
                drawThumbnails(preview);
                $('tryTitle').textContent = 'It works';
                $('tryLead').innerHTML = `The previews for <strong>${escapeHtml(nameOf(file))}</strong> are ready.`;
                start.hidden = true;
            } else {
                failed(`Couldn't show the previews: ${server.name} knows an older copy of this video. Scan the library in ${server.name}, then try again.`);
            }
        } catch (error) {
            failed(`Couldn't make the previews: ${error.message}`);
        }
        $('tryProgress').hidden = true;
    }

    // Installing a plugin restarts the server and a typed confirmation guards a loss: both stay on the Servers page.
    function plainFix(setting) {
        const action = (setting.actions || {})[window.MPGShared.fixDirection(setting)];
        const elsewhere = !action || (action.confirm && action.confirm.kind === 'type')
            || ['install_plugin', 'update_plugin', 'uninstall_plugin'].includes(action.action);
        return elsewhere ? null : action;
    }

    // One row with one button that makes several changes. Each change is described once, however many libraries it
    // covers.
    function fixesRow(server, title, fixes) {
        const changes = new Set(fixes.map(({ setting, action }) => (
            action.confirm && action.confirm.body ? sanitizeNotificationHtml(action.confirm.body) : escapeHtml(setting.reason || setting.label)
        )));
        return row({
            tone: 'bad', title, detail: [...changes].map((change) => `<div>${change}</div>`).join(''),
            action: button('Change them', async (el) => {
                el.disabled = true;
                el.textContent = 'Changing…';
                for (const { action } of fixes) {
                    const answer = await window.MPGShared.applyCheckAction(server.id, action);
                    if (!answer.ok) {
                        showFailure('change the settings', answer.error || `HTTP ${answer.status}`);
                        break;
                    }
                }
                await drawSettings(server, true);
            }),
        });
    }

    // Plex's own defaults hide new previews until the night. The Servers page only recommends changing that, but
    // someone who has just made their first preview goes to look for it.
    const SHOWN_AT_NIGHT = 'plex_scheduled_jobs_hold_previews';

    // The server's settings that hide previews.
    async function settingRows(server) {
        const openServers = () => link('Open Servers', '/servers');
        const { data, error } = await window.MPGShared.loadReadiness(server.id);
        if (error) {
            return [row({
                tone: 'bad', title: `Couldn't check the settings of ${server.name}`, detail: escapeHtml(error), action: openServers(),
            })];
        }
        const { mustFix, recommended } = health.splitChecks(data.sections);
        const withFix = (items) => items.map(({ check: setting }) => ({ setting, action: plainFix(setting) }));
        // `bulk: false` is a change that reaches beyond its row, so it is never made together with others.
        const together = ({ setting, action }) => action && setting.bulk !== false;
        const settings = withFix(mustFix);
        const fixes = settings.filter(together);
        const byHand = settings.filter((item) => !together(item));
        const atNight = withFix(recommended.filter((item) => item.check.id === SHOWN_AT_NIGHT));
        return [
            ...(fixes.length ? [fixesRow(server, `Settings to change in ${server.name}`, fixes)] : []),
            ...byHand.map(({ setting }) => row({
                tone: 'bad', title: setting.label, detail: escapeHtml(setting.reason || ''), action: openServers(),
            })),
            // Without permission to change Plex's settings the row still says when previews appear.
            ...atNight.map((fix) => (fix.action
                ? fixesRow(server, fix.setting.label, [fix])
                : row({ tone: 'bad', title: fix.setting.label, detail: escapeHtml(fix.setting.reason || '') }))),
        ];
    }

    // Draws those rows above the other next steps. `changed` is true after a change made here.
    async function drawSettings(server, changed = false) {
        const rows = await settingRows(server);
        if (changed && !rows.length) {
            rows.push(row({ tone: 'ok', title: `${server.name} is set up to show these previews` }));
        }
        rows.forEach((line) => { line.dataset.setting = ''; });
        const steps = $('setupNextSteps');
        steps.querySelectorAll('[data-setting]').forEach((line) => line.remove());
        steps.prepend(...rows);
    }

    function everythingRow(server) {
        const libraries = server.libraries.filter((library) => library.enabled);
        const line = row({
            tone: 'todo', title: 'Make previews for everything', detail: escapeHtml(libraries.map((library) => library.name).join(', ')),
            action: button('Start', async (el) => {
                el.disabled = true;
                try {
                    await apiPost('/api/jobs', { libraries: libraries.map((library) => ({ server_id: server.id, library_id: library.id })) });
                    line.replaceWith(row({ tone: 'ok', title: 'The job has started', detail: 'The Dashboard shows how far it is.' }));
                } catch (error) {
                    el.disabled = false;
                    showFailure('start the job', error);
                }
            }),
        });
        return line;
    }

    // Fills the last step. `file` is smallestFile()'s answer.
    async function tryIt(server, file) {
        const start = $('tryStart');
        start.hidden = !file;
        if (file) {
            $('tryLead').innerHTML = `Setup is finished. Make the previews of <strong>${escapeHtml(nameOf(file))}</strong> first, to see that everything works.`;
            start.onclick = () => tryFile(server, file);
        } else {
            $('tryTitle').textContent = 'Setup is finished';
            $('tryLead').textContent = check.error
                || 'There is no video to try yet: this app found none it can use in your libraries. Their paths are on the Servers page.';
        }
        $('setupNextSteps').replaceChildren(
            ...(file ? [everythingRow(server)] : []),
            row({
                tone: 'todo', title: 'Connect Sonarr and Radarr', detail: 'New films and episodes get their previews as they arrive.',
                action: link('Open Automation', '/automation'),
            }),
        );
        await drawSettings(server);
    }

    window.SetupSteps = { row, checkFiles, filesProblem, smallestFile, tryIt };
})();
