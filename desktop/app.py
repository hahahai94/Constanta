"""Окно десктоп-клиента Constanta на Tkinter.

Тонкая оболочка над ``desktop.controller.DesktopController``: вход,
список чатов, лента сообщений, отправка и периодический опрос.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from clients.sdk import ConstantaAPIError, ConstantaError, ConstantaTransportError
from desktop.controller import (
    BASE_URL_ENV,
    CONFIG_ENV,
    DEFAULT_BASE_URL,
    ConfigStore,
    DesktopController,
    DesktopError,
    SessionExpired,
    is_auth_error,
)

try:
    import tkinter as tk
    from tkinter import ttk
except ImportError as exc:  # pragma: no cover - зависит от сборки Python
    tk = None
    ttk = None
    TK_IMPORT_ERROR = exc
else:
    TK_IMPORT_ERROR = None

logger = logging.getLogger(__name__)


def format_message(message):
    """Возвращает ``(заголовок, текст, своё_ли)`` для отображения сообщения."""
    message = message if isinstance(message, dict) else {}
    stamp = message.get('created_time') or ''
    sender = message.get('sender') or {}
    own = bool(message.get('is_own'))
    if own:
        name = 'Вы'
    else:
        name = sender.get('display_name') or sender.get('username') or 'Пользователь'
    header = f'[{stamp}] {name}' if stamp else name
    lines = []
    reply = message.get('reply_to')
    if isinstance(reply, dict):
        reply_author = reply.get('sender_username') or ''
        reply_text = (reply.get('preview') or '').strip()
        lines.append(f'↪ {reply_author}: {reply_text}'.rstrip())
    content = (message.get('content') or '').strip()
    attachment = message.get('attachment')
    if isinstance(attachment, dict) and attachment.get('type') not in (None, '', 'none'):
        label = attachment.get('original_name') or attachment.get('name') or 'файл'
        kind = attachment.get('type')
        title = {
            'image': 'Изображение',
            'voice': 'Голосовое',
        }.get(kind, 'Файл')
        file_line = f'[{title}: {label}]'
        content = f'{content}\n{file_line}'.strip()
    if not content:
        content = '(без текста)'
    lines.append(content)
    return header, '\n'.join(lines), own


class DesktopApp:
    """Главное окно приложения."""

    def __init__(self, controller=None, *, root=None, poll_interval_ms=2500):
        if tk is None:  # pragma: no cover
            raise RuntimeError(
                f'tkinter недоступен: {TK_IMPORT_ERROR}. Установите python3-tk.'
            )
        self.controller = controller or DesktopController()
        self.root = root or tk.Tk()
        self.poll_interval_ms = max(500, int(poll_interval_ms))
        self.root.title('Constanta Desktop')
        self.root.geometry('1040x680')
        self.root.minsize(760, 500)
        self.container = ttk.Frame(self.root)
        self.container.pack(fill='both', expand=True)
        self._poll_after_id = None
        self._closing = False
        self._active_key = ''
        self._conversation_keys = []
        self.root.protocol('WM_DELETE_WINDOW', self._on_close)
        self._start()

    # --- навигация между экранами ---------------------------------------
    def _start(self):
        if self.controller.logged_in:
            try:
                self.controller.restore()
            except SessionExpired as exc:
                self._show_login(str(exc))
                return
            except ConstantaError as exc:
                self._show_login(f'Не удалось подключиться к серверу: {exc}')
                return
            self._show_chat()
            return
        self._show_login()

    def _clear_container(self):
        for child in self.container.winfo_children():
            child.destroy()
        self.messages_text = None
        self.conversations_list = None
        self.login_button = None
        self.send_button = None
        self.load_earlier_button = None

    def _show_login(self, message=''):
        self._cancel_poll()
        self._clear_container()
        self._active_key = ''
        frame = ttk.Frame(self.container, padding=36)
        frame.pack(expand=True)
        ttk.Label(frame, text='Constanta', font=('Segoe UI', 22, 'bold')).grid(
            row=0, column=0, columnspan=2, pady=(0, 4)
        )
        ttk.Label(frame, text='Десктоп-клиент', foreground='#666').grid(
            row=1, column=0, columnspan=2, pady=(0, 20)
        )

        self.base_url_var = tk.StringVar(
            value=self.controller.config.base_url or DEFAULT_BASE_URL
        )
        self.username_var = tk.StringVar(value=self.controller.config.username or '')
        self.password_var = tk.StringVar()
        self.remember_var = tk.BooleanVar(value=True)
        self.login_status_var = tk.StringVar(value=message or '')

        ttk.Label(frame, text='Сервер').grid(row=2, column=0, sticky='w', pady=4)
        base_entry = ttk.Entry(frame, textvariable=self.base_url_var, width=36)
        base_entry.grid(row=2, column=1, sticky='we', pady=4, padx=(10, 0))
        ttk.Label(frame, text='Логин').grid(row=3, column=0, sticky='w', pady=4)
        user_entry = ttk.Entry(frame, textvariable=self.username_var, width=36)
        user_entry.grid(row=3, column=1, sticky='we', pady=4, padx=(10, 0))
        ttk.Label(frame, text='Пароль').grid(row=4, column=0, sticky='w', pady=4)
        password_entry = ttk.Entry(
            frame, textvariable=self.password_var, show='*', width=36
        )
        password_entry.grid(row=4, column=1, sticky='we', pady=4, padx=(10, 0))
        ttk.Checkbutton(
            frame, text='Запомнить меня', variable=self.remember_var
        ).grid(row=5, column=1, sticky='w', pady=(8, 4), padx=(10, 0))
        self.login_button = ttk.Button(frame, text='Войти', command=self._submit_login)
        self.login_button.grid(row=6, column=0, columnspan=2, sticky='we', pady=(14, 6))
        ttk.Label(
            frame,
            textvariable=self.login_status_var,
            foreground='#b00020',
            wraplength=330,
        ).grid(row=7, column=0, columnspan=2, sticky='w')

        for widget in (base_entry, user_entry, password_entry):
            widget.bind('<Return>', lambda _event: self._submit_login())
        if self.username_var.get().strip():
            password_entry.focus_set()
        else:
            user_entry.focus_set()

    def _set_login_status(self, text):
        if hasattr(self, 'login_status_var'):
            try:
                self.login_status_var.set(text)
            except tk.TclError:
                pass

    @staticmethod
    def _login_error_text(exc):
        code = getattr(exc, 'code', '')
        if code == 'invalid_credentials':
            return 'Неверный логин или пароль'
        if code == 'rate_limited':
            retry = getattr(exc, 'retry_after', None)
            suffix = f' (повторите через {retry} с)' if retry else ''
            return f'Слишком много попыток входа{suffix}'
        message = getattr(exc, 'message', '') or str(exc)
        return f'{message} ({code})' if code else message

    def _submit_login(self):
        username = self.username_var.get().strip()
        password = self.password_var.get()
        if not username:
            self._set_login_status('Введите логин')
            return
        if not password:
            self._set_login_status('Введите пароль')
            return
        if self.login_button is not None:
            self.login_button.config(state='disabled')
        self._set_login_status('Вход...')
        self.root.update_idletasks()
        success = False
        try:
            self.controller.login(
                username,
                password,
                base_url=self.base_url_var.get(),
                remember=self.remember_var.get(),
            )
            success = True
        except ConstantaAPIError as exc:
            self._set_login_status(self._login_error_text(exc))
        except ConstantaTransportError as exc:
            self._set_login_status(f'Сервер недоступен: {exc}')
        except (ValueError, ConstantaError, DesktopError) as exc:
            self._set_login_status(str(exc))
        except Exception as exc:  # noqa: BLE001 - окно не должно падать
            logger.exception('Ошибка входа: %s', exc)
            self._set_login_status(f'Ошибка входа: {exc}')
        if success:
            self._show_chat()
            return
        if self.login_button is not None:
            self.login_button.config(state='normal')

    # --- экран чатов -----------------------------------------------------
    def _show_chat(self):
        self._cancel_poll()
        self._clear_container()
        view = ttk.Frame(self.container)
        view.pack(fill='both', expand=True)

        top = ttk.Frame(view, padding=(12, 8))
        top.pack(fill='x')
        profile = self.controller.profile()
        display_name = profile['display_name'] or profile['username']
        ttk.Label(
            top,
            text=f'{display_name} (@{profile["username"]})',
            font=('Segoe UI', 11, 'bold'),
        ).pack(side='left')
        ttk.Button(top, text='Выйти', command=self._logout).pack(side='right')
        ttk.Label(
            top, text=self.controller.config.base_url, foreground='#777'
        ).pack(side='right', padx=12)

        self.chat_status_var = tk.StringVar(value='')
        ttk.Label(
            view,
            textvariable=self.chat_status_var,
            foreground='#b00020',
            padding=(12, 0, 12, 6),
        ).pack(side='bottom', fill='x')

        paned = ttk.Panedwindow(view, orient='horizontal')
        paned.pack(fill='both', expand=True)

        left = ttk.Frame(paned, padding=(12, 6, 6, 10))
        paned.add(left, weight=1)
        right = ttk.Frame(paned, padding=(6, 6, 12, 10))
        paned.add(right, weight=3)

        search = ttk.Frame(left)
        search.pack(fill='x', pady=(0, 6))
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(search, textvariable=self.search_var)
        self.search_entry.pack(side='left', fill='x', expand=True)
        self.search_entry.bind('<Return>', lambda _event: self._open_direct())
        ttk.Button(search, text='Чат', width=6, command=self._open_direct).pack(
            side='left', padx=(4, 0)
        )

        list_frame = ttk.Frame(left)
        list_frame.pack(fill='both', expand=True)
        self.conversations_list = tk.Listbox(
            list_frame,
            activestyle='dotbox',
            exportselection=False,
            borderwidth=0,
            highlightthickness=1,
        )
        list_scroll = ttk.Scrollbar(
            list_frame, orient='vertical', command=self.conversations_list.yview
        )
        self.conversations_list.configure(yscrollcommand=list_scroll.set)
        self.conversations_list.pack(side='left', fill='both', expand=True)
        list_scroll.pack(side='right', fill='y')
        self.conversations_list.bind(
            '<<ListboxSelect>>', self._on_conversation_selected
        )

        self.chat_title_var = tk.StringVar(value='Выберите чат')
        header = ttk.Frame(right)
        header.pack(fill='x', pady=(0, 6))
        ttk.Label(
            header,
            textvariable=self.chat_title_var,
            font=('Segoe UI', 11, 'bold'),
        ).pack(side='left')
        self.load_earlier_button = ttk.Button(
            header,
            text='Загрузить ещё',
            command=self._load_earlier,
            state='disabled',
        )
        self.load_earlier_button.pack(side='right')

        text_frame = ttk.Frame(right)
        text_frame.pack(fill='both', expand=True)
        self.messages_text = tk.Text(
            text_frame,
            wrap='word',
            state='disabled',
            borderwidth=0,
            padx=10,
            pady=8,
            background='#fafafa',
        )
        messages_scroll = ttk.Scrollbar(
            text_frame, orient='vertical', command=self.messages_text.yview
        )
        self.messages_text.configure(yscrollcommand=messages_scroll.set)
        self.messages_text.pack(side='left', fill='both', expand=True)
        messages_scroll.pack(side='right', fill='y')
        self.messages_text.tag_configure('sender', font=('Segoe UI', 9, 'bold'))
        self.messages_text.tag_configure('own', foreground='#1f4fa8')
        self.messages_text.tag_configure('body', foreground='#222222')

        compose = ttk.Frame(right)
        compose.pack(fill='x', pady=(8, 0))
        self.message_var = tk.StringVar()
        self.message_entry = ttk.Entry(compose, textvariable=self.message_var)
        self.message_entry.pack(side='left', fill='x', expand=True)
        self.message_entry.bind('<Return>', lambda _event: self._send_message())
        self.send_button = ttk.Button(
            compose, text='Отправить', command=self._send_message, state='disabled'
        )
        self.send_button.pack(side='left', padx=(6, 0))

        last = self.controller.config.last_conversation or ''
        try:
            self.controller.refresh_conversations(last or None)
        except ConstantaAPIError as exc:
            if self._handle_auth(exc):
                return
            self._set_chat_status(f'Не удалось загрузить чаты: {exc}')
        except ConstantaError as exc:
            self._set_chat_status(f'Не удалось загрузить чаты: {exc}')
        self._active_key = last if last in self.controller.conversations else ''
        self._refresh_conversations_list()
        if self._active_key:
            self._open_conversation(self._active_key)
        self._schedule_poll()

    def _chat_visible(self):
        text = getattr(self, 'messages_text', None)
        try:
            return text is not None and bool(text.winfo_exists())
        except tk.TclError:
            return False

    def _set_chat_status(self, text):
        if not self._chat_visible():
            return
        try:
            self.chat_status_var.set(text)
        except tk.TclError:
            pass

    def _on_conversation_selected(self, _event=None):
        if not self.conversations_list:
            return
        selection = self.conversations_list.curselection()
        if not selection:
            return
        index = selection[0]
        if index >= len(self._conversation_keys):
            return
        key = self._conversation_keys[index]
        if key and key != self._active_key:
            self._open_conversation(key)

    def _open_conversation(self, key):
        try:
            self.controller.open_conversation(key)
        except ConstantaAPIError as exc:
            if self._handle_auth(exc):
                return
            self._set_chat_status(f'Не удалось открыть чат: {exc}')
            return
        except ConstantaError as exc:
            self._set_chat_status(f'Не удалось открыть чат: {exc}')
            return
        except DesktopError as exc:
            self._set_chat_status(str(exc))
            return
        self._active_key = key
        item = self.controller.conversation(key) or {}
        self.chat_title_var.set(item.get('title') or key)
        self._render_messages()
        self._refresh_conversations_list()
        if self.send_button is not None:
            self.send_button.config(state='normal')
        self.message_entry.focus_set()

    def _refresh_conversations_list(self):
        if self.conversations_list is None:
            return
        items = self.controller.conversation_list()
        self._conversation_keys = [
            item.get('conversation_key') for item in items if item.get('conversation_key')
        ]
        self.conversations_list.delete(0, 'end')
        for item in items:
            unread = int(item.get('unread_count') or 0)
            marker = '● ' if unread else '   '
            title = item.get('title') or item.get('conversation_key') or ''
            line = f'{marker}{title}'
            if unread:
                line += f'  [{unread}]'
            preview = (item.get('last_message_preview') or '').strip()
            if preview:
                line += f'  — {preview}'
            self.conversations_list.insert('end', line)
        if self._active_key in self._conversation_keys:
            index = self._conversation_keys.index(self._active_key)
            self.conversations_list.selection_set(index)
            self.conversations_list.see(index)

    def _render_messages(self):
        if not self._chat_visible():
            return
        text = self.messages_text
        text.configure(state='normal')
        text.delete('1.0', 'end')
        for message in self.controller.messages.get(self._active_key, []):
            header, body, own = format_message(message)
            text.insert('end', header + '\n', ('own' if own else 'sender',))
            text.insert('end', body + '\n\n', ('own' if own else 'body',))
        text.configure(state='disabled')
        text.see('end')
        if self.load_earlier_button is not None:
            state = self.controller.history_state.get(self._active_key) or {}
            self.load_earlier_button.config(
                state='normal' if state.get('has_earlier') else 'disabled'
            )

    def _load_earlier(self):
        if not self._active_key:
            return
        try:
            self.controller.load_earlier(self._active_key)
        except ConstantaAPIError as exc:
            if self._handle_auth(exc):
                return
            self._set_chat_status(f'Не удалось загрузить историю: {exc}')
            return
        except (ConstantaError, DesktopError) as exc:
            self._set_chat_status(f'Не удалось загрузить историю: {exc}')
            return
        self._render_messages()

    def _send_message(self):
        if not self._active_key:
            return
        content = self.message_var.get()
        if not content.strip():
            return
        try:
            self.controller.send_message(self._active_key, content)
        except ValueError as exc:
            self._set_chat_status(str(exc))
            return
        except ConstantaAPIError as exc:
            if self._handle_auth(exc):
                return
            self._set_chat_status(f'Не удалось отправить: {exc}')
            return
        except ConstantaError as exc:
            self._set_chat_status(f'Не удалось отправить: {exc}')
            return
        self.message_var.set('')
        self._set_chat_status('')
        self._render_messages()
        self._refresh_conversations_list()

    def _open_direct(self):
        username = self.search_var.get().strip()
        if not username:
            return
        try:
            key = self.controller.open_direct(username)
        except ValueError as exc:
            self._set_chat_status(str(exc))
            return
        except ConstantaAPIError as exc:
            if self._handle_auth(exc):
                return
            self._set_chat_status(f'Не удалось найти пользователя: {exc}')
            return
        except (ConstantaError, DesktopError) as exc:
            self._set_chat_status(str(exc))
            return
        self.search_var.set('')
        self._set_chat_status('')
        self._active_key = key
        item = self.controller.conversation(key) or {}
        self.chat_title_var.set(item.get('title') or key)
        self._render_messages()
        self._refresh_conversations_list()
        if self.send_button is not None:
            self.send_button.config(state='normal')
        self.message_entry.focus_set()

    def _logout(self):
        self.controller.logout()
        self._show_login('Вы вышли из аккаунта')

    def _handle_auth(self, exc):
        if not is_auth_error(exc):
            return False
        self.controller.forget_session()
        self._show_login('Сессия истекла, войдите заново')
        return True

    # --- опрос -----------------------------------------------------------
    def _schedule_poll(self):
        if self._closing:
            return
        self._poll_after_id = self.root.after(self.poll_interval_ms, self._poll_tick)

    def _cancel_poll(self):
        if self._poll_after_id is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except tk.TclError:
                pass
            self._poll_after_id = None

    def _poll_tick(self):
        self._poll_after_id = None
        if self._closing or not self._chat_visible():
            return
        if not self.controller.logged_in:
            return
        try:
            new_messages = self.controller.poll_once()
        except ConstantaAPIError as exc:
            if self._handle_auth(exc):
                return
            self._set_chat_status(f'Нет связи с сервером: {exc}')
        except ConstantaError as exc:
            self._set_chat_status(f'Нет связи с сервером: {exc}')
        except Exception as exc:  # noqa: BLE001 - цикл опроса не должен падать
            logger.exception('Ошибка опроса: %s', exc)
            self._set_chat_status(f'Ошибка опроса: {exc}')
        else:
            self._refresh_conversations_list()
            if new_messages and self._active_key:
                self._render_messages()
            self._set_chat_status('')
        if not self._closing and self._chat_visible() and self.controller.logged_in:
            self._schedule_poll()

    def _on_close(self):
        self._closing = True
        self._cancel_poll()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def build_parser():
    parser = argparse.ArgumentParser(
        prog='python -m desktop.app',
        description='Десктоп-клиент Constanta',
    )
    parser.add_argument(
        '--base-url',
        default=os.environ.get(BASE_URL_ENV, DEFAULT_BASE_URL),
        help='Адрес сервера Constanta',
    )
    parser.add_argument(
        '--config',
        default=os.environ.get(CONFIG_ENV, ''),
        help='Путь к JSON-файлу настроек',
    )
    parser.add_argument(
        '--poll-interval',
        type=float,
        default=float(os.environ.get('CONSTANTA_DESKTOP_POLL', '2.5')),
        help='Интервал опроса чатов, секунд',
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    store = ConfigStore(args.config or None)
    config = store.load()
    if args.base_url:
        config.base_url = args.base_url.strip().rstrip('/')
    controller = DesktopController(config=config, store=store)
    try:
        app = DesktopApp(
            controller,
            poll_interval_ms=int(max(0.5, args.poll_interval) * 1000),
        )
    except RuntimeError as exc:
        print(f'Не удалось открыть окно: {exc}', file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - TclError без импорта tkinter
        if tk is not None and isinstance(exc, tk.TclError):
            print(f'Не удалось открыть окно: {exc}', file=sys.stderr)
            return 2
        raise
    app.run()
    return 0


if __name__ == '__main__':  # pragma: no cover
    raise SystemExit(main())
