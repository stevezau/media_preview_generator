// =========================================================================
// Schedule create/edit modal + lifecycle actions
//
// All the UI for the modal that opens from the Schedules page when a user
// clicks "Add Schedule" or the edit icon next to a schedule row, plus the
// per-schedule lifecycle endpoints (toggle enabled/disabled, run-now,
// delete). Previously lived inline in app.js (lines 2631-2980).
//
// Functions exported on window:
//   - onScheduleTypeChange / onScheduleFilesChange — radio-group change handlers
//   - showNewScheduleModal / showEditScheduleModal — modal open
//   - saveSchedule — form submit (POST /api/schedules or PUT /<id>)
//   - toggleSchedule, runScheduleNow, deleteSchedule — row actions
//   plus three private helpers: _getSelectedScheduleType, _resetScheduleForm
//
// External dependencies (defined in app.js, available as window globals):
//   showToast, escapeHtml, updateScheduleList, plus bootstrap.Modal and the
//   prefix-keyed dialog helpers shared with Start new job (_jobKinds,
//   _renderJobLibraryList, _libraryCheckboxes, _showJobKindControls, ...). Loaded AFTER app.js in base.html so those refs
//   resolve.
// =========================================================================

const _SCHEDULE_DAY_NAMES = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

// "Mon to Fri", "Sat, Sun", "every day": consecutive days collapse into a range, in Monday-first order.
function _scheduleDaysLabel(days) {
    const order = [1, 2, 3, 4, 5, 6, 0].filter(day => days.includes(day));
    if (order.length === 7) return 'every day';
    const runs = [];
    for (const day of order) {
        const last = runs[runs.length - 1];
        if (last && (last[last.length - 1] + 1) % 7 === day && day !== 1) last.push(day);
        else runs.push([day]);
    }
    return runs.map(run => run.length > 2
        ? `${_SCHEDULE_DAY_NAMES[run[0]]} to ${_SCHEDULE_DAY_NAMES[run[run.length - 1]]}`
        : run.map(day => _SCHEDULE_DAY_NAMES[day]).join(', ')).join(', ');
}

// One plain-language line for the trigger, so the user can read back what they set. Client-side text only.
function _updateScheduleSummary() {
    const box = document.getElementById('scheduleWhenSummary');
    const type = document.querySelector('input[name="scheduleType"]:checked')?.value;
    if (!box || !type) return;
    let text = '';
    if (type === 'specific-time') {
        const time = document.getElementById('scheduleTime').value;
        const days = Array.from(document.querySelectorAll('.schedule-day:checked')).map(cb => parseInt(cb.value, 10));
        text = time && days.length ? `${_scheduleDaysLabel(days)} at ${time}, app time` : '';
    } else if (type === 'interval') {
        const amount = parseInt(document.getElementById('scheduleIntervalValue').value, 10);
        const unit = document.getElementById('scheduleIntervalUnit').value;
        text = amount >= 1 ? `Every ${amount === 1 ? unit.replace(/s$/, '') : `${amount} ${unit}`}` : '';
    } else {
        const cron = document.getElementById('scheduleCronInput').value.trim();
        text = cron ? `Cron ${cron}, app time` : '';
    }
    box.hidden = !text;
    const label = box.querySelector('span');
    if (label) label.textContent = text;
}

// Inline copy of a failed check beside its field; the toast stays for the flows that read it.
const _SCHEDULE_ERROR_IDS = ['scheduleNameError', 'scheduleLibrariesError', 'scheduleTimeError', 'scheduleDaysError', 'scheduleIntervalError', 'scheduleCronError'];

function _setScheduleFieldError(id, message) {
    const box = document.getElementById(id);
    if (!box) return;
    box.hidden = !message;
    const label = box.querySelector('span');
    if (label) label.textContent = message;
}

function _clearScheduleFieldErrors() {
    _SCHEDULE_ERROR_IDS.forEach(id => _setScheduleFieldError(id, ''));
}

document.getElementById('newScheduleForm')?.addEventListener('input', () => {
    _clearScheduleFieldErrors();
    _updateScheduleSummary();
});
document.getElementById('newScheduleForm')?.addEventListener('change', _updateScheduleSummary);

