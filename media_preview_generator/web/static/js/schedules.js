// =========================================================================
// Read-side rendering for schedules: the Dashboard's next-schedule card, the
// list and built-in jobs on the Automation page, and the pause schedule card.
// schedule_modal.js owns the create and edit dialog.
//
// base.html loads app.js and schedule_modal.js before this file.
// =========================================================================

const DAY_NAMES = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
// Monday first: the index is the app's cron day number (0 = Monday), the value a pause window's day.
const _QH_DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];

// What the Default priority choice means, for the dialog's hint and the list's badge.
const SCHEDULE_DEFAULT_PRIORITY_HINT = 'Default: in a Recently added schedule previews use Incoming job priority (Settings). '
    + 'In a Whole library schedule they run at Normal. Other job types run at Low.';


function describeSchedule(triggerType, triggerValue) {
    if (triggerType === 'interval') {
        const mins = parseInt(triggerValue, 10);
        if (mins >= 60 && mins % 60 === 0) {
            const hrs = mins / 60;
            return hrs === 1 ? 'Every hour' : `Every ${hrs} hours`;
        }
        return mins === 1 ? 'Every minute' : `Every ${mins} minutes`;
    }

    if (triggerType !== 'cron' || !triggerValue) return triggerValue || '-';

    const parts = triggerValue.split(/\s+/);
    if (parts.length !== 5) return triggerValue;

    const [minute, hour, dom, month, dow] = parts;
    const isSimple = /^\d+$/.test(minute) && /^\d+$/.test(hour)
        && dom === '*' && month === '*' && /^[\d,]+$/.test(dow);

    if (isSimple) {
        const timeStr = `${hour.padStart(2, '0')}:${minute.padStart(2, '0')}`;
        // Convert APScheduler day (0=Mon) to Unix cron day (0=Sun) for DAY_NAMES lookup
        const dayNums = dow.split(',').map(d => (Number(d) + 1) % 7);
        const allDays = dayNums.length === 7;
        const weekdays = dayNums.length === 5
            && [1,2,3,4,5].every(d => dayNums.includes(d));
        const weekends = dayNums.length === 2
            && [0,6].every(d => dayNums.includes(d));

        let dayLabel;
        if (allDays) dayLabel = 'Daily';
        else if (weekdays) dayLabel = 'Weekdays';
        else if (weekends) dayLabel = 'Weekends';
        else dayLabel = dayNums.map(d => DAY_NAMES[d] || d).join(', ');

        return `${timeStr} ${dayLabel}`;
    }

    return triggerValue;
}

// The Dashboard's read-only card: the next schedule, then how many are enabled. Editing is on the Automation page.
function updateScheduleTeaser() {
    const body = document.getElementById('scheduleTeaserBody');
    if (!body) return;
    updateQuickRunTile();

    if (!schedules || schedules.length === 0) {
        body.innerHTML =
            '<div class="dash-sched is-empty">' +
            '<span class="dash-sched-ico"><i class="bi bi-calendar-x" aria-hidden="true"></i></span>' +
            '<div><div class="dash-sched-label">Schedules</div><div class="dash-sched-name">No schedules</div></div>' +
            '<a href="/automation#schedules" class="btn btn-sm btn-outline-secondary dash-btn-sm">Create one <i class="bi bi-arrow-right" aria-hidden="true"></i></a>' +
            '</div>';
        return;
    }

    const total = schedules.length;
    const enabled = schedules.filter(s => s.enabled !== false);
    const enabledCount = enabled.length;
    const disabledCount = total - enabledCount;
    const nextOne = _nextSchedule();

    const countWord = total === 1 ? 'schedule' : 'schedules';
    let summary = total + ' ' + countWord;
    if (enabledCount === total) {
        summary += ', all enabled';
    } else if (enabledCount === 0) {
        summary += ', all disabled';
    } else {
        summary += ', ' + disabledCount + ' disabled';
    }
    const healthy = enabledCount === total;

    let block;
    if (nextOne) {
        const dt = new Date(nextOne.next_run);
        const rel = _formatRelativeToNow(dt);
        const absolute = _formatAbsoluteShort(dt);
        block =
            '<div class="dash-sched" title="' + escapeHtml(dt.toLocaleString()) + '">' +
            '<span class="dash-sched-ico"><i class="bi bi-calendar-event" aria-hidden="true"></i></span>' +
            '<div class="dash-sched-text">' +
            '<div class="dash-sched-label">Next schedule</div>' +
            '<div class="dash-sched-name text-truncate">' + escapeHtml(nextOne.name) + '</div>' +
            '<div class="dash-sched-when"><b>' + escapeHtml(rel) + '</b><span>' + escapeHtml(absolute) + '</span></div>' +
            '</div>' +
            '<a href="/automation#schedules" class="ibtn" aria-label="Manage schedules" title="Manage schedules"><i class="bi bi-sliders" aria-hidden="true"></i></a>' +
            '</div>';
    } else {
        block =
            '<div class="dash-sched is-empty">' +
            '<span class="dash-sched-ico"><i class="bi bi-clock-history" aria-hidden="true"></i></span>' +
            '<div class="dash-sched-text"><div class="dash-sched-label">Next schedule</div><div class="dash-sched-name">No upcoming jobs</div></div>' +
            '<a href="/automation#schedules" class="ibtn" aria-label="Manage schedules" title="Manage schedules"><i class="bi bi-sliders" aria-hidden="true"></i></a>' +
            '</div>';
    }

    body.innerHTML =
        block +
        '<div class="dash-sched-foot' + (healthy ? '' : ' is-warn') + '">' +
        '<i class="bi ' + (healthy ? 'bi-check-circle-fill' : 'bi-exclamation-circle-fill') + '" aria-hidden="true"></i>' +
        '<span>' + escapeHtml(summary) + '</span></div>';
}

