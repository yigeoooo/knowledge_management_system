"""Open immutable file versions and publish an explicit ONLYOFFICE save exactly once."""

from datetime import timedelta
from io import BytesIO
from pathlib import PurePath
from uuid import UUID, uuid4

from flask import Blueprint, Response, current_app, g, request, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer

from ...application.documents.service import (
    CONTENT_TYPES,
    _api_storage,
    _find_document,
    _find_knowledge_base,
    _find_version,
    _max_document_size,
    _text,
    _uuid,
)
from ...core.extensions import db
from ...core.http import ApiError, success
from ...entities import OfficeEdit, User, UserSession, now
from ...integrations import onlyoffice
from ...integrations.storage.minio_adapter import (
    StorageError,
    delete_object,
    put_object,
    read_object,
)
from ...security.permissions import ensure_active, require_page_access
from ..auth.controller import page_required
from .controller import is_latest_version, store_created_document, store_edited_version

office = Blueprint("office", __name__, url_prefix="/api/v1")
SAVE_TIMEOUT = timedelta(seconds=120)


# The result type is determined by the immutable source, never by callback metadata.
FORMATS = {
    ".doc": ("word", ".docx"),
    ".docx": ("word", ".docx"),
    ".xls": ("cell", ".xlsx"),
    ".xlsx": ("cell", ".xlsx"),
    ".pdf": ("pdf", ".pdf"),
}


def _office_version(document_id, version_id):
    version = _find_version(_uuid(version_id, "版本 ID"), document_id=document_id)
    if PurePath(version.filename).suffix.lower() not in FORMATS:
        raise ApiError("不支持该文档格式", 422, 42202)
    if version.status in {"PENDING_UPLOAD", "ARCHIVED"}:
        raise ApiError("该版本尚未上传完成或已归档", 409, 40901)
    return version


def _source_signer():
    return URLSafeTimedSerializer(current_app.config["JWT_SECRET_KEY"], salt="office-source-v1")


def _actor(session_id, *, creating=False):
    session = db.session.scalar(
        db.select(UserSession).where(
            UserSession.id == session_id,
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now(),
        )
    )
    if session is None:
        raise ApiError("编辑会话已失效，请重新登录", 403, 40301)
    g.user = db.session.get(User, session.user_id)
    ensure_active(g.user)
    require_page_access("/create-document" if creating else "/documents")


def _check_base(document_id, version_id):
    if not is_latest_version(document_id, version_id):
        raise ApiError("已有新版本。请保留修改并下载副本，重新打开最新版本。", 409, 40901)


def _office_source(document_id, version_id, *, editing):
    document = _find_document(document_id, include_archived=not editing)
    _find_knowledge_base(document.knowledge_base_id)
    version = _office_version(document_id, version_id)
    grant = [str(g.auth_session.id), str(document.id), str(version.id)]
    return version, grant


@office.post("/documents/<uuid:document_id>/office/preview")
@page_required("/documents")
def word_preview(document_id):
    """Render a read-only snapshot without loading the editor's fonts in the browser."""
    config = onlyoffice.settings()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ApiError("请选择文档版本", 422, 42202)
    version, grant = _office_source(document_id, body.get("version_id"), editing=False)
    extension = PurePath(version.filename).suffix.lower()
    if extension not in (".doc", ".docx"):
        raise ApiError("快速预览仅适用于 Word 文档", 422, 42202)
    token = _source_signer().dumps(grant)
    source_url = config["ONLYOFFICE_API_URL"] + url_for("office.source", token=token)
    db.session.rollback()
    converted = onlyoffice.convert_file(source_url, extension, ".pdf")
    pdf = onlyoffice.download_file(converted, _max_document_size(), ".pdf")
    response = Response(pdf, mimetype="application/pdf")
    response.headers["Content-Disposition"] = 'inline; filename="preview.pdf"'
    return response


