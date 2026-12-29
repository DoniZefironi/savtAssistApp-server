"""Загрузка и выдача файлов: сохранение вложений и голосовых по типам, лимиты размера,
копирование файла с NAS, удаление, распознавание голоса и скачивание по подписанной
ссылке с защитой от выхода за каталог загрузок. Файлы пишутся во временный каталог,
ffmpeg и распознавание речи подменены."""
import asyncio
import io
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

from app.config import settings
from app.core.security import create_access_token
from app.core.signed_urls import sign_url
from app.routers import upload as upload_router
from app.services import upload_service, yandex_service


@pytest.fixture(autouse=True)
def storage(tmp_path, monkeypatch):
    root = tmp_path / "uploads"
    root.mkdir()
    monkeypatch.setattr(upload_service, "UPLOAD_ROOT", root)
    monkeypatch.setattr(upload_router, "UPLOAD_ROOT", root)
    monkeypatch.setattr(settings, "static_link_secret", "test-secret")
    return root


def _upload(name="a.pdf", content_type="application/pdf", data=b"data"):
    return UploadFile(file=io.BytesIO(data), filename=name, headers=Headers({"content-type": content_type}))


def _auth(user, role="user"):
    return {"Authorization": f"Bearer {create_access_token(user_id=user.id, role=role)}"}


def _path_of(storage, url):
    return storage / url.removeprefix("/static/")


# --- сохранение вложений ---

@pytest.mark.parametrize("mime,folder,ext,doc_type", [
    ("application/pdf", "documents", "pdf", "pdf"),
    ("image/jpeg", "photos", "jpg", "photo"),
    ("video/mp4", "videos", "mp4", "video"),
    ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "documents", "xlsx", "excel"),
    ("image/gif", "photos", "gif", "other"),
    ("video/x-matroska", "videos", "x-matroska", "other"),
])
async def test_attachment_goes_to_its_folder_with_metadata(storage, mime, folder, ext, doc_type):
    info = await upload_service.save_attachment_with_meta(_upload("f", mime, b"12345"))

    assert info.url.startswith(f"/static/{folder}/") and info.mime_type == mime and info.doc_type == doc_type
    assert info.file_size_bytes == 5 and _path_of(storage, info.url).read_bytes() == b"12345"
    assert info.url.endswith(".bin") if ext == "x-matroska" else info.url.endswith(f".{ext}")


async def test_unknown_types_keep_a_safe_extension(storage):
    named = await upload_service.save_attachment_with_meta(_upload("Схема.DWG", "application/octet-stream"))
    nameless = await upload_service.save_attachment_with_meta(_upload(None, "application/octet-stream"))
    suspicious = await upload_service.save_attachment_with_meta(_upload("x.p/../hp", "text/plain"))
    audio = await upload_service.save_attachment_with_meta(_upload("a.ogg", "audio/ogg"))

    assert named.url.startswith("/static/files/") and named.url.endswith(".dwg")
    assert nameless.url.endswith(".bin") and suspicious.url.endswith(".bin")
    assert audio.url.startswith("/static/voices/")
    assert upload_service._sanitize_ext(" JPG ") == "jpg" and upload_service._sanitize_ext("a/b") == "bin"
    assert (await upload_service.save_attachment(_upload())).startswith("/static/documents/")


@pytest.mark.parametrize("mime,folder", [
    ("image/html", "photos"), ("image/svg", "photos"), ("image/xhtml", "photos"), ("image/svg+xml", "photos"),
    ("image/x-icon", "photos"), ("video/html", "videos"), ("audio/html", "voices"), ("audio/xml", "voices"),
])
async def test_a_page_disguised_as_media_never_keeps_its_extension(storage, mime, folder):
    # тип присылает клиент, а «image/html» — тоже «image/…»: .html или .svg из этих папок
    # открылись бы в браузере как страница со скриптами на нашем домене
    info = await upload_service.save_attachment_with_meta(_upload("p.html", mime, b"<script>alert(1)</script>"))

    assert info.url.startswith(f"/static/{folder}/") and info.url.endswith(".bin")


