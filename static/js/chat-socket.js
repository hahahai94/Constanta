/* WebSocket-соединение чата с автоматическим переподключением.
 *
 * Если WebSocket недоступен или соединение оборвалось, страница продолжает
 * работать через HTTP-polling: chat-messages.js и channel.js сами включают
 * резервный опрос, когда сокет не подключён.
 */
(function() {
    'use strict';

    function buildChatWebSocketUrl(path) {
        if (!path) return '';
        if (/^wss?:\/\//i.test(path)) return path;
        const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        return scheme + '//' + window.location.host + path;
    }

    window.buildChatWebSocketUrl = buildChatWebSocketUrl;

    window.createChatSocket = function(options) {
        const opts = options || {};
        const path = opts.path;
        const fallback = {
            isConnected: function() { return false; },
            send: function() { return false; },
            close: function() {}
        };
        if (!path || typeof window.WebSocket === 'undefined') {
            return fallback;
        }

        const url = buildChatWebSocketUrl(path);
        let socket = null;
        let stopped = false;
        let connected = false;
        let reconnectTimer = null;
        let pingTimer = null;
        let reconnectDelay = 1000;

        function clearReconnect() {
            if (reconnectTimer) {
                clearTimeout(reconnectTimer);
                reconnectTimer = null;
            }
        }

        function stopPing() {
            if (pingTimer) {
                clearInterval(pingTimer);
                pingTimer = null;
            }
        }

        function startPing() {
            stopPing();
            pingTimer = setInterval(function() {
                if (socket && socket.readyState === WebSocket.OPEN) {
                    try {
                        socket.send(JSON.stringify({ type: 'ping' }));
                    } catch (e) {}
                }
            }, 25000);
        }

        function scheduleReconnect() {
            if (stopped || reconnectTimer) return;
            const delay = reconnectDelay;
            reconnectDelay = Math.min(reconnectDelay * 2, 30000);
            reconnectTimer = setTimeout(function() {
                reconnectTimer = null;
                connect();
            }, delay);
        }

        function connect() {
            if (stopped) return;
            let nextSocket;
            try {
                nextSocket = new WebSocket(url);
            } catch (e) {
                scheduleReconnect();
                return;
            }
            socket = nextSocket;

            nextSocket.onopen = function() {
                if (socket !== nextSocket) return;
                connected = true;
                reconnectDelay = 1000;
                startPing();
                if (typeof opts.onOpen === 'function') opts.onOpen();
            };

            nextSocket.onmessage = function(event) {
                if (socket !== nextSocket) return;
                let data = null;
                try {
                    data = JSON.parse(event.data);
                } catch (e) {
                    return;
                }
                if (!data || data.type === 'pong') return;
                if (typeof opts.onMessage === 'function') opts.onMessage(data);
            };

            nextSocket.onerror = function() {
                // Браузер закроет сокет сам; переподключение запустит onclose.
                try {
                    nextSocket.close();
                } catch (e) {}
            };

            nextSocket.onclose = function(event) {
                if (socket !== nextSocket) return;
                socket = null;
                connected = false;
                stopPing();
                if (typeof opts.onClose === 'function') opts.onClose(event);
                if (!stopped) {
                    const code = event ? event.code : 0;
                    if (code === 4401 || code === 4403) {
                        // Нет авторизации/доступа: бесконечно стучаться незачем,
                        // оставляем HTTP-polling как резервный канал.
                        return;
                    }
                    scheduleReconnect();
                }
            };
        }

        function send(payload) {
            if (!socket || socket.readyState !== WebSocket.OPEN) return false;
            try {
                socket.send(JSON.stringify(payload));
                return true;
            } catch (e) {
                return false;
            }
        }

        function close() {
            stopped = true;
            connected = false;
            clearReconnect();
            stopPing();
            if (socket) {
                const oldSocket = socket;
                socket = null;
                try {
                    oldSocket.close();
                } catch (e) {}
            }
        }

        window.addEventListener('online', function() {
            if (!stopped && !connected && !socket) {
                clearReconnect();
                reconnectDelay = 1000;
                connect();
            }
        });
        window.addEventListener('pagehide', close);
        window.addEventListener('pageshow', function(event) {
            if (event.persisted) {
                stopped = false;
                reconnectDelay = 1000;
                connect();
            }
        });

        connect();
        return {
            isConnected: function() { return connected; },
            send: send,
            close: close
        };
    };
})();
