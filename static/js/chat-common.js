(function() {
    // Разбирает курсор вида `ISO-время|UUID` на составляющие. API присылает
    // микросекунды (2026-01-01T10:00:00.123456+00:00), а часть браузеров не
    // понимает больше трёх знаков после точки — лишние цифры отбрасываем.
    // Старый формат без `|id` тоже поддерживается.
    window.cursorParts = function(cursor) {
        if (!cursor) return { time: NaN, id: '' };
        const raw = String(cursor);
        const separator = raw.indexOf('|');
        const timestamp = separator === -1 ? raw : raw.slice(0, separator);
        const id = separator === -1 ? '' : raw.slice(separator + 1);
        const normalized = timestamp.replace(/(\.\d{3})\d+/, '$1');
        return { time: Date.parse(normalized), id: id };
    };

    window.cursorTime = function(cursor) {
        return window.cursorParts(cursor).time;
    };

    // Сравнивает курсоры: сначала по времени, затем по UUID (tie-breaker для
    // сообщений, созданных в одну микросекунду).
    window.compareCursor = function(left, right) {
        const a = window.cursorParts(left);
        const b = window.cursorParts(right);
        if (isNaN(a.time) || isNaN(b.time)) return NaN;
        if (a.time !== b.time) return a.time < b.time ? -1 : 1;
        if (a.id === b.id) return 0;
        return a.id < b.id ? -1 : 1;
    };

    // Вставляет только сообщения, которых ещё нет в DOM. Поллер и ответ на
    // отправку могут принести одно и то же сообщение — раньше из-за этого
    // появлялись дубликаты.
    window.appendUniqueMessages = function(container, html, position) {
        if (!container || !html) return false;
        const template = document.createElement('template');
        template.innerHTML = html.trim();
        const fragment = document.createDocumentFragment();
        let inserted = false;

        Array.from(template.content.children).forEach(function(node) {
            const messageId = node.dataset ? node.dataset.messageId : '';
            if (messageId && container.querySelector(
                    '[data-message-id="' + messageId + '"]')) {
                return;
            }
            fragment.appendChild(node);
            inserted = true;
        });

        if (!inserted) return false;
        if (position === 'afterbegin') {
            // Канал показывает посты от новых к старым, а API отдаёт их по
            // возрастанию времени. Вставляем по одному через prepend, чтобы
            // при нескольких новых постах самый свежий оказался сверху.
            Array.from(fragment.children).forEach(function(node) {
                container.prepend(node);
            });
        } else {
            container.appendChild(fragment);
        }
        return true;
    };

    window.advanceCursor = function(state, cursor) {
        if (!state || !cursor) return;
        // Сравниваем моменты времени и UUID, а не строки: шаблон отдаёт курсор
        // в часовом поясе пользователя, а API — в UTC.
        const comparison = state.cursor
            ? window.compareCursor(cursor, state.cursor)
            : 1;
        if (isNaN(comparison)) return;
        if (comparison >= 0) {
            state.cursor = cursor;
        }
    };

    // Курсор последнего сообщения в DOM. Шаблоны отдают `дата|id`, но для
    // старых фрагментов без id подставляем data-message-id.
    window.latestCursor = function() {
        let max = null;
        document.querySelectorAll('[data-message-id]').forEach(function(el) {
            const raw = el.dataset.cursor;
            if (!raw) return;
            const cursor = raw.indexOf('|') === -1 && el.dataset.messageId
                ? raw + '|' + el.dataset.messageId
                : raw;
            if (max === null || window.compareCursor(cursor, max) >= 0) {
                max = cursor;
            }
        });
        return max;
    };
})();
