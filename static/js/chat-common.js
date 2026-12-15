(function() {
    // Разбирает ISO-курсор в миллисекунды. API присылает микросекунды
    // (2026-01-01T10:00:00.123456+00:00), а часть браузеров не понимает
    // больше трёх знаков после точки — лишние цифры отбрасываем.
    window.cursorTime = function(cursor) {
        if (!cursor) return NaN;
        const normalized = String(cursor).replace(/(\.\d{3})\d+/, '$1');
        return Date.parse(normalized);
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
        // Сравниваем моменты времени, а не строки: шаблон отдаёт курсор в
        // часовом поясе пользователя, а API — в UTC, поэтому лексикографическое
        // сравнение могло не сдвинуть курсор и опрос каждый раз заново отдавал
        // уже показанные сообщения.
        const next = window.cursorTime(cursor);
        if (isNaN(next)) return;
        const current = state.cursor ? window.cursorTime(state.cursor) : NaN;
        if (isNaN(current) || next >= current) {
            state.cursor = cursor;
        }
    };
})();
