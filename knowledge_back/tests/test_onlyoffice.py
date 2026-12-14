"""Office publishing uses full files and explicit requests, never editor JSON."""

from datetime import timedelta
from io import BytesIO
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import jwt
import pytest
from docx import Document
from pypdf import PdfWriter
from test_document_creation import create, creation, login, word_content
from test_excel import sample_xls, sample_xlsx
from test_word_editing import grant_documents

from app.api.documents import controller, office
from app.core.config import configuration
from app.entities import AuditLog, DocumentVersion, IndexTask, OfficeEdit, UserSession, now
from app.extensions import db
from app.http import ApiError
from app.integrations import onlyoffice
from app.storage import StorageError

setup = creation
SECRET = "onlyoffice-test-secret-not-used-outside-pytest"


def test_office_testing_ignores_host_service_and_credentials(monkeypatch):
    monkeypatch.setenv("ONLYOFFICE_ENABLED", "true")
    monkeypatch.setenv("ONLYOFFICE_API_URL", "http://host.invalid")
    monkeypatch.setenv("ONLYOFFICE_INTERNAL_URL", "http://docs.invalid")
    monkeypatch.setenv("ONLYOFFICE_JWT_SECRET", SECRET)
    config = configuration({"TESTING": True, "JWT_SECRET_KEY": "test-app-secret" * 3})
    assert config["ONLYOFFICE_ENABLED"] is False
    assert not config["ONLYOFFICE_JWT_SECRET"]
    assert not config["ONLYOFFICE_API_URL"]
    assert config["ONLYOFFICE_INTERNAL_URL"] == "http://127.0.0.1:8088"


def sample():
    document = Document()
    paragraph = document.add_paragraph("保留正文和批注")
    document.add_comment(paragraph.runs[0], text="保留原批注", author="测试")
    document.add_table(1, 1).cell(0, 0).add_table(1, 1).cell(0, 0).text = "嵌套表格"
    output = BytesIO()
    document.save(output)
    return output.getvalue()


@pytest.fixture
def opened(client, app, setup, monkeypatch):
    grant_documents(app)
    app.config.update(
        ONLYOFFICE_ENABLED=True, ONLYOFFICE_JWT_SECRET=SECRET, ONLYOFFICE_API_URL="http://api:5000"
    )
    monkeypatch.setattr(office, "read_object", controller.read_object)
    response, _ = create(client, setup, format="docx", content=word_content())
    result = response.json["data"]
    endpoint = f"/api/v1/documents/{result['document']['id']}/office"
    base = result["version"]["id"]
    source = sample()
    setup["objects"][next(iter(setup["objects"]))] = source
    commands = []
    monkeypatch.setattr(onlyoffice, "force_save", lambda key, req: commands.append((key, req)))

    def open_document(mode):
        return client.post(
            endpoint, headers=setup["headers"], json={"version_id": base, "mode": mode}
        )

    edit = open_document("edit").json["data"]
    edit_url = "/api/v1/office/edits/" + edit["edit_id"]

    def notify(status=6, **updates):
        key, req = commands[-1]
        callback = "/api/v1/office/callback/" + str(UUID(key))
        payload = {
            "key": key,
            "status": status,
            "forcesavetype": 0,
            "userdata": str(req),
            "url": "https://office/onlyoffice/cache/files/result.docx?signature=fixture",
            **updates,
        }
        auth = jwt.encode({"payload": payload}, SECRET, algorithm="HS256")
        return client.post(callback, headers={"Authorization": "Bearer " + auth}, json=payload)

    return open_document, edit_url, edit, source, commands, notify


def test_preview_is_readonly_and_source_is_bound_to_login(app, client, setup, opened):
    op, path, edit, source, _, _ = opened
    view = op("view").json["data"]
    assert not view["config"]["document"]["permissions"]["edit"]
    assert not view["edit_id"] and "callbackUrl" not in view["config"]["editorConfig"]
    assert view["config"]["document"]["key"] != edit["config"]["document"]["key"]
    signed = jwt.decode(edit["config"]["token"], SECRET, algorithms=["HS256"])
    assert signed["document"] == edit["config"]["document"]
    url = signed["document"]["url"]
    assert client.get(url).data == source
    assert client.get(url + "bad").status_code == 403
    assert client.get(path).status_code == 401
    assert client.get(path, headers=login(client)).status_code == 404
    with app.app_context():
        actor = db.session.get(OfficeEdit, UUID(edit["edit_id"]))
        db.session.get(UserSession, actor.session_id).revoked_at = now()
        db.session.commit()
    assert client.get(url).status_code == 403


