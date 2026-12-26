// Segmented control drawn over a <select>. The select stays the source of truth (ids, tests and the JS that sets
// .value keep working); its value setter is wrapped so a programmatic change moves the highlight too.
window.OverlaySegments = (() => {
    function sync(select) {
        const group = select._ovSeg;
        if (!group) return;
        group.querySelectorAll('[role="radio"]').forEach(button => {
            const on = button.dataset.value === select.value;
            button.classList.toggle('on', on);
            button.setAttribute('aria-checked', String(on));
            button.tabIndex = on ? 0 : -1;
            button.querySelector('.ov-def')?.toggleAttribute('hidden', button.dataset.value !== select.dataset.segDefault);
        });
    }

    function choose(select, value) {
        select.value = value;
        select.dispatchEvent(new Event('change', { bubbles: true }));
    }

    function build(select) {
        if (select._ovSeg) return;
        const group = document.createElement('div');
        group.className = 'seg ov-seg';
        group.setAttribute('role', 'radiogroup');
        const label = select.id && document.querySelector(`label[for="${select.id}"]`);
        group.setAttribute('aria-label', (label?.firstChild?.textContent || 'Choice').trim());
        for (const option of select.options) {
            const button = document.createElement('button');
            button.type = 'button';
            button.setAttribute('role', 'radio');
            button.dataset.value = option.value;
            const badge = document.createElement('span');
            badge.className = 'ov-def';
            badge.hidden = true;
            badge.textContent = 'default';
            // Option text can come from a server, so it goes in as text.
            button.append(option.textContent.replace(/ \(from Settings\)$/, ''), badge);
            button.addEventListener('click', () => choose(select, option.value));
            group.appendChild(button);
        }
        group.addEventListener('keydown', event => {
            const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
            if (!step) return;
            const buttons = Array.from(group.querySelectorAll('button'));
            const next = buttons[(buttons.indexOf(document.activeElement) + step + buttons.length) % buttons.length];
            event.preventDefault();
            next.focus();
            choose(select, next.dataset.value);
        });
        const nativeValue = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value');
        Object.defineProperty(select, 'value', {
            get() { return nativeValue.get.call(this); },
            set(value) { nativeValue.set.call(this, value); sync(this); },
        });
        select._ovSeg = group;
        select.after(group);
        sync(select);
    }

    function init(scope = document) {
        scope.querySelectorAll('select.ov-seg-select').forEach(build);
    }
    init();
    return { init, sync, build };
})();