@office.post("/documents/<uuid:document_id>/office")
@page_required("/documents")
def open_office(document_id):
    config = onlyoffice.settings()
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("mode") not in ("edit", "view"):
        raise ApiError("请选择预览或编辑", 422, 42202)
    editing = body["mode"] == "edit"
    version, grant = _office_source(document_id, body.get("version_id"), editing=editing)
    api_url = config["ONLYOFFICE_API_URL"]
    token = _source_signer().dumps(grant)
    extension = PurePath(version.filename).suffix.lower()
    title = version.filename
    edit_id = None
    if editing:
        _check_base(document_id, version.id)
        output = FORMATS[extension][1]
        if output != extension:
            source_url = api_url + url_for("office.source", token=token)
            converted = onlyoffice.convert_file(source_url, extension, output)
            token = _source_signer().dumps([*grant, converted])
            extension = output
            title = PurePath(title).stem + output
        _expire_edits()
        edit_id = uuid4()
        db.session.add(
            OfficeEdit(id=edit_id, session_id=g.auth_session.id, base_version_id=version.id)
        )
    return _editor(title, extension, token, edit_id)


def _remove_draft(key):
    if key:
        try:
            delete_object(key)
        except StorageError:
            current_app.logger.warning("Office draft removal failed")


def _expire_edits():
    # Login sessions expire after seven days. Sweep a small batch on subsequent opens.
    rows = db.session.scalars(
        db.select(OfficeEdit)
        .where(
            OfficeEdit.updated_at
            < now() - timedelta(days=current_app.config["REFRESH_TOKEN_DAYS"] + 1)
        )
        .limit(20)
        .with_for_update(skip_locked=True)
    )
    for row in rows:
        _remove_draft((row.draft or {}).get("key"))
        db.session.delete(row)


@office.post("/office/drafts")
@page_required("/create-document")
def open_draft():
    onlyoffice.settings()
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("format") not in ("docx", "xlsx"):
        raise ApiError("请选择 Word 或 Excel 格式", 422, 42202)
    _expire_edits()
    draft = {"format": body["format"]}
    edit = None
    if body.get("edit_id"):
        edit = _edit(_uuid(body["edit_id"], "草稿编号"), lock=True, owner=True)
        if not edit.draft or edit.draft["format"] != body["format"]:
            raise ApiError("草稿格式不匹配", 409, 40901)
        if edit.status in ("SAVED", "SAVING"):
            return _result(edit)
        if edit.status == "CANCELLED":
            raise ApiError("该草稿已取消", 409, 40901)
        if edit.draft.get("key"):
            # A closed editor has a finished snapshot. Rotate the Docs cache key.
            draft["key"] = edit.draft["key"]
            edit.draft = {"format": body["format"]}
            edit.status = "CANCELLED"
            edit = None
    if edit is None:
        edit = OfficeEdit(id=uuid4(), session_id=g.auth_session.id, draft=draft)
        db.session.add(edit)
    token = _source_signer().dumps([str(g.auth_session.id), str(edit.id)])
    extension = "." + body["format"]
    return _editor("未命名" + extension, extension, token, edit.id)


def _draft_source(session_id, edit_id):
    _actor(session_id, creating=True)
    edit = _edit(edit_id)
    if edit.session_id != session_id or not edit.draft or edit.status in ("SAVED", "CANCELLED"):
        raise ApiError("草稿已失效", 403, 40301)
    extension = "." + edit.draft["format"]
    if edit.draft.get("key"):
        data = _api_storage(read_object, edit.draft["key"], max_size=_max_document_size())
    else:
        stream = BytesIO()
        if extension == ".docx":
            from docx import Document

            Document().save(stream)
        else:
            from openpyxl import Workbook

            Workbook().save(stream)
        data = stream.getvalue()
    return Response(data, content_type=CONTENT_TYPES[extension])


def _editor(title, extension, token, edit_id):
    api_url = onlyoffice.settings()["ONLYOFFICE_API_URL"]
    editing = edit_id is not None
    editor = {
        "mode": "edit" if editing else "view",
        "lang": "zh-CN",
        "user": {"id": str(g.user.id), "name": g.user.display_name or g.user.username},
        "customization": {"autosave": True, "forcesave": False, "plugins": False},
    }
    if editing:
        editor["callbackUrl"] = api_url + url_for("office.callback", edit_id=edit_id)
    # Each editor has its own cache. A discarded tab cannot change a later session.
    payload = {
        "documentType": FORMATS[extension][0],
        "document": {
            "fileType": extension[1:],
            "key": (edit_id or uuid4()).hex,
            "title": title,
            "url": api_url + url_for("office.source", token=token),
            "permissions": {
                "edit": editing,
                "review": editing,
                "comment": editing,
                "download": True,
            },
        },
        "editorConfig": editor,
    }
    result = {
        "edit_id": str(edit_id) if editing else None,
        "config": {**payload, "token": onlyoffice.signed(payload)},
    }
    if editing:
        db.session.commit()
    return success(result)


