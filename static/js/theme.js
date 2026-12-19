/* Переключатель темы (светлая / тёмная).
 *
 * Подключается в <head> синхронно, чтобы применить сохранённую тему до
 * первой отрисовки и не мигать светлым фоном. Выбор хранится в localStorage
 * под ключом constanta-theme; если пользователь ещё не выбирал тему вручную,
 * используется системная (prefers-color-scheme).
 */
(function () {
    var STORAGE_KEY = 'constanta-theme';
    var root = document.documentElement;

    function readStored() {
        try {
            var value = window.localStorage.getItem(STORAGE_KEY);
            return value === 'dark' || value === 'light' ? value : null;
        } catch (e) {
            return null;
        }
    }

    function systemTheme() {
        if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {
            return 'dark';
        }
        return 'light';
    }

    function syncToggle(theme) {
        var next = theme === 'dark' ? 'светлую' : 'тёмную';
        var toggles = document.querySelectorAll('#theme-toggle, [data-theme-toggle]');
        toggles.forEach(function (toggle) {
            toggle.setAttribute('aria-label', 'Включить ' + next + ' тему');
            toggle.setAttribute('aria-pressed', theme === 'dark' ? 'true' : 'false');
            if (toggle.id === 'theme-toggle') {
                toggle.setAttribute('title', 'Включить ' + next + ' тему');
            }
        });
        document.querySelectorAll('[data-theme-label]').forEach(function (label) {
            label.textContent = theme === 'dark' ? 'Светлая тема' : 'Тёмная тема';
        });
    }

    function apply(theme, persist) {
        root.setAttribute('data-theme', theme);
        root.setAttribute('data-bs-theme', theme);

        var meta = document.querySelector('meta[name="theme-color"]');
        if (meta) {
            meta.setAttribute('content', theme === 'dark' ? '#090b12' : '#f2f4fa');
        }

        if (persist) {
            try {
                window.localStorage.setItem(STORAGE_KEY, theme);
            } catch (e) { /* приватный режим — просто не сохраняем */ }
        }

        syncToggle(theme);
    }

    apply(readStored() || systemTheme(), false);

    document.addEventListener('DOMContentLoaded', function () {
        syncToggle(root.getAttribute('data-theme') || 'light');

        document.querySelectorAll('#theme-toggle, [data-theme-toggle]').forEach(function (toggle) {
            toggle.addEventListener('click', function () {
                var current = root.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
                apply(current === 'dark' ? 'light' : 'dark', true);
            });
        });
    });

    // Если пользователь не делал ручной выбор — следим за системной темой.
    if (window.matchMedia) {
        var mq = window.matchMedia('(prefers-color-scheme: dark)');
        var onSystemChange = function (event) {
            if (!readStored()) {
                apply(event.matches ? 'dark' : 'light', false);
            }
        };
        if (mq.addEventListener) {
            mq.addEventListener('change', onSystemChange);
        } else if (mq.addListener) {
            mq.addListener(onSystemChange);
        }
    }
})();
