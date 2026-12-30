// What the Nodes page's scripts share: the parts of a panel that writes a command to run on another machine
// (node_pairing.js, plex_db_node.js, node_update.js), and two facts about a node. Everything typed or sent is put on the
// page as text.

(function () {
    'use strict';

    // The app's image, which a worker node runs, and what the macOS installer is made of.
    const IMAGE = 'stevezzau/media_preview_generator';
    const MAC_FILES = '{install-worker.sh,uninstall-worker.sh,_common.sh,micromamba.pins,worker-env.lock}';
    const MAC_RAW = 'https://raw.githubusercontent.com/stevezau/media_preview_generator';
    // What the install commands call a node's container, by its role.
    const CONTAINERS = { worker: 'media-preview-node', plexDb: 'plex-marker-agent' };
    const NO_MAC = 'The Mac installer needs a released version or a published dev build. This app runs neither.';

    // In these the node didn't just answer as itself, so its version, cores, GPUs, load and files running are an old
    // answer (or another machine's).
    const OLD_FACTS = ['offline', 'connecting', 'disabled', 'key_refused', 'duplicate'];

    function answers(node) {
        return !OLD_FACTS.includes(node.state);
    }

    // The system's name as people say it, when its icon stands for it: a node reports "Windows", "Darwin" or "Linux".
    function systemName(node) {
        const os = String((node.platform || {}).os || '').toLowerCase();
        if (os.startsWith('win')) return 'Windows';
        return os === 'darwin' ? 'macOS' : '';
    }

    // The image of a worker node that matches this app's build.
    function workerImage({ version, released }) {
        return `${IMAGE}:${released ? version : 'dev'}`;
    }

    // One word of a POSIX shell command: quoted unless every character is plain to the shell.
    function shellWord(value) {
        const text = String(value);
        if (/^[A-Za-z0-9_@%+=:,./-]+$/.test(text)) return text;
        return `'${text.replace(/'/g, "'\\''")}'`;
    }

    // Whether an address or a host name only means the machine it is used on.
    function isLocal(address) {
        const host = (/^(?:[a-z]+:\/\/)?(\[[^\]]*\]|[^/:?#]*)/i.exec(address) || [])[1] || '';
        const name = host.toLowerCase();
        return name === 'localhost' || name.endsWith('.localhost') || name.startsWith('127.') || name === '[::1]' || name === '0.0.0.0';
    }

    function element(tag, className, text) {
        const el = document.createElement(tag);
        if (className) el.className = className;
        if (text !== undefined) el.textContent = text;
        return el;
    }

    // A labelled text field with a line under it. id: the input's own.
    function field(id, label, hint, attrs, onInput) {
        const wrap = element('div', 'sm-fld');
        const lab = element('label', 'sm-lab', label);
        lab.htmlFor = id;
        const input = element('input', 'form-control');
        Object.assign(input, { type: 'text', id, autocomplete: 'off', spellcheck: false }, attrs);
        const note = element('div', 'sm-hint', hint);
        note.id = `${id}-hint`;
        input.setAttribute('aria-describedby', note.id);
        input.addEventListener('input', onInput);
        wrap.append(lab, input, note);
        return { wrap, input, note };
    }

    // One choice of several. labels: {value: text}; first: the one picked at the start, "" for none. chosen() is the
    // value picked or "", focus() puts the cursor on it.
    function kindPicker(id, title, labels, first, onChange) {
        const wrap = element('div', 'sm-fld');
        const lab = element('span', 'sm-lab', title);
        lab.id = `${id}-kindlab`;
        const group = element('div', 'np-kind');
        group.setAttribute('role', 'radiogroup');
        group.setAttribute('aria-labelledby', lab.id);
        Object.entries(labels).forEach(([value, text]) => {
            const input = element('input', 'btn-check');
            Object.assign(input, { type: 'radio', name: `${id}-kind`, id: `${id}-kind-${value}`, value, checked: value === first });
            const label = element('label', 'btn btn-outline-secondary', text);
            label.htmlFor = input.id;
            input.addEventListener('change', onChange);
            group.append(input, label);
        });
        wrap.append(lab, group);
        const picked = () => group.querySelector('input:checked');
        return {
            wrap,
            chosen: () => (picked() ? picked().value : ''),
            focus: () => (picked() || group.querySelector('input')).focus(),
        };
    }

    // The command with its Copy button. show("") hides it.
    function commandBox() {
        const box = element('div', 'np-cmd');
        const head = element('div', 'np-cmd-head');
        const label = element('span');
        const copy = element('button', 'btn btn-sm btn-primary', 'Copy');
        copy.type = 'button';
        const text = element('pre', 'np-cmd-text');
        text.tabIndex = 0;
        text.setAttribute('aria-label', 'Command');
        copy.addEventListener('click', () => copyToClipboard(text.textContent, 'The command is on your clipboard.'));
        head.append(label, copy);
        box.append(head, text);
        return {
            box,
            show(command, title) {
                box.classList.toggle('d-none', !command);
                label.textContent = title;
                // Left alone when nothing changed, so a selection in it stays.
                if (text.textContent !== command) text.textContent = command;
            },
        };
    }

    // A dev build has no tag: its installer and its files come from the commit it was built from. The steps are chained,
    // so a download that fails never runs an older installer left in the folder. Without an app address and a code it
    // updates a node that is already set up. "" for a build nobody can download.
    function macCommand(v) {
        if (!v.released && !v.commit) return '';
        const option = (flag, value) => (value ? ` ${flag} ${shellWord(value)}` : '');
        const commit = v.released ? '' : option('--commit', v.commit);
        const ref = encodeURIComponent(v.released ? v.version : v.commit);
        const options = option('--app', v.app) + option('--code', v.code) + option('--name', v.name);
        return [
            'mkdir -p ~/mpg-node && cd ~/mpg-node &&',
            `  curl -fsSLO --fail-early "${MAC_RAW}/${ref}/nodes/macos/${MAC_FILES}" &&`,
            '  chmod +x *.sh &&',
            `  ./install-worker.sh --version ${shellWord(v.version)}${commit}${options}`,
        ].join('\n');
    }

    // A status with a spinner or an icon, in host. tone: "", "ok" or "bad"; icon: "spin" or a Bootstrap icon's class.
    // Rebuilt only when it says something new: a screen reader reads a status each time it changes. say('') empties it.
    function statusLine(host) {
        let shown = '';
        return function say(tone, icon, title, detail = []) {
            const key = JSON.stringify([tone, icon, title, detail]);
            if (key === shown) return;
            shown = key;
            host.replaceChildren();
            if (!title) return;
            const line = element('div', `np-state ${tone}`);
            const mark = element('i', icon === 'spin' ? 'sm-spin' : `bi ${icon}`);
            mark.setAttribute('aria-hidden', 'true');
            const words = element('div', 'np-words');
            words.append(element('div', 'np-title', title));
            detail.filter(Boolean).forEach((part) => words.append(element('div', 'sm-hint', part)));
            line.append(mark, words);
            host.append(line);
        };
    }

    window.NodeCommand = {
        CONTAINERS, NO_MAC, answers, systemName, workerImage, shellWord, isLocal, element, field, kindPicker, commandBox, macCommand, statusLine,
    };
})();