def test_binary_roundtrip_idempotency_and_callback_auth(client, app, setup, opened, monkeypatch):
    op, path, edit, source, commands, notify = opened
    headers = setup["headers"]
    result = sample()
    document = Document(BytesIO(result))
    document.add_paragraph("已修改")
    out = BytesIO()
    document.save(out)
    actual = out.getvalue()
    monkeypatch.setattr(onlyoffice, "download_file", lambda *args: actual)
    for _ in range(2):
        assert client.post(path + "/save", headers=headers).json["data"]["status"] == "SAVING"
    assert len(commands) == 1
    callback = urlsplit(edit["config"]["editorConfig"]["callbackUrl"]).path
    assert client.post(callback, json={"status": 6}).status_code == 403
    assert notify(key="other").status_code == 403
    assert notify(status=2).json == {"error": 0}
    assert notify(userdata=str(uuid4())).json == {"error": 0}
    assert client.delete(path, headers=headers).status_code == 409
    assert len(setup["objects"]) == 1
    for _ in range(2):
        assert notify().json == {"error": 0}
    saved = client.get(path, headers=headers).json["data"]
    assert saved["version_id"] == str(commands[0][1]) and saved["status"] == "SAVED"
    assert client.post(path + "/save", headers=headers).json["data"] == saved
    assert len(commands) == 1 and setup["schedule"].call_count == 2
    assert list(setup["objects"].values()) == [source, actual]
    assert op("edit").status_code == 409 and op("view").status_code == 200
    with app.app_context():
        for model in (DocumentVersion, IndexTask):
            assert db.session.scalar(db.select(db.func.count()).select_from(model)) == 2


def test_discard_and_late_callbacks_never_publish(client, opened, setup):
    _, path, edit, _, commands, notify = opened
    commands.append((UUID(edit["edit_id"]).hex, uuid4()))
    assert client.delete(path, headers=setup["headers"]).json["data"]["status"] == "CANCELLED"
    assert client.post(path + "/save", headers=setup["headers"]).status_code == 409
    assert notify(status=2).json == notify().json == {"error": 0}
    assert len(setup["objects"]) == 1


def test_failed_write_does_not_create_a_version(client, opened, setup, monkeypatch):
    _, path, _, _, commands, notify = opened
    monkeypatch.setattr(onlyoffice, "download_file", lambda *args: sample())
    with monkeypatch.context() as patch:
        patch.setattr(
            controller, "put_object", lambda *a, **kw: (_ for _ in ()).throw(StorageError("不可用"))
        )
        client.post(path + "/save", headers=setup["headers"])
        assert notify().json == {"error": 1}
    assert len(setup["objects"]) == 1
    assert client.get(path, headers=setup["headers"]).json["data"]["status"] == "FAILED"
    client.post(path + "/save", headers=setup["headers"])
    assert commands[0] != commands[1]
    notify(userdata=str(commands[0][1]))
    assert len(setup["objects"]) == 1
    assert notify().json == {"error": 0}
    assert len(setup["objects"]) == 2


def test_stale_session_and_timeout(app, client, opened, setup, monkeypatch):
    op, path, edit, _, commands, notify = opened
    monkeypatch.setattr(onlyoffice, "download_file", lambda *args: sample())
    headers = setup["headers"]
    client.post(path + "/save", headers=headers)
    with app.app_context():
        db.session.get(OfficeEdit, UUID(edit["edit_id"])).updated_at = now() - timedelta(minutes=4)
        db.session.commit()
    assert client.get(path, headers=headers).json["data"]["status"] == "FAILED"
    assert notify().json == {"error": 0}
    assert len(setup["objects"]) == 1
    second = op("edit").json["data"]["edit_id"]
    client.post(path + "/save", headers=headers)
    client.post("/api/v1/office/edits/" + second + "/save", headers=headers)
    assert notify().json == {"error": 0}
    commands.pop()
    assert notify().json == {"error": 1}
    assert "新版本" in client.get(path, headers=headers).json["data"]["message"]
    assert len(setup["objects"]) == 2


def test_download_is_pinned_and_verified(app, monkeypatch):
    app.config.update(
        ONLYOFFICE_ENABLED=True,
        ONLYOFFICE_JWT_SECRET=SECRET,
        ONLYOFFICE_INTERNAL_URL="http://local:8088",
        ONLYOFFICE_API_URL="http://api",
    )
    original = sample()

    class File:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def iter_content(self, size):
            yield original

    def download(url, **kwargs):
        assert url == "http://local:8088/cache/files/abc/output.docx?sig=1"
        assert not kwargs["allow_redirects"]
        return File()

    monkeypatch.setattr(onlyoffice.requests, "get", download)
    with app.app_context():
        url = "https://external/onlyoffice/cache/files/abc/output.docx?sig=1"
        assert onlyoffice.download_file(url, len(original), ".docx") == original
        for address in (url, "https://external/other", "https://external/cache/files/%2e%2e/other"):
            with pytest.raises(ApiError):
                onlyoffice.download_file(address, 1, ".docx")
        with pytest.raises(ApiError):
            onlyoffice.validate_package(BytesIO(b"incomplete"), ".docx")


