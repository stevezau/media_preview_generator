// Add node for a Plex database node: the command that installs it beside Plex, and the Plex it is used for. The app
// calls this node, so the page makes the key, puts it in the command and saves it with the node's address.

(function () {
    'use strict';

    const { CONTAINERS, shellWord, isLocal, element, field, kindPicker, commandBox } = window.NodeCommand;
    const api = window.MPGShared.requestJson;

    // The release the commands install; scripts/node_release_check.py writes it with the node's own version.
    const IMAGE = 'ghcr.io/stevezau/plex-marker-agent:1.3.4';
    const VERSION = IMAGE.split(':')[1];
    const RELEASES = 'https://github.com/stevezau/media_preview_generator/releases/download';
    const PORT = 9494;
    const KINDS = { linux: 'Docker or Linux', windows: 'Windows', mac: 'Mac' };
    const RUN_ON = {
        linux: 'Run this on the machine Plex runs on. It needs Docker.',
        windows: 'Paste this into PowerShell, as the Windows user Plex runs as. It asks for administrator rights once.',
        mac: 'Paste this into Terminal on a Mac with Apple silicon, as the user Plex runs as. It may ask for your password.',
    };
    const FOLDER_HINT = 'The folder on that machine with "Library" in it. For Plex without Docker: /var/lib/plexmediaserver.';
    const OWNER_HINT = "The PUID and PGID of Plex's container, or the ids of the user Plex runs as.";

    // 48 hex digits: the same as the "openssl rand -hex 24" of the node's README.
    function newKey() {
        return Array.from(crypto.getRandomValues(new Uint8Array(24)), (byte) => byte.toString(16).padStart(2, '0')).join('');
    }

    function linuxCommand(v) {
        return [
            `docker run -d --name ${CONTAINERS.plexDb} --restart unless-stopped`,
            `--user ${v.owner}`,
            // A container's own host name is its id, so the shell there is asked for the machine's.
            `-e NODE_KEY=${v.key} -e NODE_NAME="$(hostname)"`,
            '-e PLEX_CONFIG_DIR="/plex/Library/Application Support/Plex Media Server"',
            `-v ${shellWord(`${v.folder}:/plex`)} -v plex-db-node-config:/config -p ${PORT}:${PORT}`,
            '--security-opt no-new-privileges:true --cap-drop ALL',
            IMAGE,
        ].join(' \\\n  ');
    }

    function windowsCommand(v) {
        return [
            // One block, so a download that fails stops it instead of installing an older download.
            '& {',
            '  $ErrorActionPreference = "Stop"; $ProgressPreference = "SilentlyContinue"',
            '  $node = "$env:TEMP\\PlexDbNode-windows"',
            `  Invoke-WebRequest -UseBasicParsing ${RELEASES}/marker-agent-v${VERSION}/PlexDbNode-windows.zip -OutFile "$node.zip"`,
            '  Expand-Archive "$node.zip" $node -Force',
            ...(v.key ? [`  $env:NODE_KEY = "${v.key}"`] : []),
            // An update keeps the key, and the firewall rule of the first install.
            `  powershell -ExecutionPolicy Bypass -File "$node\\install.ps1"${v.key ? ' -AddFirewallRule' : ''}${v.port ? ` -Port ${v.port}` : ''}`,
            '}',
        ].join('\n');
    }

    function macCommand(v) {
        return [
            'cd "$(mktemp -d)" &&',
            `  curl -fsSLO ${RELEASES}/marker-agent-v${VERSION}/PlexDbNode-macos.tar.gz &&`,
            '  tar -xzf PlexDbNode-macos.tar.gz &&',
            `  ${v.key ? `NODE_KEY=${v.key} ` : ''}./PlexDbNode-macos/install.sh --allow-firewall${v.port ? ` --port ${v.port}` : ''}`,
        ].join('\n');
    }

    const COMMANDS = { linux: linuxCommand, windows: windowsCommand, mac: macCommand };

    // Whether a host is on the user's own network: only there does the page fill in an address its key goes to unasked.
    function isPrivate(host) {
        return /^(10|127|192\.168|169\.254|172\.(1[6-9]|2\d|3[01]))\.[\d.]+$/.test(host)
            || /^[^.]+$|\.(lan|local|localdomain|internal|home|home\.arpa)$/i.test(host);
    }

    // The node's address when it runs on the machine this Plex server's address names; "" when that says nothing.
    function addressBeside(server) {
        let host;
        try {
            host = new URL(server.url).hostname;
        } catch (_) {
            return '';
        }
        // Plex's own certificate names (192-168-1-10.<hash>.plex.direct) hold the address.
        const direct = /^(\d+)-(\d+)-(\d+)-(\d+)\.[0-9a-f]+\.plex\.direct$/i.exec(host);
        if (direct) host = direct.slice(1).join('.');
        return !host || isLocal(host) || !isPrivate(host) ? '' : `http://${host}:${PORT}`;
    }

    function usesNode(server) {
        const agent = (((server.markers || {}).plex || {}).agent) || {};
        return Boolean(agent.enabled);
    }

    // The configured Plex servers; none when they couldn't be read.
    async function plexServers() {
        const r = await api('GET', '/api/servers');
        const servers = r.ok && r.data && Array.isArray(r.data.servers) ? r.data.servers : [];
        return servers.filter((server) => String(server.type).toLowerCase() === 'plex');
    }

    function plexBeside(info) {
        return String(((info && info.plex_db) || {}).machine_identifier || '');
    }

    // The servers a node can be used for, by the Plex it found itself beside (its info); all when it doesn't say.
    function serversFor(servers, info) {
        const found = plexBeside(info);
        return servers.filter((server) => !found || !server.server_identity || server.server_identity === found);
    }

    // The server to offer first: the one asked for, the one the node is beside, or the only one there is. One that uses
    // a node already keeps it unless it was asked for, and a guess between several could point the wrong Plex here.
    function firstChoice(servers, wanted, info) {
        const found = plexBeside(info);
        const asked = servers.find((server) => String(server.id) === wanted);
        const likely = found && servers.find((server) => server.server_identity === found);
        const first = likely || (servers.length === 1 ? servers[0] : null);
        return asked || (first && !usesNode(first) ? first : null);
    }

    // Have a Plex server's database opened through this node; everything else about the server stays as it is saved.
    function useFor(serverId, nodeId) {
        return api('PUT', `/api/servers/${encodeURIComponent(serverId)}`,
            { markers: { plex: { agent: { enabled: true, node_id: nodeId } } } });
    }

    // host: an empty element with an id, which becomes the panel.
    function create(host) {
        const id = host.id;
        // One key for as long as the page is open: closing the window after running the command and coming back to it
        // must not ask the node with another one.
        let key = '';
        let refs = null;

        function render() {
            const kind = refs.picker.chosen();
            const linux = kind === 'linux';
            refs.fields.classList.toggle('d-none', !linux);
            const v = { key, folder: refs.folder.input.value.trim().replace(/(.)\/+$/, '$1'), owner: refs.owner.input.value.trim() };
            let problem = '';
            if (linux && !v.folder.startsWith('/')) problem = "Enter Plex's config folder to get the command.";
            else if (linux && !/^\d+:\d+$/.test(v.owner)) problem = 'Enter the user and group as two numbers, for example 1000:1000.';
            refs.command.show(problem ? '' : COMMANDS[kind](v), RUN_ON[kind]);
            refs.problem.textContent = problem;
            refs.problem.classList.toggle('d-none', !problem);
        }

        function build() {
            const picker = kindPicker(id, 'Plex runs on', KINDS, 'linux', render);
            const fields = element('div', 'np-fields');
            const folder = field(`${id}-folder`, "Plex's config folder", FOLDER_HINT, { placeholder: '/path/to/plex/config' }, render);
            const owner = field(`${id}-owner`, 'User and group', OWNER_HINT, { value: '1000:1000' }, render);
            fields.append(folder.wrap, owner.wrap);
            const command = commandBox();
            const problem = element('div', 'sm-hint');
            const root = element('div', 'np');
            root.append(picker.wrap, fields, problem, command.box);
            host.replaceChildren(root);
            refs = { picker, fields, folder, owner, command, problem };
        }

        return {
            start() {
                key = key || newKey();
                build();
                render();
            },
            clear() {
                refs = null;
                host.replaceChildren();
            },
            focus() {
                if (refs) refs.picker.focus();
            },
            key: () => key,
            // The node with this key was added: the next command is for another one.
            used() {
                key = '';
            },
        };
    }

    // The commands without a key update a node that is installed: it keeps the one it has, and a Mac its port.
    const updates = { windows: (port) => windowsCommand({ port }), mac: () => macCommand({}) };

    window.PlexDbNode = { IMAGE, VERSION, PORT, updates, create, plexServers, serversFor, firstChoice, addressBeside, usesNode, useFor };
})();
