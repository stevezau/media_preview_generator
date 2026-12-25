// Per-GPU FFmpeg thread counts, shared between /settings and /setup wizard step 4. Which GPUs work, and how many
// files each takes at once, is set in worker groups.
//
// Callers must supply:
//   - <div id="gpuConfigList"></div>          (the panel mounts here)
//   - global function markDirty()              (called when a field changes; optional)
//   - <div id="gpuDetecting"></div>            (hidden once loadGpuPanel has filled the panel)
// Callers read the values back with collectGpuConfig(), the shape /api/settings expects in gpu_config[].

// Vendor mark for the small caption under the GPU name. Uses the shared
// helper from app.js (window.MPGShared.gpuVendorLogo) so the dashboard and
// settings/setup panels stay visually in sync. Falls back to escaped text
// (e.g. "ARM", "UNKNOWN") when we don't ship an icon for the vendor.
function _gpuPanelVendorMark(type) {
    const fallback = `${escapeHtml(type || 'UNKNOWN')} &middot; `;
    return window.MPGShared.gpuVendorLogo(type, 14) || fallback;
}

// Failed GPUs keep their input so the saved value is not dropped from gpu_config.
function renderGpuConfigPanel(detectedGpus, savedConfig) {
    const container = document.getElementById('gpuConfigList');
    const saved = new Map((savedConfig || []).map(gpu => [gpu.device, gpu]));
    const rows = detectedGpus.map((gpu, index) => {
        const config = saved.get(gpu.device) || {};
        const failed = gpu.status === 'failed';
        const decoding = failed ? '' : `<div class="vk-line"><span class="vk-ok" aria-hidden="true">✓</span> Video decoding (previews) <span class="vk-detail">${escapeHtml(gpu.acceleration || '')}</span></div>`;
        const vulkan = failed ? '' : window.MPGShared.vulkanLine(gpu.vulkan, { bundle: true });
        const failure = failed ? `<div class="hint-line hint-bad"><i class="bi bi-exclamation-triangle-fill" aria-hidden="true"></i><span><strong>${escapeHtml(gpu.error || 'This GPU failed its decode test.')}</strong>${gpu.error_detail ? ' ' + escapeHtml(gpu.error_detail) : ''} Fix the issue, then click Rescan GPUs.</span></div>` : '';
        return `<div class="gpu-row${failed ? ' is-failed' : ''}">
            <span class="gpu-ico" aria-hidden="true"><i class="bi bi-gpu-card"></i></span>
            <div class="gpu-main"><strong class="gpu-name">${escapeHtml(gpu.name || 'GPU')}</strong><div class="gpu-id">${_gpuPanelVendorMark(gpu.type)}${escapeHtml(gpu.device || '')}</div>${decoding}${vulkan}${failure}</div>
            <div class="gpu-control"><label for="gpuTuning${index}">FFmpeg threads per worker</label>
            <input id="gpuTuning${index}" type="number" min="0" max="32" class="form-control gpu-tuning-threads has-stepper"
                data-device="${escapeHtml(gpu.device)}" data-name="${escapeHtml(gpu.name)}" data-type="${escapeHtml(gpu.type)}" value="${config.ffmpeg_threads ?? 2}"></div></div>`;
    }).join('');
    container.innerHTML = rows + `<div class="hint-line"><i class="bi bi-info-circle" aria-hidden="true"></i><span>Caps CPU threads per GPU worker. 0 = no cap. Set worker counts in Worker groups.<button type="button" class="info-icon ms-1" tabindex="0" data-bs-toggle="tooltip" data-bs-placement="top" title="About FFmpeg threads" data-explain-title="FFmpeg threads per worker" data-explain-html="Caps how many CPU threads each GPU worker uses, so several workers don&#39;t fight over your cores. The GPU decodes the video, but FFmpeg still uses CPU threads for filtering and scaling. 0 means no cap: FFmpeg picks its own. Default 2. Raise it only if the GPU sits idle while CPU cores are free. Worker counts are set per group in Worker groups. CPU workers use as many threads as FFmpeg chooses." aria-label="About FFmpeg threads"><i class="bi bi-info-circle"></i></button></span></div>`;
    window._initBootstrapTooltips(container);
    container.querySelectorAll('input').forEach(input => input.addEventListener('change', () => {
        if (typeof markDirty === 'function') markDirty();
    }));
    window.MPGShared.attachSteppersTo(container);
}

