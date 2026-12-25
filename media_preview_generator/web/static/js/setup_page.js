/* Setup wizard: its steps, from sign-in to the last save. */
document.addEventListener('DOMContentLoaded', function() {
    // Initialize managers
    const plexAuth = new PlexAuth({
        onSuccess: onAuthSuccess,
        onError: onAuthError,
        onCancel: onAuthCancel
    });
    const serverManager = new PlexServerManager();
    const settingsManager = new SettingsManager();
    const setupManager = new SetupManager();

    // State
    let currentStep = 1;
    let isAuthenticated = false;
    // The Plex server in use: a server from the signed-in account, or {manual: true, ...} from the manual form.
    let selectedServer = null;
    // The Plex token of this browser tab's sign-in or manual test. The app saves it only with the server, so it is kept
    // for the tab: a reload before step 2's Next still has it.
    const TOKEN_KEY = 'setupPlexToken';
    let plexToken = sessionStorage.getItem(TOKEN_KEY) || '';
    let selectedLibraries = [];
    // Which server the ticks belong to (ids repeat between servers): 'saved' for the server already in the settings.
    let tickedServer = null;
    // What step 2's Next saves: the connection the libraries on screen were listed with.
    let loadedConnection = null;
    let offeredLibraries = [];
    let librarySequence = 0;
    let savedPlexPromise = readSavedPlex();
    // The vendor picked on Step 1 ("plex" | "emby" | "jellyfin"). Plex goes through steps 2 and 3; Emby and
    // Jellyfin skip step 2 and see only the path mappings and exclude paths on step 3.
    let chosenVendor = null;

    // Set by the mediaServerAdded handler when an Emby / Jellyfin server is
    // saved. ``chosenEjServerId`` flags the wizard as "E/J path" so Step 3
    // PATCHes the server record directly instead of going through the
    // legacy-Plex shim in /api/settings. Declared up here (not next to the
    // handler) so the goToStep() helper above can see them — `let` doesn't
    // hoist like `var` would.
    let chosenEjServerId = '';
    let chosenEjServerName = '';
    let navigationSequence = 0;

    // Elements
    const steps = document.querySelectorAll('.setup-step');
    const progressSteps = document.querySelectorAll('.progress-step');
    const connectors = document.querySelectorAll('.step-connector');

    // Tooltip init is handled centrally by app.js (_initBootstrapTooltips
    // on DOMContentLoaded). Nothing extra needed here for static tooltips.

    // Wrap every numeric input flagged .has-stepper with −/+ buttons.
    if (window.MPGShared && window.MPGShared.attachSteppersTo) {
        window.MPGShared.attachSteppersTo(document);
    }

    // Load saved state
    loadSavedState();

    // =========================================================================
    // Step Navigation
    // =========================================================================

    function goToStep(step) {
        currentStep = step;
        const sequence = ++navigationSequence;
        // A message about the step being left doesn't apply to the next one.
        document.getElementById('setupResumeNotice')?.remove();
        const progress = document.querySelector('.setup-progress');
        const stepLabels = ['Server type', 'Connect', 'Paths', 'Options', 'Security'];
        const flowSteps = chosenEjServerId ? [1, 3, 4, 5] : [1, 2, 3, 4, 5];
        const stepPosition = flowSteps.indexOf(step) + 1;
        if (progress) {
            progress.setAttribute('aria-valuenow', String(stepPosition));
            progress.setAttribute('aria-valuemax', String(flowSteps.length));
            progress.setAttribute('aria-label', `Setup progress: step ${stepPosition} of ${flowSteps.length}, ${stepLabels[step - 1]}`);
        }
        const currentLabel = document.getElementById('setupProgressCurrent');
        if (currentLabel) currentLabel.textContent = `Step ${stepPosition} of ${flowSteps.length} · ${stepLabels[step - 1]}`;

        // Update step visibility
        steps.forEach(s => {
            s.classList.toggle('active', parseInt(s.dataset.step) === step);
        });

        // Update progress indicators. For Emby / Jellyfin wizards we
        // skip Step 2 (Plex library multi-select) entirely, so its
        // progress dot is hidden — otherwise it'd render as "completed"
        // even though the user never visited it.
        const skipStep2 = !!chosenEjServerId;
        progressSteps.forEach((p) => {
            const stepNum = parseInt(p.dataset.step);
            p.classList.toggle('d-none', skipStep2 && stepNum === 2);
            p.classList.toggle('active', stepNum === step);
            p.classList.toggle('completed', stepNum < step);
            const number = p.querySelector('.step-number');
            if (number && flowSteps.includes(stepNum)) number.textContent = String(flowSteps.indexOf(stepNum) + 1);
        });

        // Update connectors. When we're hiding Step 2, hide the connector
        // BEFORE it (index 0 = step 1 ↔ step 2) so the bar closes up to
        // [1]─[3]─[4]─[5]; leaving the trailing connector (index 1) visible
        // gives the bridge from step 1 across to step 3.
        connectors.forEach((c, i) => {
            c.classList.toggle('d-none', skipStep2 && i === 0);
            c.classList.toggle('completed', i < step - 1);
        });

        // Save state
        saveState();

        // Step-specific actions
        if (step === 2 && isAuthenticated) {
            if (selectedServer?.manual) {
                // Manual URL + token path: skip server discovery, pre-fill
                // the server card, and jump straight to loading libraries.
                document.getElementById('serverLoading').classList.add('d-none');
                const select = document.getElementById('serverSelect');
                select.innerHTML = '';
                const option = document.createElement('option');
                option.value = JSON.stringify(selectedServer);
                option.textContent = `${selectedServer.name || 'Plex Server'} (${selectedServer.uri})`;
                option.selected = true;
                select.appendChild(option);
                select.classList.remove('d-none');

                const overrideEl = document.getElementById('serverUrlOverride');
                document.getElementById('serverUrlInput').value = selectedServer.uri;
                document.getElementById('setupPlexVerifySsl').checked = selectedServer.verifySsl;
                overrideEl.classList.remove('d-none');

                document.getElementById('librariesCard').style.display = 'block';
                loadLibraries();
            } else {
                loadServers();
            }
        } else if (step === 3) {
            document.getElementById('step3Next').disabled = true;
            if (chosenEjServerId) {
                apiGet(`/api/servers/${encodeURIComponent(chosenEjServerId)}`).then(server => {
                    if (sequence !== navigationSequence) return;
                    setupRenderPathMappingRows(server.path_mappings || []);
                    setupRenderExcludePathRows(server.exclude_paths || []);
                    document.getElementById('step3Next').disabled = false;
                }).catch(() => {
                    if (sequence !== navigationSequence) return;
                    showSetupResumeMessage('Couldn\'t load this server\'s saved paths. Go back and reconnect the server.', true);
                });
            } else {
                settingsManager.get().then(settings => {
                    if (sequence !== navigationSequence) return;
                    const folderInput = document.getElementById('wizardPlexConfigFolder');
                    folderInput.value = settings.plex_config_folder || '/plex';
                    // Checked only now, so the answer is about the saved folder and not the placeholder.
                    window.MPGShared.validateLocalPathInput(folderInput);
                    setupRenderPathMappingRows(settings.path_mappings || []);
                    setupRenderExcludePathRows(settings.exclude_paths || []);
                    document.getElementById('step3Next').disabled = false;
                }).catch(() => {
                    if (sequence !== navigationSequence) return;
                    showSetupResumeMessage("Couldn't load the saved Plex paths. Go back and try again before continuing.", true);
                });
            }
        } else if (step === 4) {
            loadOptions();
        } else if (step === 5) {
            loadTokenInfo();
        } else if (chosenEjServerId) {
            // Back on step 1 with a server already added: offer Next, so it isn't added a second time.
            _showVendorPicker();
        }
    }

    // Every step's Next: keeps the button busy during the save and only moves on when it worked.
    async function saveThenGo(button, action, save, nextStep) {
        const label = button.innerHTML;
        button.disabled = true;
        button.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Saving…';
        let saved = false;
        try {
            await save();
            saved = true;
        } catch (error) {
            showFailure(action, error);
        }
        button.disabled = false;
        button.innerHTML = label;
        if (saved) goToStep(nextStep);
    }

    // =========================================================================
    // Step 1: Plex Authentication
    // =========================================================================

    document.getElementById('plexSignInBtn').addEventListener('click', async function() {
        this.disabled = true;
        this.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Connecting…';
        document.getElementById('authError').classList.add('d-none');

        try {
            await plexAuth.login();
        } catch (error) {
            // Error handled in callbacks
        }

        this.disabled = false;
        this.innerHTML = '<i class="bi bi-box-arrow-in-right me-2"></i>Sign in with Plex';
    });

    function rememberPlexToken(token) {
        plexToken = token;
        sessionStorage.setItem(TOKEN_KEY, token);
    }

    function onAuthSuccess(token) {
        isAuthenticated = true;
        rememberPlexToken(typeof token === 'string' ? token : '');
        // Signing in replaces a manual connection; step 2 then lists the account's servers.
        if (selectedServer?.manual) selectedServer = null;
        document.getElementById('authStatus').classList.remove('d-none');
        document.getElementById('authStatus').classList.add('authenticated');
        document.getElementById('authError').classList.add('d-none');
        updateStep1Next();
    }

    function onAuthError(error) {
        document.getElementById('authError').textContent = error.message;
        document.getElementById('authError').classList.remove('d-none');
    }

    function onAuthCancel() {
        document.getElementById('authError').textContent = 'Plex sign-in was cancelled.';
        document.getElementById('authError').classList.remove('d-none');
    }

    // Next is offered for a picked Plex sign-in panel, and beside the picker once an Emby or Jellyfin server is added.
    function updateStep1Next() {
        const next = document.getElementById('step1Next');
        const plexOpen = !document.getElementById('plexSignInPanel').classList.contains('d-none');
        const added = !!chosenEjServerId && !document.getElementById('vendorPicker').classList.contains('d-none');
        next.classList.toggle('d-none', !(plexOpen || added));
        next.disabled = plexOpen ? !isAuthenticated : !added;
        const note = document.getElementById('addedServerNote');
        note.textContent = added
            ? `${chosenEjServerName} is added. Choose Next to continue, or pick a server type to add another.`
            : '';
        note.classList.toggle('d-none', !added);
    }

    document.getElementById('step1Next').addEventListener('click', () => goToStep(chosenEjServerId ? 3 : 2));

    // Vendor picker on Step 1:
    //   * Plex: show the sign-in panel in place.
    //   * Emby / Jellyfin: show the shared connection form inside the same card. It posts to /api/servers and
    //     dispatches `mediaServerAdded`, which moves the wizard to step 3. servers.js's pickVendor primes it.
    function _showVendorPicker() {
        navigationSequence++;
        if (selectedServer?.manual) selectedServer = null;
        document.getElementById('plexSignInPanel').classList.add('d-none');
        document.getElementById('ejConnectPanel').classList.add('d-none');
        document.getElementById('vendorPicker').classList.remove('d-none');
        updateStep1Next();
        if (window.MPGShared && window.MPGShared.resetServerWizard) {
            window.MPGShared.resetServerWizard();
        }
    }

    document.querySelectorAll('.wizard-vendor-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
            navigationSequence++;
            const vendor = btn.dataset.vendor;
            if (vendor !== chosenVendor) {
                chosenEjServerId = '';
                chosenEjServerName = '';
                document.getElementById('step3PlexConfigSection').classList.toggle('d-none', vendor !== 'plex');
            }
            chosenVendor = vendor;
            document.getElementById('vendorPicker').classList.add('d-none');
            if (vendor === 'plex') {
                document.getElementById('plexSignInPanel').classList.remove('d-none');
                updateStep1Next();
                return;
            }
            // E/J inline panel — reveal it then ask servers.js to set up
            // the form state for this vendor (vendor label + auth-method
            // visibility + step-connect view).
            document.getElementById('ejConnectPanel').classList.remove('d-none');
            updateStep1Next();
            if (window.MPGShared && window.MPGShared.pickVendor) {
                window.MPGShared.pickVendor(vendor);
            }
        });
    });

    document.getElementById('vendorPickerBackBtn')?.addEventListener('click', _showVendorPicker);

    // The connection form's modal-style Back/Edit buttons default to
    // showing #step-type, which doesn't exist in the wizard's inline
    // panel. Re-target them to return to the vendor picker instead.
    document.getElementById('step-connect-back')?.addEventListener('click', _showVendorPicker);

    // An Emby or Jellyfin server was saved: go straight to step 3 (step 2 is Plex's library picker). Its id lets
    // step 3 save the paths to that server's own record.
    document.addEventListener('mediaServerAdded', (event) => {
        const t = (event.detail && event.detail.type) || '';
        chosenVendor = t;
        const added = event.detail && event.detail.server;
        if (added && added.id) {
            chosenEjServerId = added.id;
            chosenEjServerName = added.name || window.MPGShared.serverTypeName(t);
        }
        // Hide the Plex-specific config folder block on Step 3; the rest
        // (path mappings + exclude paths) is vendor-neutral.
        const plexCfgBlock = document.getElementById('step3PlexConfigSection');
        if (plexCfgBlock) plexCfgBlock.classList.add('d-none');
        goToStep(3);
    });

    // Manual URL + token fallback for environments where plex.tv is
    // unreachable or OAuth discovery isn't working.  The button verifies
    // the credentials against /api/plex/libraries, then treats auth as
    // successful and synthesises a `selectedServer` so Step 2 can skip
    // the OAuth-driven server discovery. Nothing is saved until step 2's Next.
    document.getElementById('manualPlexTestBtn').addEventListener('click', async function() {
        const urlInput = document.getElementById('manualPlexUrl');
        const tokenInput = document.getElementById('manualPlexToken');
        const verifySslInput = document.getElementById('manualPlexVerifySsl');
        const resultEl = document.getElementById('manualPlexResult');

        const url = urlInput.value.trim().replace(/\/$/, '');
        const token = tokenInput.value.trim();
        const verifySsl = verifySslInput.checked;

        resultEl.className = 'small mt-2 text-muted';
        resultEl.textContent = '';

        if (!url || !token) {
            resultEl.className = 'small mt-2 text-warning';
            resultEl.textContent = 'Enter both a server URL and a token.';
            return;
        }

        this.disabled = true;
        this.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Checking…';

        try {
            const data = await apiPost('/api/plex/libraries', { url, token, verify_ssl: verifySsl });

            const name = await readPlexName(url, token, verifySsl);
            selectedServer = { manual: true, name, uri: url, verifySsl };
            rememberPlexToken(token);

            isAuthenticated = true;
            document.getElementById('authStatus').classList.remove('d-none');
            document.getElementById('authStatus').classList.add('authenticated');
            document.getElementById('authError').classList.add('d-none');
            updateStep1Next();

            const libraryCount = Array.isArray(data.libraries) ? data.libraries.length : 0;
            resultEl.className = 'small mt-2 text-success';
            resultEl.innerHTML =
                '<i class="bi bi-check-circle-fill me-1"></i>' +
                'Connected. Found ' + libraryCount + ' librar' +
                (libraryCount === 1 ? 'y' : 'ies') + '.';
        } catch (err) {
            resultEl.className = 'small mt-2 text-danger';
            resultEl.textContent = "Couldn't test the connection: " + (err && err.message ? err.message : 'this app got no answer. Check the URL and that this container can reach Plex.');
        } finally {
            this.disabled = false;
            this.innerHTML = '<i class="bi bi-plug me-1"></i>Test connection';
        }
    });

    // The name the server gives itself, or '' so that saving leaves the default one. It never fails the connection:
    // the libraries have already been read.
    async function readPlexName(url, token, verifySsl) {
        try {
            const data = await apiPost('/api/plex/test', { url, token, verify_ssl: verifySsl });
            return data.success && data.server_name !== 'Unknown Server' ? data.server_name : '';
        } catch (error) {
            console.warn("Couldn't read the Plex server's name", error);
            return '';
        }
    }

    // =========================================================================
    // Step 2: Server & Libraries
    // =========================================================================

    async function loadServers() {
        const loading = document.getElementById('serverLoading');
        const select = document.getElementById('serverSelect');
        const loadError = document.getElementById('serverLoadError');

        loading.classList.remove('d-none');
        loadError.classList.add('d-none');
        select.classList.add('d-none');

        try {
            const servers = await getPlexServers();

            select.innerHTML = '<option value="">Select a server…</option>';
            let previous = null;
            servers.forEach(server => {
                const option = document.createElement('option');
                option.value = JSON.stringify(server);
                option.textContent = `${server.name} (${server.host}:${server.port})`;
                if (server.owned) option.textContent += ' (owned)';
                select.appendChild(option);
                if (selectedServer && server.machine_id === selectedServer.machine_id) previous = option;
            });

            loading.classList.add('d-none');
            select.classList.remove('d-none');

            if (previous) {
                previous.selected = true;
                await loadLibraries();
            } else {
                clearServerChoice();
            }
        } catch (error) {
            loading.classList.add('d-none');
            loadError.textContent = `Couldn't load your Plex servers: ${error.message}`;
            loadError.classList.remove('d-none');
        }
    }

    // Lists the account's servers with the token just signed in with. Without one (after a reload) the app uses the
    // saved token.
    async function getPlexServers() {
        const data = await apiGet('/api/plex/servers', plexToken ? { headers: { 'X-Plex-Token': plexToken } } : {});
        return data.servers || [];
    }

    function clearServerChoice() {
        selectedServer = null;
        loadedConnection = null;
        librarySequence++;
        document.getElementById('librariesCard').style.display = 'none';
        document.getElementById('serverUrlOverride').classList.add('d-none');
        document.getElementById('step2Next').disabled = true;
    }

    // plex.tv's address comes first: it matches Plex's HTTPS certificate, which a bare LAN IP does not.
    function getServerUrl() {
        const protocol = selectedServer.ssl ? 'https' : 'http';
        return selectedServer.uri || `${protocol}://${selectedServer.host}:${selectedServer.port}`;
    }

    document.getElementById('serverSelect').addEventListener('change', async function() {
        if (!this.value) {
            clearServerChoice();
            return;
        }

        selectedServer = JSON.parse(this.value);

        document.getElementById('serverUrlInput').value = getServerUrl();
        document.getElementById('serverUrlOverride').classList.remove('d-none');

        document.getElementById('librariesCard').style.display = 'block';
        await loadLibraries();
    });

    document.getElementById('serverUrlApply').addEventListener('click', async function() {
        if (selectedServer?.manual) selectedServer.uri = document.getElementById('serverUrlInput').value.trim();
        await loadLibraries();
    });
    document.getElementById('setupPlexVerifySsl').addEventListener('change', async function() {
        if (selectedServer?.manual) selectedServer.verifySsl = this.checked;
        if (selectedServer) {
            await loadLibraries();
        }
    });

    function normalizeUrl(url) {
        return (url || '').trim().replace(/\/+$/, '').toLowerCase();
    }

    async function readSavedPlex() {
        try {
            const { servers } = await apiGet('/api/servers');
            return servers.find(server => server.type === 'plex') || null;
        } catch (error) {
            console.warn("Couldn't read the saved Plex server", error);
            return null;
        }
    }

    function isSavedServer(saved, machineId, url) {
        if (!saved) return false;
        if (machineId && saved.server_identity) return saved.server_identity === machineId;
        return normalizeUrl(saved.url) === normalizeUrl(url);
    }

    // Only the latest call may draw: an earlier, slower answer belongs to another server.
    async function loadLibraries() {
        const sequence = ++librarySequence;
        const loading = document.getElementById('libraryLoading');
        const grid = document.getElementById('libraryGrid');

        loading.classList.remove('d-none');
        grid.innerHTML = '';
        loadedConnection = null;
        document.getElementById('step2Next').disabled = true;

        const url = document.getElementById('serverUrlInput').value.trim() || getServerUrl();
        const verifySsl = document.getElementById('setupPlexVerifySsl').checked;
        const { name, machine_id: machineId } = selectedServer;
        const token = plexToken;

        try {
            let saved = await savedPlexPromise;
            if (sequence !== librarySequence) return;
            // The app sends the saved token only to the saved URL.
            if (!token && normalizeUrl(url) !== normalizeUrl(saved?.url)) {
                throw new Error('Sign in with Plex again to use this server.');
            }

            const libraries = await serverManager.getLibraries(url, token || null, verifySsl);
            if (sequence !== librarySequence) return;

            loading.classList.add('d-none');
            offeredLibraries = libraries;

            const ticksFor = isSavedServer(saved, machineId, url) ? 'saved' : machineId || normalizeUrl(url);
            if (ticksFor !== tickedServer) {
                selectedLibraries = ticksFor === 'saved'
                    ? (saved.libraries || []).filter(lib => lib.enabled).map(lib => String(lib.id))
                    : [];
                tickedServer = ticksFor;
            }
            loadedConnection = {
                plex_url: url,
                plex_name: name,
                plex_verify_ssl: verifySsl,
                ...(token ? { plex_token: token } : {}),
            };

            if (!libraries.length) {
                grid.innerHTML = `
                    <div class="alert alert-warning" role="alert">
                        Plex returned no movie, TV or photo libraries. Add a library in Plex, then check the Server URL
                        and try again.
                    </div>`;
            }
            libraries.forEach(lib => {
                // The card itself is a <label for="lib-X"> so the browser
                // toggles the checkbox natively when the user clicks anywhere
                // inside it (including the strong/small text). A separate
                // click handler on the card would toggle it a second time.
                const card = document.createElement('label');
                card.className = 'library-card mb-0';
                card.dataset.id = lib.id;
                card.htmlFor = `lib-${lib.id}`;
                // escapeHtml every interpolation: library name + id come
                // from Plex but the user picks them, so a name like
                // 'Movies <scr'+'ipt>alert(1)</scr'+'ipt>' would otherwise
                // execute in their own browser (the literal tokens are
                // split across string concatenation here so the surrounding
                // template's HTML parser doesn't terminate this script
                // tag at the embedded </scr+ipt>).
                // lib.id is also stringified and used both as DOM id and
                // inside the for= attribute.
                const safeId = escapeHtml(String(lib.id));
                card.innerHTML = `
                    <input type="checkbox" id="lib-${safeId}">
                    <strong>${escapeHtml(lib.name)}</strong>
                    <br><small class="text-muted">${escapeHtml(libraryTypeLabel(lib))}</small>
                `;
                const checkbox = card.querySelector('input[type="checkbox"]');
                checkbox.checked = selectedLibraries.map(String).includes(String(lib.id));
                card.classList.toggle('selected', checkbox.checked);
                checkbox.addEventListener('change', () => {
                    card.classList.toggle('selected', checkbox.checked);
                    updateSelectedLibraries();
                });
                grid.appendChild(card);
            });
            updateSelectedLibraries();

        } catch (error) {
            if (sequence !== librarySequence) return;
            loading.classList.add('d-none');
            grid.innerHTML = `
                <div class="alert alert-danger" role="alert">
                    <strong>Couldn't load libraries:</strong> ${escapeHtml(error.message)}
                    <hr class="my-2">
                    <small>
                        Try changing the Server URL above. Inside Docker the detected address is often
                        unreachable. Use the host's LAN IP or <code>host.docker.internal</code> instead.
                    </small>
                </div>`;
        }
    }

    function updateSelectedLibraries() {
        const cards = document.querySelectorAll('.library-card');
        selectedLibraries = [];

        cards.forEach(card => {
            if (card.classList.contains('selected')) {
                selectedLibraries.push(card.dataset.id);
            }
        });

        document.getElementById('step2Next').disabled = !loadedConnection || selectedLibraries.length === 0;
    }

    document.getElementById('step2Back').addEventListener('click', () => goToStep(1));
    document.getElementById('step2Next').addEventListener('click', function() {
        const picks = offeredLibraries
            .filter(lib => selectedLibraries.includes(String(lib.id)))
            .map(({ id, name, type }) => ({ id, name, type }));
        saveThenGo(this, 'save the server and libraries', async () => {
            await settingsManager.save({ ...loadedConnection, selected_libraries: picks });
            await saveLibraryDetails();
            savedPlexPromise = readSavedPlex();
        }, 3);
    });

    // The picks are saved with their name and type. This adds each library's folders, which webhooks match files by.
    async function saveLibraryDetails() {
        try {
            const { servers } = await apiGet('/api/servers');
            const plex = servers.find(server => server.type === 'plex');
            if (plex) await apiPost(`/api/servers/${encodeURIComponent(plex.id)}/refresh-libraries`);
        } catch (error) {
            showToast("Couldn't read the library details from Plex",
                `${error.message} Use Refresh libraries on the Servers page.`, 'warning');
        }
    }

    // =========================================================================
    // Step 3: Path Configuration
    // =========================================================================

    // The row editors are path_rows.js's, as on Edit server.
    const setupMappingsBody = () => document.querySelector('#setupPathMappingsContainer .path-mapping-rows');
    const setupExcludesBody = () => document.querySelector('#setupExcludePathsContainer .exclude-path-rows');
    const setupMappingOptions = {
        // Keep one empty row to type into.
        onRemove: () => {
            if (!setupMappingsBody().querySelector('tr')) setupRenderPathMappingRows([]);
        },
    };

    function setupRenderPathMappingRows(rows) {
        window.MPGShared.pathRows.renderMappings(setupMappingsBody(), rows, setupMappingOptions);
        if (rows && rows.length) openSetupAdvanced();
    }

    // Saved mappings and exclusions must not hide behind a collapsed section.
    function openSetupAdvanced() {
        const details = document.getElementById('setupAdvancedDetails');
        if (details) details.open = true;
    }

    function setupRenderExcludePathRows(rows) {
        window.MPGShared.pathRows.renderExcludes(setupExcludesBody(), rows);
        if (rows && rows.length) openSetupAdvanced();
    }

    const setupCollectPathMappingRows = () => window.MPGShared.pathRows.readMappings(setupMappingsBody());
    const setupCollectExcludePathRows = () => window.MPGShared.pathRows.readExcludes(setupExcludesBody());

    document.getElementById('step3Back').addEventListener('click', () => {
        // E/J flows never visited Step 2 (Plex-only library picker), so
        // jump them back to Step 1 instead of dropping them on an unused
        // tab. Plex flows go back to Step 2 as before.
        goToStep(chosenEjServerId ? 1 : 2);
    });

    let filePreviewSequence = 0;
    const samplePathInput = document.getElementById('setupSamplePath');
    const previewResult = document.getElementById('setupPathPreviewResult');
    const checkFileButton = document.getElementById('setupCheckFile');
    function invalidateFilePreview() {
        filePreviewSequence++;
        previewResult.textContent = '';
        checkFileButton.disabled = false;
    }
    samplePathInput.addEventListener('input', invalidateFilePreview);
    document.getElementById('setupPathMappingsContainer').addEventListener('input', invalidateFilePreview);
    document.getElementById('setupPathMappingsContainer').addEventListener('click', invalidateFilePreview);
    checkFileButton.addEventListener('click', async () => {
        const sequence = ++filePreviewSequence;
        checkFileButton.disabled = true;
        previewResult.className = 'small mt-2 text-muted';
        previewResult.textContent = 'Checking the mapped file…';
        try {
            const result = await apiPost('/api/setup/preview-file-path', {
                path: samplePathInput.value, path_mappings: setupCollectPathMappingRows()
            });
            if (sequence !== filePreviewSequence) return;
            previewResult.replaceChildren();
            const path = document.createElement('code');
            path.textContent = result.local_path;
            previewResult.append('Path in this container: ', path, document.createElement('br'));
            const outcome = result.readable ? 'File found and readable.' : !result.exists ? 'File not found. Check the mapping and Docker media mount.' : !result.is_file ? 'This is a folder, not a media file. Include the filename.' : 'File found but not readable. Check the container’s permissions.';
            previewResult.append(outcome + (result.mapping_applied ? ' A mapping was applied.' : ' No mapping matched; the original path was checked.'));
            previewResult.className = `small mt-2 ${result.readable ? 'text-success' : 'text-warning'}`;
        } catch (error) {
            if (sequence !== filePreviewSequence) return;
            previewResult.className = 'small mt-2 text-danger';
            previewResult.textContent = `Couldn't check the file: ${error.message}`;
        } finally {
            if (sequence === filePreviewSequence) checkFileButton.disabled = false;
        }
    });

    document.getElementById('setupAddPathMappingBtn').addEventListener('click', () =>
        window.MPGShared.pathRows.addMapping(setupMappingsBody(), {}, setupMappingOptions));
    document.getElementById('setupAddExcludePathBtn').addEventListener('click', () =>
        window.MPGShared.pathRows.addExclude(setupExcludesBody(), {}));

    // Plex config folder: same debounced validation + Browse button as the
    // /servers Edit modal. The validator (servers.js) recognises the wizard
    // ID and runs the deeper structural Plex check via
    // /api/settings/validate-plex-config-folder.
    const plexCfgInput = document.getElementById('wizardPlexConfigFolder');
    if (plexCfgInput && window.MPGShared) {
        plexCfgInput.addEventListener('input', window.MPGShared.debouncedValidatePath(plexCfgInput));
    }
    const plexCfgBrowseBtn = document.getElementById('wizardPlexConfigFolderBrowseBtn');
    if (plexCfgBrowseBtn) {
        plexCfgBrowseBtn.addEventListener('click', () => window.MPGShared.browseInto(plexCfgInput));
    }

    // Every field on this step is checked as it is typed, so there is no separate check button.

    async function savePaths() {
        if (!chosenEjServerId) {
            await settingsManager.save({
                plex_config_folder: document.getElementById('wizardPlexConfigFolder').value,
                path_mappings: setupCollectPathMappingRows(),
                exclude_paths: setupCollectExcludePathRows()
            });
            return;
        }
        // Emby / Jellyfin: update the just-added server's record. /api/settings routes these keys to the Plex entry.
        await apiPatch(`/api/servers/${encodeURIComponent(chosenEjServerId)}`, {
            path_mappings: setupCollectPathMappingRows(),
            exclude_paths: setupCollectExcludePathRows(),
        });
    }

    // Jobs check the Plex config folder again when they start and stop on a wrong one, so Next asks first. It is
    // not a hard stop: the folder may be mounted later. False means the wizard stays where it is.
    async function acceptPlexConfigFolder() {
        const input = document.getElementById('wizardPlexConfigFolder');
        const sequence = navigationSequence;
        await window.MPGShared.validateLocalPathInput(input);
        let accepted = true;
        if (input.classList.contains('is-invalid')) {
            const reason = input.parentElement.querySelector('.invalid-feedback').textContent.replace(/\.$/, '');
            accepted = await window.appConfirm(
                `${reason}. Jobs won't start until this folder is right. Continue anyway?`,
                { title: 'Check the Plex config folder', confirmText: 'Continue', variant: 'warning' },
            );
        }
        // Back may have been pressed while the folder was checked.
        return accepted && sequence === navigationSequence;
    }

    document.getElementById('step3Next').addEventListener('click', async function() {
        const button = this;
        if (!chosenEjServerId) {
            button.disabled = true;
            const accepted = await acceptPlexConfigFolder();
            if (!accepted) {
                button.disabled = false;
                return;
            }
        }
        const action = chosenEjServerId ? `save the path settings for ${chosenEjServerName}` : 'save the path settings';
        saveThenGo(button, action, savePaths, 4);
    });

    // =========================================================================
    // Step 4: Processing options
    // =========================================================================

    // Step 4 reuses /settings' FFmpeg threads panel (renderGpuConfigPanel and collectGpuConfig in
    // static/js/gpu_config_panel.js). Which GPUs work, and their worker counts, are set in worker groups.
    const NO_GPU_TEXT = 'No GPU found. Set up a CPU worker group below.';

    async function loadOptions() {
        // Next saves every control here, so it stays off until the saved values are on screen.
        const next = document.getElementById('step4Next');
        next.disabled = true;
        try {
            const settings = await settingsManager.get();
            window._gpuConfig = settings.gpu_config || [];
            for (const [id, value] of [['thumbnailInterval', settings.thumbnail_interval], ['thumbnailQuality', settings.thumbnail_quality]]) {
                if (value !== undefined && value !== null) document.getElementById(id).value = value;
            }
            document.getElementById('qualityValue').textContent = document.getElementById('thumbnailQuality').value;
            window.MPGShared.attachSteppersTo(document);
            next.disabled = false;
        } catch (error) {
            showSetupResumeMessage(`Couldn't load the saved options: ${error.message} Go back and try again.`, true);
            window._gpuConfig = [];
        }
        await loadGpuPanel(apiGet('/api/system/status'), window._gpuConfig, NO_GPU_TEXT);
    }

    document.getElementById('gpuRescanBtn').addEventListener('click', function() {
        rescanGpuPanel(this, NO_GPU_TEXT);
    });

    // Quality slider value display
    document.getElementById('thumbnailQuality').addEventListener('input', function() {
        document.getElementById('qualityValue').textContent = this.value;
    });

    document.getElementById('step4Back').addEventListener('click', () => {
        goToStep(3);
    });

    document.getElementById('step4Next').addEventListener('click', function() {
        saveThenGo(this, 'save the options', async () => {
            await window.WorkerGroups.save();
            // Per-GPU config matches the /settings shape so settings_manager
            // doesn't need the legacy gpu_threads distribution shim.
            await settingsManager.save({
                gpu_config: collectGpuConfig(),
                thumbnail_interval: parseInt(document.getElementById('thumbnailInterval').value),
                thumbnail_quality: parseInt(document.getElementById('thumbnailQuality').value)
            });
        }, 5);
    });

    // =========================================================================
    // Step 5: Security / Access Token
    //
    // Like Settings, Web Authentication: the current token is never shown, you set a new one. /api/setup/token-info
    // says whether an environment variable controls it, and whether it is still the one the app generated: only
    // then must a new one be set.
    // =========================================================================

    let tokenIsGenerated = true;

    async function loadTokenInfo() {
        try {
            const data = await apiGet('/api/setup/token-info');
            if (data.env_controlled) {
                document.getElementById('tokenEnvNotice').classList.remove('d-none');
                document.getElementById('customTokenSection').classList.add('d-none');
            } else {
                document.getElementById('tokenEnvNotice').classList.add('d-none');
                document.getElementById('customTokenSection').classList.remove('d-none');
            }
            tokenIsGenerated = data.generated !== false;
            if (!tokenIsGenerated) {
                document.getElementById('tokenLead').textContent = 'Your access token signs in to this app. Leave both fields blank to keep it, or set a new one.';
                document.getElementById('newToken').required = false;
                document.getElementById('confirmToken').required = false;
            }
        } catch (error) {
            console.error('Failed to load token info:', error);
        }
    }

    document.getElementById('step5Back').addEventListener('click', () => goToStep(4));

    // Skip for now: finish setup without a server; the Servers page handles all three vendors.
    document.getElementById('skipSetupBtn').addEventListener('click', async function() {
        const skipConfirm = await window.appConfirm("Skip setup? You'll need to add a server on the Servers page before anything is generated.", { title: 'Skip setup wizard', confirmText: 'Skip', variant: 'warning' });
        if (!skipConfirm) {
            return;
        }
        this.disabled = true;
        try {
            await apiPost('/api/setup/skip');
            sessionStorage.removeItem(TOKEN_KEY);
            window.location.href = '/servers';
        } catch (error) {
            showFailure('skip setup', error);
            this.disabled = false;
        }
    });

    // Setting the token and finishing are two requests: a retry after the second failed must not set it again,
    // because the app refuses a token that is already current.
    let tokenAlreadySet = '';

    document.getElementById('finishSetup').addEventListener('click', async function() {
        this.disabled = true;
        this.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Saving…';

        const tokenError = document.getElementById('tokenError');
        const tokenSuccess = document.getElementById('tokenSuccess');
        const restoreBtn = () => {
            this.disabled = false;
            this.innerHTML = '<i class="bi bi-check-lg me-1"></i> Finish setup';
        };
        tokenError.classList.add('d-none');
        tokenSuccess.classList.add('d-none');

        try {
            // env-controlled tokens can't be changed from the UI — let the
            // user proceed without entering anything (the section is hidden).
            const envControlled = !document.getElementById('tokenEnvNotice').classList.contains('d-none');
            const newToken = document.getElementById('newToken').value;
            const confirmToken = document.getElementById('confirmToken').value;

            const keepsToken = (!tokenIsGenerated && !newToken && !confirmToken)
                || (tokenAlreadySet && newToken === tokenAlreadySet && confirmToken === tokenAlreadySet);
            if (!envControlled && !keepsToken) {
                if (!newToken || !confirmToken) {
                    tokenError.textContent = 'Set a new access token to finish.';
                    tokenError.classList.remove('d-none');
                    restoreBtn();
                    return;
                }
                if (newToken.length < 8) {
                    tokenError.textContent = 'The access token must be at least 8 characters.';
                    tokenError.classList.remove('d-none');
                    restoreBtn();
                    return;
                }
                if (newToken !== confirmToken) {
                    tokenError.textContent = 'The access tokens do not match.';
                    tokenError.classList.remove('d-none');
                    restoreBtn();
                    return;
                }

                try {
                    await apiPost('/api/setup/set-token', { token: newToken, confirm_token: confirmToken });
                } catch (error) {
                    // The app's own reason, such as a token that is already in use.
                    tokenError.textContent = error.message;
                    tokenError.classList.remove('d-none');
                    restoreBtn();
                    return;
                }

                tokenAlreadySet = newToken;
                tokenSuccess.classList.remove('d-none');
            }

            // Complete setup
            const result = await setupManager.complete();
            sessionStorage.removeItem(TOKEN_KEY);

            // Redirect to dashboard
            window.location.href = result.redirect || '/';

        } catch (error) {
            tokenError.textContent = 'Couldn\'t finish setup: ' + (error.message || 'the app didn\'t answer. Check the Logs page.');
            tokenError.classList.remove('d-none');
            restoreBtn();
        }
    });

    // =========================================================================
    // State Management
    // =========================================================================

    async function loadSavedState() {
        const restoreSequence = navigationSequence;
        try {
            const settings = await settingsManager.get();
            if (restoreSequence !== navigationSequence) return;
            document.getElementById('setupPlexVerifySsl').checked = settings.plex_verify_ssl !== false;
            const status = await setupManager.getStatus();
            const state = await setupManager.getState();
            if (restoreSequence !== navigationSequence) return;
            const saved = state.data || {};
            selectedLibraries = Array.isArray(saved.selectedLibraries) ? saved.selectedLibraries : [];
            tickedServer = saved.librariesServer || null;
            const requestedStep = Math.min(5, Math.max(1, Number(Object.keys(saved).length ? state.step : status.current_step) || 1));

            if (saved.chosenEjServerId && ['emby', 'jellyfin'].includes(saved.chosenVendor)) {
                let server = null;
                try {
                    server = await apiGet(`/api/servers/${encodeURIComponent(saved.chosenEjServerId)}`);
                } catch (error) {
                    console.warn('The server of the unfinished setup could not be read:', error);
                }
                if (restoreSequence !== navigationSequence) return;
                if (!server) {
                    showSetupResumeMessage('The server from your previous setup is unavailable. Choose a server to continue.', true);
                    return;
                }
                if (server.type !== saved.chosenVendor || server.id !== saved.chosenEjServerId) {
                    showSetupResumeMessage('Your saved setup doesn\'t match this server. Choose a server to continue.', true);
                    return;
                }
                chosenVendor = server.type;
                chosenEjServerId = server.id;
                chosenEjServerName = server.name || server.type;
                document.getElementById('step3PlexConfigSection').classList.add('d-none');
                goToStep(requestedStep === 2 ? 3 : requestedStep);
                showSetupResumeMessage(`Continuing setup for ${chosenEjServerName}.`);
                return;
            }

            const signedIn = status.plex_authenticated || !!plexToken;
            if (signedIn) {
                isAuthenticated = true;
                document.getElementById('authStatus').classList.remove('d-none');
                document.getElementById('authStatus').classList.add('authenticated');
                updateStep1Next();
            }

            if (requestedStep > 1) {
                const looksPlex = signedIn && (!saved.chosenVendor || saved.chosenVendor === 'plex');
                chosenVendor = looksPlex ? 'plex' : null;
                goToStep(looksPlex ? requestedStep : 1);
                if (looksPlex) showSetupResumeMessage('Continuing your Plex setup. Re-enter any fields you hadn\'t saved.');
            }
        } catch (error) {
            if (restoreSequence !== navigationSequence) return;
            showSetupResumeMessage('Couldn\'t load your saved setup. Reload to retry, or choose a server to continue.', true);
        }
    }

    function showSetupResumeMessage(message, warning = false) {
        let notice = document.getElementById('setupResumeNotice');
        if (!notice) {
            notice = document.createElement('div');
            notice.id = 'setupResumeNotice';
            notice.setAttribute('role', 'status');
            document.querySelector('.setup-progress').before(notice);
        }
        notice.className = `alert ${warning ? 'alert-warning' : 'alert-info'} small`;
        notice.textContent = message;
    }

    async function saveState() {
        try {
            await setupManager.saveState(currentStep, {
                selectedLibraries,
                librariesServer: tickedServer,
                chosenVendor,
                chosenEjServerId
            });
        } catch (error) {
            console.warn('Failed to save state:', error);
        }
    }
});