@pytest.mark.parametrize("mime,name", [
    ("application/x-msdownload", "setup.exe"), ("image/png", "photo.exe"), ("application/octet-stream", "RUN.BAT"),
    ("text/plain", "a.ps1"), ("application/java-archive", "x.jar"), ("application/vnd.android.package-archive", "a.apk"),
])
async def test_executables_are_refused_and_leave_no_file(storage, mime, name):
    with pytest.raises(HTTPException) as err:
        await upload_service.save_attachment_with_meta(_upload(name, mime, b"MZ"))

    assert err.value.status_code == 415 and "нельзя" in err.value.detail
    assert [path for path in storage.rglob("*") if path.is_file()] == []


async def test_html_as_a_plain_file_lands_in_the_download_only_folder(storage):
    # папку files nginx отдаёт принудительно как скачиваемый файл, там .html безопасен
    info = await upload_service.save_attachment_with_meta(_upload("page.html", "text/html", b"<p>"))

    assert info.url.startswith("/static/files/") and info.url.endswith(".html")


async def test_ordinary_media_keeps_its_extension(storage):
    for mime, ext in (("image/heic", "heic"), ("video/webm", "webm"), ("audio/mp4", "mp4"), ("image/jpg", "jpg")):
        info = await upload_service.save_attachment_with_meta(_upload("f", mime, b"x"))
        assert info.url.endswith(f".{ext}"), (mime, info.url)


async def test_oversized_attachment_is_refused_and_leaves_no_file(storage, monkeypatch):
    monkeypatch.setattr(upload_service, "MAX_ATTACHMENT_SIZE", 4)

    with pytest.raises(HTTPException) as err:
        await upload_service.save_attachment_with_meta(_upload("big.pdf", "application/pdf", b"123456"))

    assert err.value.status_code == 413
    assert list(storage.rglob("*.pdf")) == []


class _SlowSource(io.BytesIO):
    """Источник, у которого каждое чтение занимает время, как у занятого диска."""

    def read(self, size=-1):
        time.sleep(0.1)
        return super().read(size)


async def test_saving_a_file_does_not_block_the_event_loop(storage, monkeypatch):
    monkeypatch.setattr(upload_service, "_CHUNK_SIZE", 4)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.tasks.sleep(0.01)
            ticks += 1

    upload = UploadFile(
        file=_SlowSource(b"0123456789abcdef"), filename="a.pdf", headers=Headers({"content-type": "application/pdf"}),
    )
    task = asyncio.create_task(ticker())
    try:
        info = await upload_service.save_attachment_with_meta(upload)
    finally:
        task.cancel()

    assert info.file_size_bytes == 16 and _path_of(storage, info.url).read_bytes() == b"0123456789abcdef"
    assert ticks >= 20


async def test_voice_accepts_only_audio_formats(storage):
    url = await upload_service.save_voice(_upload("v.webm", "audio/webm", b"voice"))
    assert url.startswith("/static/voices/") and url.endswith(".webm")

    # Браузеры (MediaRecorder) и мобильные клиенты часто дописывают кодек или присылают m4a/amr/3gpp
    for ctype, expected_ext in (
        ("audio/webm;codecs=opus", ".webm"),
        ("audio/ogg; codecs=opus", ".ogg"),
        ("AUDIO/MP4; codecs=mp4a.40.2", ".m4a"),
        ("audio/m4a", ".m4a"),
        ("audio/opus", ".opus"),
        ("audio/3gpp", ".3gp"),
        ("audio/amr", ".amr"),
    ):
        u = await upload_service.save_voice(_upload("v", ctype, b"voice"))
        assert u.startswith("/static/voices/") and u.endswith(expected_ext), (ctype, u)

    with pytest.raises(HTTPException) as err:
        await upload_service.save_voice(_upload("v.txt", "text/plain"))
    assert err.value.status_code == 415


async def test_oversized_voice_is_refused(monkeypatch):
    monkeypatch.setattr(upload_service, "MAX_VOICE_SIZE", 3)

    with pytest.raises(HTTPException) as err:
        await upload_service.save_voice(_upload("v.ogg", "audio/ogg", b"12345"))

    assert err.value.status_code == 413


