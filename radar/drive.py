"""Google Drive: два режима авторизации.

1. GOOGLE_OAUTH_TOKEN_JSON — от имени обычного пользователя (личный «Мой диск»).
   Токен получают командой `python -m radar auth`. Scopes: drive.file (создавать и менять только свои файлы)
   и drive.readonly (читать файлы, которые UA-менеджер вручную кладёт в «03 Креативы Yolla»).
   Старый токен только с drive.file продолжает работать, но ручные загрузки не видит.
2. GOOGLE_SERVICE_ACCOUNT_JSON — сервисный аккаунт, работает только с Shared Drive.
Значение переменной — сам JSON или base64 от него.
"""
from __future__ import annotations

import base64
import json
import mimetypes
import os
from pathlib import Path

OAUTH_SCOPES = ["https://www.googleapis.com/auth/drive.file",
                "https://www.googleapis.com/auth/drive.readonly"]
READ_SCOPES = {"https://www.googleapis.com/auth/drive.readonly", "https://www.googleapis.com/auth/drive"}
SA_SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER = "application/vnd.google-apps.folder"


def _env_json(name: str) -> dict | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    if not raw.startswith("{"):
        raw = base64.b64decode(raw).decode()
    return json.loads(raw)


def auth_mode() -> str | None:
    if os.environ.get("GOOGLE_OAUTH_TOKEN_JSON"):
        return "oauth"
    if os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON"):
        return "service_account"
    return None


class Drive:
    def __init__(self, creds=None):
        from googleapiclient.discovery import build

        if creds is None:
            mode = auth_mode()
            if mode == "oauth":
                from google.oauth2.credentials import Credentials
                info = _env_json("GOOGLE_OAUTH_TOKEN_JSON")
                # scopes берём из самого токена: запрос лишних при обновлении даёт invalid_scope
                creds = Credentials.from_authorized_user_info(info, info.get("scopes") or OAUTH_SCOPES[:1])
            elif mode == "service_account":
                from google.oauth2 import service_account
                creds = service_account.Credentials.from_service_account_info(
                    _env_json("GOOGLE_SERVICE_ACCOUNT_JSON"), scopes=SA_SCOPES)
            else:
                raise SystemExit("Не задан ни GOOGLE_OAUTH_TOKEN_JSON, ни GOOGLE_SERVICE_ACCOUNT_JSON")
        self.creds = creds
        self.svc = build("drive", "v3", credentials=creds, cache_discovery=False)

    def can_read_manual_uploads(self) -> bool:
        """Видит ли радар файлы, загруженные в его папки людьми (а не им самим)."""
        scopes = set(getattr(self.creds, "scopes", None) or getattr(self.creds, "_scopes", None) or [])
        return bool(scopes & READ_SCOPES) or not hasattr(self.creds, "refresh_token")  # сервисный аккаунт видит всё

    def _find(self, name: str, parent: str, mime: str | None = None) -> str | None:
        q = f"name = '{name.replace(chr(39), chr(92) + chr(39))}' and '{parent}' in parents and trashed = false"
        if mime:
            q += f" and mimeType = '{mime}'"
        res = self.svc.files().list(q=q, fields="files(id)", supportsAllDrives=True,
                                    includeItemsFromAllDrives=True, corpora="allDrives").execute()
        files = res.get("files", [])
        return files[0]["id"] if files else None

    def folder(self, name: str, parent: str) -> str:
        fid = self._find(name, parent, FOLDER)
        if fid:
            return fid
        meta = {"name": name, "mimeType": FOLDER, "parents": [parent]}
        return self.svc.files().create(body=meta, fields="id", supportsAllDrives=True).execute()["id"]

    def upload(self, path: Path, parent: str, name: str | None = None,
               convert_to: str | None = None, mime: str | None = None) -> dict:
        """Загружает файл (перезаписывает одноимённый). convert_to — Google-тип (Docs/Sheets)."""
        from googleapiclient.http import MediaFileUpload

        name = name or path.name
        mime = mime or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        media = MediaFileUpload(str(path), mimetype=mime, resumable=path.stat().st_size > 5 * 2**20)
        existing = self._find(name, parent, convert_to)
        fields = "id, webViewLink"
        if existing:
            return self.svc.files().update(fileId=existing, media_body=media, fields=fields,
                                           supportsAllDrives=True).execute()
        meta = {"name": name, "parents": [parent]}
        if convert_to:
            meta["mimeType"] = convert_to
        return self.svc.files().create(body=meta, media_body=media, fields=fields,
                                       supportsAllDrives=True).execute()

    def info(self, file_id: str) -> dict:
        return self.svc.files().get(fileId=file_id, fields="name, driveId, webViewLink",
                                    supportsAllDrives=True).execute()

    def find(self, name: str, parent: str, mime: str | None = None) -> str | None:
        return self._find(name, parent, mime)

    def list(self, parent: str) -> list[dict]:
        """Файлы в папке: id, name, mimeType, webViewLink (видны только созданные этим приложением)."""
        out, token = [], None
        while True:
            res = self.svc.files().list(
                q=f"'{parent}' in parents and trashed = false", pageToken=token, pageSize=1000,
                fields="nextPageToken, files(id, name, mimeType, webViewLink, size)",
                supportsAllDrives=True, includeItemsFromAllDrives=True, corpora="allDrives").execute()
            out += res.get("files", [])
            token = res.get("nextPageToken")
            if not token:
                return out

    def download(self, file_id: str, dest: Path, export_mime: str | None = None) -> Path:
        """Скачивает файл; для Google-документов — экспорт в export_mime (например text/csv)."""
        from googleapiclient.http import MediaIoBaseDownload

        req = (self.svc.files().export_media(fileId=file_id, mimeType=export_mime) if export_mime
               else self.svc.files().get_media(fileId=file_id, supportsAllDrives=True))
        with open(dest, "wb") as f:
            dl = MediaIoBaseDownload(f, req, chunksize=16 * 2**20)
            done = False
            while not done:
                _, done = dl.next_chunk()
        return dest

    def link(self, file_id: str) -> str:
        return self.svc.files().get(fileId=file_id, fields="webViewLink",
                                    supportsAllDrives=True).execute()["webViewLink"]


DOC = "application/vnd.google-apps.document"
SHEET = "application/vnd.google-apps.spreadsheet"