function onScheduleTypeChange() {
    const selected = document.querySelector('input[name="scheduleType"]:checked').value;
    document.getElementById('scheduleFieldsTime').classList.toggle('d-none', selected !== 'specific-time');
    document.getElementById('scheduleFieldsInterval').classList.toggle('d-none', selected !== 'interval');
    document.getElementById('scheduleFieldsCron').classList.toggle('d-none', selected !== 'cron');
    // stop_time only makes sense for time-of-day triggers.
    // Hide the field for interval triggers so users aren't confused
    // (and so the value gets cleared in saveSchedule).
    const stopGroup = document.getElementById('scheduleStopTimeGroup');
    if (stopGroup) {
        stopGroup.classList.toggle('d-none', selected === 'interval');
    }
    _updateScheduleSummary();
}

// Look-back picker, and what the Files choice means for the ticked job types.
function refreshScheduleFilesUi() {
    const recentlyAdded = !!document.getElementById('scheduleFilesRecent')?.checked;
    const lookbackGroup = document.getElementById('scheduleLookbackGroup');
    if (lookbackGroup) lookbackGroup.hidden = !recentlyAdded;
    const hint = document.getElementById('scheduleFilesHint');
    if (!hint) return;
    const kinds = _jobKinds('schedule');
    const previews = kinds.includes('previews');
    if (!recentlyAdded) {
        hint.textContent = 'Checks every file in the chosen libraries. Files already done are skipped. The filters below apply to every ticked job.';
    } else if (!previews) {
        hint.textContent = 'Checks what each server added within the look back time and runs the ticked jobs on just those files. No previews are made.';
    } else if (kinds.length > 1) {
        hint.textContent = 'Checks what each server added within the look back time, makes previews for it, then runs the other ticked jobs on the same files.';
    } else {
        hint.textContent = 'Checks what each server added within the look back time and makes previews for it.';
    }
}

function onScheduleFilesChange() {
    refreshScheduleFilesUi();
    _showJobKindControls('schedule');
    // When flipping to recently-added in "Add" mode with untouched defaults,
    // nudge the trigger type to Interval and pre-fill 15 minutes — that's
    // the canonical shape of a Recently Added scanner.
    if (document.getElementById('scheduleFilesRecent')?.checked) {
        const editId = document.getElementById('scheduleEditId').value;
        const intervalInput = document.getElementById('scheduleIntervalValue');
        if (!editId && intervalInput && intervalInput.value === '2') {
            document.getElementById('scheduleTypeInterval').checked = true;
            intervalInput.value = '15';
            document.getElementById('scheduleIntervalUnit').value = 'minutes';
            onScheduleTypeChange();
        }
    }
}

function _setScheduleKinds(kinds) {
    const boxes = {
        previews: 'scheduleKindPreviews',
        intro_credits: 'scheduleKindMarkers',
        loudness: 'scheduleKindLoudness',
        voice: 'scheduleKindVoice',
    };
    for (const [kind, id] of Object.entries(boxes)) {
        const box = document.getElementById(id);
        if (box) box.checked = kinds.includes(kind);
    }
}

// Only the latest load draws the list: an answer from an earlier opening would untick what this one ticked.
let _scheduleLibrariesLoadSequence = 0;
// Settles once the list shows the schedule's saved picks. Until then it reads as All libraries, so Save waits for it.
let _scheduleLibrariesReady = Promise.resolve();

// Fetches the libraries fresh on every open so the list matches the servers as they are now. False: a later opening
// took over.
async function _loadScheduleLibraries() {
    const sequence = ++_scheduleLibrariesLoadSequence;
    MediaScanFilters.setLoading('schedule', true);
    const listEl = document.getElementById('scheduleLibraryList');
    if (listEl) listEl.innerHTML = '<div class="text-muted small">Loading libraries…</div>';
    try {
        const data = await apiGet('/api/libraries');
        if (sequence !== _scheduleLibrariesLoadSequence) return false;
        libraries = data.libraries || [];
        librariesLoadError = null;
        _renderJobLibraryList(libraries, 'schedule');
    } catch (e) {
        if (sequence !== _scheduleLibrariesLoadSequence) return false;
        console.warn('Failed to load libraries for the schedule dialog:', e);
        if (listEl) listEl.innerHTML = "<div class=\"text-warning small\">Couldn't load libraries.</div>";
        showFailure('load libraries', e);
    }
    MediaScanFilters.setLoading('schedule', false);
    _updateJobScopeBadge('schedule');
    return true;
}