@pytest.mark.parametrize("role,expected_mb", [
    ("user", 30), (None, 30), ("bot", 30), ("operator", 500), ("admin", 500), ("superadmin", 500),
])
def test_staff_may_upload_up_to_the_ceiling_and_everyone_else_up_to_the_user_limit(role, expected_mb):
    assert upload_service.attachment_limit_for(role) == expected_mb * 1024 * 1024


def test_the_user_limit_is_configurable_but_never_above_the_ceiling(monkeypatch):
    monkeypatch.setattr(settings, "user_upload_max_mb", 10)
    assert upload_service.attachment_limit_for("user") == 10 * 1024 * 1024

    monkeypatch.setattr(settings, "user_upload_max_mb", 5000)
    assert upload_service.attachment_limit_for("user") == upload_service.MAX_ATTACHMENT_SIZE


@pytest.mark.parametrize("role,mime,expected_mb", [
    ("user", "video/mp4", 100), ("user", "video/quicktime", 100), ("user", "image/jpeg", 30),
    ("user", "application/pdf", 30), ("user", None, 30), ("operator", "video/mp4", 500),
    ("admin", "application/pdf", 500),
])
def test_videos_get_their_own_larger_user_limit(role, mime, expected_mb):
    assert upload_service.attachment_limit_for(role, mime) == expected_mb * 1024 * 1024


def test_the_video_limit_is_configurable_and_capped_too(monkeypatch):
    monkeypatch.setattr(settings, "user_video_upload_max_mb", 60)
    assert upload_service.attachment_limit_for("user", "video/mp4") == 60 * 1024 * 1024
    assert upload_service.attachment_limit_for("user", "image/png") == 30 * 1024 * 1024

    monkeypatch.setattr(settings, "user_video_upload_max_mb", 9000)
    assert upload_service.attachment_limit_for("user", "video/mp4") == upload_service.MAX_ATTACHMENT_SIZE


async def test_a_per_call_limit_applies_but_cannot_exceed_the_ceiling(storage, monkeypatch):
    with pytest.raises(HTTPException) as err:
        await upload_service.save_attachment_with_meta(_upload("a.pdf", "application/pdf", b"123456"), max_size=5)
    assert err.value.status_code == 413 and list(storage.rglob("*.pdf")) == []

    monkeypatch.setattr(upload_service, "MAX_ATTACHMENT_SIZE", 4)
    with pytest.raises(HTTPException):                      # просьба «до 1000» упирается в потолок 4
        await upload_service.save_attachment_with_meta(_upload("a.pdf", "application/pdf", b"12345"), max_size=1000)


async def test_users_are_limited_but_staff_is_not_over_http(api, make_user, storage, monkeypatch):
    monkeypatch.setattr(settings, "user_upload_max_mb", 1)
    limit = 1024 * 1024

    def pdf(size):
        return {"file": ("big.pdf", io.BytesIO(b"x" * size), "application/pdf")}

    user, operator, admin = await make_user(), await make_user("operator"), await make_user("admin")

    at_limit = await api.post("/upload/attachment", headers=_auth(user), files=pdf(limit))
    too_big = await api.post("/upload/attachment", headers=_auth(user), files=pdf(limit + 1))
    by_operator = await api.post("/upload/attachment", headers=_auth(operator, "operator"), files=pdf(limit + 1))
    by_admin = await api.post("/upload/attachment", headers=_auth(admin, "admin"), files=pdf(2 * limit))

    assert at_limit.status_code == 200
    assert too_big.status_code == 413 and "Максимум: 1 МБ" in too_big.json()["detail"]
    assert by_operator.status_code == by_admin.status_code == 200
    assert len([path for path in storage.rglob("*.pdf")]) == 3        # у отказанного файла не осталось следа


async def test_a_user_may_send_a_video_larger_than_an_ordinary_file(api, make_user, storage, monkeypatch):
    monkeypatch.setattr(settings, "user_upload_max_mb", 1)
    monkeypatch.setattr(settings, "user_video_upload_max_mb", 3)
    user = await make_user()
    two_mb = b"x" * (2 * 1024 * 1024)

    video = await api.post("/upload/attachment", headers=_auth(user),
                           files={"file": ("clip.mp4", io.BytesIO(two_mb), "video/mp4")})
    document = await api.post("/upload/attachment", headers=_auth(user),
                              files={"file": ("doc.pdf", io.BytesIO(two_mb), "application/pdf")})
    huge_video = await api.post("/upload/attachment", headers=_auth(user),
                                files={"file": ("clip.mp4", io.BytesIO(b"x" * (4 * 1024 * 1024)), "video/mp4")})

    assert video.status_code == 200 and video.json()["url"].startswith("/static/videos/")
    assert document.status_code == 413 and "Максимум: 1 МБ" in document.json()["detail"]
    assert huge_video.status_code == 413 and "Максимум: 3 МБ" in huge_video.json()["detail"]


