/**
 * Plex OAuth Authentication Module
 *
 * Handles Plex PIN-based OAuth authentication flow.
 * Opens a popup window for user to authenticate with plex.tv. Depends on app.js: apiGet, apiPost.
 */

// Sign-in keeps polling through a dropped answer or two, and stops with the reason after this many in a row
// (about 5 s of the app not answering at the 1 s poll).
const PLEX_PIN_MAX_FAILURES = 5;

class PlexAuth {
    constructor(options = {}) {
        this.pollInterval = options.pollInterval || 1000;
        this.pollTimeout = options.pollTimeout || 180000; // 3 minutes
        this.popup = null;
        this.pollTimer = null;
        this.onSuccess = options.onSuccess || (() => {});
        this.onError = options.onError || (() => {});
        this.onCancel = options.onCancel || (() => {});
    }

    /**
     * Request a new PIN from the server.
     * @returns {Promise<{id: number, code: string, auth_url: string}>}
     */
    async requestPin() {
        return apiPost('/api/plex/auth/pin');
    }

    /**
     * Check if a PIN has been authenticated.
     * @param {number} pinId - The PIN ID to check
     * @returns {Promise<{authenticated: boolean, auth_token: string|null}>}
     */
    async checkPin(pinId) {
        return apiGet(`/api/plex/auth/pin/${pinId}`);
    }

    /**
     * Open the Plex authentication popup window.
     * @param {string} [authUrl] - The plex.tv auth URL; omitted: an empty window to point there later.
     * @returns {Window}
     * @throws {Error} When the browser blocked the window.
     */
    openAuthWindow(authUrl = '') {
        const width = 600;
        const height = 700;
        const left = (window.screen.width - width) / 2;
        const top = (window.screen.height - height) / 2;

        this.popup = window.open(
            authUrl,
            'PlexAuth',
            `width=${width},height=${height},left=${left},top=${top},` +
            'menubar=no,toolbar=no,location=no,status=no,resizable=yes,scrollbars=yes'
        );

        if (!this.popup) {
            throw new Error('Your browser blocked the Plex sign-in window. Allow pop-ups for this page, then sign in again.');
        }
        return this.popup;
    }

    /**
     * Poll for authentication token.
     * @param {number} pinId - The PIN ID to poll
     * @returns {Promise<string>} - The auth token when authenticated
     */
    pollForToken(pinId) {
        return new Promise((resolve, reject) => {
            const startTime = Date.now();
            let failures = 0;

            const poll = async () => {
                // Check if timeout exceeded
                if (Date.now() - startTime > this.pollTimeout) {
                    this.cleanup();
                    reject(new Error('Plex sign-in timed out. Start again.'));
                    return;
                }

                // Check if popup was closed
                if (this.popup && this.popup.closed) {
                    this.cleanup();
                    reject(Object.assign(new Error('Plex sign-in cancelled'), { cancelled: true }));
                    return;
                }

                try {
                    const result = await this.checkPin(pinId);
                    failures = 0;

                    if (result.authenticated) {
                        this.cleanup();
                        // Resolve with the actual auth_token (not the
                        // boolean) so the multi-server "Add Plex Server"
                        // wizard can populate the per-server auth.token
                        // field. The legacy single-Plex setup.html flow
                        // ignores the resolve value and reads the saved
                        // settings.plex_token, so it isn't affected.
                        // Falls back to the boolean for back-compat with
                        // any consumer that pre-dated the auth_token field.
                        resolve(result.auth_token || result.authenticated);
                        return;
                    }
                } catch (error) {
                    console.warn('Poll error:', error);
                    failures += 1;
                    if (failures >= PLEX_PIN_MAX_FAILURES) {
                        this.cleanup();
                        reject(error);
                        return;
                    }
                }

                // Continue polling
                this.pollTimer = setTimeout(poll, this.pollInterval);
            };

            poll();
        });
    }

    /**
     * Clean up popup and timers.
     */
    cleanup() {
        if (this.pollTimer) {
            clearTimeout(this.pollTimer);
            this.pollTimer = null;
        }
        if (this.popup && !this.popup.closed) {
            this.popup.close();
        }
        this.popup = null;
    }

    /**
     * Start the complete OAuth login flow.
     * @returns {Promise<string>} - The auth token when successful
     */
    async login() {
        try {
            // Opened before the first request, while the browser still counts it as the user's click.
            const popup = this.openAuthWindow();
            const pinData = await this.requestPin();
            if (!popup.closed) popup.location.href = pinData.auth_url;

            const token = await this.pollForToken(pinData.id);
            await this.onSuccess(token);
            return token;

        } catch (error) {
            this.cleanup();
            console.error('Plex auth error:', error);

            if (error.cancelled) {
                this.onCancel();
            } else {
                this.onError(error);
            }

            throw error;
        }
    }

    /**
     * Cancel the current authentication attempt.
     */
    cancel() {
        this.cleanup();
        this.onCancel();
    }
}

/**
 * Plex Server Manager
 *
 * Manages server discovery and selection.
 */
class PlexServerManager {
    /**
     * Fetch available Plex servers.
     * @returns {Promise<Array>}
     */
    async getServers() {
        // A 401 here says there is no Plex token, not that this session ended.
        const data = await apiGet('/api/plex/servers', { signInOn401: false });
        return data.servers || [];
    }

    /**
     * Fetch libraries from a Plex server.
     * @param {string} url - The Plex server URL (optional, uses saved)
     * @param {string} token - The Plex token (optional, uses saved)
     * @returns {Promise<Array>}
     */
    async getLibraries(url = null, token = null, verifySsl = null) {
        // POST so the token stays out of the URL (and out of proxy/access logs).
        const data = await apiPost('/api/plex/libraries', { url, token, verify_ssl: verifySsl });
        return data.libraries || [];
    }
}

/**
 * Settings Manager
 *
 * Manages application settings via API.
 */
class SettingsManager {
    /**
     * Get all settings.
     * @returns {Promise<Object>}
     */
    async get() {
        return apiGet('/api/settings');
    }

    /**
     * Save settings.
     * @param {Object} settings - The settings to save
     * @returns {Promise<{success: boolean}>}
     */
    async save(settings) {
        return apiPost('/api/settings', settings);
    }
}

/**
 * Setup Wizard Manager
 *
 * Manages setup wizard state and progress.
 */
class SetupManager {
    /**
     * Check setup status.
     * @returns {Promise<{configured: boolean, setup_complete: boolean, current_step: number, plex_authenticated: boolean}>}
     */
    async getStatus() {
        return apiGet('/api/setup/status');
    }

    /**
     * Get current setup state.
     * @returns {Promise<{step: number, data: Object}>}
     */
    async getState() {
        return apiGet('/api/setup/state');
    }

    /**
     * Save setup state.
     * @param {number} step - Current step number
     * @param {Object} data - Step data
     * @returns {Promise<{success: boolean}>}
     */
    async saveState(step, data) {
        return apiPost('/api/setup/state', { step, data });
    }

    /**
     * Complete setup.
     * @returns {Promise<{success: boolean, redirect: string}>}
     */
    async complete() {
        return apiPost('/api/setup/complete');
    }
}

// Export for use in other scripts
window.PlexAuth = PlexAuth;
window.PlexServerManager = PlexServerManager;
window.SettingsManager = SettingsManager;
window.SetupManager = SetupManager;