// A saved library the list has no row for (its server is off or didn't answer, or the library is turned off) still
// gets a ticked row, so saving keeps it until the user unticks it.
async function _keepUnlistedScheduleLibraries(entries) {
    let servers = [];
    try {
        servers = (await apiGet('/api/servers')).servers || [];
    } catch (e) {
        console.warn('Failed to load server names for the schedule dialog:', e);
    }
    const rows = entries.map((entry, index) => {
        const server = servers.find(s => s.id === entry.server_id);
        const library = server?.libraries?.find(l => String(l.id) === entry.library_id);
        const name = library?.name || `Library ${entry.library_id}`;
        const why = server?.enabled === false ? 'Server disabled'
            : library?.enabled === false ? 'Turned off' : 'Not available now';
        const id = `scheduleLibKept${index}`;
        return `
            <div class="form-check ov-lib">
                <input class="form-check-input schedule-library-checkbox" type="checkbox" checked
                       value="${escapeHtml(entry.library_id)}" id="${id}"
                       data-server-id="${escapeHtml(entry.server_id)}"
                       data-server-name="${escapeHtml(server?.name || '')}"
                       data-library-kind="${escapeHtml(library?.kind || '')}"
                       data-library-name="${escapeHtml(name)}">
                <label class="form-check-label" for="${id}">
                    ${escapeHtml(server?.name ? `${name} on ${server.name}` : name)} <span class="ov-lib-tag">${why}</span>
                </label>
            </div>
        `;
    }).join('');
    return `<div class="ov-lg" data-kept-libraries><div class="ov-lg-h"><strong>Saved in this schedule</strong>`
        + `<span class="ov-lg-count">${entries.length}</span></div>${rows}</div>`;
}

function _schedulePriorityValue() {
    // null = "no pin, use the default"; the API distinguishes an absent
    // priority from an explicit one, so this must not fall back to 2.
    const raw = document.getElementById('schedulePriority').value;
    return raw === '' ? null : (parseInt(raw, 10) || 2);
}

function _getSelectedScheduleType() {
    return document.querySelector('input[name="scheduleType"]:checked').value;
}

function _resetScheduleForm() {
    _clearScheduleFieldErrors();
    MediaScanFilters.reset('schedule');
    MediaScanFilters.setLoading('schedule', false);
    document.getElementById('scheduleLibraryAll').checked = true;
    document.getElementById('scheduleName').value = '';
    document.getElementById('scheduleEditId').value = '';
    document.getElementById('scheduleEnabled').checked = true;
    // '' = Default (inherit). Seeding '2' here was why no schedule ever
    // reached the inherit path — every save posted an explicit Normal.
    document.getElementById('schedulePriority').value = '';

    _setScheduleKinds(['previews']);
    document.getElementById('scheduleFilesAll').checked = true;
    const lookbackEl = document.getElementById('scheduleLookback');
    lookbackEl.querySelector('option[data-stored]')?.remove();
    lookbackEl.value = '1';
    const sortByEl = document.getElementById('scheduleSortBy');
    if (sortByEl) {
        sortByEl.querySelector('option[value="inherit"]')?.remove();
        sortByEl.value = 'default';
    }
    refreshScheduleFilesUi();
    _showJobKindControls('schedule');

    // Reset schedule type to Specific Time
    document.getElementById('scheduleTypeTime').checked = true;
    onScheduleTypeChange();

    // Reset Specific Time fields
    document.getElementById('scheduleTime').value = '02:00';
    const defaultDays = new Set(['1', '2', '3', '4', '5']);
    document.querySelectorAll('.schedule-day').forEach(cb => {
        cb.checked = defaultDays.has(cb.value);
    });

    // Reset Interval fields
    document.getElementById('scheduleIntervalValue').value = '2';
    document.getElementById('scheduleIntervalUnit').value = 'hours';

    // Reset Cron Expression field
    document.getElementById('scheduleCronInput').value = '';

    // Clear the optional stop time
    const stopInput = document.getElementById('scheduleStopTime');
    if (stopInput) stopInput.value = '';
}