// The enabled schedule that fires soonest, or null.
function _nextSchedule() {
    return (schedules || [])
        .filter(s => s.enabled !== false && s.next_run)
        .sort((a, b) => new Date(a.next_run) - new Date(b.next_run))[0] || null;
}

// Quick actions tile: one click runs the schedule the Dashboard's card calls "next".
function updateQuickRunTile() {
    const tile = document.getElementById('quickRunNextSchedule');
    if (!tile) return;
    const next = _nextSchedule();
    tile.disabled = !next;
    tile.dataset.scheduleId = next ? next.id : '';
    document.getElementById('quickRunNextTitle').textContent = next ? 'Run ' + next.name + ' now' : 'No schedules';
    document.getElementById('quickRunNextSub').textContent = next ? 'Next schedule' : 'Nothing to run';
    tile.setAttribute('aria-label', next ? 'Run schedule ' + next.name + ' now' : 'No schedule to run');
}

async function runNextScheduleNow() {
    const tile = document.getElementById('quickRunNextSchedule');
    const id = tile && tile.dataset.scheduleId;
    if (!id) return;
    tile.disabled = true;
    await runScheduleNow(id);
    updateQuickRunTile();
}

document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('quickRunNextSchedule')?.addEventListener('click', runNextScheduleNow);
    const priorityHint = document.getElementById('schedulePriorityDefaultHint');
    if (priorityHint) priorityHint.textContent = SCHEDULE_DEFAULT_PRIORITY_HINT;
});

// A trigger as a sentence, "Weekdays at 02:00": describeSchedule puts the time first.
function scheduleInWords(triggerType, triggerValue) {
    const described = describeSchedule(triggerType, triggerValue);
    const match = /^(\d{2}:\d{2}) (.+)$/.exec(described);
    return match ? `${match[2]} at ${match[1]}` : described;
}

// Calendar days from today to ``dt``; negative for the past.
function _dayDiff(dt) {
    const midnight = d => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
    return Math.round((midnight(dt) - midnight(new Date())) / 86400000);
}

// "Today 02:00", "Tomorrow 02:00", "Wed 02:00", else a short date — the list's next-run cell.
function _scheduleNextRunLabel(dt) {
    const time = dt.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
    const dayDiff = _dayDiff(dt);
    if (dayDiff === 0) return `Today ${time}`;
    if (dayDiff === 1) return `Tomorrow ${time}`;
    if (dayDiff > 1 && dayDiff < 7) return `${dt.toLocaleDateString(undefined, { weekday: 'short' })} ${time}`;
    return `${dt.toLocaleDateString(undefined, { day: 'numeric', month: 'short' })} ${time}`;
}

// "in 20 minutes", "tomorrow": how far off a run is. formatDate can't say this about the future.
function _formatRelativeToNow(dt) {
    const diffMs = dt.getTime() - Date.now();
    const absMs = Math.abs(diffMs);
    const past = diffMs < 0;

    if (absMs < 45 * 1000) return past ? 'just now' : 'any moment now';

    const mins = Math.round(absMs / 60000);
    if (mins < 60) {
        const unit = mins === 1 ? 'minute' : 'minutes';
        return past ? mins + ' ' + unit + ' ago' : 'in ' + mins + ' ' + unit;
    }

    const hours = Math.round(mins / 60);
    if (hours < 24) {
        const unit = hours === 1 ? 'hour' : 'hours';
        return past ? 'about ' + hours + ' ' + unit + ' ago' : 'in about ' + hours + ' ' + unit;
    }

    // 24h+ — prefer day-anchored wording ("tomorrow", "Saturday", "in 2 weeks")
    if (past) {
        const days = Math.round(hours / 24);
        if (days === 1) return 'yesterday';
        if (days < 7) return days + ' days ago';
        if (days < 14) return '1 week ago';
        if (days < 30) return Math.round(days / 7) + ' weeks ago';
        return days + ' days ago';
    }

    const dayDiff = _dayDiff(dt);
    // Late today, seen just after midnight: over 23.5 hours away but not another day.
    if (dayDiff < 1) return 'in about ' + hours + ' hours';
    if (dayDiff === 1) return 'tomorrow';
    if (dayDiff >= 2 && dayDiff <= 6) {
        const weekday = dt.toLocaleDateString(undefined, { weekday: 'long' });
        return 'on ' + weekday;
    }
    if (dayDiff === 7) return 'in 1 week';
    if (dayDiff < 14) return 'in ' + dayDiff + ' days';
    if (dayDiff < 30) return 'in ' + Math.round(dayDiff / 7) + ' weeks';
    return 'in ' + dayDiff + ' days';
}

// The time today, weekday and time within a week, else date and time.
function _formatAbsoluteShort(dt) {
    const dayDiff = _dayDiff(dt);
    const timeStr = dt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    if (dayDiff === 0) return timeStr;
    if (dayDiff >= 1 && dayDiff <= 6) {
        const weekday = dt.toLocaleDateString(undefined, { weekday: 'short' });
        return weekday + ' ' + timeStr;
    }
    return dt.toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) + ' ' + timeStr;
}

// The saved pause schedule, for the overlap warning in the list and the dialog.
window._quietHoursConfig = window._quietHoursConfig || null;

// Parse "HH:MM" → [hour, minute] or null on bad input.
function _parseHHMM(value) {
    const v = String(value || '').trim();
    if (!v) return null;
    const m = /^(\d{1,2}):(\d{1,2})$/.exec(v);
    if (!m) return null;
    const h = parseInt(m[1], 10);
    const min = parseInt(m[2], 10);
    if (!(h >= 0 && h < 24 && min >= 0 && min < 60)) return null;
    return [h, min];
}