def sample_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


@pytest.mark.parametrize("extension", ["doc", "docx"])
def test_word_pdf_preview_is_private_and_does_not_publish(
    client, app, opened, setup, monkeypatch, extension
):
    with app.app_context():
        base = db.session.scalar(db.select(DocumentVersion))
        base.filename = "原稿." + extension
        endpoint = f"/api/v1/documents/{base.document_id}/office/preview"
        body = {"version_id": str(base.id)}
        db.session.commit()
    headers = setup["headers"]
    assert client.post(endpoint, json=body).status_code == 401
    unknown = {"version_id": str(uuid4())}
    assert client.post(endpoint, json=unknown, headers=headers).status_code == 404
    urls = []
    pdf = sample_pdf()

    def convert(source, old, target):
        assert (old, target) == ("." + extension, ".pdf")
        urls.append(source)
        return "http://docs/cache/files/preview.pdf"

    def download(url, limit, target):
        assert url.endswith("/preview.pdf") and target == ".pdf"
        return pdf

    monkeypatch.setattr(onlyoffice, "convert_file", convert)
    monkeypatch.setattr(onlyoffice, "download_file", download)
    response = client.post(endpoint, json=body, headers=headers)
    assert response.status_code == 200
    assert response.content_type == "application/pdf"
    assert response.cache_control.no_store and not response.cache_control.public
    assert response.data == pdf
    assert client.get(urls[0]).data == opened[3]
    with app.app_context():
        assert db.session.query(OfficeEdit).count() == 1  # created by the edit fixture
        assert db.session.query(DocumentVersion).count() == 1
        assert db.session.query(IndexTask).count() == 1


def test_word_preview_rejects_other_formats(client, app, opened, setup):
    with app.app_context():
        base = db.session.scalar(db.select(DocumentVersion))
        base.filename = "表格.xlsx"
        endpoint = f"/api/v1/documents/{base.document_id}/office/preview"
        body = {"version_id": str(base.id)}
        db.session.commit()
    assert client.post(endpoint, json=body, headers=setup["headers"]).status_code == 422


@pytest.mark.parametrize(
    "extension,kind,result,action",
    [
        ("doc", "word", "docx", "word"),
        ("xls", "cell", "xlsx", "excel"),
        ("xlsx", "cell", "xlsx", "excel"),
        ("pdf", "pdf", "pdf", "pdf"),
    ],
)
def test_file_types_and_legacy_conversion(
    app, client, setup, opened, monkeypatch, extension, kind, result, action
):
    op, _, _, _, commands, notify = opened
    with app.app_context():
        base = db.session.scalar(db.select(DocumentVersion))
        base.filename = "原稿." + extension
        db.session.commit()
    file = {"docx": sample, "xlsx": sample_xlsx, "pdf": sample_pdf}[result]()
    sources = {"xls": sample_xls, "doc": lambda: b"legacy-doc"}
    original = sources[extension]() if extension in sources else file
    setup["objects"][next(iter(setup["objects"]))] = original
    conversions = []

    def convert(source, old, target):
        conversions.append((old, target))
        return "https://docs/cache/files/result." + result

    def download(url, limit, target):
        assert target == "." + result
        return file

    monkeypatch.setattr(onlyoffice, "convert_file", convert)
    monkeypatch.setattr(onlyoffice, "download_file", download)
    view = op("view").json["data"]["config"]
    assert view["document"]["fileType"] == extension
    assert client.get(view["document"]["url"]).data == original
    assert not conversions
    edit = op("edit").json["data"]
    config = edit["config"]
    assert config["documentType"] == kind and config["document"]["fileType"] == result
    assert client.get(config["document"]["url"]).data == file
    assert conversions == ([("." + extension, "." + result)] if result != extension else [])
    path = "/api/v1/office/edits/" + edit["edit_id"]
    client.post(path + "/save", headers=setup["headers"])
    assert notify().json == {"error": 0}
    with app.app_context():
        version = db.session.get(DocumentVersion, commands[-1][1])
        assert version.filename == "原稿." + result
        assert version.minio_object_key.endswith("." + result)
        assert version.content_type == office.CONTENT_TYPES["." + result]
        assert (
            db.session.scalar(
                db.select(AuditLog).where(AuditLog.action == f"document.{action}.edit")
            ).detail["editor"]
            == "onlyoffice"
        )
    assert list(setup["objects"].values()) == [original, file]