// Enter pressed twice on the button that opens the dialog must not make a second dialog object over the first: its
// backdrop would stay on the page after closing.
function _showScheduleDialog() {
    const dialog = document.getElementById('newScheduleModal');
    if (!modalOpening(dialog)) new bootstrap.Modal(dialog).show();
}

function showNewScheduleModal() {
    _resetScheduleForm();
    document.getElementById('scheduleModalTitle').textContent = 'Add schedule';
    const addIcon = document.getElementById('scheduleModalIcon');
    if (addIcon) addIcon.className = 'bi bi-calendar-plus';
    document.getElementById('scheduleSubmitBtn').innerHTML =
        '<i class="bi bi-check me-1"></i>Create schedule';

    _scheduleLibrariesReady = _loadScheduleLibraries();
    _showScheduleDialog();
}

function showEditScheduleModal(scheduleId) {
    const schedule = schedules.find(s => s.id === scheduleId);
    if (!schedule) {
        showFailure('open the schedule', 'Schedule not found');
        return;
    }

    _resetScheduleForm();

    document.getElementById('scheduleEditId').value = schedule.id;
    document.getElementById('scheduleName').value = schedule.name || '';
    document.getElementById('scheduleEnabled').checked = schedule.enabled !== false;
    // ``|| 2`` would rewrite a stored null to Normal on the first edit,
    // silently pinning a schedule the user never pinned.
    const storedPriority = schedule.priority;
    document.getElementById('schedulePriority').value =
        storedPriority === null || storedPriority === undefined ? '' : String(storedPriority);
    // Pre-fill optional stop time
    const stopInput = document.getElementById('scheduleStopTime');
    if (stopInput) stopInput.value = schedule.stop_time || '';

    // Pre-select the library checkboxes from schedule.library_ids (single-element fallback for legacy entries).
    // Library ids repeat across servers, so a pinned schedule only matches the libraries of its own server.
    const savedPairs = schedule.config && Array.isArray(schedule.config.libraries) ? schedule.config.libraries : [];
    const savedIds = Array.isArray(schedule.library_ids) && schedule.library_ids.length
        ? schedule.library_ids
        : (schedule.library_id ? [schedule.library_id] : []);
    const saved = (savedPairs.length
        ? savedPairs
        : savedIds.map(id => ({ server_id: schedule.server_id, library_id: id }))
    ).map(entry => ({ server_id: String(entry.server_id || ''), library_id: String(entry.library_id) }));
    const isRowOf = (cb, entry) => cb.value === entry.library_id
        && (!entry.server_id || cb.dataset.serverId === entry.server_id);

    async function _applyLibraryPreselect() {
        const sequence = _scheduleLibrariesLoadSequence;
        const unlisted = saved.filter(entry => !_libraryCheckboxes('schedule').some(cb => isRowOf(cb, entry)));
        const keptRows = unlisted.length ? await _keepUnlistedScheduleLibraries(unlisted) : '';
        if (sequence !== _scheduleLibrariesLoadSequence) return;
        const allCb = document.getElementById('scheduleLibraryAll');
        if (allCb) allCb.checked = !saved.length;
        toggleAllLibraries(allCb, 'schedule');
        if (saved.length) {
            _libraryCheckboxes('schedule').forEach(cb => {
                cb.disabled = false;
                cb.checked = saved.some(entry => isRowOf(cb, entry));
            });
        }
        if (keptRows) {
            const listEl = document.getElementById('scheduleLibraryList');
            listEl.insertAdjacentHTML('beforeend', keptRows);
            listEl.querySelectorAll('[data-kept-libraries] input').forEach(cb => {
                cb.addEventListener('change', () => _updateJobScopeBadge('schedule'));
            });
        }
        MediaScanFilters.reset('schedule', schedule.config || {});
        _updateJobScopeBadge('schedule');
    }
    _scheduleLibrariesReady = _loadScheduleLibraries().then(latest => latest ? _applyLibraryPreselect() : null);

    // Pre-fill job types, files and look-back from the schedule's (normalised) config
    const cfg = schedule.config || {};
    _setScheduleKinds(Array.isArray(cfg.job_kinds) && cfg.job_kinds.length ? cfg.job_kinds : ['previews']);
    if (cfg.job_type === 'recently_added') {
        document.getElementById('scheduleFilesRecent').checked = true;
        const lookbackSelect = document.getElementById('scheduleLookback');
        const lookbackVal = String(cfg.lookback_hours || 1);
        // The API takes any look back from 15 minutes to 30 days, so list a stored one the picker doesn't offer.
        if (!Array.from(lookbackSelect.options).some(o => o.value === lookbackVal)) {
            const label = _lookbackLabel(Number(lookbackVal));
            const option = new Option(label.charAt(0).toUpperCase() + label.slice(1), lookbackVal);
            option.dataset.stored = '1';
            lookbackSelect.add(option);
        }
        lookbackSelect.value = lookbackVal;
    } else {
        document.getElementById('scheduleFilesAll').checked = true;
    }
    const sortBySelect = document.getElementById('scheduleSortBy');
    if (sortBySelect) {
        const savedSortBy = Object.prototype.hasOwnProperty.call(cfg, 'sort_by')
            ? (cfg.sort_by || 'default') : 'inherit';
        if (savedSortBy === 'inherit') {
            sortBySelect.add(new Option('Use configured order', 'inherit'));
        }
        if (Array.from(sortBySelect.options).some(o => o.value === savedSortBy)) {
            sortBySelect.value = savedSortBy;
        } else {
            sortBySelect.value = 'default';
        }
    }
    onScheduleFilesChange();

    if (schedule.trigger_type === 'interval' && schedule.trigger_value) {
        // Interval schedule: populate interval fields
        document.getElementById('scheduleTypeInterval').checked = true;
        const totalMinutes = parseInt(schedule.trigger_value, 10);
        if (totalMinutes >= 60 && totalMinutes % 60 === 0) {
            document.getElementById('scheduleIntervalValue').value = String(totalMinutes / 60);
            document.getElementById('scheduleIntervalUnit').value = 'hours';
        } else {
            document.getElementById('scheduleIntervalValue').value = String(totalMinutes);
            document.getElementById('scheduleIntervalUnit').value = 'minutes';
        }
    } else if (schedule.trigger_type === 'cron' && schedule.trigger_value) {
        const parts = schedule.trigger_value.split(/\s+/);
        const isSimpleTimeDays = parts.length === 5
            && /^\d+$/.test(parts[0])
            && /^\d+$/.test(parts[1])
            && parts[2] === '*'
            && parts[3] === '*'
            && /^[\d,]+$/.test(parts[4]);

        if (isSimpleTimeDays) {
            // Simple time+days pattern: use the Specific Time UI
            document.getElementById('scheduleTypeTime').checked = true;
            document.getElementById('scheduleTime').value =
                `${parts[1].padStart(2, '0')}:${parts[0].padStart(2, '0')}`;
            // Convert APScheduler day (0=Mon) back to Unix cron day (0=Sun)
            const cronDays = parts[4].split(',').map(d => String((parseInt(d.trim()) + 1) % 7));
            document.querySelectorAll('.schedule-day').forEach(cb => {
                cb.checked = cronDays.includes(cb.value);
            });
        } else {
            // Complex cron: show the raw cron input
            document.getElementById('scheduleTypeCron').checked = true;
            document.getElementById('scheduleCronInput').value = schedule.trigger_value;
        }
    }
    onScheduleTypeChange();

    document.getElementById('scheduleModalTitle').textContent = 'Edit schedule';
    const editIcon = document.getElementById('scheduleModalIcon');
    if (editIcon) editIcon.className = 'bi bi-pencil';
    document.getElementById('scheduleSubmitBtn').innerHTML =
        '<i class="bi bi-check me-1"></i>Save changes';

    _showScheduleDialog();
}

