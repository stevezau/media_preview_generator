/* Automation page: tab switching, the schedules poll and ScrollSpy.
 * The sidebar groups ("Triggers" / "Schedules") act as tab switchers while
 * their child links scroll to sections within the active pane. */
(function () {

    /* --- Tab switching --------------------------------------------------- */

    function setHeading(which) {
        var icon = document.getElementById('automationHeadingIcon');
        var text = document.getElementById('automationHeadingText');
        var subtitle = document.getElementById('automationSubtitle');
        if (!icon || !text) return;
        if (which === 'schedules') {
            icon.className = 'bi bi-calendar-event me-2';
            text.textContent = 'Schedules';
            if (subtitle) subtitle.textContent = 'Start jobs on a schedule, with an optional stop time. Set when workers are available in Settings.';
        } else {
            icon.className = 'bi bi-broadcast me-2';
            text.textContent = 'Triggers';
            if (subtitle) subtitle.textContent = 'Start a job as soon as new media appears.';
        }
    }

    // Shows a tab's pane and sidebar links, and marks it in the phone picker.
    function switchTab(which) {
        var schedules = which === 'schedules';
        [['triggers', !schedules], ['schedules', schedules]].forEach(function (entry) {
            var name = entry[0];
            var on = entry[1];
            var pane = document.getElementById('pane-' + name);
            pane.classList.toggle('show', on);
            pane.classList.toggle('active', on);
            document.getElementById('sidebar-' + name + '-links').classList.toggle('d-none', !on);
            document.getElementById('sidebar-group-' + name).classList.toggle('active', on);
        });
        document.querySelectorAll('[data-automation-mobile-target]').forEach(function (item) {
            if (item.dataset.automationMobileTarget === which) item.setAttribute('aria-current', 'location');
            else item.removeAttribute('aria-current');
        });
        setHeading(which);
        var feedback = document.getElementById('automationMobileFeedback');
        if (feedback) feedback.textContent = 'Showing ' + (schedules ? 'Schedules' : 'Triggers');
        activateScrollSpy('#sidebar-' + which + '-links');
    }

    // The query stays: ?editSchedule is read after the schedules have loaded.
    function setHash(sectionId) {
        history.replaceState(null, '', window.location.pathname + window.location.search + '#' + sectionId);
    }

    // A section of either tab: open its tab, put it in the address and scroll to it. The browser can't scroll to a
    // section in the hidden tab.
    function openSection(sectionId) {
        var section = document.getElementById(sectionId);
        if (!section) return false;
        var which = section.closest('#pane-schedules') ? 'schedules' : 'triggers';
        if (!document.getElementById('pane-' + which).classList.contains('active')) switchTab(which);
        setHash(sectionId);
        section.scrollIntoView();
        return true;
    }

    var OVERVIEW_IDS = { triggers: 'section-webhooks-overview', schedules: 'section-schedules-overview' };

    // A whole tab, from its top.
    function showAutomationTab(which) {
        switchTab(which);
        setHash(OVERVIEW_IDS[which]);
        window.scrollTo({ top: 0 });
    }
    window.showAutomationTab = showAutomationTab;

    document.querySelectorAll('[data-automation-mobile-target]').forEach(function (button) {
        button.addEventListener('click', function () {
            var target = button.dataset.automationMobileTarget;
            if (target === 'quiet-hours') { window.location.href = '/settings#section-worker-quiet-hours'; return; }
            openSection(OVERVIEW_IDS[target]);
        });
    });

    /* --- Initial tab from URL -------------------------------------------- */

    // #section-… comes from the navbar's Automation menu and links between pages; #webhooks and #schedules are
    // where the old /webhooks and /schedules addresses redirect.
    function showFromHash() {
        var hash = window.location.hash;
        if (hash === '#schedules') showAutomationTab('schedules');
        else if (hash === '#webhooks') showAutomationTab('triggers');
        else return hash.indexOf('#section-') === 0 && openSection(hash.slice(1));
        return true;
    }
    window.addEventListener('hashchange', showFromHash);

    document.addEventListener('DOMContentLoaded', function () {
        if (showFromHash()) return;
        var params = new URLSearchParams(window.location.search);
        if ((params.get('tab') || '').toLowerCase() === 'schedules' || params.has('editSchedule')) {
            showAutomationTab('schedules');
        }
    });

    /* --- Schedules ------------------------------------------------------- */

    // Polled on both tabs: the header's enabled-schedules chip shows on Triggers too.
    startPoller(loadSchedules, 10000);
    loadSchedules().then(function () {
        maybeAutoOpenScheduleEdit();
    });

    /* --- ScrollSpy per-tab ----------------------------------------------- */

    var _currentSpy = null;
    function activateScrollSpy(target) {
        if (_currentSpy) { try { _currentSpy.dispose(); } catch (e) { /* */ } }
        _currentSpy = new bootstrap.ScrollSpy(document.body, {
            target: target,
            rootMargin: '0px 0px -60%',
        });
        if (target === '#sidebar-triggers-links') window._triggersScrollSpy = _currentSpy;
    }

    // Activate for the default tab
    activateScrollSpy('#sidebar-triggers-links');
})();