@pytest.mark.parametrize("extension", [".docx", ".xlsx", ".pdf"])
def test_onlyoffice_file_validation(extension):
    valid = {".docx": sample, ".xlsx": sample_xlsx, ".pdf": sample_pdf}[extension]()
    wrong = sample_xlsx() if extension == ".docx" else sample()

    def check(body):
        if extension == ".pdf":
            onlyoffice.validate_pdf(BytesIO(body))
        else:
            onlyoffice.validate_package(BytesIO(body), extension)

    check(valid)
    for invalid in (wrong, valid[: len(valid) // 2], b"%PDF-1.4\nno pages\n%%EOF"):
        with pytest.raises(ApiError):
            check(invalid)


@pytest.mark.parametrize("format_name", ["docx", "xlsx"])
def test_private_draft_and_creation_permission(client, app, setup, monkeypatch, format_name):
    app.config.update(
        ONLYOFFICE_ENABLED=True, ONLYOFFICE_JWT_SECRET=SECRET, ONLYOFFICE_API_URL="http://api:5000"
    )
    headers = setup["headers"]
    alternate = login(client)
    drafts = "/api/v1/office/drafts"
    assert client.post(drafts, headers=headers, json={"format": "md"}).status_code == 422
    data = client.post(drafts, headers=headers, json={"format": format_name}).json["data"]
    assert data["config"]["document"]["fileType"] == format_name
    source = client.get(data["config"]["document"]["url"])
    assert source.status_code == 200
    onlyoffice.validate_package(BytesIO(source.data), "." + format_name)
    assert not setup["objects"]
    edit_id = data["edit_id"]
    resume = {"format": format_name, "edit_id": edit_id}
    assert client.post(drafts, headers=alternate, json=resume).status_code == 404
    file = sample() if format_name == "docx" else sample_xlsx()
    private = {}
    monkeypatch.setattr(
        office, "put_object", lambda key, data, **kwargs: private.update({key: data.read()})
    )
    monkeypatch.setattr(office, "read_object", lambda key, **kwargs: private[key])
    monkeypatch.setattr(office, "delete_object", private.pop)
    monkeypatch.setattr(onlyoffice, "download_file", lambda *args: file)
    payload = {"key": UUID(edit_id).hex, "status": 2, "url": "https://docs/cache/files/result"}
    signed = jwt.encode({"payload": payload}, SECRET, algorithm="HS256")
    url = "/api/v1/office/callback/" + edit_id
    response = client.post(url, json={"token": signed})
    assert response.json == {"error": 0}
    assert list(private.values()) == [file] and not setup["objects"]
    restored = client.post(drafts, headers=headers, json=resume).json["data"]
    assert client.get(restored["config"]["document"]["url"]).data == file
    assert restored["edit_id"] != edit_id
    assert client.get(data["config"]["document"]["url"]).status_code == 403
    path = "/api/v1/office/edits/" + restored["edit_id"]
    assert client.post(path + "/save", headers=headers, json={}).status_code == 422

    def unchanged(*args):
        raise ApiError("无新增修改", 409, 40904)

    monkeypatch.setattr(onlyoffice, "force_save", unchanged)
    for _ in range(2):
        saved = client.post(
            path + "/save",
            headers=headers,
            json={"knowledge_base_id": setup["base_id"], "title": "新文档"},
        ).json["data"]
        assert saved["status"] == "SAVED"
        assert saved["document_id"] == restored["edit_id"]
    assert list(setup["objects"].values()) == [file] and not private
    assert setup["schedule"].call_count == 1
    document_id = saved["document_id"]
    assert client.get("/api/v1/documents/" + document_id, headers=headers).status_code == 403
    result = client.get("/api/v1/documents/created/" + document_id, headers=headers)
    assert result.json["data"]["version"]["filename"] == "新文档." + format_name


def test_no_publication_on_draft_cancellation(client, app, setup):
    app.config.update(
        ONLYOFFICE_ENABLED=True, ONLYOFFICE_JWT_SECRET=SECRET, ONLYOFFICE_API_URL="http://api:5000"
    )
    headers = setup["headers"]
    draft = client.post("/api/v1/office/drafts", headers=headers, json={"format": "docx"}).json[
        "data"
    ]
    path = "/api/v1/office/edits/" + draft["edit_id"]
    assert client.delete(path, headers=headers).json["data"]["status"] == "CANCELLED"
    assert client.get(draft["config"]["document"]["url"]).status_code == 403
    assert client.post(path + "/save", headers=headers, json={}).status_code == 409
    assert not setup["objects"]