async def test_voice_messages_keep_their_own_limit_for_everyone(api, make_user, storage, monkeypatch):
    monkeypatch.setattr(upload_service, "MAX_VOICE_SIZE", 3)
    admin = await make_user("admin")

    response = await api.post(
        "/upload/voice", headers=_auth(admin, "admin"), files={"file": ("v.ogg", io.BytesIO(b"12345"), "audio/ogg")},
    )

    assert response.status_code == 413


# --- файлы с NAS и удаление ---

def test_local_file_is_copied_with_the_same_metadata(storage, tmp_path):
    source = tmp_path / "Паспорт.pdf"
    source.write_bytes(b"%PDF-1")
    photo = tmp_path / "snimok.png"
    photo.write_bytes(b"png")
    odd = tmp_path / "data.xyz123"
    odd.write_bytes(b"?")
    others = {}
    for name, folder in (("anim.gif", "photos"), ("clip.mpeg", "videos"), ("sound.mp3", "voices")):
        path = tmp_path / name
        path.write_bytes(b"x")
        others[name] = folder

    pdf_info = upload_service.save_local_file(source)
    photo_info = upload_service.save_local_file(photo)
    odd_info = upload_service.save_local_file(odd)

    assert pdf_info.url.startswith("/static/documents/") and pdf_info.doc_type == "pdf" and pdf_info.file_size_bytes == 6
    assert photo_info.url.startswith("/static/photos/") and photo_info.doc_type == "photo"
    assert odd_info.url.startswith("/static/files/") and odd_info.url.endswith(".xyz123")
    assert _path_of(storage, pdf_info.url).read_bytes() == b"%PDF-1" and source.exists()
    for name, folder in others.items():
        assert upload_service.save_local_file(tmp_path / name).url.startswith(f"/static/{folder}/")


def test_delete_removes_only_files_inside_the_upload_root(storage, tmp_path):
    inside = storage / "photos" / "a.jpg"
    inside.parent.mkdir()
    inside.write_bytes(b"x")
    outside = tmp_path / "secret.txt"
    outside.write_text("не трогать")

    upload_service.delete_uploaded_file("/static/photos/a.jpg")
    upload_service.delete_uploaded_file("/static/photos/a.jpg")        # повторно — не ошибка
    upload_service.delete_uploaded_file("/static/../secret.txt")
    upload_service.delete_uploaded_file(None)

    assert not inside.exists() and outside.exists()


# --- перекодирование голоса ---

def test_transcoding_returns_ffmpeg_output(monkeypatch):
    seen_path: list[Path] = []

    def fake_run(cmd, **kw):
        # Вход должен идти через seekable-файл (для .m4a с moov в конце), а не через pipe:0
        in_arg = cmd[cmd.index("-i") + 1]
        assert in_arg != "pipe:0"
        p = Path(in_arg)
        assert p.read_bytes() == b"raw"
        seen_path.append(p)
        return SimpleNamespace(returncode=0, stdout=b"OggS")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert upload_service.transcode_to_ogg_opus(b"raw") == b"OggS"
    assert seen_path and not seen_path[0].exists()


