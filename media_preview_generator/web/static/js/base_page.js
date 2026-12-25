// Mobile navbar auto-close — when a user taps a real navigation link inside the offcanvas drawer, dismiss the
// drawer so the page navigation feels instant (otherwise the drawer would stay slid in over the destination page
// until they tapped X). Excludes dropdown toggles (which need to keep the drawer open to expand the accordion) and
// no-op anchors.
(function () {
    var offcanvasEl = document.getElementById('navbarNav');
    if (!offcanvasEl || !window.bootstrap || !window.bootstrap.Offcanvas) return;
    offcanvasEl.addEventListener('click', function (event) {
        var link = event.target.closest('a.nav-link, a.dropdown-item');
        if (!link) return;
        if (link.matches('[data-bs-toggle="dropdown"], [data-nav-menu-toggle]')) return;
        var href = link.getAttribute('href') || '';
        if (href === '' || href === '#') return;
        // Only dismiss on viewports below the navbar-expand-xl
        // breakpoint (1200px). At xl+ the offcanvas isn't really
        // an offcanvas — it renders inline as a regular navbar
        // and there's nothing to hide.
        if (window.innerWidth >= 1200) return;
        var instance = window.bootstrap.Offcanvas.getInstance(offcanvasEl)
            || new window.bootstrap.Offcanvas(offcanvasEl);
        instance.hide();
    });
})();

// Theme toggle: every [data-theme-toggle] button flips data-bs-theme on <html> and saves the choice, which the
// script in <head> applies before the next page paints.
(function () {
    var buttons = document.querySelectorAll('[data-theme-toggle]');
    function current() {
        return document.documentElement.getAttribute('data-bs-theme') || 'dark';
    }
    function sync() {
        var dark = current() === 'dark';
        var title = dark ? 'Switch to light theme' : 'Switch to dark theme';
        buttons.forEach(function (button) {
            button.querySelector('i').className = dark ? 'bi bi-moon-stars-fill' : 'bi bi-sun-fill';
            button.setAttribute('title', title);
            button.setAttribute('aria-pressed', dark ? 'true' : 'false');
            var label = button.querySelector('[data-theme-label]');
            if (label) label.textContent = title;
        });
    }

    sync();

    buttons.forEach(function (button) {
        button.addEventListener('click', function () {
            var next = current() === 'dark' ? 'light' : 'dark';
            document.documentElement.setAttribute('data-bs-theme', next);
            try { localStorage.setItem('theme', next); } catch (e) { /* best-effort */ }
            sync();
        });
    });
})();
