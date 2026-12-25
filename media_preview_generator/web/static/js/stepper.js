// Stepper widget: wraps a plain <input type="number" class="has-stepper"> on Settings and in the setup wizard
// with minus and plus buttons. The worker group editor and the Dashboard have steppers of their own, because they
// need per-device labels, a reason on the disabled button, or a save on each click.
//
//   window.MPGShared.attachStepper(input)           wraps one input
//   window.MPGShared.attachSteppersTo(container)    wraps every .has-stepper inside container
//
// A click sets input.value and dispatches `input` and `change`, so autosave and form collectors work unchanged.
// Setting input.value from code fires no event: call attachSteppersTo again afterwards to update the buttons.
(function () {
    'use strict';

    function _intOrDefault(s, fallback) {
        const n = parseInt(s, 10);
        return Number.isFinite(n) ? n : fallback;
    }

    function attachStepper(input) {
        if (!input) return;
        if (input.dataset.stepperAttached === '1') {
            input._refreshStepper();
            return;
        }
        input.dataset.stepperAttached = '1';

        const min = _intOrDefault(input.getAttribute('min'), -Infinity);
        const max = _intOrDefault(input.getAttribute('max'), Infinity);
        const step = _intOrDefault(input.getAttribute('step'), 1) || 1;

        // Wrap the input in an input-group. If it's already inside one
        // (e.g. labelled as "seconds"), wrap a level deeper so we don't
        // disturb the existing trailing addon.
        const parent = input.parentElement;
        const alreadyInGroup = parent && parent.classList.contains('input-group');
        const wrapper = document.createElement('div');
        wrapper.className = alreadyInGroup ? 'input-group input-group-sm flex-nowrap me-2' : 'input-group';
        if (alreadyInGroup) {
            // Insert wrapper before the input, then move just the input inside.
            parent.insertBefore(wrapper, input);
        } else {
            input.replaceWith(wrapper);
        }

        const minusBtn = document.createElement('button');
        minusBtn.type = 'button';
        minusBtn.className = 'btn btn-outline-secondary stepper-minus';
        minusBtn.title = 'Decrease';
        minusBtn.setAttribute('aria-label', 'Decrease');
        minusBtn.innerHTML = '<i class="bi bi-dash-lg"></i>';

        const plusBtn = document.createElement('button');
        plusBtn.type = 'button';
        plusBtn.className = 'btn btn-outline-secondary stepper-plus';
        plusBtn.title = 'Increase';
        plusBtn.setAttribute('aria-label', 'Increase');
        plusBtn.innerHTML = '<i class="bi bi-plus-lg"></i>';

        wrapper.appendChild(minusBtn);
        wrapper.appendChild(input);
        wrapper.appendChild(plusBtn);

        function _refreshDisabled() {
            const v = _intOrDefault(input.value, min);
            minusBtn.disabled = input.disabled || v <= min;
            plusBtn.disabled = input.disabled || v >= max;
        }

        // Pages load saved values by assigning input.value, which fires no event. Without this the buttons keep
        // the state of the old value and can stay greyed out.
        const native = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
        Object.defineProperty(input, 'value', {
            configurable: true,
            get: () => native.get.call(input),
            set: (v) => {
                native.set.call(input, v);
                _refreshDisabled();
            },
        });

        function _bump(direction) {
            if (input.disabled) return;
            const cur = _intOrDefault(input.value, 0);
            const next = Math.max(min, Math.min(max, cur + direction * step));
            if (next === cur) return;
            input.value = String(next);
            // The same events typing fires.
            input.dispatchEvent(new Event('input', { bubbles: true }));
            input.dispatchEvent(new Event('change', { bubbles: true }));
            _refreshDisabled();
        }

        input._refreshStepper = _refreshDisabled;

        minusBtn.addEventListener('click', () => _bump(-1));
        plusBtn.addEventListener('click', () => _bump(1));
        input.addEventListener('input', _refreshDisabled);
        input.addEventListener('change', _refreshDisabled);
        _refreshDisabled();
    }

    function attachSteppersTo(container) {
        const root = container || document;
        root.querySelectorAll('input.has-stepper').forEach(attachStepper);
    }

    window.MPGShared = window.MPGShared || {};
    window.MPGShared.attachStepper = attachStepper;
    window.MPGShared.attachSteppersTo = attachSteppersTo;
})();