let _scheduleSaving = false;

// One save at a time, and none from a dialog that is closing: each extra click would create another schedule.
async function saveSchedule() {
    const opening = modalOpening(document.getElementById('newScheduleModal'));
    if (_scheduleSaving || !opening) return;
    const button = document.getElementById('scheduleSubmitBtn');
    _scheduleSaving = true;
    button.disabled = true;
    try {
        await _scheduleLibrariesReady;
        if (modalOpening(document.getElementById('newScheduleModal'))?.count !== opening.count) return;
        await _saveScheduleForm(opening);
    } finally {
        _scheduleSaving = false;
        button.disabled = false;
    }
}

async function _saveScheduleForm(opening) {
    const editId = document.getElementById('scheduleEditId').value;
    const name = document.getElementById('scheduleName').value.trim();
    _clearScheduleFieldErrors();
    if (!name) {
        _setScheduleFieldError('scheduleNameError', 'Name is required.');
        return;
    }

    const scheduleType = _getSelectedScheduleType();
    // Empty list → "All Libraries" master is checked → backend treats as None.
    const allLibsCb = document.getElementById('scheduleLibraryAll');
    const ticked = allLibsCb && !allLibsCb.checked ? _libraryCheckboxes('schedule', true) : [];
    if (allLibsCb && !allLibsCb.checked && ticked.length === 0) {
        _setScheduleFieldError('scheduleLibrariesError', 'Select at least one library or check All Libraries.');
        return;
    }
    const selectedLibraryIds = ticked.map(cb => cb.value);
    // Always sent: the one server when every ticked library is on it, else "" (clears a pin on edit). Ids repeat across servers.
    const tickedServerIds = new Set(ticked.map(cb => cb.dataset.serverId || ''));
    const serverId = tickedServerIds.size === 1 ? Array.from(tickedServerIds)[0] : '';
    // Display name: a single library uses its name; multi shows count.
    let libraryDisplay = 'All Libraries';
    if (selectedLibraryIds.length === 1) {
        const lib = libraries.find(l => String(l.id) === String(selectedLibraryIds[0])
            && (l.server_id || '') === (ticked[0].dataset.serverId || ''));
        libraryDisplay = lib?.name || ticked[0].dataset.libraryName || 'Selected library';
    } else if (selectedLibraryIds.length > 1) {
        libraryDisplay = `${selectedLibraryIds.length} libraries`;
    }
    const files = document.querySelector('input[name="scheduleFiles"]:checked').value;
    const jobKinds = _jobKinds('schedule');

    // Build the config blob: which job types, which files, and the options that go with those files.
    const scheduleConfig = { job_kinds: jobKinds, job_type: files };
    // Exact {server_id, library_id} picks, as Start new job sends them; absent for All Libraries.
    if (ticked.length && ticked.every(cb => cb.dataset.serverId)) {
        scheduleConfig.libraries = ticked.map(cb => ({ server_id: cb.dataset.serverId, library_id: cb.value }));
    }
    if (files === 'recently_added') {
        scheduleConfig.lookback_hours = parseFloat(document.getElementById('scheduleLookback').value) || 1;
    } else {
        const scanFilters = MediaScanFilters.read('schedule');
        if (scanFilters === null) return;
        Object.assign(scheduleConfig, scanFilters);
        // Processing order is for Previews, loudness and voice activity; Intro & Credits keeps each season together.
        const sortByEl = document.getElementById('scheduleSortBy');
        const sortBy = sortByEl ? sortByEl.value : '';
        if ((jobKinds.includes('previews') || jobKinds.includes('loudness') || jobKinds.includes('voice')) && sortBy && sortBy !== 'inherit') {
            scheduleConfig.sort_by = sortBy;
        }
    }

    // stop_time only applies to time-of-day triggers; for
    // interval triggers we always send an empty string so the backend
    // clears any pre-existing stop cron.
    const stopInputEl = document.getElementById('scheduleStopTime');
    const stopTimeValue = (scheduleType === 'interval')
        ? ''
        : (stopInputEl ? (stopInputEl.value || '') : '');

    const payload = {
        name: name,
        library_id: selectedLibraryIds.length === 1 ? selectedLibraryIds[0] : null,
        library_ids: selectedLibraryIds,
        library_name: libraryDisplay,
        server_id: serverId,
        enabled: document.getElementById('scheduleEnabled').checked,
        priority: _schedulePriorityValue(),
        config: scheduleConfig,
        stop_time: stopTimeValue,
    };

    if (scheduleType === 'specific-time') {
        const timeValue = document.getElementById('scheduleTime').value;
        if (!timeValue) {
            _setScheduleFieldError('scheduleTimeError', 'Time is required.');
            return;
        }
        const selectedDays = Array.from(document.querySelectorAll('.schedule-day:checked')).map(cb => cb.value);
        if (selectedDays.length === 0) {
            _setScheduleFieldError('scheduleDaysError', 'Select at least one day.');
            return;
        }
        const [hours, minutes] = timeValue.split(':');
        // Convert Unix cron day (0=Sun) to APScheduler day (0=Mon)
        const apsDays = selectedDays.map(d => (parseInt(d) + 6) % 7);
        payload.cron_expression = `${parseInt(minutes)} ${parseInt(hours)} * * ${apsDays.join(',')}`;
    } else if (scheduleType === 'interval') {
        const intervalValue = parseInt(document.getElementById('scheduleIntervalValue').value, 10);
        if (!intervalValue || intervalValue < 1) {
            _setScheduleFieldError('scheduleIntervalError', 'Interval must be at least 1.');
            return;
        }
        const unit = document.getElementById('scheduleIntervalUnit').value;
        payload.interval_minutes = unit === 'hours' ? intervalValue * 60 : intervalValue;
    } else if (scheduleType === 'cron') {
        const cronInput = document.getElementById('scheduleCronInput').value.trim();
        if (!cronInput) {
            _setScheduleFieldError('scheduleCronError', 'Cron expression is required.');
            return;
        }
        const parts = cronInput.split(/\s+/);
        if (parts.length !== 5) {
            _setScheduleFieldError('scheduleCronError', 'Cron expression must have 5 fields: minute, hour, day of month, month, day of week.');
            return;
        }
        payload.cron_expression = cronInput;
    }

    // Warn the user when this schedule's fire time falls inside
    // the active Quiet Hours window. The processing_paused gate in
    // execute_scheduled_job will silently skip every fire from this
    // schedule until quiet hours ends — better to flag it now than
    // have the user think the schedule is broken.
    if (typeof window._scheduleQuietHoursOverlap === 'function') {
        const synthetic = {
            trigger_type: payload.cron_expression ? 'cron' : 'interval',
            trigger_value: payload.cron_expression || String(payload.interval_minutes || ''),
        };
        const overlap = window._scheduleQuietHoursOverlap(synthetic);
        if (overlap && !await window.appConfirm(overlap + ' Save anyway?', { title: 'Schedule overlaps the pause schedule', confirmText: 'Save anyway', variant: 'warning' })) {
            return;
        }
    }

    try {
        if (editId) {
            await apiPut(`/api/schedules/${editId}`, payload);
            showToast('Schedule updated', name, 'success');
        } else {
            await apiPost('/api/schedules', payload);
            showToast('Schedule created', name, 'success');
        }

        hideModalSafely(document.getElementById('newScheduleModal'), opening);
        loadSchedules();
    } catch (error) {
        showFailure(editId ? 'update the schedule' : 'create the schedule', error);
    }
}

async function toggleSchedule(scheduleId, enabled) {
    try {
        await apiPut(`/api/schedules/${scheduleId}`, { enabled: enabled });
        loadSchedules();
    } catch (error) {
        showFailure('update the schedule', error);
    }
}

async function runScheduleNow(scheduleId) {
    try {
        await apiPost(`/api/schedules/${scheduleId}/run`);
        loadJobs();
        loadJobStats();
        showToast('Schedule started', 'Its job will appear on the Dashboard.', 'success');
    } catch (error) {
        showFailure('run the schedule', error);
    }
}

async function deleteSchedule(scheduleId) {
    if (!await window.appConfirm('Delete this schedule?', { title: 'Delete schedule', confirmText: 'Delete' })) return;

    try {
        await apiDelete(`/api/schedules/${scheduleId}`);
        loadSchedules();
        showToast('Schedule deleted', "It won't run again.", 'info');
    } catch (error) {
        showFailure('delete the schedule', error);
    }
}
