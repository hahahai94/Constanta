import os
import uuid

from django.core.files.storage import FileSystemStorage


class AttachmentStorage(FileSystemStorage):
    """Хранилище вложений с дедупликацией по детерминированному имени.

    Имя файла — это хеш содержимого и отправителя, поэтому повторная загрузка
    того же файла не должна создавать копию с суффиксом ``_1``.

    Байты пишутся во временный файл рядом и публикуются через ``os.replace``
    только после полной записи. ``exists()`` смотрит на конечный путь и не
    видит недописанный временный файл. Уже лежащие файлы по старым путям
    читаются как раньше.
    """

    def _final_is_ready(self, name):
        if not super().exists(name):
            return False
        try:
            return self.size(name) > 0
        except OSError:
            return False

    def save(self, name, content, max_length=None):
        name = str(name).replace('\\', '/')
        if self._final_is_ready(name):
            return name

        full_path = self.path(name)
        directory = os.path.dirname(full_path)
        os.makedirs(directory, exist_ok=True)
        temporary = f'{full_path}.{uuid.uuid4().hex}.part'
        try:
            with open(temporary, 'wb') as out:
                if hasattr(content, 'chunks'):
                    chunks = content.chunks()
                else:
                    chunks = iter(lambda: content.read(65536), b'')
                for chunk in chunks:
                    if chunk:
                        out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, full_path)
        except Exception:
            if os.path.exists(temporary):
                try:
                    os.remove(temporary)
                except OSError:
                    pass
            raise
        return name


attachment_storage = AttachmentStorage()