// The weekdays (0 = Monday) a cron day-of-week field names, or null when it isn't * or a list of days and ranges.
function _cronDays(field) {
    if (field === '*') return [0, 1, 2, 3, 4, 5, 6];
    const days = [];
    for (const part of field.toLowerCase().split(',')) {
        const range = part.split('-').map(value => (/^[0-6]$/.test(value) ? Number(value) : _QH_DAYS.indexOf(value)));
        const [first, last = first] = range;
        if (range.length > 2 || first < 0 || last < first) return null;
        for (let day = first; day <= last; day++) days.push(day);
    }
    return days;
}

// {hour, minute, days} for a cron schedule with one time of day, else null: an interval or a complex time fires
// often enough that some runs fall outside any window. ``days`` is null when they can't be read from the cron.
function _scheduleFireTime(schedule) {
    if (!schedule || schedule.trigger_type !== 'cron' || !schedule.trigger_value) return null;
    const parts = String(schedule.trigger_value).split(/\s+/);
    if (parts.length !== 5) return null;
    if (!/^\d+$/.test(parts[0]) || !/^\d+$/.test(parts[1])) return null;
    const minute = parseInt(parts[0], 10);
    const hour = parseInt(parts[1], 10);
    if (!(hour >= 0 && hour < 24 && minute >= 0 && minute < 60)) return null;
    const everyDate = parts[2] === '*' && parts[3] === '*';
    return { hour, minute, days: everyDate ? _cronDays(parts[4]) : null };
}

// The warning for a schedule that fires inside a pause window, else "". A window belongs to its start day, so an
// overnight one also covers the early hours of the next day.
function _scheduleQuietHoursOverlap(schedule) {
    const qh = window._quietHoursConfig;
    if (!qh || !qh.enabled) return '';
    const windows = Array.isArray(qh.windows) ? qh.windows : [];
    const fire = _scheduleFireTime(schedule);
    if (!fire) return '';
    const fireMin = fire.hour * 60 + fire.minute;
    const fireDays = fire.days || [0, 1, 2, 3, 4, 5, 6];
    const dayName = day => day.charAt(0).toUpperCase() + day.slice(1);
    for (const w of windows) {
        const startHM = _parseHHMM(w.start);
        const endHM = _parseHHMM(w.end);
        if (!startHM || !endHM) continue;
        const startMin = startHM[0] * 60 + startHM[1];
        const endMin = endHM[0] * 60 + endHM[1];
        if (startMin === endMin) continue;
        const windowDays = Array.isArray(w.days) && w.days.length ? w.days : _QH_DAYS;
        const startsOn = day => windowDays.includes(_QH_DAYS[day]);
        const met = fireDays.filter(day => {
            if (startMin < endMin) return startsOn(day) && fireMin >= startMin && fireMin < endMin;
            return (startsOn(day) && fireMin >= startMin) || (startsOn((day + 6) % 7) && fireMin < endMin);
        });
        if (met.length === 0) continue;
        const time = String(fire.hour).padStart(2, '0') + ':' + String(fire.minute).padStart(2, '0');
        const onDays = fire.days && met.length < 7
            ? ' on ' + [...met].sort((a, b) => a - b).map(day => dayName(_QH_DAYS[day])).join('/')
            : '';
        const windowLabel = windowDays.length < 7 ? ' on ' + windowDays.map(dayName).join('/') : '';
        return 'This schedule starts at ' + time + onDays + ', inside a pause schedule window (' + w.start + ' to '
            + w.end + windowLabel + '). Jobs that start then are skipped.';
    }
    return '';
}
window._scheduleQuietHoursOverlap = _scheduleQuietHoursOverlap;

// Render a recovery banner above the schedules table when the backend
// failed to load schedules.json. Pre-fix the user saw an empty list
// with no indication their schedules existed but were unreadable
// (typical cause: file owned root:root after host-side `chown` /
// upgrade; container runs as abc:abc per linuxserver.io PUID/PGID).
//
// The banner offers a one-click recovery from the newest .bak file, plus
// a fallback explanation of the manual `chown` recovery path.
function _renderScheduleLoadBanner() {
    const tbody = document.getElementById('scheduleList');
    if (!tbody) return;
    const card = tbody.closest('.card') || tbody.closest('section') || tbody.parentElement;
    if (!card) return;

    let banner = document.getElementById('scheduleLoadBanner');
    const status = (window._schedulesLoadStatus || {}).status;
    if (!status || status === 'ok') {
        if (banner) banner.remove();
        return;
    }

    const detail = window._schedulesLoadStatus || {};
    const titleByStatus = {
        permission_denied: "Couldn't read saved schedules: file permissions.",
        corrupt_json: "Couldn't read saved schedules: the file is corrupt.",
        load_failed: "Couldn't read saved schedules.",
        no_backup: "Couldn't load schedules and no backup is available.",
    };
    const title = titleByStatus[status] || "Couldn't load schedules.";
    const hint = detail.recovery_hint || 'Check the Logs page for details.';
    const hasBackup = !!detail.backup_path;

    const recoveryButton = hasBackup
        ? `<button type="button" class="btn btn-sm btn-warning ms-2" onclick="recoverSchedulesFromBackup()">
              <i class="bi bi-arrow-counterclockwise me-1"></i>Recover from backup
           </button>`
        : '';

    const html = `
        <div id="scheduleLoadBanner" class="alert alert-warning d-flex flex-column gap-2 mb-3" role="alert">
            <div class="d-flex align-items-start gap-2">
                <i class="bi bi-exclamation-triangle-fill mt-1"></i>
                <div class="flex-grow-1">
                    <strong>${escapeHtml(title)}</strong>
                    <div class="small mt-1">${escapeHtml(hint)}</div>
                </div>
                ${recoveryButton}
            </div>
        </div>`;

    if (banner) {
        banner.outerHTML = html;
    } else {
        // Insert above the table's containing card body so it sits at the
        // top of the schedules section.
        const cardBody = tbody.closest('.card-body') || card;
        cardBody.insertAdjacentHTML('afterbegin', html);
    }
}

