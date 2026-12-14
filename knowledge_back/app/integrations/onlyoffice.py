"""Signed ONLYOFFICE Docs requests and retrieval of completed Office files."""

from io import BytesIO
from threading import BoundedSemaphore
from urllib.parse import unquote, urlsplit
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import jwt
import requests
from flask import current_app, request
from lxml import etree
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from ..core.http import ApiError

# Conversion calls back into the same API for the source. Reserve worker
# threads for those requests and for saves, even during bursts of previews.
_conversions = BoundedSemaphore(2)


def settings():
    config = current_app.config
    secret = config["ONLYOFFICE_JWT_SECRET"]
    if not config["ONLYOFFICE_ENABLED"]:
        raise ApiError("Office 服务未开启", 404, 40401)
    if (
        len(secret) < 32
        or secret == config["JWT_SECRET_KEY"]
        or not config["ONLYOFFICE_API_URL"]
        or not config["ONLYOFFICE_INTERNAL_URL"]
    ):
        raise ApiError("Office 服务配置不完整", 503, 50301)
    return config


def signed(payload):
    return jwt.encode(payload, settings()["ONLYOFFICE_JWT_SECRET"], algorithm="HS256")


def callback_payload():
    """Only use claims covered by the outbox signature, never unsigned body fields."""
    secret = settings()["ONLYOFFICE_JWT_SECRET"]
    header = request.headers.get("Authorization", "")
    data = request.get_json(silent=True)
    token = (
        header.removeprefix("Bearer ")
        if header
        else (data or {}).get("token")
        if isinstance(data, dict)
        else None
    )
    try:
        claims = jwt.decode(token, secret, algorithms=["HS256"], leeway=30)
    except jwt.InvalidTokenError:
        raise ApiError("Office 回调签名无效", 403, 40301) from None
    payload = claims.get("payload", claims)
    if not isinstance(payload, dict) or type(payload.get("status")) is not int:
        raise ApiError("Office 回调内容无效", 403, 40301)
    return payload


def force_save(key, request_id):
    payload = {"c": "forcesave", "key": key, "userdata": str(request_id)}
    url = settings()["ONLYOFFICE_INTERNAL_URL"] + "/command"
    try:
        with requests.post(
            url, json={**payload, "token": signed(payload)}, timeout=(4, 15), allow_redirects=False
        ) as response:
            response.raise_for_status()
            result = response.json()
    except (requests.RequestException, ValueError):
        raise ApiError("文档服务暂时无法连接，请保留编辑页面后重试", 503, 50301) from None
    code = result.get("error") if isinstance(result, dict) else None
    if code == 4:
        raise ApiError("文档服务尚未收到新的修改，请等待同步后重试", 409, 40904)
    if code != 0:
        current_app.logger.warning("Office force save failed code=%s", code)
        raise ApiError("文档服务未能生成文件，请保留编辑页面后重试", 503, 50301)


def convert_file(source_url, extension, output):
    """Render Word previews or upgrade legacy DOC/XLS files before editing."""
    payload = {
        "key": uuid4().hex,
        "filetype": extension[1:],
        "outputtype": output[1:],
        "url": source_url,
    }
    if not _conversions.acquire(blocking=False):
        raise ApiError("文档转换服务繁忙，请稍候重试", 503, 50301)
    try:
        with requests.post(
            settings()["ONLYOFFICE_INTERNAL_URL"] + "/converter",
            json={**payload, "token": signed(payload)},
            headers={"Accept": "application/json"},
            timeout=(4, 90),
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            result = response.json()
    except (requests.RequestException, ValueError):
        raise ApiError("文档转换服务暂不可用，请稍后重试", 503, 50301) from None
    finally:
        _conversions.release()
    if not isinstance(result, dict) or not result.get("endConvert") or not result.get("fileUrl"):
        raise ApiError("文档转换失败，请检查文件格式及密码保护", 422, 42202)
    return result["fileUrl"]


def download_file(file_url, limit, extension):
    # The browser and the command service have different public/private names.
    # Only retrieve a signed cache path on the configured internal service.
    try:
        url = urlsplit(file_url if isinstance(file_url, str) else "")
    except ValueError:
        raise ApiError("文档服务返回的文件地址无效", 422, 42202) from None
    path = url.path.removeprefix("/onlyoffice")
    if (
        url.scheme not in ("http", "https")
        or not url.netloc
        or not path.startswith("/cache/files/")
        or ".." in unquote(path)
        or "\\" in unquote(path)
    ):
        raise ApiError("文档服务返回的文件地址无效", 422, 42202)
    address = settings()["ONLYOFFICE_INTERNAL_URL"] + path + "?" + url.query
    stream = BytesIO()
    try:
        with requests.get(address, stream=True, timeout=(4, 45), allow_redirects=False) as response:
            if response.status_code != 200:
                raise ApiError("文档服务未返回已保存的文件，请重试", 503, 50301)
            for block in response.iter_content(256 * 1024):
                if stream.tell() + len(block) > limit:
                    raise ApiError("文档超过允许保存的大小", 422, 42202)
                stream.write(block)
    except requests.RequestException:
        raise ApiError("获取保存结果失败，请保留编辑页面后重试", 503, 50301) from None
    stream.seek(0)
    if extension == ".pdf":
        validate_pdf(stream)
    else:
        validate_package(stream, extension)
    return stream.getvalue()


def validate_pdf(stream):
    try:
        if stream.read(5) != b"%PDF-" or not stream.getvalue().rstrip().endswith(b"%%EOF"):
            raise ValueError
        reader = PdfReader(stream)
        if reader.is_encrypted or not len(reader.pages):
            raise ValueError
    except (PyPdfError, ValueError, KeyError, TypeError, OSError, IndexError):
        raise ApiError("保存结果不是完整的 PDF，原文件已保留", 422, 42202) from None


def validate_package(stream, extension):
    # Check the envelope without reserializing any part or interpreting the layout.
    if extension == ".xlsx":
        part, root_name, required = "xl/workbook.xml", "workbook", "sheets"
        kind = "spreadsheetml.sheet"
    elif extension == ".docx":
        part, root_name, required = "word/document.xml", "document", "body"
        kind = "wordprocessingml.document"
    else:
        raise ApiError("不支持此保存格式", 422, 42202)
    try:
        with ZipFile(stream) as archive:
            if (
                len(archive.infolist()) > 20000
                or sum(item.file_size for item in archive.infolist()) > 1024**3
                or archive.getinfo(part).file_size > 128 * 1024**2
                or archive.getinfo("[Content_Types].xml").file_size > 4 * 1024**2
                or archive.testzip() is not None
            ):
                raise ValueError
            parser = etree.XMLParser(resolve_entities=False, no_network=True)
            types = etree.fromstring(archive.read("[Content_Types].xml"), parser)
            main = f"application/vnd.openxmlformats-officedocument.{kind}.main+xml"
            if not any(
                item.get("PartName") == "/" + part and item.get("ContentType") == main
                for item in types
            ):
                raise ValueError
            root = etree.fromstring(archive.read(part), parser)
            if etree.QName(root).localname != root_name or root.find("{*}" + required) is None:
                raise ValueError
    except (BadZipFile, KeyError, ValueError, RuntimeError, OSError, etree.XMLSyntaxError):
        label = extension[1:].upper()
        raise ApiError(f"保存结果不是完整的 {label}，原文件已保留", 422, 42202) from None
