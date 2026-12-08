// Servers → Configure → Processing → Voice activity (Plex only): this server's switch, and the Libraries tab's
// Voice column (voice.library_ids), shown while the switch is on. Same library-choice rules as the Intro & Credits column
// (markers_server_tab.js). servers.js calls the window globals exported at the bottom.

(function () {
    'use strict';

    // Mirrors voice.settings.DEFAULT_KINDS: movie and TV libraries unless the user chose.
    const DEFAULT_KINDS = ['movie', 'episode', 'show'];

    const $ = (sel, el) => (el || document).querySelector(sel);
    const $$ = (sel, el) => Array.from((el || document).querySelectorAll(sel));

    const tab = {
        server: null,
        // Library id → the Voice activity switch as the user last left it; empty until they flip one.
        libraryChoices: new Map(),
    };

    function isPlex(server) {
        return String((server && server.type) || '').toLowerCase() === 'plex';
    }

    function stored(server) {
        const block = server && server.voice;
        return block && typeof block === 'object' ? block : {};
    }

    function libraryDomId(libraryId) {
        return `voiceLib-${String(libraryId).replace(/[^A-Za-z0-9_-]/g, '_')}`;
    }

    function selectedByDefault(kind) {
        return DEFAULT_KINDS.includes(String(kind || '').toLowerCase());
    }

    function syncLibraryColumn() {
        const on = !!tab.server && isPlex(tab.server) && !!($('#voiceEnabled') || {}).checked;
        $$('#editLibraryTable .voice-lib-col').forEach((el) => el.classList.toggle('d-none', !on));
    }

    function syncSwitch() {
        // Any route other than "Open it from this app" (the select's empty value) goes through a Plex database node.
        const helper = !!($('#markersPlexDatabase') || {}).value;
        const hint = $('#voiceHelperHint');
        if (hint) hint.classList.toggle('d-none', !helper);
    }

    // Fills the Voice activity cell of every row servers.js rendered. A switch the user flipped keeps its state across a
    // re-render (Refresh libraries); every other one shows the stored choice, or the default when none.
    function renderLibraryColumn() {
        const ids = stored(tab.server).library_ids;
        const chosen = Array.isArray(ids) ? ids.map(String) : null;
        $$('#editLibraryList tr[data-lib-id]').forEach((row) => {
            const cell = row.querySelector('.voice-lib-cell');
            if (!cell) return;
            const id = String(row.dataset.libId);
            const byDefault = selectedByDefault(row.dataset.libKind);
            const supported = !row.dataset.libKind || byDefault;
            if (!supported) {
                cell.innerHTML = '<span class="small text-muted" title="Voice activity supports movie and TV libraries only">Not supported</span>';
                return;
            }
            const checked = tab.libraryChoices.has(id)
                ? tab.libraryChoices.get(id)
                : (chosen === null ? byDefault : chosen.includes(id));
            const label = `Voice activity for ${row.dataset.libName || id}`;
            cell.innerHTML = '<div class="form-check form-switch edit-lib-switch">'
                + `<input type="checkbox" role="switch" class="form-check-input voice-lib-toggle" id="${escapeHtml(libraryDomId(id))}" data-id="${escapeHtml(id)}" data-default="${byDefault ? '1' : '0'}" aria-label="${escapeHtml(label)}"${checked ? ' checked' : ''}>`
                + '</div>';
        });
        syncLibraryColumn();
    }

    function readLibraryIds(server) {
        const ids = stored(server).library_ids;
        const unsupported = new Set($$('#editLibraryList tr[data-lib-id]')
            .filter((row) => row.dataset.libKind && !selectedByDefault(row.dataset.libKind))
            .map((row) => String(row.dataset.libId)));
        const storedIds = Array.isArray(ids) ? ids.map(String).filter((id) => !unsupported.has(id)) : null;
        const toggles = $$('#editLibraryList .voice-lib-toggle');
        // Untouched switches keep the stored choice exactly (an explicit list equal to the defaults stays a list).
        if (tab.libraryChoices.size === 0 || !toggles.length) return storedIds;
        const ticked = toggles.filter((el) => el.checked).map((el) => el.dataset.id);
        const defaults = toggles.filter((el) => el.dataset.default === '1').map((el) => el.dataset.id);
        const sameAsDefault = ticked.length === defaults.length && ticked.every((id) => defaults.includes(id));
        return sameAsDefault ? null : ticked;
    }

    // ---------- public surface for servers.js ------------------------------------

    function loadVoiceTab(server) {
        tab.server = server;
        tab.libraryChoices = new Map();
        const plex = isPlex(server);
        const li = $('#edit-tab-voice');
        if (li) li.classList.toggle('d-none', !plex);
        const toggle = $('#voiceEnabled');
        if (toggle) toggle.checked = plex && stored(server).enabled === true;
        syncSwitch();
        renderLibraryColumn();
    }

    function readVoiceFromForm(server) {
        // The form only describes the Plex server it was loaded for; anything else keeps its stored block untouched.
        if (!tab.server || !server || tab.server.id !== server.id || !isPlex(server)) return { ...stored(server) };
        return {
            enabled: !!($('#voiceEnabled') || {}).checked,
            library_ids: readLibraryIds(server),
        };
    }

    // The same section switch as the rail and the phone strip (servers.js exports it); the direct call is the
    // fallback for a page that loaded this file without servers.js.
    function showLibrariesTab() {
        const shared = window.MPGShared && window.MPGShared.activateSection;
        if (shared) {
            shared('edit-tab-libraries');
            return;
        }
        const trigger = $('#editServerModal [data-bs-target="#edit-tab-libraries"]');
        if (trigger && window.bootstrap && window.bootstrap.Tab) window.bootstrap.Tab.getOrCreateInstance(trigger).show();
    }

    function wire() {
        const toggle = $('#voiceEnabled');
        if (toggle) toggle.addEventListener('change', () => { syncSwitch(); syncLibraryColumn(); });
        const plexDbSelect = $('#markersPlexDatabase');
        if (plexDbSelect) plexDbSelect.addEventListener('change', syncSwitch);
        const list = $('#editLibraryList');
        if (list) {
            list.addEventListener('change', (event) => {
                const el = event.target;
                if (el.classList.contains('voice-lib-toggle')) tab.libraryChoices.set(el.dataset.id, el.checked);
            });
        }
        const pointer = $('#voiceLibrariesPointer');
        if (pointer) {
            pointer.addEventListener('click', (event) => {
                if (!event.target.closest('.voice-libraries-link')) return;
                event.preventDefault();
                showLibrariesTab();
            });
        }
        const tabButton = $('#editServerModal [data-bs-target="#edit-tab-processing"]');
        if (tabButton) tabButton.addEventListener('shown.bs.tab', syncSwitch);
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wire);
    else wire();

    window.loadVoiceTab = loadVoiceTab;
    window.readVoiceFromForm = readVoiceFromForm;
    window.renderVoiceLibraryColumn = renderLibraryColumn;
})();