// Trigger backend restore from the newest schedules.json[.<stamp>].bak file.
// Used by the recovery banner above. On success, refreshes the list.
async function recoverSchedulesFromBackup() {
    const confirmed = await window.appConfirm(
        'Replace your schedules (schedules.json) with the newest backup? Your current schedules are overwritten.',
        { title: 'Recover from backup', confirmText: 'Recover' },
    );
    if (!confirmed) return;
    let result;
    try {
        result = await apiPost('/api/schedules/recover_from_backup', {});
    } catch (err) {
        showFailure('restore schedules', err);
        return;
    }
    const count = result.restored_count || 0;
    showToast('Schedules restored', `Restored ${count} ${count === 1 ? 'schedule' : 'schedules'} from ${result.backup_path}.`, 'success');
    // The file is restored even where the container may not change its owner; say how to fix that on the host.
    if (result.chown && result.chown.ok === false) {
        showToast('Schedules restored', result.chown.hint || "Couldn't set the file's owner.", 'warning');
    }
    await loadSchedules();
}
window.recoverSchedulesFromBackup = recoverSchedulesFromBackup;

// Header chip, count pill and the "next run" hero above the list; each element exists only on /automation.
function _renderScheduleSummary() {
    const total = schedules.length;
    const enabled = schedules.filter(s => s.enabled !== false);

    const countPill = document.getElementById('scheduleCountPill');
    if (countPill) {
        countPill.hidden = total === 0;
        countPill.className = 'pill ms-2' + (enabled.length ? ' ok' : '');
        countPill.textContent = enabled.length + ' enabled';
    }
    const headerPill = document.getElementById('automationSchedulePill');
    if (headerPill) {
        headerPill.innerHTML = '<i class="bi bi-calendar-check" aria-hidden="true"></i> ' + enabled.length
            + (enabled.length === 1 ? ' schedule enabled' : ' schedules enabled');
    }

    const hero = document.getElementById('scheduleNextHero');
    if (!hero) return;
    const next = _nextSchedule();
    if (!next) {
        hero.hidden = true;
        hero.innerHTML = '';
        return;
    }
    const dt = new Date(next.next_run);
    hero.hidden = false;
    hero.innerHTML =
        '<span class="tile" aria-hidden="true"><i class="bi bi-alarm"></i></span>' +
        '<div class="next-hero-text"><div class="next-hero-label">Next run</div>' +
        '<div class="next-hero-name">' + escapeHtml(next.name) + '</div>' +
        '<div class="next-hero-when"><b>' + escapeHtml(_formatRelativeToNow(dt)) + '</b><span>' + escapeHtml(_formatAbsoluteShort(dt)) + '</span></div></div>' +
        '<button type="button" class="btn btn-sm btn-outline-secondary" onclick="runScheduleNow(\'' + escapeHtml(next.id) + '\')">' +
        '<i class="bi bi-play-fill me-1" aria-hidden="true"></i>Run now</button>';
}

const _SCHEDULE_KIND_CHIPS = {
    previews: { icon: 'bi-film', name: 'Previews' },
    intro_credits: { icon: 'bi-skip-forward', name: 'Intro &amp; Credits' },
    loudness: { icon: 'bi-soundwave', name: 'Plex loudness' },
    voice: { icon: 'bi-chat-quote', name: 'Plex voice activity' },
};

// 0.25 -> "last 15 minutes", 1 -> "last 1 hour", 72 -> "last 3 days".
function _lookbackLabel(hours) {
    const minutes = Math.round(hours * 60);
    if (minutes < 60) return `last ${minutes} minutes`;
    if (hours < 24 || hours % 24 !== 0) return `last ${hours} ${hours === 1 ? 'hour' : 'hours'}`;
    const days = hours / 24;
    return `last ${days} ${days === 1 ? 'day' : 'days'}`;
}

