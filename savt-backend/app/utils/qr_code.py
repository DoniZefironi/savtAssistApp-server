import re
from urllib.parse import unquote, urlsplit


_DRIVE_FOLDER_PATH = re.compile(r"/drive/(?:u/[0-9]+/)?folders/([A-Za-z0-9_-]+)/?")


def clean_code(raw: str) -> str:
    """Код из QR/ссылки в том виде, в каком он лежит в БД: ссылка может прийти
    с процент-кодированием ("%3D%3D" вместо "==" в конце Fernet-кода проекта),
    с лишним "/" на конце, с параметрами запроса или якорем."""
    code = raw.strip().split("#", 1)[0].split("?", 1)[0]
    return unquote(code).strip().rstrip("/")


def canonical_drive_folder_url(raw: str) -> str | None:
    try:
        url = urlsplit(raw.strip())
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc.lower() != "drive.google.com":
        return None
    match = _DRIVE_FOLDER_PATH.fullmatch(url.path)
    if match is None:
        return None
    return f"https://drive.google.com/drive/folders/{match.group(1)}"