@pytest.mark.parametrize("failure", ["bad-format", "empty", "timeout"])
def test_transcoding_failures_become_400(monkeypatch, failure):
    def fake_run(*args, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("ffmpeg", 60)
        return SimpleNamespace(returncode=1 if failure == "bad-format" else 0, stdout=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(HTTPException) as err:
        upload_service.transcode_to_ogg_opus(b"raw")
    assert err.value.status_code == 400


# --- HTTP ---

async def test_upload_endpoints_return_signed_urls(api, make_user, storage):
    user = await make_user()
    pdf = {"file": ("Паспорт.pdf", io.BytesIO(b"data"), "application/pdf")}

    attachment = await api.post("/upload/attachment", headers=_auth(user), files=pdf)
    voice = await api.post("/upload/voice", headers=_auth(user), files={"file": ("v.ogg", io.BytesIO(b"v"), "audio/ogg")})
    bad_voice = await api.post("/upload/voice", headers=_auth(user), files={"file": ("v.txt", io.BytesIO(b"v"), "text/plain")})
    anonymous = await api.post("/upload/attachment", files=pdf)

    assert attachment.status_code == 200 and "md5=" in attachment.json()["url"] and "expires=" in attachment.json()["url"]
    assert _path_of(storage, attachment.json()["url"].split("?")[0]).exists()
    assert voice.status_code == 200 and voice.json()["url"].startswith("/static/voices/")
    assert bad_voice.status_code == 415 and anonymous.status_code in (401, 403)


@pytest.mark.parametrize("path,file", [
    ("/upload/attachment", ("a.pdf", b"%PDF", "application/pdf")),
    ("/upload/voice", ("v.ogg", b"voice", "audio/ogg")),
])
async def test_database_connection_is_released_while_a_file_is_being_scanned(
    api, db_session, make_user, storage, monkeypatch, path, file,
):
    """Проверка антивирусом идёт до 3 минут: всё это время соединение из пула занято быть не должно."""
    user = await make_user()
    states = []

    async def scan(file_path):
        states.append(db_session.in_transaction())

    monkeypatch.setattr(upload_service.antivirus_service, "ensure_clean", scan)
    name, data, content_type = file

    response = await api.post(path, headers=_auth(user), files={"file": (name, io.BytesIO(data), content_type)})

    assert response.status_code == 200
    assert states == [False]


async def test_download_returns_the_file_as_an_attachment(api, make_user, storage):
    user = await make_user()
    target = storage / "documents" / "doc.pdf"
    target.parent.mkdir()
    target.write_bytes(b"%PDF content")

    response = await api.get("/upload/download", params={"url": sign_url("/static/documents/doc.pdf")}, headers=_auth(user))

    assert response.status_code == 200 and response.content == b"%PDF content"
    assert 'attachment; filename="doc.pdf"' in response.headers["content-disposition"]


@pytest.mark.parametrize("url,expected", [
    ("/static/documents/doc.pdf", 403),                                  # без подписи
    ("/static/documents/doc.pdf?md5=deadbeef&expires=1", 403),            # подпись протухла и неверна
    (None, 404),                                                          # подпись верна, файла нет (None → подписать missing)
])
async def test_download_rejects_unsigned_and_missing_files(api, make_user, storage, url, expected):
    user = await make_user()
    if url is None:
        url = sign_url("/static/documents/missing.pdf")

    response = await api.get("/upload/download", params={"url": url}, headers=_auth(user))

    assert response.status_code == expected


async def test_download_cannot_leave_the_upload_root(api, make_user, storage, tmp_path):
    user = await make_user()
    (tmp_path / "secret.txt").write_text("секрет")

    escape = await api.get("/upload/download", params={"url": sign_url("/static/../secret.txt")}, headers=_auth(user))
    foreign_prefix = await api.get("/upload/download", params={"url": sign_url("/etc/passwd")}, headers=_auth(user))

    assert escape.status_code == 400 and b"\xd1\x81\xd0\xb5\xd0\xba\xd1\x80\xd0\xb5\xd1\x82" not in escape.content
    assert foreign_prefix.status_code in (400, 403)


async def test_download_requires_authorization(api, storage):
    assert (await api.get("/upload/download", params={"url": "/static/x"})).status_code in (401, 403)


# --- распознавание голоса ---

@pytest.fixture
def speech(monkeypatch, storage):
    calls = SimpleNamespace(short=[], long=[], error=None)
    (storage / "voices").mkdir()
    (storage / "voices" / "v.ogg").write_bytes(b"raw")

    async def short(audio, format):
        if calls.error:
            raise calls.error
        calls.short.append(audio)
        return "Не работает насос"

    async def long(audio, format):
        calls.long.append(audio)
        return "Длинная запись"

    monkeypatch.setattr(upload_router, "transcode_to_ogg_opus", lambda raw: b"opus:" + raw)
    monkeypatch.setattr(yandex_service, "transcribe_voice", short)
    monkeypatch.setattr(yandex_service, "transcribe_voice_long", long)
    return calls


async def test_transcribe_returns_the_text(api, make_user, speech):
    user = await make_user()

    response = await api.post("/upload/transcribe", headers=_auth(user), json={"file_url": sign_url("/static/voices/v.ogg")})

    assert response.status_code == 200 and response.json() == {"text": "Не работает насос"}
    assert speech.short == [b"opus:raw"] and speech.long == []


async def test_recognition_failure_does_not_expose_the_provider_error(api, make_user, speech, caplog):
    """В тексте ошибки — ответ Яндекса и сведения о нашей настройке; клиенту это не отдаётся."""
    speech.error = RuntimeError('Yandex STT 401: {"error_code":"UNAUTHORIZED","folder":"b1g-secret-folder"}')
    user = await make_user()

    with caplog.at_level("WARNING"):
        response = await api.post("/upload/transcribe", headers=_auth(user),
                                  json={"file_url": sign_url("/static/voices/v.ogg")})

    assert response.status_code == 503
    assert response.json() == {"detail": "Не удалось распознать голосовое сообщение. Попробуйте позже"}
    assert "b1g-secret-folder" in caplog.text          # причина осталась в логе


async def test_long_recordings_use_the_long_recognition(api, make_user, speech, monkeypatch):
    monkeypatch.setattr(yandex_service, "MAX_SYNC_STT_BYTES", 3)
    user = await make_user()

    response = await api.post("/upload/transcribe", headers=_auth(user), json={"file_url": sign_url("/static/voices/v.ogg")})

    assert response.json() == {"text": "Длинная запись"} and speech.short == []


async def test_files_too_big_for_a_voice_message_are_not_recognized(api, make_user, speech, monkeypatch):
    monkeypatch.setattr(upload_service, "MAX_VOICE_SIZE", 2)       # файл в хранилище — 3 байта
    user = await make_user()

    response = await api.post("/upload/transcribe", headers=_auth(user), json={"file_url": sign_url("/static/voices/v.ogg")})

    assert response.status_code == 413 and "Максимум" in response.json()["detail"]
    assert speech.short == [] and speech.long == []


async def test_the_bot_skips_voice_files_too_big_for_recognition(speech, monkeypatch):
    from app.services import chat_service

    monkeypatch.setattr(upload_service, "transcode_to_ogg_opus", lambda raw: b"opus:" + raw)
    monkeypatch.setattr(yandex_service, "MAX_SYNC_STT_BYTES", 1000)
    assert await chat_service._transcribe_voice_attachment("/static/voices/v.ogg") == "Не работает насос"

    monkeypatch.setattr(upload_service, "MAX_VOICE_SIZE", 2)
    assert await chat_service._transcribe_voice_attachment("/static/voices/v.ogg") is None
    assert await chat_service._transcribe_voice_attachment("/static/voices/missing.ogg") is None


async def test_uploads_are_rate_limited_per_client(api, make_user, monkeypatch):
    from app.core.limiter import limiter

    monkeypatch.setattr(limiter, "enabled", True)
    limiter.reset()
    user = await make_user()
    pdf = lambda: {"file": ("a.pdf", io.BytesIO(b"x"), "application/pdf")}

    try:
        statuses = [(await api.post("/upload/attachment", headers=_auth(user), files=pdf())).status_code for _ in range(61)]
    finally:
        limiter.reset()

    assert statuses[:60] == [200] * 60 and statuses[60] == 429


async def test_recognition_failure_is_a_503_and_bad_links_are_refused(api, make_user, speech):
    user = await make_user()
    speech.error = RuntimeError("SpeechKit недоступен")

    failed = await api.post("/upload/transcribe", headers=_auth(user), json={"file_url": sign_url("/static/voices/v.ogg")})
    unsigned = await api.post("/upload/transcribe", headers=_auth(user), json={"file_url": "/static/voices/v.ogg"})

    assert failed.status_code == 503 and "SpeechKit" not in failed.json()["detail"]
    assert unsigned.status_code == 403