@office.get("/office/source")
def source():
    onlyoffice.settings()
    try:
        grant = _source_signer().loads(request.args.get("token", ""), max_age=600)
        if len(grant) == 2:
            return _draft_source(*map(UUID, grant))
        session_id, document_id, version_id = map(UUID, grant[:3])
    except (BadSignature, TypeError, ValueError):
        raise ApiError("文档链接已失效，请重新打开", 403, 40301) from None
    _actor(session_id)
    document = _find_document(document_id, include_archived=True)
    _find_knowledge_base(document.knowledge_base_id)
    version = _office_version(document_id, version_id)
    if len(grant) == 4:
        output = FORMATS[PurePath(version.filename).suffix.lower()][1]
        content = onlyoffice.download_file(grant[3], _max_document_size(), output)
        return Response(content, content_type=CONTENT_TYPES[output])
    data = _api_storage(
        read_object,
        version.minio_object_key,
        bucket=version.minio_bucket,
        max_size=_max_document_size(),
    )
    return Response(data, content_type=CONTENT_TYPES[PurePath(version.filename).suffix.lower()])


def _edit(edit_id, *, lock=False, owner=False):
    query = db.select(OfficeEdit).where(OfficeEdit.id == edit_id)
    if owner:
        query = query.where(OfficeEdit.session_id == g.auth_session.id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    edit = db.session.scalar(query)
    if edit is None:
        raise ApiError("未找到该编辑会话", 404, 40401)
    if owner:
        require_page_access("/create-document" if edit.draft else "/documents")
    return edit


def _result(edit):
    return success(
        {
            "status": edit.status,
            "document_id": str(edit.id) if edit.draft and edit.status == "SAVED" else None,
            "version_id": str(edit.request_id) if edit.status == "SAVED" else None,
            "message": edit.error_message,
        }
    )


def _fail(edit_id, request_id, message):
    db.session.rollback()
    edit = _edit(edit_id, lock=True)
    if edit.request_id == request_id and edit.status == "SAVING":
        edit.status = "FAILED"
        edit.error_message = message
        db.session.commit()
    return edit


@office.route("/office/edits/<uuid:edit_id>", methods=["GET", "DELETE"])
@page_required("/documents", "/create-document")
def edit_status(edit_id):
    edit = _edit(edit_id, owner=True, lock=True)
    if (
        edit.status == "SAVING"
        and now() - edit.updated_at.replace(tzinfo=now().tzinfo) > SAVE_TIMEOUT
    ):
        edit.status = "FAILED"
        edit.error_message = "文档服务响应超时，请保留编辑页面后重试"
    remove_key = None
    if request.method == "DELETE":
        if edit.status in ("SAVING", "SAVED"):
            raise ApiError("保存已提交，请先确认保存结果", 409, 40901)
        edit.status = "CANCELLED"
        if edit.draft:
            remove_key = edit.draft.get("key")
            edit.draft = {"format": edit.draft["format"]}
    if db.session.is_modified(edit):
        db.session.commit()
        _remove_draft(remove_key)
    return _result(edit)


@office.post("/office/edits/<uuid:edit_id>/save")
@page_required("/documents", "/create-document")
def save(edit_id):
    onlyoffice.settings()
    edit = _edit(edit_id, owner=True, lock=True)
    if edit.status in ("SAVING", "SAVED"):
        return _result(edit)
    if edit.status == "CANCELLED":
        raise ApiError("该编辑会话已取消", 409, 40901)
    if edit.draft:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ApiError("请填写文档标题和知识库", 422, 42202)
        title = _text(body.get("title"), "文档标题", 200)
        kb = _find_knowledge_base(_uuid(body.get("knowledge_base_id"), "知识库 ID"))
        edit.draft = {**edit.draft, "title": title, "knowledge_base_id": str(kb.id)}
    else:
        base = _find_version(edit.base_version_id)
        document = _find_document(base.document_id)
        _find_knowledge_base(document.knowledge_base_id)
        _check_base(document.id, base.id)
    request_id = uuid4()
    edit.request_id = request_id
    edit.status = "SAVING"
    edit.error_message = None
    # Release the row before a different worker can receive the callback.
    db.session.commit()
    try:
        onlyoffice.force_save(edit_id.hex, request_id)
    except ApiError as error:
        if error.code == 40904 and edit.draft and edit.draft.get("key"):
            edit = _edit(edit_id, owner=True, lock=True)
            if edit.status == "SAVING" and edit.request_id == request_id:
                try:
                    content = _api_storage(
                        read_object, edit.draft["key"], max_size=_max_document_size()
                    )
                    _publish_draft(edit, content)
                except ApiError as failure:
                    return _result(_fail(edit_id, request_id, failure.message))
                except Exception as failure:  # noqa: BLE001 - leave the editor usable for retry
                    current_app.logger.error("Office draft failed type=%s", type(failure).__name__)
                    return _result(_fail(edit_id, request_id, "草稿保存失败，请重试"))
            return _result(edit)
        return _result(_fail(edit_id, request_id, error.message))
    return _result(_edit(edit_id, owner=True))


def _publish_draft(edit, content):
    data = edit.draft
    kb = _find_knowledge_base(UUID(data["knowledge_base_id"]))
    edit.status = "SAVED"
    edit.draft = {"format": data["format"]}
    store_created_document(
        edit.id,
        edit.request_id,
        kb.id,
        data["title"],
        data["format"],
        content,
        {"editor": "onlyoffice"},
    )
    _remove_draft(data.get("key"))


def _keep_draft(edit_id, data):
    edit = _edit(edit_id)
    if not edit.draft or edit.status not in ("OPEN", "FAILED"):
        return
    _actor(edit.session_id, creating=True)
    extension = "." + edit.draft["format"]
    db.session.rollback()
    content = onlyoffice.download_file(data.get("url"), _max_document_size(), extension)
    edit = _edit(edit_id, lock=True)
    if edit.status not in ("OPEN", "FAILED"):
        return
    _actor(edit.session_id, creating=True)
    key = f"office-drafts/{edit.session_id}/{edit.id}{extension}"
    _api_storage(
        put_object,
        key,
        BytesIO(content),
        length=len(content),
        content_type=CONTENT_TYPES[extension],
    )
    old = edit.draft.get("key")
    edit.draft = {"format": edit.draft["format"], "key": key}
    db.session.commit()
    if old != key:
        _remove_draft(old)


@office.post("/office/callback/<uuid:edit_id>")
def callback(edit_id):
    data = onlyoffice.callback_payload()
    if data.get("key") != edit_id.hex:
        raise ApiError("回调与编辑会话不匹配", 403, 40301)
    # Closing may preserve a private creation draft, never a published version.
    if data["status"] == 2:
        _keep_draft(edit_id, data)
        return {"error": 0}
    if data["status"] not in (6, 7) or data.get("forcesavetype") != 0:
        return {"error": 0}
    request_id = _uuid(data.get("userdata"), "保存请求")
    edit = _edit(edit_id)
    if edit.status != "SAVING" or edit.request_id != request_id:
        return {"error": 0}
    if data["status"] == 7:
        _fail(edit_id, request_id, "文档服务生成文件失败，请重试")
        return {"error": 0}
    try:
        _actor(edit.session_id, creating=bool(edit.draft))
        if edit.draft:
            output = "." + edit.draft["format"]
        else:
            base = _find_version(edit.base_version_id)
            output = FORMATS[PurePath(base.filename).suffix.lower()][1]
        db.session.rollback()
        content = onlyoffice.download_file(data.get("url"), _max_document_size(), output)
        edit = _edit(edit_id, lock=True)
        if edit.status != "SAVING" or edit.request_id != request_id:
            return {"error": 0}
        _actor(edit.session_id, creating=bool(edit.draft))
        if edit.draft:
            _publish_draft(edit, content)
            return {"error": 0}
        base = _find_version(edit.base_version_id)
        document = _find_document(base.document_id, lock=True)
        _find_knowledge_base(document.knowledge_base_id)
        _check_base(document.id, base.id)
        edit.status = "SAVED"
        store_edited_version(document, base, request_id, content, {"editor": "onlyoffice"})
    except ApiError as error:
        _fail(edit_id, request_id, error.message)
        return {"error": 1}
    except Exception as error:  # noqa: BLE001 - report the failure to the waiting browser
        current_app.logger.error("Office commit failed type=%s", type(error).__name__)
        _fail(edit_id, request_id, "新版本保存失败，请重试")
        return {"error": 1}
    return {"error": 0}