function updateScheduleList() {
    // Always update the teaser card if it exists (Dashboard).
    updateScheduleTeaser();

    // Full schedule table only lives on the Schedules page.  When the
    // tbody isn't in the DOM, there's nothing else to render.
    const tbody = document.getElementById('scheduleList');
    if (!tbody) return;

    _renderScheduleLoadBanner();
    _renderScheduleSummary();

    // The list is redrawn on a timer: an open tooltip would outlive the row it belongs to.
    if (typeof _disposeBootstrapTooltips === 'function') _disposeBootstrapTooltips(tbody);

    if (schedules.length === 0) {
        tbody.innerHTML = `
            <tr>
                <td colspan="7" class="text-center text-muted py-4">
                    No schedules configured
                </td>
            </tr>
        `;
        return;
    }

    let html = '';

    for (const schedule of schedules) {
        const statusBadge = schedule.enabled ?
            '<span class="pill ok"><i class="bi bi-check-circle-fill" aria-hidden="true"></i>Enabled</span>' :
            '<span class="pill"><i class="bi bi-pause-circle" aria-hidden="true"></i>Disabled</span>';

        const nextDate = schedule.next_run ? new Date(schedule.next_run) : null;
        const nextValid = nextDate && !Number.isNaN(nextDate.getTime());
        const nextRun = schedule.enabled && nextValid
            ? '<span class="next"><i class="bi bi-clock" aria-hidden="true"></i>' + escapeHtml(_scheduleNextRunLabel(nextDate)) + '</span>'
                + '<span class="sched-sub">' + escapeHtml(_formatRelativeToNow(nextDate)) + '</span>'
            : '<span class="next off">' + (nextValid ? escapeHtml(_scheduleNextRunLabel(nextDate)) : '-') + '</span>';

        // One coloured chip per job type, then which files the schedule covers.
        const cfg = schedule.config || {};
        const isRecentlyAdded = cfg.job_type === 'recently_added';
        const kinds = Array.isArray(cfg.job_kinds) && cfg.job_kinds.length ? cfg.job_kinds : ['previews'];

        // A null priority means "no pin": what it runs at depends on the job type and the files, so it isn't Normal.
        const rawPri = schedule.priority;
        const priIsDefault = rawPri === null || rawPri === undefined;
        const schedPriLabel = priIsDefault ? 'Default' : (PRIORITY_LABELS[rawPri] || 'Normal');
        const schedPriBadge = priIsDefault ? 'bg-secondary' : (PRIORITY_BADGE_CLASS[rawPri] || 'bg-primary');
        const schedPriTitle = priIsDefault ? SCHEDULE_DEFAULT_PRIORITY_HINT : '';
        const kindChips = kinds.map(kind => {
            const chip = _SCHEDULE_KIND_CHIPS[kind];
            return chip ? '<span class="ov-task schedule-kind-badge" data-kind="' + kind + '"><i class="bi ' + chip.icon + '" aria-hidden="true"></i>' + chip.name + '</span>' : '';
        }).join('');
        const filesText = isRecentlyAdded ? 'Recently added, ' + _lookbackLabel(cfg.lookback_hours || 1) : 'Whole library';
        const typeBadge = '<div class="sched-kinds">' + kindChips + '</div>';
        const filesLabel = '<span class="sched-sub schedule-files-label">' + escapeHtml(filesText) + '</span>';

        // The optional stop time sits under the schedule so users can see at a glance which schedules pause.
        const stopBadge = schedule.stop_time
            ? '<span class="sched-sub" title="Pauses any running job from this schedule daily; resumes on next start">Stops at ' + escapeHtml(schedule.stop_time) + '</span>'
            : '';

        // A schedule that starts during a pause is skipped without a job, so it would look broken.
        const overlapTip = _scheduleQuietHoursOverlap(schedule);
        const overlapBadge = overlapTip
            ? ' <button type="button" class="info-icon" data-bs-toggle="tooltip" title="' + escapeHtml(overlapTip) + '">'
                + '<i class="bi bi-exclamation-triangle text-warning" aria-hidden="true"></i></button>'
            : '';

        const toggleLabel = schedule.enabled ? 'Disable' : 'Enable';
        const sid = escapeHtml(schedule.id);

        html += `
            <tr>
                <td class="sched-name"><div class="sched-name-text"><span class="sched-title">${escapeHtml(schedule.name)}</span>${overlapBadge}${typeBadge}</div></td>
                <td><span class="sched-main">${escapeHtml(schedule.library_name) || 'All libraries'}</span>${_serverBadge(schedule)}${filesLabel}</td>
                <td><span class="sched-main">${escapeHtml(scheduleInWords(schedule.trigger_type, schedule.trigger_value))}</span>${stopBadge}</td>
                <td><span class="badge ${schedPriBadge} priority-badge" title="${escapeHtml(schedPriTitle)}">${schedPriLabel}</span></td>
                <td>${nextRun}</td>
                <td>${statusBadge}</td>
                <td class="text-nowrap">
                    <div class="racts" role="group" aria-label="Schedule actions">
                        <button type="button" class="ibtn" onclick="runScheduleNow('${sid}')" title="Run now" aria-label="Run now">
                            <i class="bi bi-play-fill" aria-hidden="true"></i>
                        </button>
                        <button type="button" class="ibtn" onclick="showEditScheduleModal('${sid}')" title="Edit" aria-label="Edit schedule">
                            <i class="bi bi-pencil" aria-hidden="true"></i>
                        </button>
                        <button type="button" class="ibtn" onclick="toggleSchedule('${sid}', ${!schedule.enabled})"
                                title="${toggleLabel}" aria-label="${toggleLabel} schedule">
                            <i class="bi bi-${schedule.enabled ? 'pause' : 'play'}" aria-hidden="true"></i>
                        </button>
                        <button type="button" class="ibtn danger" onclick="deleteSchedule('${sid}')" title="Delete" aria-label="Delete schedule">
                            <i class="bi bi-trash3" aria-hidden="true"></i>
                        </button>
                    </div>
                </td>
            </tr>
        `;
    }

    tbody.innerHTML = html;
    if (typeof _initBootstrapTooltips === 'function') _initBootstrapTooltips(tbody);
}


// ---------------------------------------------------------------------------
// Quiet Hours card load / save / sync (multi-window)
// ---------------------------------------------------------------------------

let _quietHoursLoaded = false;

// The card stays read-only until the saved schedule has been read: saving the empty template would erase it.
function _setQuietHoursEditable(editable) {
    for (const id of ['quietHoursEnabled', 'quietHoursAddWindowBtn', 'quietHoursSaveBtn']) {
        const control = document.getElementById(id);
        if (control) control.disabled = !editable;
    }
}

