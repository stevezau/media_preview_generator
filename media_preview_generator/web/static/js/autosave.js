/**
 * autosave.js — "save as you type" binding for settings pages.
 *
 * Saves each control of a page as it changes, so the page needs no Save button.
 * Every control saves on the native `change` event, which fires only when
 * the user changed something; text inputs also have a debounced `input`
 * fallback. All save calls for a given container are serialised via a
 * Promise chain so rapid edits never race.
 *
 * A control that saves itself, or holds nothing this page saves, carries
 * `data-no-autosave`, on itself or on any element around it.
 *
 * Usage:
 *
 *   bindAutoSave({
 *       containerSelector: '#pageContent',
 *       saveFn: () => saveWebhookSettings(),
 *       indicatorId: 'saveStatusIndicator',
 *       skipSelectors: ['#plexWebhookPublicUrl', '.action-only'],
 *   });
 *
 * The `saveFn` should be an async function that POSTs whatever state
 * it wants to persist; it already exists on both of our settings
 * pages (saveAllSettings / saveWebhookSettings).  autosave.js just
 * calls it at the right times.
 */

(function () {
    'use strict';

    const TEXT_DEBOUNCE_MS = 1200;
    const SAVED_FADE_MS = 3000;

    // Per-container save state.  Keyed by container element.
    const _saveState = new WeakMap();
    let _stopped = false;

    function _getState(container) {
        let state = _saveState.get(container);
        if (!state) {
            state = {
                savePromise: Promise.resolve(),
                debounceTimers: new Map(),
                pendingControls: new Set(),
                lastSavedAt: null,
                lastError: null,
                container,
                saveFn: null,
                indicator: null,
            };
            _saveState.set(container, state);
        }
        return state;
    }

    function _elementMatchesAny(el, selectors) {
        if (!selectors || selectors.length === 0) return false;
        for (const sel of selectors) {
            try {
                if (el.matches(sel)) return true;
            } catch (_) {
                // Invalid selector — ignore.
            }
        }
        return false;
    }

    function _classifyControl(el) {
        if (!el || !el.tagName) return 'ignore';
        const tag = el.tagName.toLowerCase();
        const type = (el.type || '').toLowerCase();

        if (tag === 'select') return 'instant';
        if (tag === 'textarea') return 'text';
        if (tag !== 'input') return 'ignore';

        switch (type) {
            case 'checkbox':
            case 'radio':
            case 'range':
            case 'color':
            case 'number':
                return 'instant';
            case 'hidden':
            case 'button':
            case 'submit':
            case 'reset':
            case 'file':
            case 'image':
                return 'ignore';
            default:
                return 'text';
        }
    }

    // Marks which control a save is for, so the user sees WHICH field persisted rather than only a page-level state.
    function _markControls(controls, phase) {
        controls.forEach((el) => {
            clearTimeout(el._autosaveRing);
            el.classList.remove('is-saving', 'is-saved', 'is-save-error');
            if (phase === 'saving') el.classList.add('is-saving');
            if (phase === 'saved') {
                el.classList.add('is-saved');
                el._autosaveRing = setTimeout(() => el.classList.remove('is-saved'), 1000);
            }
            if (phase === 'error') el.classList.add('is-save-error');
        });
    }

    function _triggerSave(container) {
        const state = _getState(container);
        if (_stopped || !state.saveFn) return;
        _markControls(state.pendingControls, 'saving');

        // Chain off the previous save (catch to break error propagation)
        // so we serialize per-container and never lose a later edit to an
        // earlier failed save.
        const saveId = (state.saveCounter = (state.saveCounter || 0) + 1);
        state.savePromise = state.savePromise.catch(() => {}).then(async () => {
            _render(state, 'saving');
            // Taken only now, so a save queued behind a failed one also covers the controls that one gave back.
            const controls = Array.from(state.pendingControls);
            state.pendingControls.clear();
            try {
                await state.saveFn();
                state.lastSavedAt = new Date();
                state.lastError = null;
                _markControls(controls, 'saved');
                _render(state, 'saved');
                // Fade to idle after a moment so the indicator doesn't
                // stay "just saved" forever.
                setTimeout(() => {
                    // Only fade if no newer save has started since.
                    if (state.saveCounter === saveId && state.lastError === null) _render(state, 'idle');
                }, SAVED_FADE_MS);
            } catch (err) {
                console.error('Auto-save failed:', err);
                state.lastError = err;
                controls.forEach((el) => state.pendingControls.add(el));
                _markControls(controls, 'error');
                _render(state, 'error');
            }
        });
    }

    function _flushAndTriggerSave(container, el) {
        // Cancel any pending debounce for this element and save now.
        const state = _getState(container);
        const timer = state.debounceTimers.get(el);
        if (timer) {
            clearTimeout(timer);
            state.debounceTimers.delete(el);
        }
        state.pendingControls.add(el);
        _triggerSave(container);
    }

    function _debouncedTriggerSave(container, el) {
        const state = _getState(container);
        const existing = state.debounceTimers.get(el);
        if (existing) clearTimeout(existing);
        const timer = setTimeout(() => {
            state.debounceTimers.delete(el);
            state.pendingControls.add(el);
            _triggerSave(container);
        }, TEXT_DEBOUNCE_MS);
        state.debounceTimers.set(el, timer);
    }

    function _render(state, phase) {
        const ind = state.indicator;
        if (!ind) return;
        ind.dataset.phase = phase;
        const timeStr = state.lastSavedAt
            ? state.lastSavedAt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
            : '';

        switch (phase) {
            case 'saving':
                ind.className = 'autosave-indicator saving text-muted small';
                ind.innerHTML =
                    '<i class="bi bi-arrow-clockwise me-1 autosave-spin"></i>Saving…';
                break;
            case 'saved':
                ind.className = 'autosave-indicator saved text-success small';
                ind.innerHTML =
                    '<i class="bi bi-check-circle me-1"></i>Saved' +
                    (timeStr ? ' at ' + timeStr : '');
                break;
            case 'idle':
                if (state.lastSavedAt) {
                    ind.className = 'autosave-indicator idle text-muted small';
                    ind.innerHTML =
                        '<i class="bi bi-check-circle me-1"></i>All changes saved';
                } else {
                    ind.className = 'autosave-indicator idle';
                    ind.innerHTML = '';
                }
                break;
            case 'error': {
                const msg = state.lastError
                    ? state.lastError.message || String(state.lastError)
                    : "The app didn't answer. Check the Logs page.";
                ind.className = 'autosave-indicator error small';
                ind.innerHTML =
                    '<a href="#" class="text-danger text-decoration-none" data-autosave-retry="1" title="' + msg.replace(/"/g, '&quot;').replace(/</g, '&lt;') + '">' +
                    '<i class="bi bi-exclamation-triangle me-1"></i>Not saved. Retry' +
                    '</a>';
                // Attach retry handler
                const link = ind.querySelector('[data-autosave-retry]');
                if (link) {
                    link.addEventListener('click', function (e) {
                        e.preventDefault();
                        _triggerSave(state.container);
                    });
                }
                console.warn('Auto-save error state:', msg);
                break;
            }
        }
    }

    function _injectStyles() {
        if (document.getElementById('autosave-styles')) return;
        const style = document.createElement('style');
        style.id = 'autosave-styles';
        style.textContent =
            '.autosave-indicator { display: inline-flex; align-items: center; min-height: 1.75rem; padding: 0 0.25rem; }' +
            '.autosave-indicator.saving { opacity: 0.85; }' +
            '.autosave-spin { display: inline-block; animation: autosave-spin 1s linear infinite; }' +
            '@keyframes autosave-spin { from { transform: rotate(0deg); } to { transform: rotate(360deg); } }';
        document.head.appendChild(style);
    }

    /**
     * Bind auto-save to all eligible form controls inside ``containerSelector``.
     *
     * @param {Object}   opts
     * @param {string}   opts.containerSelector - CSS selector for the root element.
     * @param {Function} opts.saveFn - Async function called on each save tick.
     * @param {string}   opts.indicatorId - id of the status indicator element.
     * @param {string[]} [opts.skipSelectors] - CSS selectors for controls to skip.
     */
    window.bindAutoSave = function bindAutoSave(opts) {
        _injectStyles();
        const container = document.querySelector(opts.containerSelector);
        if (!container) {
            console.warn('bindAutoSave: container not found:', opts.containerSelector);
            return;
        }
        const indicator = opts.indicatorId ? document.getElementById(opts.indicatorId) : null;
        const state = _getState(container);
        state.saveFn = opts.saveFn;
        state.indicator = indicator;

        const skip = opts.skipSelectors || [];

        function bindOne(el) {
            if (el.dataset.autosaveBound === '1') return;
            if (el.closest('[data-no-autosave]') || _elementMatchesAny(el, skip)) return;
            const kind = _classifyControl(el);
            if (kind === 'ignore') return;

            el.addEventListener('change', () => _flushAndTriggerSave(container, el));
            if (kind === 'text') {
                // For users who type and never leave the field.
                el.addEventListener('input', () => _debouncedTriggerSave(container, el));
            }
            el.dataset.autosaveBound = '1';
        }

        container.querySelectorAll('input, select, textarea').forEach(bindOne);

        // Watch for dynamically-added controls (e.g., library checkboxes
        // loaded from /api/libraries after page-ready).  A MutationObserver
        // catches children appended after bindAutoSave runs.
        const obs = new MutationObserver((mutations) => {
            for (const m of mutations) {
                for (const n of m.addedNodes) {
                    if (!(n instanceof Element)) continue;
                    if (n.matches && n.matches('input, select, textarea')) bindOne(n);
                    n.querySelectorAll && n.querySelectorAll('input, select, textarea').forEach(bindOne);
                }
            }
        });
        obs.observe(container, { childList: true, subtree: true });

        _render(state, 'idle');
    };

    /**
     * Save nothing more on this page: what it shows is out of date and it is about to be loaded again.
     */
    window.stopAutoSave = function stopAutoSave() {
        _stopped = true;
    };

    /**
     * Manually trigger a save (e.g. from a button that wraps an async
     * action and wants to flush pending debounced changes).
     */
    window.autoSaveFlush = function autoSaveFlush(containerSelector) {
        const container = document.querySelector(containerSelector);
        if (!container) return;
        const state = _getState(container);
        // Flush any debounced timers
        for (const timer of state.debounceTimers.values()) clearTimeout(timer);
        state.debounceTimers.clear();
        _triggerSave(container);
    };
})();
