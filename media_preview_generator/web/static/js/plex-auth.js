/**
 * Plex OAuth Authentication Module
 *
 * Handles Plex PIN-based OAuth authentication flow.
 * Opens a popup window for user to authenticate with plex.tv.
 */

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
        const response = await fetch('/api/plex/auth/pin', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': typeof getCsrfToken === 'function' ? getCsrfToken() : '',
            },
        });

        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.error || "Couldn't start Plex sign-in. Check that this app can reach plex.tv.");
        }

        return response.json();
    }

    /**
     * Check if a PIN has been authenticated.
     * @param {number} pinId - The PIN ID to check
     * @returns {Promise<{authenticated: boolean, auth_token: string|null}>}
     */
    async checkPin(pinId) {
        const response = await fetch(`/api/plex/auth/pin/${pinId}`);

        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.error || "Couldn't check Plex sign-in. Try again.");
        }

        return response.json();
    }

    /**
     * Open the Plex authentication popup window.
     * @param {string} authUrl - The plex.tv auth URL
     * @returns {Window}
     */
    openAuthWindow(authUrl) {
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
                    reject(new Error('Plex sign-in cancelled'));
                    return;
                }

                try {
                    const result = await this.checkPin(pinId);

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
                    // Continue polling on network errors
                    console.warn('Poll error:', error);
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
            // Step 1: Request PIN
            const pinData = await this.requestPin();
            console.log('PIN created:', pinData.id);

            // Step 2: Open popup
            this.openAuthWindow(pinData.auth_url);

            // Step 3: Poll for token
            const token = await this.pollForToken(pinData.id);
            console.log('Authentication successful');

            this.onSuccess(token);
            return token;

        } catch (error) {
            console.error('Plex auth error:', error);

            if (error.message === 'Plex sign-in cancelled') {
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
        const response = await fetch('/api/plex/servers');

        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.error || "Couldn't list your Plex servers. Try again.");
        }

        const data = await response.json();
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
        const response = await fetch('/api/plex/libraries', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url, token, verify_ssl: verifySsl })
        });

        if (!response.ok) {
            let detail = `This app answered with an error (HTTP ${response.status}).`;
            try {
                const body = await response.json();
                if (body.error) detail = body.error;
            } catch {
                // response wasn't JSON
            }
            throw new Error(detail);
        }

        const data = await response.json();
        return data.libraries || [];
    }

    /**
     * Test connection to a Plex server.
     * @param {string} url - The Plex server URL
     * @param {string} token - The Plex token
     * @returns {Promise<{success: boolean, server_name: string|null, error: string|null}>}
     */
    async testConnection(url = null, token = null, verifySsl = null) {
        const response = await fetch('/api/plex/test', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': typeof getCsrfToken === 'function' ? getCsrfToken() : '',
            },
            body: JSON.stringify({ url, token, verify_ssl: verifySsl }),
        });

        return response.json();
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
        const response = await fetch('/api/settings');

        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.error || "Couldn't load the settings. Try again.");
        }

        return response.json();
    }

    /**
     * Save settings.
     * @param {Object} settings - The settings to save
     * @returns {Promise<{success: boolean}>}
     */
    async save(settings) {
        const response = await fetch('/api/settings', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': typeof getCsrfToken === 'function' ? getCsrfToken() : '',
            },
            body: JSON.stringify(settings),
        });

        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.error || "Couldn't save the settings. Try again.");
        }

        return response.json();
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
        const response = await fetch('/api/setup/status');
        return response.json();
    }

    /**
     * Get current setup state.
     * @returns {Promise<{step: number, data: Object}>}
     */
    async getState() {
        const response = await fetch('/api/setup/state');

        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.error || "Couldn't load your setup progress. Try again.");
        }

        return response.json();
    }

    /**
     * Save setup state.
     * @param {number} step - Current step number
     * @param {Object} data - Step data
     * @returns {Promise<{success: boolean}>}
     */
    async saveState(step, data) {
        const response = await fetch('/api/setup/state', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': typeof getCsrfToken === 'function' ? getCsrfToken() : '',
            },
            body: JSON.stringify({ step, data }),
        });

        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.error || "Couldn't save your setup progress. Try again.");
        }

        return response.json();
    }

    /**
     * Complete setup.
     * @returns {Promise<{success: boolean, redirect: string}>}
     */
    async complete() {
        const response = await fetch('/api/setup/complete', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': typeof getCsrfToken === 'function' ? getCsrfToken() : '',
            },
        });

        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.error || "Couldn't finish setup. Try again.");
        }

        return response.json();
    }
}

// Export for use in other scripts
window.PlexAuth = PlexAuth;
window.PlexServerManager = PlexServerManager;
window.SettingsManager = SettingsManager;
window.SetupManager = SetupManager;
