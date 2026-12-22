(function () {
    const button = document.getElementById('load-earlier-btn');
    const container = document.getElementById('messages-container');
    if (!button || !container) return;

    button.addEventListener('click', async function () {
        const url = button.dataset.url;
        if (!url) return;
        button.disabled = true;

        try {
            const response = await fetch(url, {
                headers: { 'X-Requested-With': 'XMLHttpRequest' },
            });
            if (!response.ok) throw new Error('history request failed');
            const data = await response.json();

            const previousHeight = container.scrollHeight;
            const anchor = container.querySelector('[data-message-id]');
            const messages = Array.isArray(data.messages) ? data.messages : [];

            messages.forEach(function(message) {
                if (!message) return;
                const messageId = message.id != null ? String(message.id) : '';
                if (messageId && window.deletedMessageIds &&
                        window.deletedMessageIds.has(messageId)) {
                    return;
                }
                if (messageId && container.querySelector(
                        '[data-message-id="' + messageId + '"]')) {
                    return;
                }
                const node = window.renderMessageNode
                    ? window.renderMessageNode(message)
                    : null;
                if (node) container.insertBefore(node, anchor);
            });
            container.scrollTop += container.scrollHeight - previousHeight;
            if (window.trimMessageWindow) window.trimMessageWindow(container);

            button.dataset.url = data.earlier_url || '';
            button.disabled = false;
            if (!data.has_earlier) {
                button.parentElement.hidden = true;
            }
        } catch (error) {
            button.disabled = false;
        }
    });
})();
