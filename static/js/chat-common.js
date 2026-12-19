(function() {
    window.deletedMessageIds = window.deletedMessageIds || new Set();

    window.rememberDeletedMessage = function(id) {
        if (!id) return;
        const key = String(id);
        window.deletedMessageIds.add(key);
        document.querySelectorAll('[data-message-id="' + key + '"]').forEach(function(node) {
            node.remove();
        });
    };

    // Микросекунды с эпохи без Date.parse: браузер обрезает дробную часть
    // до миллисекунд и путает порядок сообщений внутри одной миллисекунды.
    function instantMicros(timestamp) {
        const match = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$/.exec(timestamp);
        if (!match) return NaN;
        const frac = (match[7] || '').padEnd(6, '0').slice(0, 6);
        const microsOfSecond = parseInt(frac, 10) || 0;
        let offsetMinutes = 0;
        const zone = match[8] || 'Z';
        if (zone !== 'Z') {
            const sign = zone[0] === '-' ? -1 : 1;
            const digits = zone.slice(1).replace(':', '');
            const zh = parseInt(digits.slice(0, 2), 10) || 0;
            const zm = parseInt(digits.slice(2, 4), 10) || 0;
            offsetMinutes = sign * (zh * 60 + zm);
        }
        const utcMs = Date.UTC(
            +match[1], +match[2] - 1, +match[3],
            +match[4], +match[5] - offsetMinutes, +match[6]
        );
        if (isNaN(utcMs)) return NaN;
        return utcMs * 1000 + microsOfSecond;
    }

    // Разбирает курсор вида `ISO-время|UUID`. Старый формат без `|id` тоже
    // поддерживается. Сравнение идёт по полным микросекундам, затем по UUID.
    window.cursorParts = function(cursor) {
        if (!cursor) return { time: NaN, id: '' };
        const raw = String(cursor);
        const separator = raw.indexOf('|');
        const timestamp = separator === -1 ? raw : raw.slice(0, separator);
        const id = separator === -1 ? '' : raw.slice(separator + 1);
        return { time: instantMicros(timestamp), id: id };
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
        if (!a.id || !b.id) return a.id ? 1 : (b.id ? -1 : 0);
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
            if (messageId && window.deletedMessageIds &&
                    window.deletedMessageIds.has(String(messageId))) {
                return;
            }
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