function _showQuietHoursLoadError(error) {
    document.getElementById('quietHoursLoadError')?.remove();
    const body = document.getElementById('quietHoursEnabled')?.closest('.card-body');
    if (!error || !body) return;
    body.insertAdjacentHTML('afterbegin',
        '<div id="quietHoursLoadError" class="alert alert-warning d-flex align-items-center gap-2" role="alert">'
        + '<span class="flex-grow-1">' + escapeHtml("Couldn't load the pause schedule: " + error.message) + '</span>'
        + '<button type="button" class="btn btn-sm btn-outline-secondary">Check again</button></div>');
    body.querySelector('#quietHoursLoadError button').addEventListener('click', loadQuietHours);
}

async function loadQuietHours() {
    if (!document.getElementById('quietHoursSaveBtn') && !document.getElementById('scheduleList')) return;
    try {
        const data = await apiGet('/api/quiet-hours');
        window._quietHoursConfig = data || null;
    } catch (e) {
        console.error('Failed to load quiet hours config:', e);
        // A card already showing the saved schedule stays as it is.
        if (!_quietHoursLoaded) _showQuietHoursLoadError(e);
        return;
    }
    _quietHoursLoaded = true;
    _showQuietHoursLoadError(null);
    _setQuietHoursEditable(true);
    _renderQuietHoursCard();
    if (typeof updateScheduleList === 'function') updateScheduleList();
}
window.loadQuietHours = loadQuietHours;
window.refreshQuietHoursState = async function () {
    if (!document.getElementById('quietHoursStateBadge')) return;
    try {
        const data = await apiGet('/api/quiet-hours');
        window._quietHoursConfig = data;
        _refreshQuietHoursBadge();
    } catch (_) { /* Keep the last known state without replacing an unsaved editor. */ }
};

function _renderQuietHoursCard() {
    const qh = window._quietHoursConfig || {};
    const enabledEl = document.getElementById('quietHoursEnabled');
    const wrap = document.getElementById('quietHoursWindows');
    if (!enabledEl || !wrap) return;
    enabledEl.checked = !!qh.enabled;
    wrap.innerHTML = '';
    const windows = Array.isArray(qh.windows) && qh.windows.length
        ? qh.windows
        : [{ start: '08:00', end: '01:00', days: _QH_DAYS.slice() }];
    for (const w of windows) {
        wrap.appendChild(_buildQuietHoursWindowRow(w));
    }
    _showQuietHoursEmpty();
    _refreshQuietHoursBadge();
}

// Only once a saved schedule has been drawn: before that, "no windows" may be untrue.
function _showQuietHoursEmpty() {
    const empty = document.getElementById('quietHoursEmpty');
    if (empty) empty.hidden = !!document.querySelector('#quietHoursWindows .qh-window');
}

function _buildQuietHoursWindowRow(w) {
    const tpl = document.getElementById('quietHoursWindowTemplate');
    const node = tpl.content.firstElementChild.cloneNode(true);
    const start = node.querySelector('.qh-window-start');
    const end = node.querySelector('.qh-window-end');
    if (w && w.start) start.value = w.start;
    if (w && w.end) end.value = w.end;
    const days = (w && Array.isArray(w.days) && w.days.length) ? w.days : _QH_DAYS.slice();
    // Wire each day toggle. btn-check requires unique `id`+`for` so we
    // generate them per row to keep multiple windows independent.
    const checks = node.querySelectorAll('.qh-day');
    const labels = node.querySelectorAll('.qh-day-label');
    const uid = 'qh-' + Math.random().toString(36).slice(2, 9);
    checks.forEach((cb, i) => {
        const id = uid + '-' + cb.value;
        cb.id = id;
        labels[i].setAttribute('for', id);
        cb.checked = days.indexOf(cb.value) !== -1;
    });
    node.querySelector('.qh-window-remove').addEventListener('click', () => {
        node.parentElement.removeChild(node);
        _showQuietHoursEmpty();
    });
    return node;
}

function _readQuietHoursWindowsFromDom() {
    const wrap = document.getElementById('quietHoursWindows');
    if (!wrap) return [];
    const out = [];
    wrap.querySelectorAll('.qh-window').forEach((row) => {
        const start = row.querySelector('.qh-window-start').value;
        const end = row.querySelector('.qh-window-end').value;
        const days = [];
        row.querySelectorAll('.qh-day').forEach((cb) => {
            if (cb.checked) days.push(cb.value);
        });
        out.push({ start, end, days });
    });
    return out;
}

function _refreshQuietHoursBadge() {
    const badge = document.getElementById('quietHoursStateBadge');
    if (!badge) return;
    const qh = window._quietHoursConfig || {};
    const windows = Array.isArray(qh.windows) ? qh.windows : [];
    if (!qh.enabled || windows.length === 0) {
        badge.dataset.state = 'off';
        badge.textContent = 'off';
        badge.className = 'badge bg-secondary';
        badge.title = qh.enabled
            ? 'The pause schedule is on but has no windows'
            : 'The pause schedule is off';
        return;
    }
    const pausedNow = !!qh.currently_in_quiet_window;
    badge.dataset.state = pausedNow ? 'paused' : 'scheduled';
    if (pausedNow) {
        badge.textContent = 'paused now';
        badge.className = 'badge bg-warning text-dark';
        badge.title = 'Processing is paused by the pause schedule';
    } else {
        badge.textContent = 'on (' + windows.length + ' window' + (windows.length === 1 ? '' : 's') + ')';
        badge.className = 'badge bg-info text-dark';
        badge.title = 'The pause schedule is on and outside every window now';
    }
}
window._refreshQuietHoursBadge = _refreshQuietHoursBadge;

