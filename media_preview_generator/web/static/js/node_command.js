// The parts of a panel that writes a command to run on another machine: node_pairing.js (a worker node) and
// plex_db_node.js (a Plex database node) use them. Everything typed or sent is put on the page as text.

(function () {
    'use strict';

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

    // One choice of several. labels: {value: text}; chosen() is the value picked, focus() puts the cursor on it.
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
        return { wrap, chosen: () => picked().value, focus: () => picked().focus() };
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

    window.NodeCommand = { shellWord, isLocal, element, field, kindPicker, commandBox };
})();