function collectGpuConfig() {
    return [...document.querySelectorAll('.gpu-tuning-threads')].map(input => ({
        device: input.dataset.device, name: input.dataset.name, type: input.dataset.type,
        ffmpeg_threads: Number(input.value),
    }));
}

// Below the GPUs found before: why the last check didn't finish.
function renderGpuCheckUnfinished(message) {
    if (!message) return;
    document.getElementById('gpuConfigList').insertAdjacentHTML('beforeend',
        `<div class="hint-line"><i class="bi bi-exclamation-triangle" aria-hidden="true"></i><span>${escapeHtml(message)}</span></div>`);
}

// In place of the panel, when there is no GPU to show.
function _renderNoGpus(message, failed) {
    document.getElementById('gpuConfigList').innerHTML =
        `<div class="hint-line${failed ? ' hint-bad' : ''}"><i class="bi ${failed ? 'bi-x-circle' : 'bi-exclamation-triangle'}" aria-hidden="true"></i>` +
        `<span>${escapeHtml(message)}</span></div>`;
}

// Why an answer's GPU list isn't the whole truth: the check failed, or FFmpeg hasn't answered yet.
function _gpuCheckTrouble(data) {
    return data.gpu_check_error || data.gpu_check_unfinished || '';
}

// First fill of the panel from a GET /api/system/status answer. noGpuText is what the page says when the check
// ran and found no GPU.
async function loadGpuPanel(statusPromise, savedConfig, noGpuText) {
    try {
        const data = await statusPromise;
        if (data.gpus && data.gpus.length > 0) {
            renderGpuConfigPanel(data.gpus, savedConfig);
            renderGpuCheckUnfinished(data.gpu_check_unfinished);
        } else {
            _renderNoGpus(_gpuCheckTrouble(data) || noGpuText, Boolean(data.gpu_check_error));
        }
    } catch (error) {
        _renderNoGpus(`Couldn't detect GPUs: ${error.message} Check the Logs page, then use Rescan GPUs.`, true);
    }
    document.getElementById('gpuDetecting').classList.add('d-none');
}

// The Rescan GPUs button. A rescan that finds nothing or fails leaves the GPUs on screen, with their typed values.
async function rescanGpuPanel(button, noGpuText) {
    const label = button.innerHTML;
    button.disabled = true;
    button.innerHTML = '<span class="spinner-border spinner-border-sm" role="status" aria-label="Scanning"></span>';
    try {
        const data = await apiPost('/api/system/rescan-gpus');
        const trouble = _gpuCheckTrouble(data);
        if (data.gpus && data.gpus.length > 0) {
            renderGpuConfigPanel(data.gpus, collectGpuConfig());
            renderGpuCheckUnfinished(data.gpu_check_unfinished);
            const failed = data.gpus.filter(gpu => gpu.status === 'failed').length;
            const working = data.gpus.length - failed;
            const found = failed > 0 ? `${working} working, ${failed} failed` : `Detected ${working} GPU(s)`;
            showToast('GPU rescan', trouble || found, trouble || failed > 0 ? 'warning' : 'success');
        } else {
            if (!document.querySelector('#gpuConfigList .gpu-row')) {
                _renderNoGpus(trouble || noGpuText, Boolean(data.gpu_check_error));
            }
            showToast('GPU rescan', trouble || 'No GPUs found', 'warning');
        }
        window.WorkerGroups.refreshHardware();
    } catch (error) {
        showFailure('rescan the GPUs', error);
    }
    button.disabled = false;
    button.innerHTML = label;
}