async function saveQuietHours() {
    const enabled = document.getElementById('quietHoursEnabled').checked;
    const windows = _readQuietHoursWindowsFromDom();
    for (let i = 0; i < windows.length; i++) {
        const w = windows[i];
        if (!_parseHHMM(w.start) || !_parseHHMM(w.end)) {
            if (typeof showToast === 'function') {
                showToast('Invalid time', 'Window #' + (i + 1) + ' has an invalid time. Use HH:MM, from 00:00 to 23:59.', 'danger');
            }
            return;
        }
        if (enabled && w.start === w.end) {
            if (typeof showToast === 'function') {
                showToast('Pause schedule', 'Window #' + (i + 1) + ": Pause and Resume can't be the same time.", 'warning');
            }
            return;
        }
        if (enabled && w.days.length === 0) {
            if (typeof showToast === 'function') {
                showToast('Pause schedule', 'Window #' + (i + 1) + ': pick at least one day of the week.', 'warning');
            }
            return;
        }
    }
    if (enabled && windows.length === 0) {
        if (typeof showToast === 'function') showToast('Pause schedule', 'Add at least one window or turn the pause schedule off.', 'warning');
        return;
    }
    const btn = document.getElementById('quietHoursSaveBtn');
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Saving…';
    }
    try {
        await apiPost('/api/quiet-hours', { enabled, windows });
        await loadQuietHours();
        if (typeof showToast === 'function') showToast('Pause schedule', 'Saved', 'success');
    } catch (e) {
        if (typeof showToast === 'function') showFailure('save the pause schedule', e);
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = '<i class="bi bi-check me-1"></i>Save';
        }
    }
}
window.saveQuietHours = saveQuietHours;

function _addQuietHoursWindowRow() {
    const wrap = document.getElementById('quietHoursWindows');
    if (!wrap) return;
    wrap.appendChild(_buildQuietHoursWindowRow({ start: '22:00', end: '06:00', days: _QH_DAYS.slice() }));
    _showQuietHoursEmpty();
}

document.addEventListener('DOMContentLoaded', () => {
    const btn = document.getElementById('quietHoursSaveBtn');
    if (btn) {
        btn.addEventListener('click', saveQuietHours);
    }
    _setQuietHoursEditable(false);
    loadQuietHours();
    const addBtn = document.getElementById('quietHoursAddWindowBtn');
    if (addBtn) addBtn.addEventListener('click', _addQuietHoursWindowRow);
});


// ---------------------------------------------------------------------------
// Built-in jobs card: the app's own daily Library Health check and Check servers run
// ---------------------------------------------------------------------------

let _builtinJobs = [];

async function loadBuiltinJobs() {
    const tbody = document.getElementById('builtinJobList');
    if (!tbody) return;
    try {
        const data = await apiGet('/api/schedules/builtin');
        _builtinJobs = data.jobs || [];
    } catch (error) {
        console.error('Failed to load built-in jobs:', error);
        // With rows already shown the next poll refreshes them; otherwise say why there are none.
        if (_builtinJobs.length === 0) {
            tbody.innerHTML = '<tr><td colspan="7" class="text-center text-muted py-4">'
                + escapeHtml("Couldn't load the built-in jobs: " + error.message) + '</td></tr>';
        }
        return;
    }
    _renderBuiltinJobs();
}
window.loadBuiltinJobs = loadBuiltinJobs;

function _builtinJobRow(job) {
    const isHealth = job.id === 'library_health';
    const idle = !isHealth && !job.intro_credits_on;
    let statusBadge;
    if (!job.enabled) {
        statusBadge = '<span class="pill"><i class="bi bi-pause-circle" aria-hidden="true"></i>Disabled</span>';
    } else if (idle) {
        statusBadge = '<span class="pill" data-bs-toggle="tooltip" data-bs-placement="top" tabindex="0"'
            + ' title="Runs only while Intro &amp; Credits is on for a server">'
            + '<i class="bi bi-moon" aria-hidden="true"></i>Idle</span>';
    } else {
        statusBadge = '<span class="pill ok"><i class="bi bi-check-circle-fill" aria-hidden="true"></i>Enabled</span>';
    }

    const nextDate = job.next_run ? new Date(job.next_run) : null;
    const nextValid = job.enabled && nextDate && !Number.isNaN(nextDate.getTime());
    const nextRun = nextValid
        ? '<span class="next"><i class="bi bi-clock" aria-hidden="true"></i>' + escapeHtml(_scheduleNextRunLabel(nextDate)) + '</span>'
            + '<span class="sched-sub">' + escapeHtml(_formatRelativeToNow(nextDate)) + '</span>'
        : '<span class="next off">-</span>';

    const kindChip = isHealth
        ? '<span class="ov-task schedule-kind-badge" data-kind="previews"><i class="bi bi-heart-pulse" aria-hidden="true"></i>Library Health</span>'
        : '<span class="ov-task schedule-kind-badge" data-kind="intro_credits"><i class="bi bi-skip-forward-btn" aria-hidden="true"></i>Intro &amp; Credits</span>';
    const librarySub = isHealth ? 'Counts work left' : 'Restores markers';
    let scheduleSub;
    if (!isHealth) {
        scheduleSub = '';
    } else {
        scheduleSub = job.catch_up ? 'Then catch-up jobs' : 'No catch-up jobs';
    }
    // Both jobs queue their work at Low priority (Check servers: run_markers_reconcile's default).
    const lowPriority = 3;
    const priorityBadge = '<span class="badge ' + PRIORITY_BADGE_CLASS[lowPriority] + ' priority-badge">' + PRIORITY_LABELS[lowPriority] + '</span>';

    const jid = escapeHtml(job.id);
    const label = escapeHtml(job.name);
    const toggleLabel = job.enabled ? 'Disable' : 'Enable';
    return `
        <tr data-builtin-id="${jid}">
            <td class="sched-name"><div class="sched-name-text"><span class="sched-title">${label}</span><div class="sched-kinds">${kindChip}</div></div></td>
            <td><span class="sched-main">All libraries</span><span class="sched-sub">${librarySub}</span></td>
            <td><span class="sched-main">${'Daily at ' + escapeHtml(job.time)}</span>${scheduleSub ? '<span class="sched-sub">' + scheduleSub + '</span>' : ''}</td>
            <td>${priorityBadge}</td>
            <td>${nextRun}</td>
            <td>${statusBadge}</td>
            <td class="text-nowrap">
                <div class="racts" role="group" aria-label="${label} actions">
                    <button type="button" class="ibtn" onclick="runBuiltinJob('${jid}')" title="Run now" aria-label="Run ${label} now">
                        <i class="bi bi-play-fill" aria-hidden="true"></i>
                    </button>
                    <button type="button" class="ibtn" onclick="showBuiltinJobModal('${jid}')" title="Edit" aria-label="Edit ${label}">
                        <i class="bi bi-pencil" aria-hidden="true"></i>
                    </button>
                    <button type="button" class="ibtn" onclick="toggleBuiltinJob('${jid}', ${!job.enabled})"
                            title="${toggleLabel}" aria-label="${toggleLabel} ${label}">
                        <i class="bi bi-${job.enabled ? 'pause' : 'play'}" aria-hidden="true"></i>
                    </button>
                </div>
            </td>
        </tr>
    `;
}

