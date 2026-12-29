// Initialize dashboard on load
document.addEventListener('DOMContentLoaded', function() {
    // GPU/system status is loaded by initDashboard() -> refreshStatus()
    // and then polled on an interval — no need to call loadSystemStatus()
    // separately (it triggers a duplicate /api/system/status request that
    // runs expensive GPU detection subprocesses).
    initDashboard();
    loadDashboardVersionInfo();
    // The tile text is cut with an ellipsis in a narrow card; the full name stays one hover or long-press away.
    const quickTitle = document.getElementById('quickRunNextTitle');
    const quickTile = document.getElementById('quickRunNextSchedule');
    if (quickTitle && quickTile) {
        const syncQuickTitle = () => quickTile.setAttribute('title', quickTitle.textContent.trim());
        syncQuickTitle();
        new MutationObserver(syncQuickTitle).observe(quickTitle, {childList: true, characterData: true, subtree: true});
    }
    setTimeout(checkWhatsNew, 2000);

    // Tooltip init is handled centrally by app.js (_initBootstrapTooltips
    // on DOMContentLoaded). Re-init only for tooltips added by initDashboard().
    window._initBootstrapTooltips(document);
});

// Either button on the star card answers it. Hidden, not removed: a link taken out of the page during its own click
// doesn't open.
function answerStarCard() {
    document.getElementById('starCard').hidden = true;
    apiPost('/api/system/star-card/answered').catch((err) => console.warn('Could not save the star card answer', err));
}

async function loadDashboardVersionInfo() {
    const badge = document.getElementById('dashboardUpdateBadge');
    try {
        const response = await fetch('/api/system/version');
        const data = await response.json();
        const versionEl = document.getElementById('dashboardVersion');
        versionEl.textContent = data.label || 'unknown';
        versionEl.title = versionEl.textContent;

        const status = versionStatus(data);
        if (!status) return;
        badge.textContent = status.text;
        badge.className = `pill ${status.tone} text-decoration-none`;
        if (data.state === 'current') {
            badge.insertAdjacentHTML('afterbegin', '<i class="bi bi-check2" aria-hidden="true"></i>');
            badge.removeAttribute('href');
            badge.removeAttribute('target');
        }
        if (data.state !== 'update') badge.removeAttribute('title');
    } catch (error) {
        document.getElementById('dashboardVersion').textContent = 'unknown';
    }
}

// Library loading is handled by app.js loadLibraries()
// which calls /api/libraries (uses settings.json)
