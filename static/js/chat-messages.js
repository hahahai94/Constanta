/* Общая логика переписки: эмодзи, вложения, ответы, удаление, отправка,
 * прокрутка и polling для личного и группового чата. Отличающиеся части
 * (URL управления группой, превью чата) передаются через настройки.
 */
(function() {
    const emojiList = [
        '😀','😃','😄','😁','😆','😅','🤣','😂','🙂','😉','😊','🥰','😍','🤩','😘','😗',
        '😋','😛','😜','😝','🤑','🤗','🤭','🤐','🤨','😐','😑','😶','😏','😒','🙄','😬',
        '😌','😔','😪','🤤','😴','😷','🤒','🤕','🤢','🤮','🤧','🥵','🥶','🥴','😵','🤯',
        '🤠','🥳','🥸','😎','🤓','🧐','😕','😟','🙁','😮','😲','😳','🥺','😢','😭','😱',
        '😤','😡','🤬','👻','💀','☠️','👽','🤖','🎃','🙈','🙉','🙊','💫','💨','💣',
        '👋','🤚','🖐️','✋','🖖','👌','🤌','🤏','✌️','🤞','🤟','🤘','🤙','👈','👉','👆',
        '🖕','👇','☝️','👍','👎','✊','👊','🤛','🤜','👏','🙌','👐','🤲','🤝','🙏',
        '💪','🦵','🦶','👂','🦻','👃','🧠','🦷','👀','👅','👄',
        '❤️','🧡','💛','💚','💙','💜','🖤','🤍','🤎','💔','🔥','⭐','✨','💥','💯','💢',
        '💬','💭','💤','🎉','🎊','🎈','🎁','🎀','🎯','🎲','🎭',
        '💻','📱','📞','📟','📠','🔋','💡','🔦','📖','📕','📗','📘','📙','📚','📰',
        '💰','💴','💵','💶','💷','💸','📧','📨','📩','📥','📦',
        '✅','❌','❓','❔','❕','❗','➕','➖','➗','♠️','♥️','♦️','♣️',
        '🔇','🔈','🔉','🔊','📢','📣','🔔','🎵','🎶','🎼','🎤','🎧','🎷','🎸','🎹','🎺',
        '⚽','⚾','🏀','🏐','🎾','🎳','🏓','🏸','🥊','🥋','🎿','🏂',
        '🏋️','🤼','🤸','🏄','🏊','🤽','🚣','🚵','🚴',
        '☀️','🌞','⭐','🌟','🌙','☁️','⛅','🌈','⚡','💧','❄️','🌊','🔥','🌪️',
        '🍏','🍎','🍐','🍊','🍋','🍌','🍉','🍇','🍓','🍈','🍒','🍑','🥭','🍍',
        '🍅','🍆','🥑','🥦','🥒','🌽','🥕','🍞','🥖','🧀','🥚','🍳','🥓','🍗','🍖',
        '🌭','🍔','🍟','🍕','🌮','🌯','🥗','🍝','🍜','🍲','🍛','🍣','🍱','🍤',
        '🍦','🍰','🎂','🍭','🍬','🍫','🍿','🍩','🍪','☕','🍵','🧃','🥤','🍺','🍻','🥂',
        '🍷','🥃','🍸','🍹','🍾','🥄','🔪',
        '🌍','🌎','🌏','🏔️','🏖️','🏜️','🏝️','🏞️','🏟️','🏛️','🏠','🏡','🏢','🏣',
        '🏥','🏦','🏨','🏩','🏪','🏫','🏬','🏭','🏯','🏰','🗼','🗽','⛪','🕌','🕍',
        '🌁','🌃','🏙️','🌄','🌅','🌆','🌇','🌉','🎠','🎡','🎢',
        '🚂','🚃','🚄','🚅','🚆','🚇','🚈','🚉','🚊','🚌','🚍','🚎','🚐','🚑','🚒',
        '🚓','🚔','🚕','🚖','🚗','🚘','🚙','🚚','🚛','🚜','🚲','🛴','🛹',
        '🚨','🚥','🚦','🛑','🚧','⚓','⛵','🚤','🚢','✈️','🚁','🚀','🛸',
        '🏁','🚩','🎌'
    ];

    function getCSRFToken() {
        const meta = document.querySelector('meta[name="csrf-token"]');
        if (meta && meta.content) return meta.content;
        const input = document.querySelector('[name=csrfmiddlewaretoken]');
        return input ? input.value : '';
    }

    window.chatGetCSRFToken = getCSRFToken;

    window.initChatMessages = function(options) {
        const config = options || {};
        const container = document.getElementById('messages-container');
        const messageInput = document.getElementById('message-input');
        const emojiPicker = document.getElementById('emoji-picker');
        const emojiBtn = document.getElementById('emoji-btn');
        const fileUpload = document.getElementById('file-upload');
        const fileTagContainer = document.getElementById('file-tag-container');
        const chatForm = document.getElementById('chat-form');
        const sendBtn = document.getElementById('send-btn');
        const replyToId = document.getElementById('reply-to-id');
        const replyAuthor = document.getElementById('reply-author');
        const replyText = document.getElementById('reply-text');
        const replyPanel = document.getElementById('reply-panel');
        const headerStatus = document.getElementById('chat-header-status');
        const defaultHeaderHtml = headerStatus ? headerStatus.innerHTML : '';
        const headerStatusHasDot = !!(
            headerStatus && headerStatus.querySelector('.status-dot'));
        const currentUserId = container && container.dataset.currentUserId
            ? Number(container.dataset.currentUserId)
            : null;
        let realtimeSocket = null;

        // ===== ЭМОДЗИ =====
        if (emojiPicker && emojiBtn && messageInput) {
            emojiPicker.innerHTML = emojiList.map(function(emoji) {
                return '<button type="button" class="emoji-btn" data-emoji="' +
                    emoji + '">' + emoji + '</button>';
            }).join('');

            emojiBtn.addEventListener('click', function(e) {
                e.stopPropagation();
                emojiPicker.classList.toggle('active');
            });

            emojiPicker.addEventListener('click', function(e) {
                if (!e.target.classList.contains('emoji-btn')) return;
                const emoji = e.target.dataset.emoji;
                const start = messageInput.selectionStart;
                const text = messageInput.value;
                messageInput.value = text.substring(0, start) + emoji +
                    text.substring(messageInput.selectionEnd);
                messageInput.focus();
                messageInput.selectionStart = messageInput.selectionEnd = start + emoji.length;
                emojiPicker.classList.remove('active');
            });

            document.addEventListener('click', function(e) {
                if (!emojiPicker.contains(e.target) && e.target.id !== 'emoji-btn') {
                    emojiPicker.classList.remove('active');
                }
            });
        }

        // ===== ФАЙЛЫ =====
        if (fileUpload && fileTagContainer) {
            fileUpload.addEventListener('change', function() {
                fileTagContainer.innerHTML = '';
                if (this.files.length === 0) return;

                const file = this.files[0];
                const sizeKB = (file.size / 1024).toFixed(1);
                const tag = document.createElement('div');
                tag.className = 'file-tag mb-2';
                // Имя файла подставляется через textContent: в шаблонной строке с
                // innerHTML оно исполнялось бы как разметка.
                const nameSpan = document.createElement('span');
                nameSpan.style.margin = '0 5px';
                nameSpan.textContent = file.name;
                const sizeSpan = document.createElement('small');
                sizeSpan.textContent = `(${sizeKB} КБ)`;
                const removeBtn = document.createElement('button');
                removeBtn.type = 'button';
                removeBtn.textContent = '×';
                removeBtn.addEventListener('click', function() {
                    tag.remove();
                    fileUpload.value = '';
                });
                const clipIcon = document.createElement('i');
                clipIcon.className = 'fa-solid fa-paperclip me-1';
                tag.append(clipIcon, nameSpan, ' ', sizeSpan, ' ', removeBtn);
                fileTagContainer.appendChild(tag);
            });
        }

        // ===== ОТВЕТЫ =====
        window.startReply = function(msgId, author, text) {
            if (replyToId) replyToId.value = msgId;
            if (replyAuthor) replyAuthor.textContent = author + ':';
            if (replyText) {
                const preview = text || '';
                replyText.textContent = preview.length > 60
                    ? preview.substring(0, 60) + '...'
                    : preview;
            }
            if (replyPanel) replyPanel.classList.add('active');
            if (messageInput) messageInput.focus();
        };

        window.cancelReply = function() {
            if (replyToId) replyToId.value = '';
            if (replyPanel) replyPanel.classList.remove('active');
            if (messageInput) messageInput.focus();
        };

        window.scrollToMessage = function(msgId) {
            const element = document.querySelector(`[data-message-id="${msgId}"]`);
            if (!element) return;
            const bubble = element.querySelector('.message-bubble') || element;
            element.scrollIntoView({ behavior: 'smooth', block: 'center' });
            bubble.classList.remove('message-flash');
            void bubble.offsetWidth;
            bubble.classList.add('message-flash');
            setTimeout(function() { bubble.classList.remove('message-flash'); }, 2100);
        };

        if (container) {
            // Кнопки ответа обрабатываются делегированием, а значения берутся из
            // data-атрибутов, а не подставляются в JS-код. Поэтому имя пользователя
            // не может влиять на исполняемый сценарий.
            container.addEventListener('click', function(e) {
                const btn = e.target.closest('.reply-btn');
                if (!btn) return;
                window.startReply(
                    btn.dataset.replyId,
                    btn.dataset.replyAuthor,
                    btn.dataset.replyText || ''
                );
            });

            // Удаление своего сообщения: мягкое удаление на сервере,
            // из разметки убираем после успешного ответа.
            container.addEventListener('click', function(e) {
                const btn = e.target.closest('.delete-btn');
                if (!btn) return;
                if (!window.confirm('Удалить сообщение?')) return;
                fetch('/api/message/' + btn.dataset.deleteId + '/delete/', {
                    method: 'POST',
                    headers: {
                        'X-CSRFToken': getCSRFToken(),
                        'X-Requested-With': 'XMLHttpRequest'
                    }
                }).then(function(response) {
                    if (!response.ok) return;
                    const message = btn.closest('[data-message-id]');
                    if (message) message.remove();
                }).catch(function() {});
            });
        }

        window.scrollToBottom = function() {
            if (container) container.scrollTop = container.scrollHeight;
        };

        // ===== СТАТУС «ПЕЧАТАЕТ» В ШАПКЕ =====
        // Как в Telegram: пока собеседник печатает, строка статуса под именем
        // (в группе — строка с числом участников) показывает «печатает…»,
        // а затем возвращается к обычному состоянию. События typing не
        // сохраняются в БД: это эфемерный сигнал, который живёт только пока
        // открыт WebSocket. При отключении сокета статус гаснет, а сообщения
        // продолжает доставлять HTTP-polling.
        const typingUsers = new Map();
        let lastTypingSentAt = 0;
        let typingStopPending = false;

        function renderTypingStatus() {
            if (!headerStatus) return;
            const names = [];
            typingUsers.forEach(function(entry) {
                if (entry.name) names.push(entry.name);
            });
            if (!names.length) {
                headerStatus.innerHTML = defaultHeaderHtml;
                headerStatus.classList.remove('typing');
                return;
            }
            let text;
            const showName = config.typingShowName === true;
            if (!showName) {
                text = names.length === 1 ? 'печатает…' : 'печатают…';
            } else if (names.length === 1) {
                text = names[0] + ' печатает…';
            } else if (names.length === 2) {
                text = names[0] + ' и ' + names[1] + ' печатают…';
            } else {
                text = names.slice(0, 2).join(', ') + ' и ещё ' +
                    (names.length - 2) + ' печатают…';
            }
            headerStatus.textContent = '';
            if (headerStatusHasDot) {
                const dot = document.createElement('span');
                dot.className = 'status-dot online';
                headerStatus.appendChild(dot);
            }
            const label = document.createElement('small');
            label.className = headerStatusHasDot
                ? 'text-success'
                : 'text-muted';
            label.textContent = text;
            headerStatus.appendChild(label);
            headerStatus.classList.add('typing');
        }

        function clearTypingUser(userId) {
            const entry = typingUsers.get(userId);
            if (!entry) return;
            if (entry.timer) clearTimeout(entry.timer);
            typingUsers.delete(userId);
            renderTypingStatus();
        }

        function clearAllTyping() {
            typingUsers.forEach(function(entry) {
                if (entry.timer) clearTimeout(entry.timer);
            });
            typingUsers.clear();
            renderTypingStatus();
        }

        function handleTyping(payload) {
            if (!payload || payload.type !== 'typing') return;
            const userId = Number(payload.user_id);
            if (!userId || userId === currentUserId) return;
            if (payload.active === false) {
                clearTypingUser(userId);
                return;
            }
            const name = payload.display_name || 'Пользователь';
            const existing = typingUsers.get(userId);
            if (existing && existing.timer) clearTimeout(existing.timer);
            const timer = setTimeout(function() {
                typingUsers.delete(userId);
                renderTypingStatus();
            }, 3000);
            typingUsers.set(userId, { name: name, timer: timer });
            renderTypingStatus();
        }

        function sendTyping(active) {
            if (!realtimeSocket ||
                    typeof realtimeSocket.send !== 'function') {
                return false;
            }
            const sent = realtimeSocket.send({
                type: 'typing',
                active: !!active
            });
            if (sent) typingStopPending = !active;
            return sent;
        }

        if (messageInput && config.typingEnabled !== false) {
            messageInput.addEventListener('input', function() {
                const hasText = messageInput.value.trim().length > 0;
                if (!hasText) {
                    if (typingStopPending) sendTyping(false);
                    return;
                }
                const now = Date.now();
                if (now - lastTypingSentAt < 1200) return;
                if (sendTyping(true)) lastTypingSentAt = now;
            });
        }

        function removeEmptyState() {
            if (!container) return;
            container.querySelectorAll('.empty-state, .h-100.text-muted, .text-muted.py-5')
                .forEach(function(empty) {
                    if (empty.parentElement === container) {
                        empty.remove();
                    } else if (empty.parentElement &&
                            empty.parentElement.parentElement === container &&
                            !empty.parentElement.querySelector('[data-message-id]')) {
                        empty.parentElement.remove();
                    } else {
                        empty.remove();
                    }
                });
        }

        // ===== ОТПРАВКА =====
        if (chatForm) {
            chatForm.addEventListener('submit', function(e) {
                e.preventDefault();
                const formData = new FormData(this);
                const textContent = messageInput ? messageInput.value.trim() : '';
                const hasFile = fileUpload && fileUpload.files.length > 0;

                if (!textContent && !hasFile) {
                    if (messageInput) {
                        messageInput.placeholder = 'Введите текст или прикрепите файл';
                        setTimeout(function() {
                            messageInput.placeholder = 'Написать сообщение...';
                        }, 2000);
                    }
                    return;
                }

                formData.set('content', textContent);
                removeEmptyState();

                // Показываем «отправляется...» сразу.
                const sendingDiv = document.createElement('div');
                sendingDiv.className = 'd-flex justify-content-end mb-3';
                const bubble = document.createElement('div');
                bubble.className = 'message-bubble message-own sending';
                bubble.textContent = textContent || 'Файл';
                sendingDiv.appendChild(bubble);
                if (container) {
                    container.appendChild(sendingDiv);
                    window.scrollToBottom();
                }

                if (sendBtn) {
                    sendBtn.disabled = true;
                    sendBtn.innerHTML = '<i class="fa-solid fa-hourglass-half"></i>';
                }

                fetch(this.action, { method: 'POST', body: formData })
                    .then(function(r) { return r.json(); })
                    .then(function(data) {
                        sendingDiv.remove();
                        if (data.status !== 'ok' || !data.html) {
                            alert('Ошибка: ' + (data.message || data.error || 'Неизвестная'));
                            return;
                        }
                        if (window.appendUniqueMessages) {
                            window.appendUniqueMessages(container, data.html);
                        } else if (container) {
                            container.insertAdjacentHTML('beforeend', data.html);
                        }
                        const state = config.pollStateName
                            ? window[config.pollStateName]
                            : null;
                        if (state && window.advanceCursor) {
                            window.advanceCursor(state, data.cursor);
                        }
                        window.scrollToBottom();
                        if (typeof config.onServerData === 'function') {
                            config.onServerData(data);
                        }
                        if (messageInput) messageInput.value = '';
                        if (fileUpload) fileUpload.value = '';
                        if (fileTagContainer) fileTagContainer.innerHTML = '';
                        window.cancelReply();
                        if (typingStopPending) sendTyping(false);
                    })
                    .catch(function(err) {
                        sendingDiv.remove();
                        console.error('Error:', err);
                        alert('Ошибка соединения');
                    })
                    .finally(function() {
                        if (sendBtn) {
                            sendBtn.disabled = false;
                            sendBtn.innerHTML = '<i class="fa-solid fa-paper-plane"></i>';
                        }
                    });
            });
        }

        // ===== ПРОКРУТКА К ПОСЛЕДНЕМУ СООБЩЕНИЮ =====
        // Переписка отдаётся целиком, поэтому к последнему сообщению нужно вернуться
        // и после загрузки страницы, и после того, как догрузятся картинки: без этого
        // высота контейнера меняется уже после прокрутки.
        if (container) {
            container.querySelectorAll('img').forEach(function(image) {
                if (!image.complete) {
                    image.addEventListener('load', window.scrollToBottom, { once: true });
                }
            });
            window.addEventListener('load', window.scrollToBottom);
        }

        // ===== ПОЛЛЕР И WEBSOCKET =====
        // window.latestCursor определён в chat-common.js (сравнение по времени и UUID).
        const stateName = config.pollStateName;
        const pollState = config.pollState;
        if (stateName && pollState) {
            window[stateName] = pollState;
            let isPolling = false;
            let pendingForcedPoll = false;
            let realtimeConnected = false;

            function handleRealtimeMessage(payload) {
                if (!payload) return;
                if (payload.type === 'typing') {
                    handleTyping(payload);
                    return;
                }
                if (payload.type === 'message.created') {
                    if (payload.sender_id != null) {
                        clearTypingUser(Number(payload.sender_id));
                    }
                    const wasAtBottom = container
                        ? container.scrollHeight - container.scrollTop <=
                            container.clientHeight + 50
                        : false;
                    let inserted = false;
                    if (container && payload.html) {
                        removeEmptyState();
                        inserted = window.appendUniqueMessages
                            ? window.appendUniqueMessages(container, payload.html)
                            : (container.insertAdjacentHTML('beforeend', payload.html), true);
                    }
                    if (window.advanceCursor && payload.cursor) {
                        window.advanceCursor(pollState, payload.cursor);
                    }
                    if (inserted && wasAtBottom) window.scrollToBottom();
                    if (typeof config.onServerData === 'function') {
                        config.onServerData({
                            ...payload,
                            count: inserted ? 1 : 0
                        });
                    }
                } else if (payload.type === 'message.deleted') {
                    if (!container || !payload.message_id) return;
                    const node = container.querySelector(
                        '[data-message-id="' + payload.message_id + '"]');
                    if (node) node.remove();
                }
            }

            window.doPoll = function(force) {
                if (isPolling) {
                    if (force) pendingForcedPoll = true;
                    return;
                }
                if (document.hidden || !pollState.param) return;
                if (realtimeConnected && !force) return;
                isPolling = true;
                const url = '/api/poll/?' +
                    (pollState.cursor
                        ? 'after=' + encodeURIComponent(pollState.cursor) + '&'
                        : '') +
                    pollState.param;
                fetch(url, { headers: { 'X-Requested-With': 'XMLHttpRequest' } })
                    .then(function(r) { return r.ok ? r.json() : null; })
                    .then(function(data) {
                        if (!data || data.count === 0) return;
                        const wasAtBottom = container
                            ? container.scrollHeight - container.scrollTop <=
                                container.clientHeight + 50
                            : false;
                        let inserted = false;
                        if (container && data.html) {
                            removeEmptyState();
                            inserted = window.appendUniqueMessages
                                ? window.appendUniqueMessages(container, data.html)
                                : (container.insertAdjacentHTML('beforeend', data.html), true);
                        }
                        if (window.advanceCursor) {
                            window.advanceCursor(pollState, data.cursor);
                        }
                        if (inserted && wasAtBottom) window.scrollToBottom();
                        if (typeof config.onServerData === 'function') {
                            config.onServerData(data);
                        }
                    })
                    .catch(function() {})
                    .finally(function() {
                        isPolling = false;
                        if (pendingForcedPoll) {
                            pendingForcedPoll = false;
                            window.doPoll(true);
                        }
                    });
            };

            window.autoRefreshInterval = setInterval(window.doPoll, 1000);
            document.addEventListener('visibilitychange', function() {
                if (!document.hidden) window.doPoll();
            });

            if (typeof window.createChatSocket === 'function' && config.wsPath) {
                realtimeSocket = window.createChatSocket({
                    path: config.wsPath,
                    onOpen: function() {
                        realtimeConnected = true;
                        // Догоняем сообщения, которые могли прийти между
                        // загрузкой страницы и открытием сокета.
                        window.doPoll(true);
                    },
                    onClose: function() {
                        realtimeConnected = false;
                        typingStopPending = false;
                        clearAllTyping();
                        if (!document.hidden) window.doPoll();
                    },
                    onMessage: handleRealtimeMessage
                });
            }

            if (config.pollImmediately) window.doPoll();
        }

        window.scrollToBottom();
    };
})();