function _renderBuiltinJobs() {
    const tbody = document.getElementById('builtinJobList');
    if (!tbody) return;
    if (typeof _disposeBootstrapTooltips === 'function') _disposeBootstrapTooltips(tbody);
    tbody.innerHTML = _builtinJobs.map(_builtinJobRow).join('');
    if (typeof _initBootstrapTooltips === 'function') _initBootstrapTooltips(tbody);
}

async function runBuiltinJob(jobId) {
    const job = _builtinJobs.find(j => j.id === jobId);
    const name = job ? job.name : 'Built-in job';
    try {
        await apiPost(`/api/schedules/builtin/${encodeURIComponent(jobId)}/run`);
        loadJobs();
        loadJobStats();
        showToast('Job started', name, 'success');
    } catch (error) {
        showFailure(`run ${name}`, error);
    }
}

async function _saveBuiltinChanges(jobId, changes) {
    const updated = await apiPut(`/api/schedules/builtin/${encodeURIComponent(jobId)}`, changes);
    _builtinJobs = _builtinJobs.map(j => (j.id === jobId ? updated : j));
    _renderBuiltinJobs();
}

async function toggleBuiltinJob(jobId, enabled) {
    const job = _builtinJobs.find(j => j.id === jobId);
    const name = job ? job.name : 'Built-in job';
    try {
        await _saveBuiltinChanges(jobId, { enabled: enabled });
        showToast('Job saved', `${name} ${enabled ? 'enabled' : 'disabled'}`, 'success');
    } catch (error) {
        showFailure('update the built-in job', error);
    }
}

const _BUILTIN_OFF_HINTS = {
    library_health: 'Off: counts stay from the last run until you press Check now.',
    check_servers: 'Off: markers a server drops stay missing until you run Check servers yourself.',
};

function _updateBuiltinOffHint() {
    const jobId = document.getElementById('builtinJobId').value;
    const hint = document.getElementById('builtinJobOffHint');
    const off = !document.getElementById('builtinJobEnabled').checked;
    hint.textContent = _BUILTIN_OFF_HINTS[jobId] || '';
    hint.hidden = !off;
}

document.addEventListener('DOMContentLoaded', () => {
    const toggle = document.getElementById('builtinJobEnabled');
    if (toggle) toggle.addEventListener('change', _updateBuiltinOffHint);
});

function showBuiltinJobModal(jobId) {
    const job = _builtinJobs.find(j => j.id === jobId);
    if (!job) return;
    document.getElementById('builtinJobId').value = job.id;
    document.getElementById('builtinJobModalTitle').textContent = job.name;
    document.getElementById('builtinJobTime').value = job.time;
    document.getElementById('builtinJobError').hidden = true;
    const isHealth = job.id === 'library_health';
    document.getElementById('builtinJobCatchUpSection').hidden = !isHealth;
    document.getElementById('builtinJobCheckServersSection').hidden = isHealth;
    if (isHealth) {
        document.getElementById('builtinJobCatchUp').checked = !!job.catch_up;
    }
    document.getElementById('builtinJobEnabled').checked = !!job.enabled;
    _updateBuiltinOffHint();
    const modalEl = document.getElementById('builtinJobModal');
    bootstrap.Modal.getOrCreateInstance(modalEl).show();
    if (typeof _initBootstrapTooltips === 'function') _initBootstrapTooltips(modalEl);
}

async function saveBuiltinJob() {
    const jobId = document.getElementById('builtinJobId').value;
    const time = document.getElementById('builtinJobTime').value;
    const errorBox = document.getElementById('builtinJobError');
    if (!time) {
        errorBox.querySelector('span').textContent = 'Pick a time.';
        errorBox.hidden = false;
        return;
    }
    const changes = { time: time, enabled: document.getElementById('builtinJobEnabled').checked };
    if (jobId === 'library_health') {
        changes.catch_up = document.getElementById('builtinJobCatchUp').checked;
    }
    try {
        await _saveBuiltinChanges(jobId, changes);
        bootstrap.Modal.getOrCreateInstance(document.getElementById('builtinJobModal')).hide();
        showToast('Job saved', 'Built-in job saved', 'success');
    } catch (error) {
        errorBox.querySelector('span').textContent = error.message;
        errorBox.hidden = false;
    }
}
