import hashlib


def generate_file_hash(file, user_id, timestamp=None):
    hasher = hashlib.sha256()
    if hasattr(file, 'chunks'):
        for chunk in file.chunks():
            hasher.update(chunk)
    else:
        while True:
            chunk = file.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    file.seek(0)
    hasher.update(f"{user_id}".encode('utf-8'))
    if timestamp is not None:
        hasher.update(str(timestamp).encode('utf-8'))
    return hasher.hexdigest()
