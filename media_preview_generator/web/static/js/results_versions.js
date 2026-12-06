// =========================================================================
// Settings lines for older results
//
// Fills each .results-version-line container on the Settings page from
// /api/results-versions: one sentence and a Redo button, shown only while
// that feature has older results. Loaded AFTER app.js so apiGet, apiPost and
// showFailure are available.
// =========================================================================

function loadResultsVersionLines() {
    var containers = document.querySelectorAll('.results-version-line');
    if (!containers.length) return Promise.resolve();
    return apiGet('/api/results-versions')
        .then(function (data) {
            var rows = {};
            ((data && data.features) || []).forEach(function (row) { rows[row.key] = row; });
            containers.forEach(function (container) {
                renderResultsVersionLine(container, rows[container.dataset.feature]);
            });
        })
        .catch(function (err) {
            // A line that can't load stays hidden; the page works without it.
            console.error('loadResultsVersionLines failed:', err);
        });
}

function renderResultsVersionLine(container, row) {
    container.textContent = '';
    if (!row || !row.show) {
        container.hidden = true;
        return;
    }
    var wrap = document.createElement('div');
    wrap.className = 'd-flex align-items-center gap-2 flex-wrap';
    var text = document.createElement('span');
    text.className = 'small';
    text.textContent = row.line;
    var button = document.createElement('button');
    button.type = 'button';
    button.id = 'resultsRedo-' + row.key;
    button.className = 'btn btn-sm btn-outline-secondary';
    button.textContent = 'Redo';
    button.onclick = function () { redoResultsVersion(row.key, button); };
    wrap.appendChild(text);
    wrap.appendChild(button);
    container.appendChild(wrap);
    container.hidden = false;
}

function redoResultsVersion(feature, button) {
    button.disabled = true;
    apiPost('/api/results-versions/' + encodeURIComponent(feature) + '/redo')
        .then(function () {
            if (typeof showToast === 'function') {
                showToast('Job started', 'The redo is on the Dashboard.', 'info');
            }
            if (typeof loadNotifications === 'function') loadNotifications();
            return loadResultsVersionLines();
        })
        .catch(function (err) {
            button.disabled = false;
            showFailure('start the redo', err);
        });
}

document.addEventListener('DOMContentLoaded', loadResultsVersionLines);
