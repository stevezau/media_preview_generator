// Servers → Configure: the Libraries tab's per-feature columns, and the Processing tabs of the Plex-only features
// (Loudness and Voice activity). markers_server_tab.js builds its column here too. servers.js calls the window globals
// exported at the bottom.
//
// A feature's key names its elements: `.<key>-lib-col`, `.<key>-lib-cell`, `.<key>-lib-toggle`, `#<key>Enabled`,
// `#<key>LibrariesPointer` with `.<key>-libraries-link`, and the server's stored `<key>.library_ids`.

(function () {
    'use strict';

    const $ = (sel) => document.querySelector(sel);
    const $$ = (sel) => Array.from(document.querySelectorAll(sel));
    const rows = () => $$('#editLibraryList tr[data-lib-id]');

    /**
     * One feature's column of library switches.
     *
     * @param {Object} options
     * @param {string} options.key - The feature's key (above).
     * @param {string} options.label - The feature's name on screen.
     * @param {function(HTMLElement): boolean} options.supported - Whether the feature runs on a library row's library.
     * @param {function(HTMLElement): boolean} options.onByDefault - Its switch when the server stores no choice.
     * @param {function(): boolean} options.isOn - Whether the column is shown.
     */
    function libraryColumn({ key, label, supported, onByDefault, isOn }) {
        // Library id → the switch as the user last left it; empty until they flip one.
        const choices = new Map();

        function sync() {
            const on = isOn();
            $$(`#editLibraryTable .${key}-lib-col`).forEach((el) => el.classList.toggle('d-none', !on));
        }

        // Fills the cell of every row servers.js rendered. A switch the user flipped keeps its state across a re-render
        // (Refresh libraries); every other one shows the stored choice, or the default when none.
        function render(storedIds) {
            const chosen = Array.isArray(storedIds) ? storedIds.map(String) : null;
            rows().forEach((row) => {
                const cell = row.querySelector(`.${key}-lib-cell`);
                if (!cell) return;
                const id = String(row.dataset.libId);
                if (!supported(row)) {
                    cell.innerHTML = `<span class="small text-muted" title="${escapeHtml(label)} supports movie and TV libraries only">Not supported</span>`;
                    return;
                }
                const byDefault = onByDefault(row);
                const checked = choices.has(id) ? choices.get(id) : (chosen === null ? byDefault : chosen.includes(id));
                const domId = `${key}Lib-${id.replace(/[^A-Za-z0-9_-]/g, '_')}`;
                cell.innerHTML = '<div class="form-check form-switch edit-lib-switch">'
                    + `<input type="checkbox" role="switch" class="form-check-input ${key}-lib-toggle" id="${escapeHtml(domId)}" data-id="${escapeHtml(id)}" data-default="${byDefault ? '1' : '0'}" aria-label="${escapeHtml(`${label} for ${row.dataset.libName || id}`)}"${checked ? ' checked' : ''}>`
                    + '</div>';
            });
            sync();
        }

        // The library_ids to save. Untouched switches keep the stored choice (an explicit list equal to the defaults
        // stays a list), less the libraries the feature can't run on, which the server refuses.
        function read(storedIds) {
            const unsupported = new Set(rows().filter((row) => !supported(row)).map((row) => String(row.dataset.libId)));
            const kept = Array.isArray(storedIds) ? storedIds.map(String).filter((id) => !unsupported.has(id)) : null;
            const toggles = $$(`#editLibraryList .${key}-lib-toggle`);
            if (choices.size === 0 || !toggles.length) return kept;
            const ticked = toggles.filter((el) => el.checked).map((el) => el.dataset.id);
            const defaults = toggles.filter((el) => el.dataset.default === '1').map((el) => el.dataset.id);
            const sameAsDefault = ticked.length === defaults.length && ticked.every((id) => defaults.includes(id));
            return sameAsDefault ? null : ticked;
        }

        // Once per page: remember flipped switches and open the Libraries tab from the feature's link to it.
        function wire() {
            $('#editLibraryList')?.addEventListener('change', (event) => {
                const el = event.target;
                if (el.classList.contains(`${key}-lib-toggle`)) choices.set(el.dataset.id, el.checked);
            });
            $(`#${key}LibrariesPointer`)?.addEventListener('click', (event) => {
                if (!event.target.closest(`.${key}-libraries-link`)) return;
                event.preventDefault();
                window.MPGShared.activateSection('edit-tab-libraries');
            });
        }

        return { render, read, sync, wire, forget: () => choices.clear(), touched: () => choices.size > 0 };
    }

    // Mirrors loudness.settings.DEFAULT_KINDS and voice.settings.DEFAULT_KINDS: movie and TV libraries unless the user
    // chose, and the only ones either feature runs on.
    const PLEX_FEATURE_KINDS = ['movie', 'episode', 'show'];

    // A Plex-only feature: its switch on this server and its library column, shown while the switch is on.
    function plexFeatureTab({ key, label }) {
        let server = null;

        const isPlex = (s) => String((s && s.type) || '').toLowerCase() === 'plex';
        const stored = (s) => {
            const block = s && s[key];
            return block && typeof block === 'object' ? block : {};
        };
        const isMovieOrTv = (row) => PLEX_FEATURE_KINDS.includes(String(row.dataset.libKind || '').toLowerCase());
        const column = libraryColumn({
            key,
            label,
            supported: (row) => !row.dataset.libKind || isMovieOrTv(row),
            onByDefault: isMovieOrTv,
            isOn: () => !!server && isPlex(server) && !!$(`#${key}Enabled`)?.checked,
        });

        function syncHelperHint() {
            // Any route other than "Open it from this app" (the select's empty value) goes through a Plex database node.
            $(`#${key}HelperHint`)?.classList.toggle('d-none', !$('#markersPlexDatabase')?.value);
        }

        function load(next) {
            server = next;
            column.forget();
            $(`#edit-tab-${key}`)?.classList.toggle('d-none', !isPlex(server));
            const toggle = $(`#${key}Enabled`);
            if (toggle) toggle.checked = isPlex(server) && stored(server).enabled === true;
            syncHelperHint();
            render();
        }

        function read(current) {
            // The form only describes the Plex server it was loaded for; anything else keeps its stored block untouched.
            if (!server || !current || server.id !== current.id || !isPlex(current)) return { ...stored(current) };
            return {
                enabled: !!$(`#${key}Enabled`)?.checked,
                library_ids: column.read(stored(current).library_ids),
            };
        }

        function render() {
            column.render(stored(server).library_ids);
        }

        function wire() {
            column.wire();
            $(`#${key}Enabled`)?.addEventListener('change', () => { syncHelperHint(); column.sync(); });
            $('#markersPlexDatabase')?.addEventListener('change', syncHelperHint);
            $('#editServerModal [data-bs-target="#edit-tab-processing"]')?.addEventListener('shown.bs.tab', syncHelperHint);
        }

        if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wire);
        else wire();

        return { load, read, render };
    }

    window.MPGShared.libraryColumn = libraryColumn;

    const loudness = plexFeatureTab({ key: 'loudness', label: 'Loudness' });
    window.loadLoudnessTab = loudness.load;
    window.readLoudnessFromForm = loudness.read;
    window.renderLoudnessLibraryColumn = loudness.render;

    const voice = plexFeatureTab({ key: 'voice', label: 'Voice activity' });
    window.loadVoiceTab = voice.load;
    window.readVoiceFromForm = voice.read;
    window.renderVoiceLibraryColumn = voice.render;
})();
