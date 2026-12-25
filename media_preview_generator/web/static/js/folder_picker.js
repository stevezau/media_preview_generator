// Folder picker — Bootstrap modal for browsing the running container's
// filesystem so users don't have to type local paths into path-mapping inputs
// or the Plex config folder field. Calls /api/system/browse, server-side
// guarded against /proc, /sys, /dev etc.
//
// Usage:
//   openFolderPicker('/data', (pickedPath) => { input.value = pickedPath; });
//   // Allow picking an individual video file too (Manual Generation):
//   openFolderPicker('/data', (path, meta) => { ... meta.isDir ... },
//                    { includeFiles: true });

(function () {
    'use strict';

    const MODAL_ID = 'folderPickerModal';
    let _onPickCallback = null;
    // The folder whose contents are listed; '' until one has opened, because the start path can be a wrong one the
    // user came here to fix. Nothing can be picked while it is '' and nothing is ticked.
    let _currentPath = '';
    let _showHidden = false;
    // In includeFiles mode the browse API also returns video files and the picker is multi-select: _selected maps
    // each ticked path -> isDir and persists as the user navigates between folders, so they can gather files/folders
    // from several places before confirming. Folder-only mode leaves _selected empty and confirms the open folder.
    let _includeFiles = false;
    let _selected = new Map();

    function _ensureModalMarkup() {
        if (document.getElementById(MODAL_ID)) return;
        const html = `
            <div class="modal fade" id="${MODAL_ID}" tabindex="-1" aria-hidden="true" aria-labelledby="folderPickerTitle">
                <div class="modal-dialog modal-dialog-centered modal-lg">
                    <div class="modal-content">
                        <div class="modal-header">
                            <h5 class="modal-title" id="folderPickerTitle"><i class="bi bi-folder2-open me-2"></i>Pick a folder</h5>
                            <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button>
                        </div>
                        <div class="modal-body">
                            <div class="input-group input-group-sm mb-2">
                                <button type="button" class="btn btn-outline-secondary" id="folderPickerUpBtn" title="Go to parent folder" aria-label="Go to parent folder">
                                    <i class="bi bi-arrow-up"></i>
                                </button>
                                <input type="text" class="form-control" id="folderPickerPathInput"
                                       placeholder="/path/to/folder" aria-label="Folder path"
                                       autocomplete="off" spellcheck="false">
                                <button type="button" class="btn btn-outline-secondary" id="folderPickerGoBtn" title="Go to typed path (Enter)" aria-label="Go to typed path">
                                    <i class="bi bi-arrow-right-circle"></i>
                                </button>
                            </div>
                            <nav id="folderPickerBreadcrumb" aria-label="folder breadcrumb" class="mb-2"></nav>
                            <div class="form-check form-check-inline mb-2 small">
                                <input class="form-check-input" type="checkbox" id="folderPickerShowHidden">
                                <label class="form-check-label" for="folderPickerShowHidden">Show hidden directories</label>
                            </div>
                            <div id="folderPickerList" class="list-group small" tabindex="-1" style="max-height: 360px; overflow-y: auto;"></div>
                            <div id="folderPickerError" class="alert alert-warning small mt-2 d-none"></div>
                        </div>
                        <div class="modal-footer">
                            <div class="me-auto small text-muted">
                                Selected: <code id="folderPickerSelectedPath">—</code>
                            </div>
                            <button type="button" class="btn btn-secondary" data-bs-dismiss="modal">Cancel</button>
                            <button type="button" class="btn btn-primary" id="folderPickerConfirmBtn">
                                <i class="bi bi-check2 me-1"></i>Pick this folder
                            </button>
                        </div>
                    </div>
                </div>
            </div>
        `;
        const wrapper = document.createElement('div');
        wrapper.innerHTML = html;
        document.body.appendChild(wrapper.firstElementChild);

        document.getElementById('folderPickerShowHidden').addEventListener('change', (ev) => {
            _showHidden = ev.target.checked;
            _loadPath(_openOrTypedPath());
        });
        document.getElementById('folderPickerConfirmBtn').addEventListener('click', () => {
            // Ticked items win; with nothing ticked, fall back to the current
            // folder (legacy single-folder behaviour). The callback runs once
            // per pick so multi-select adds several chips in one go.
            const picks = _selected.size
                ? [..._selected.entries()].map(([path, isDir]) => ({ path, isDir }))
                : [{ path: _currentPath, isDir: true }];
            if (_onPickCallback) {
                try { picks.forEach((p) => _onPickCallback(p.path, { isDir: p.isDir })); } catch (e) { console.error(e); }
            }
            const modal = bootstrap.Modal.getInstance(document.getElementById(MODAL_ID));
            if (modal) modal.hide();
        });

        // Path input — Enter key navigates to the typed path, mirroring the
        // Go button. Typing alone doesn't navigate (intrusive); the user has
        // to commit with Enter or the Go button.
        const pathInput = document.getElementById('folderPickerPathInput');
        pathInput.addEventListener('keydown', (ev) => {
            if (ev.key === 'Enter') {
                ev.preventDefault();
                _loadPath(_typedPath());
            }
        });
        document.getElementById('folderPickerGoBtn').addEventListener('click', () => {
            _loadPath(_typedPath());
        });

        document.getElementById('folderPickerUpBtn').addEventListener('click', () => {
            _loadPath(_openOrTypedPath().replace(/\/+[^/]+\/?$/, '') || '/');
        });
    }

    function _typedPath() {
        return document.getElementById('folderPickerPathInput').value.trim() || '/';
    }

    // Before any folder has opened, Up and Show hidden work from the path in the box, so Up climbs out of a wrong path.
    function _openOrTypedPath() {
        return _currentPath || _typedPath();
    }

    function _renderBreadcrumb(path) {
        const el = document.getElementById('folderPickerBreadcrumb');
        const segs = path === '/' ? [''] : path.split('/');
        let cum = '';
        const items = segs.map((seg, i) => {
            if (i === 0) {
                return `<li class="breadcrumb-item"><a href="#" data-fp-path="/">/</a></li>`;
            }
            cum += '/' + seg;
            const isLast = i === segs.length - 1;
            return isLast
                ? `<li class="breadcrumb-item active" aria-current="page">${escapeHtml(seg)}</li>`
                : `<li class="breadcrumb-item"><a href="#" data-fp-path="${escapeHtml(cum)}">${escapeHtml(seg)}</a></li>`;
        });
        el.innerHTML = `<ol class="breadcrumb mb-0">${items.join('')}</ol>`;
        el.querySelectorAll('a[data-fp-path]').forEach((a) => {
            a.addEventListener('click', (ev) => {
                ev.preventDefault();
                _loadPath(ev.currentTarget.dataset.fpPath);
            });
        });
    }

    function _renderEntries(entries) {
        const list = document.getElementById('folderPickerList');
        if (!entries.length) {
            list.innerHTML = `<div class="list-group-item text-muted">No ${_includeFiles ? 'subfolders or videos' : 'subfolders'}.</div>`;
            return;
        }
        // ``is_dir`` is absent on responses from before files were supported;
        // treat a missing flag as a directory so legacy callers keep working.
        list.innerHTML = entries.map((e, index) => {
            const isDir = e.is_dir !== false;
            // Legacy folder-only mode: dirs are plain navigable rows.
            if (!_includeFiles) {
                return `<button type="button" class="list-group-item list-group-item-action d-flex justify-content-between align-items-center" data-fp-dir="${escapeHtml(e.path)}">
                    <span><i class="bi bi-folder2 me-2"></i>${escapeHtml(e.name)}</span>
                    <i class="bi bi-chevron-right text-muted"></i>
                </button>`;
            }
            // Multi-select mode: a checkbox to tick, and a name that opens the folder or labels the file's checkbox.
            const checkId = `folderPickerCheck${index}`;
            const checked = _selected.has(e.path) ? ' checked' : '';
            const checkbox = `<input type="checkbox" class="form-check-input mt-0 flex-shrink-0 fp-check" id="${checkId}" data-fp-path="${escapeHtml(e.path)}" data-fp-isdir="${isDir ? '1' : '0'}"${checked} aria-label="Select ${escapeHtml(e.name)}">`;
            const name = isDir
                ? `<button type="button" class="flex-grow-1 text-truncate text-start text-reset bg-transparent border-0 p-0 fp-nav" data-fp-dir="${escapeHtml(e.path)}"><i class="bi bi-folder2 me-2"></i>${escapeHtml(e.name)}</button>
                <i class="bi bi-chevron-right text-muted flex-shrink-0"></i>`
                : `<label class="flex-grow-1 text-truncate" style="cursor: pointer;" for="${checkId}"><i class="bi bi-film me-2"></i>${escapeHtml(e.name)}</label>`;
            return `<div class="list-group-item d-flex align-items-center gap-2">
                ${checkbox}
                ${name}
            </div>`;
        }).join('');
        list.querySelectorAll('button[data-fp-dir]').forEach((el) => {
            el.addEventListener('click', () => _loadPath(el.dataset.fpDir));
        });
        list.querySelectorAll('.fp-check').forEach((cb) => {
            cb.addEventListener('change', () => {
                if (cb.checked) _selected.set(cb.dataset.fpPath, cb.dataset.fpIsdir === '1');
                else _selected.delete(cb.dataset.fpPath);
                _syncChrome();
            });
        });
    }

    function _syncChrome() {
        document.getElementById('folderPickerUpBtn').disabled = _openOrTypedPath() === '/';
        const n = _selected.size;
        document.getElementById('folderPickerSelectedPath').textContent = n
            ? `${n} item${n === 1 ? '' : 's'} selected`
            : _currentPath || '—';
        const confirmBtn = document.getElementById('folderPickerConfirmBtn');
        confirmBtn.disabled = !n && !_currentPath;
        confirmBtn.innerHTML = n
            ? `<i class="bi bi-check2 me-1"></i>Add ${n} selected`
            : '<i class="bi bi-check2 me-1"></i>Pick this folder';
    }

    let _loadSeq = 0;

    async function _loadPath(path) {
        const seq = ++_loadSeq;
        const errEl = document.getElementById('folderPickerError');
        const list = document.getElementById('folderPickerList');
        const pathInput = document.getElementById('folderPickerPathInput');
        errEl.classList.add('d-none');
        errEl.textContent = '';
        // On failure the box keeps this path, so the user can edit it instead of typing it again.
        pathInput.value = path;
        // The row that was pressed is about to go; without this, focus would drop out of the dialog and Escape with it.
        if (list.contains(document.activeElement)) list.focus();
        list.innerHTML = '<div class="list-group-item text-muted"><span class="spinner-border spinner-border-sm me-1"></span>Loading…</div>';
        // Selections persist across navigation in multi-select mode, so we do
        // NOT clear them here — the user can gather picks from several folders.
        try {
            const qs = new URLSearchParams({ path });
            if (_showHidden) qs.set('show_hidden', '1');
            if (_includeFiles) qs.set('include_files', '1');
            const data = await apiGet('/api/system/browse?' + qs.toString());
            if (seq !== _loadSeq) return;
            _currentPath = data.path || path;
            pathInput.value = _currentPath;
            _renderBreadcrumb(_currentPath);
            _renderEntries(data.entries || []);
            _syncChrome();
            if (data.error) {
                errEl.textContent = data.error;
                errEl.classList.remove('d-none');
            }
        } catch (e) {
            if (seq !== _loadSeq) return;
            list.innerHTML = '';
            errEl.textContent = (e && e.message) || "Couldn't open this folder.";
            errEl.classList.remove('d-none');
        }
    }

    window.openFolderPicker = function (initialPath, onPick, options) {
        _ensureModalMarkup();
        _onPickCallback = typeof onPick === 'function' ? onPick : null;
        _currentPath = '';
        _showHidden = false;
        _includeFiles = !!(options && options.includeFiles);
        _selected = new Map();
        document.getElementById('folderPickerShowHidden').checked = false;
        const title = document.querySelector(`#${MODAL_ID} .modal-title`);
        if (title) {
            title.innerHTML = _includeFiles
                ? '<i class="bi bi-folder2-open me-2"></i>Pick folders or video files'
                : '<i class="bi bi-folder2-open me-2"></i>Pick a folder';
        }
        document.getElementById('folderPickerBreadcrumb').innerHTML = '';
        _loadPath(initialPath || '/');
        _syncChrome();
        const modalEl = document.getElementById(MODAL_ID);
        // Browse is often pressed inside another dialog, which would otherwise keep the keyboard.
        _pauseUnderlyingFocusTraps(modalEl);
        bootstrap.Modal.getOrCreateInstance(modalEl).show();
    };
})();
