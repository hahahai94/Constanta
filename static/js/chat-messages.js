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

    function collectMessageIds(container) {
        const ids = new Set();
        if (!container) return ids;
        container.querySelectorAll('[data-message-id]').forEach(function(node) {
            ids.add(node.dataset.messageId);
        });
        return ids;
    }

    function hasNewOwnMessage(container, seenIds) {
        if (!container) return false;
        let found = false;
        container.querySelectorAll('[data-message-id]').forEach(function(node) {
            if (seenIds.has(node.dataset.messageId)) return;
            if (node.querySelector('.message-own') || node.classList.contains('message-own')) {
                found = true;
            }
        });
        return found;
    }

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
        const jumpBtn = document.getElementById('jump-to-bottom');
        const jumpCount = document.getElementById('jump-to-bottom-count');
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
                if (typeof window.autoGrowMessageInput === 'function') {
                    window.autoGrowMessageInput();
                }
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
                    if (window.rememberDeletedMessage) {
                        window.rememberDeletedMessage(btn.dataset.deleteId);
                    } else {
                        const message = btn.closest('[data-message-id]');
                        if (message) message.remove();
                    }
                }).catch(function() {});
            });
        }

        // ===== ПРОКРУТКА: «N новых ↓» =====
        // Если пользователь читает историю выше, новые сообщения не дёргают
        // экран вниз, а копятся в плавающей кнопке над полем ввода.
        let awayCount = 0;

        function isAtBottom() {
            if (!container) return true;
            return container.scrollHeight - container.scrollTop -
                container.clientHeight <= 60;
        }

        function updateJumpButton() {
            if (!jumpBtn) return;
            if (awayCount > 0) {
                if (jumpCount) {
                    jumpCount.textContent = awayCount > 99 ? '99+' : String(awayCount);
                }
                jumpBtn.classList.add('show');
            } else {
                jumpBtn.classList.remove('show');
            }
        }

        window.scrollToBottom = function() {
            if (!container) return;
            awayCount = 0;
            container.scrollTop = container.scrollHeight;
            updateJumpButton();
        };

        function insertMessagesCounting(html) {
            if (!container || !html) return 0;
            const before = container.querySelectorAll('[data-message-id]').length;
            if (window.appendUniqueMessages) {
                window.appendUniqueMessages(container, html);
            } else {
                container.insertAdjacentHTML('beforeend', html);
            }
            const after = container.querySelectorAll('[data-message-id]').length;
            return Math.max(0, after - before);
        }

        if (container) {
            container.addEventListener('scroll', function() {
                if (awayCount > 0 && isAtBottom()) {
                    awayCount = 0;
                    updateJumpButton();
                }
            }, { passive: true });
        }
        if (jumpBtn) {
            jumpBtn.addEventListener('click', function() {
                window.scrollToBottom();
            });
        }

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

        // ===== ПОЛЕ ВВОДА: автовысота и Enter =====
        function autoGrowInput() {
            if (!messageInput || messageInput.tagName !== 'TEXTAREA') return;
            const maxHeight = 140;
            messageInput.style.height = 'auto';
            messageInput.style.height = Math.min(messageInput.scrollHeight, maxHeight) + 'px';
            messageInput.style.overflowY = messageInput.scrollHeight > maxHeight
                ? 'auto'
                : 'hidden';
        }
        window.autoGrowMessageInput = autoGrowInput;

        if (messageInput) {
            messageInput.addEventListener('input', autoGrowInput);
            if (messageInput.tagName === 'TEXTAREA' && chatForm) {
                // Enter отправляет, Shift+Enter переносит строку.
                messageInput.addEventListener('keydown', function(e) {
                    if (e.key !== 'Enter' || e.shiftKey || e.isComposing) return;
                    e.preventDefault();
                    if (typeof chatForm.requestSubmit === 'function') {
                        chatForm.requestSubmit();
                    } else {
                        chatForm.dispatchEvent(new Event('submit', {
                            cancelable: true,
                            bubbles: true
                        }));
                    }
                });
            }
            autoGrowInput();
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
        let sending = false;
        let pendingClientKey = '';
        if (chatForm) {
            chatForm.addEventListener('submit', function(e) {
                e.preventDefault();
                if (sending) return;
                sending = true;
                let handedOff = false;
                try {
                    const formData = new FormData(this);
                    const textContent = messageInput ? messageInput.value.trim() : '';
                    const hasFile = fileUpload && fileUpload.files.length > 0;

                    if (!textContent && !hasFile) {
                        if (messageInput) {
                            messageInput.placeholder = 'Введите текст или прикрепите файл';
                            setTimeout(function() {
                                messageInput.placeholder = 'Сообщение…';
                            }, 2000);
                        }
                        return;
                    }

                    formData.set('content', textContent);
                    if (!pendingClientKey) {
                        pendingClientKey = window.newClientRequestKey
                            ? window.newClientRequestKey()
                            : String(Date.now());
                    }
                    formData.set('client_key', pendingClientKey);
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

                    const seenIds = collectMessageIds(container);
                    const action = this.action;

                    function clearComposer() {
                        pendingClientKey = '';
                        if (messageInput) messageInput.value = '';
                        autoGrowInput();
                        if (fileUpload) fileUpload.value = '';
                        if (fileTagContainer) fileTagContainer.innerHTML = '';
                        window.cancelReply();
                        if (typingStopPending) sendTyping(false);
                    }

                    function showAccepted(data) {
                        if (data.html) {
                            if (window.appendUniqueMessages) {
                                window.appendUniqueMessages(container, data.html);
                            } else if (container) {
                                container.insertAdjacentHTML('beforeend', data.html);
                            }
                        }
                        const state = config.pollStateName
                            ? window[config.pollStateName]
                            : null;
                        if (state && window.advanceCursor && data.cursor) {
                            window.advanceCursor(state, data.cursor);
                        }
                        window.scrollToBottom();
                        if (typeof config.onServerData === 'function') {
                            config.onServerData(data);
                        }
                        clearComposer();
                        if (!data.html && window.doPoll) window.doPoll(true);
                    }

                    function finishSend() {
                        sending = false;
                        if (sendBtn) {
                            sendBtn.disabled = false;
                            sendBtn.innerHTML = '<i class="fa-solid fa-paper-plane"></i>';
                        }
                    }

                    function postOnce() {
                        return fetch(action, { method: 'POST', body: formData })
                            .then(function(r) { return r.json(); });
                    }

                    handedOff = true;
                    postOnce()
                        .then(function(data) {
                            sendingDiv.remove();
                            if (data.status === 'ok' && data.message_id) {
                                showAccepted(data);
                                return;
                            }
                            pendingClientKey = '';
                            alert('Ошибка: ' + (data.message || data.error || 'Неизвестная'));
                        })
                        .catch(function(err) {
                            sendingDiv.remove();
                            console.error('Error:', err);
                            return postOnce().then(function(data) {
                                if (data.status === 'ok' && data.message_id) {
                                    showAccepted(data);
                                    return;
                                }
                                throw new Error('retry-failed');
                            }).catch(function() {
                                const recover = window.doPoll ? window.doPoll(true) : Promise.resolve();
                                return Promise.resolve(recover).then(function() {
                                    if (hasNewOwnMessage(container, seenIds)) {
                                        clearComposer();
                                        return;
                                    }
                                    alert('Ошибка соединения');
                                });
                            });
                        })
                        .finally(finishSend);
                } finally {
                    if (!handedOff) {
                        sending = false;
                        if (sendBtn) {
                            sendBtn.disabled = false;
                            sendBtn.innerHTML = '<i class="fa-solid fa-paper-plane"></i>';
                        }
                    }
                }
            });
        }

        // ===== ПРОКРУТКА К ПОСЛЕДНЕМУ СООБЩЕНИЮ =====
        // На экране только окно последних сообщений. К низу нужно вернуться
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
                    let added = 0;
                    if (container && payload.html) {
                        removeEmptyState();
                        added = insertMessagesCounting(payload.html);
                    }
                    if (window.advanceCursor && payload.cursor) {
                        window.advanceCursor(pollState, payload.cursor);
                    }
                    if (added > 0) {
                        if (wasAtBottom) {
                            window.scrollToBottom();
                        } else {
                            awayCount += added;
                            updateJumpButton();
                        }
                    }
                    if (typeof config.onServerData === 'function') {
                        config.onServerData({
                            ...payload,
                            count: added
                        });
                    }
                } else if (payload.type === 'message.deleted') {
                    if (window.rememberDeletedMessage) {
                        window.rememberDeletedMessage(payload.message_id);
                    } else if (container && payload.message_id) {
                        const node = container.querySelector(
                            '[data-message-id="' + payload.message_id + '"]');
                        if (node) node.remove();
                    }
                }
            }

            // Догон идёт полными пачками, пока хвост не кончится. За один
            // заход не больше CATCHUP_PAGES запросов и с паузой, чтобы вместе
            // с обычным опросом не упереться в api_poll 300/мин.
            const POLL_PAGE = 30;
            const CATCHUP_PAGES = 20;
            const CATCHUP_PAUSE_MS = 200;
            const CATCHUP_RETRY_MS = 2000;
            let catchupBudget = 0;
            let catchupRetryTimer = null;
            let catchupPauseTimer = null;

            function scheduleCatchup(delay) {
                if (catchupRetryTimer) return;
                catchupRetryTimer = setTimeout(function() {
                    catchupRetryTimer = null;
                    if (!document.hidden) window.doPoll(true);
                }, delay);
            }

            function requestPoll(force) {
                return new Promise(function(resolve) {
                    if (isPolling) {
                        if (force) pendingForcedPoll = true;
                        resolve(null);
                        return;
                    }
                    if (!pollState.param) {
                        resolve(null);
                        return;
                    }
                    if (document.hidden) {
                        if (force || catchupBudget > 0) pendingForcedPoll = true;
                        resolve(null);
                        return;
                    }
                    if (realtimeConnected && !force && catchupBudget <= 0) {
                        resolve(null);
                        return;
                    }
                    isPolling = true;
                    let payload = null;
                    const url = '/api/poll/?' +
                        (pollState.cursor
                            ? 'after=' + encodeURIComponent(pollState.cursor) + '&'
                            : '') +
                        pollState.param;
                    fetch(url, { headers: { 'X-Requested-With': 'XMLHttpRequest' } })
                        .then(function(r) {
                            if (r.status === 429) return { rateLimited: true };
                            if (!r.ok) return { failed: true };
                            return r.json();
                        })
                        .then(function(data) {
                            if (data && data.rateLimited) {
                                payload = data;
                                scheduleCatchup(CATCHUP_RETRY_MS);
                                return;
                            }
                            if (data && data.failed) {
                                pollFailures += 1;
                                return;
                            }
                            if (!data) {
                                pollFailures += 1;
                                return;
                            }
                            pollFailures = 0;
                            payload = data;
                            if (!data || data.count === 0) {
                                if (!pendingForcedPoll) catchupBudget = 0;
                                return;
                            }
                            const wasAtBottom = container
                                ? container.scrollHeight - container.scrollTop <=
                                    container.clientHeight + 50
                                : false;
                            let html = data.html;
                            if (window.filterHtmlAfterCursor) {
                                html = window.filterHtmlAfterCursor(html, pollState.cursor);
                            }
                            let added = 0;
                            if (container && html) {
                                removeEmptyState();
                                added = insertMessagesCounting(html);
                            }
                            if (window.advanceCursor) {
                                window.advanceCursor(pollState, data.cursor);
                            }
                            if (added > 0) {
                                if (wasAtBottom) {
                                    window.scrollToBottom();
                                } else {
                                    awayCount += added;
                                    updateJumpButton();
                                }
                            }
                            if (typeof config.onServerData === 'function') {
                                config.onServerData(data);
                            }
                            if (data.count === POLL_PAGE) {
                                if (catchupBudget > 0) catchupBudget -= 1;
                                if (catchupBudget > 0) {
                                    pendingForcedPoll = true;
                                } else {
                                    scheduleCatchup(CATCHUP_RETRY_MS);
                                }
                            } else if (!pendingForcedPoll) {
                                catchupBudget = 0;
                            }
                        })
                        .catch(function() { pollFailures += 1; })
                        .finally(function() {
                            isPolling = false;
                            if (pendingForcedPoll && !document.hidden) {
                                pendingForcedPoll = false;
                                if (catchupPauseTimer) clearTimeout(catchupPauseTimer);
                                catchupPauseTimer = setTimeout(function() {
                                    catchupPauseTimer = null;
                                    requestPoll(true).then(function() { resolve(payload); });
                                }, CATCHUP_PAUSE_MS);
                                return;
                            }
                            resolve(payload);
                        });
                });
            }

            window.doPoll = function(force) {
                if (force) {
                    catchupBudget = CATCHUP_PAGES;
                    if (!document.hidden) pendingForcedPoll = false;
                }
                return requestPoll(!!force);
            };

            // Опрос — только резерв: при живом WebSocket достаточно редкой
            // проверки, без него — чаще, а при ошибках сети интервал растёт,
            // чтобы не будить телефон и не упираться в лимит запросов.
            const POLL_SOCKET_MS = 5000;
            const POLL_FALLBACK_MS = 2000;
            const POLL_MAX_RETRY_MS = 30000;
            let pollFailures = 0;
            let pollTimer = null;

            function nextPollDelay() {
                const base = realtimeConnected ? POLL_SOCKET_MS : POLL_FALLBACK_MS;
                if (pollFailures <= 0) return base;
                return Math.min(base * Math.pow(2, Math.min(pollFailures, 4)), POLL_MAX_RETRY_MS);
            }

            function schedulePoll() {
                if (pollTimer) {
                    clearTimeout(pollTimer);
                    pollTimer = null;
                }
                if (document.hidden) return;
                pollTimer = setTimeout(function() {
                    pollTimer = null;
                    if (document.hidden) return;
                    window.doPoll(false).then(schedulePoll, schedulePoll);
                }, nextPollDelay());
            }

            window.autoRefreshInterval = null;
            schedulePoll();
            document.addEventListener('visibilitychange', function() {
                if (document.hidden) {
                    if (pollTimer) {
                        clearTimeout(pollTimer);
                        pollTimer = null;
                    }
                    return;
                }
                pollFailures = 0;
                window.doPoll(true);
                schedulePoll();
            });
            window.addEventListener('online', function() {
                pollFailures = 0;
                if (!document.hidden) window.doPoll(true);
            });

            if (typeof window.createChatSocket === 'function' && config.wsPath) {
                realtimeSocket = window.createChatSocket({
                    path: config.wsPath,
                    onOpen: function() {
                        realtimeConnected = true;
                        pollFailures = 0;
                        schedulePoll();
                        // Догоняем сообщения, которые могли прийти между
                        // загрузкой страницы и открытием сокета.
                        window.doPoll(true);
                    },
                    onClose: function() {
                        realtimeConnected = false;
                        typingStopPending = false;
                        clearAllTyping();
                        schedulePoll();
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
