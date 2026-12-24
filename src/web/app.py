"""FastAPI application, optional password auth, and REST endpoints for Data Hub."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from src.core.cd2_client import Cd2Error
from src.core.database import DatabaseError
from src.core.exporter import ExportError
from src.web.state import WebAppService, safe_filename

STATIC_DIR = Path(__file__).resolve().parent / "static"
_SESSION_COOKIE = "data_hub_session"
_AUTH_TOKEN_TTL_OK = "ok"
logger = logging.getLogger(__name__)


def _make_session_token(password: str, secret_key: str) -> str:
    mac = hmac.new(
        secret_key.encode("utf-8"),
        f"auth:{password}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return mac


def _is_authenticated(request: Request, password: str, secret_key: str) -> bool:
    if not password:
        return True
    token = request.cookies.get(_SESSION_COOKIE, "")
    if not token:
        return False
    expected = _make_session_token(password, secret_key)
    return hmac.compare_digest(token, expected)


async def _save_uploads(files: list[UploadFile], target_dir: Path) -> list[Path]:
    saved: list[Path] = []
    used_names: set[str] = set()
    for idx, uf in enumerate(files, start=1):
        if not uf.filename:
            continue
        raw_name = safe_filename(uf.filename, f"upload_{idx}.bin")
        candidate = raw_name
        if candidate.lower() in used_names:
            stem = Path(raw_name).stem
            ext = Path(raw_name).suffix
            n = 2
            while f"{stem}_{n}{ext}".lower() in used_names:
                n += 1
            candidate = f"{stem}_{n}{ext}"
        used_names.add(candidate.lower())
        dest = target_dir / candidate
        with open(dest, "wb") as out:
            while True:
                chunk = await uf.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        saved.append(dest)
    return saved


def _file_response_with_cleanup(path: Path, filename: str, tmp_dir: Path) -> FileResponse:
    return FileResponse(
        path=str(path),
        filename=filename,
        media_type="application/octet-stream",
        background=BackgroundTask(shutil.rmtree, tmp_dir, True),
    )


class LoginRequest(BaseModel):
    password: str = ""


class CreateDbRequest(BaseModel):
    name: str
    display_name: str = ""


class SwitchDbRequest(BaseModel):
    key: str


class RenameDbRequest(BaseModel):
    new_name: str


class RecordUpdateRequest(BaseModel):
    canonical_code: Optional[str] = None
    file_name: Optional[str] = None
    full_path: Optional[str] = None
    tags: Optional[list[str] | str] = None
    part: Optional[str] = None
    note: Optional[str] = None


class IdsRequest(BaseModel):
    ids: list[int] = Field(default_factory=list)


class PreviewTextRequest(BaseModel):
    text: str
    source_name: str = "粘贴文本"
    ignore_companion: Optional[bool] = None
    base_path: str = ""


class PreviewFolderRequest(BaseModel):
    folder_path: str
    recursive: bool = True
    ignore_companion: Optional[bool] = None


class PreviewFixRequest(BaseModel):
    parsed_index: int
    canonical_code: str


class PreviewCommitRequest(BaseModel):
    include_multiparts: bool = True
    include_db_duplicates: bool = True
    include_batch_duplicates: bool = True


class DuplicatePlanRequest(BaseModel):
    strategy: str = "keep_highest_tag_score"
    protect_multipart: bool = True
    include_multipart: bool = True
    search: str = ""


class DuplicateCleanupRequest(BaseModel):
    delete_ids: list[int] = Field(default_factory=list)


class StagedTableLoadRequest(BaseModel):
    token: str
    sheet_names: Optional[list[str]] = None
    table_indices: Optional[list[int]] = None
    has_header: bool = True
    header_row: int = 0
    include_paragraphs_as_table: bool = False


class TableUpdateRequest(BaseModel):
    name: Optional[str] = None
    rename_column: Optional[dict[str, str]] = None
    drop_columns: Optional[list[str]] = None
    move: Optional[str] = None


class SingleTableDedupRequest(BaseModel):
    mode: str = "smart_code"
    key_columns: list[str] = Field(default_factory=list)
    keep_strategy: str = "first"
    ignore_case: bool = True
    strip_whitespace: bool = True
    ignore_punctuation: bool = False


class MergedImportRequest(BaseModel):
    code_column: Optional[str] = None
    skip_existing: bool = True


class ParseTestRequest(BaseModel):
    text: str = ""


class RestoreBackupRequest(BaseModel):
    backup_name: str


class Cd2ConfigRequest(BaseModel):
    url: Optional[str] = None
    token: Optional[str] = None
    clear_token: bool = False
    pending_dir: Optional[str] = None
    library_dir: Optional[str] = None


class Cd2TestRequest(BaseModel):
    url: Optional[str] = None
    token: Optional[str] = None


class Cd2BackfillPathsRequest(BaseModel):
    base_dir: Optional[str] = None
    overwrite: bool = False


class Cd2SyncLibraryRequest(BaseModel):
    library_dir: Optional[str] = None
    import_missing: bool = False
    force_refresh: bool = False


class Cd2ScanPendingRequest(BaseModel):
    pending_dir: Optional[str] = None
    library_dir: Optional[str] = None
    force_refresh: bool = False
    recursive: bool = False


class Cd2DeleteRequest(BaseModel):
    session_id: str
    pending_paths: list[str] = Field(default_factory=list)
    library_record_ids: list[int] = Field(default_factory=list)


class Cd2MoveRequest(BaseModel):
    session_id: str
    pending_paths: list[str] = Field(default_factory=list)
    conflict_policy: str = "skip"


def create_app(
    *,
    data_dir: Optional[str | Path] = None,
    scan_roots: Optional[str] = None,
    app_password: Optional[str] = None,
) -> FastAPI:
    """Build and configure the FastAPI application."""
    service = WebAppService(data_dir=data_dir, scan_roots=scan_roots)
    password = (
        app_password
        if app_password is not None
        else os.environ.get("APP_PASSWORD", "").strip()
    )
    secret_key = secrets.token_hex(32)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            service.close()

    app = FastAPI(title="Data Hub", version=service.version, lifespan=lifespan)
    app.state.service = service

    @app.middleware("http")
    async def auth_and_error_middleware(request: Request, call_next):
        path = request.url.path
        if password and path.startswith("/api/"):
            open_paths = {"/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}
            if path not in open_paths and not _is_authenticated(request, password, secret_key):
                return JSONResponse({"detail": "未登录"}, status_code=401)
        try:
            return await call_next(request)
        except (ValueError, DatabaseError, ExportError, Cd2Error, FileNotFoundError, NotADirectoryError) as exc:
            logger.warning("%s %s -> 400: %s", request.method, path, exc)
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except InterruptedError as exc:
            logger.warning("%s %s -> 499: %s", request.method, path, exc)
            return JSONResponse({"detail": str(exc)}, status_code=499)

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def serve_index() -> HTMLResponse:
        index_file = STATIC_DIR / "index.html"
        if not index_file.is_file():
            raise HTTPException(status_code=404, detail="Web UI not found")
        return HTMLResponse(index_file.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # Health & Auth
    # ------------------------------------------------------------------

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": service.version}

    @app.get("/api/auth/status")
    def auth_status(request: Request) -> dict[str, Any]:
        return {
            "required": bool(password),
            "authenticated": _is_authenticated(request, password, secret_key),
        }

    @app.post("/api/auth/login")
    def auth_login(payload: LoginRequest) -> JSONResponse:
        if password and not hmac.compare_digest(payload.password, password):
            return JSONResponse({"detail": "密码错误"}, status_code=401)
        resp = JSONResponse({"authenticated": True})
        if password:
            resp.set_cookie(
                key=_SESSION_COOKIE,
                value=_make_session_token(password, secret_key),
                httponly=True,
                samesite="lax",
                max_age=7 * 86400,
            )
        return resp

    @app.post("/api/auth/logout")
    def auth_logout() -> JSONResponse:
        resp = JSONResponse({"authenticated": False})
        resp.delete_cookie(_SESSION_COOKIE)
        return resp

    @app.get("/api/bootstrap")
    def bootstrap() -> dict[str, Any]:
        return service.get_bootstrap_state()

    # ------------------------------------------------------------------
    # Databases
    # ------------------------------------------------------------------

    @app.get("/api/databases")
    def list_databases() -> dict[str, Any]:
        return {"databases": service.list_databases()}

    @app.post("/api/databases/create")
    def create_database(payload: CreateDbRequest) -> dict[str, Any]:
        return service.create_database(payload.name, payload.display_name)

    @app.post("/api/databases/switch")
    def switch_database(payload: SwitchDbRequest) -> dict[str, Any]:
        return service.switch_database(payload.key)

    @app.post("/api/databases/rename")
    def rename_database(payload: RenameDbRequest) -> dict[str, Any]:
        return service.rename_database(payload.new_name)

    @app.post("/api/databases/upload")
    async def upload_database(file: UploadFile = File(...)) -> dict[str, Any]:
        tmp_dir = service.create_temp_dir("db_up_")
        try:
            saved = await _save_uploads([file], tmp_dir)
            if not saved:
                raise ValueError("请选择数据库文件")
            return service.import_uploaded_database(saved[0], file.filename or saved[0].name)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @app.get("/api/databases/download")
    def download_database() -> FileResponse:
        tmp_dir = service.create_temp_dir("db_dl_")
        try:
            active_name = Path(service.db.db_path).name if not service.db.is_memory else "database.db"
            dest = tmp_dir / active_name
            service.export_active_db_snapshot(dest)
            return _file_response_with_cleanup(dest, active_name, tmp_dir)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    # ------------------------------------------------------------------
    # Library
    # ------------------------------------------------------------------

    @app.get("/api/library/records")
    def query_library_records(
        search: str = "",
        filter_mode: str = "all",
        prefix: str = "",
        source_name: str = "",
        batch_id: Optional[int] = None,
        sort_by: str = "id",
        sort_desc: bool = True,
        page: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        return service.query_library(
            search=search,
            filter_mode=filter_mode,
            prefix=prefix,
            source_name=source_name,
            batch_id=batch_id,
            sort_by=sort_by,
            sort_desc=sort_desc,
            page=page,
            page_size=page_size,
        )

    @app.get("/api/library/codes")
    def query_library_codes(
        search: str = "",
        filter_mode: str = "all",
        prefix: str = "",
        source_name: str = "",
        batch_id: Optional[int] = None,
        sort_by: str = "id",
        sort_desc: bool = True,
    ) -> dict[str, Any]:
        codes = service.query_library_codes(
            search=search,
            filter_mode=filter_mode,
            prefix=prefix,
            source_name=source_name,
            batch_id=batch_id,
            sort_by=sort_by,
            sort_desc=sort_desc,
        )
        return {"codes": codes}

    @app.put("/api/library/records/{record_id}")
    def update_library_record(record_id: int, payload: RecordUpdateRequest) -> dict[str, Any]:
        return service.update_record(
            record_id,
            canonical_code=payload.canonical_code,
            file_name=payload.file_name,
            full_path=payload.full_path,
            tags=payload.tags,
            part=payload.part,
            note=payload.note,
        )

    @app.post("/api/library/records/delete")
    def delete_library_records(payload: IdsRequest) -> dict[str, Any]:
        return service.delete_records(payload.ids)

    @app.post("/api/library/clear")
    def clear_library() -> dict[str, Any]:
        return service.clear_library()

    @app.get("/api/library/batches")
    def list_batches(limit: int = 100) -> dict[str, Any]:
        return {"batches": service.list_batches(limit=limit)}

    @app.post("/api/library/batches/{batch_id}/undo")
    def undo_batch(batch_id: int) -> dict[str, Any]:
        return service.undo_batch(batch_id)

    @app.get("/api/library/export")
    def export_library(
        fmt: str = "xlsx",
        search: str = "",
        filter_mode: str = "all",
        prefix: str = "",
        source_name: str = "",
        batch_id: Optional[int] = None,
        sort_by: str = "id",
        sort_desc: bool = True,
    ) -> FileResponse:
        ext = fmt.strip().lower()
        if ext not in ("xlsx", "csv", "txt"):
            raise ValueError(f"不支持的导出格式：{fmt}")
        tmp_dir = service.create_temp_dir("exp_lib_")
        try:
            fname = f"library_export.{ext}"
            dest = tmp_dir / fname
            service.export_library(
                ext,
                dest,
                search=search,
                filter_mode=filter_mode,
                prefix=prefix,
                source_name=source_name,
                batch_id=batch_id,
                sort_by=sort_by,
                sort_desc=sort_desc,
            )
            return _file_response_with_cleanup(dest, fname, tmp_dir)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    # ------------------------------------------------------------------
    # Server FS Browse & Batch Import
    # ------------------------------------------------------------------

    @app.get("/api/fs/browse")
    def browse_fs(path: Optional[str] = None) -> dict[str, Any]:
        return service.browse_fs(path)

    @app.post("/api/import/preview-files")
    async def preview_import_files(
        files: list[UploadFile] = File(...),
        ignore_companion: Optional[bool] = Form(None),
        base_path: str = Form(""),
    ) -> dict[str, Any]:
        tmp_dir = service.create_temp_dir("imp_files_")
        try:
            saved = await _save_uploads(files, tmp_dir)
            return service.preview_files(
                saved,
                ignore_companion=ignore_companion,
                base_path=base_path,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @app.post("/api/import/preview-text")
    def preview_import_text(payload: PreviewTextRequest) -> dict[str, Any]:
        return service.preview_text(
            payload.text,
            source_name=payload.source_name,
            ignore_companion=payload.ignore_companion,
            base_path=payload.base_path,
        )

    @app.post("/api/import/preview-folder")
    def preview_import_folder(payload: PreviewFolderRequest) -> dict[str, Any]:
        return service.preview_folder(
            payload.folder_path,
            recursive=payload.recursive,
            ignore_companion=payload.ignore_companion,
        )

    @app.patch("/api/import/preview/{preview_id}/fix")
    def fix_import_preview_item(preview_id: str, payload: PreviewFixRequest) -> dict[str, Any]:
        return service.fix_preview_item(preview_id, payload.parsed_index, payload.canonical_code)

    @app.post("/api/import/preview/{preview_id}/commit")
    def commit_import_preview(preview_id: str, payload: PreviewCommitRequest) -> dict[str, Any]:
        return service.commit_preview_session(
            preview_id,
            include_multiparts=payload.include_multiparts,
            include_db_duplicates=payload.include_db_duplicates,
            include_batch_duplicates=payload.include_batch_duplicates,
        )

    # ------------------------------------------------------------------
    # Compare
    # ------------------------------------------------------------------

    @app.post("/api/compare/db")
    async def compare_with_db_route(
        files: list[UploadFile] = File(default=[]),
        text: str = Form(""),
        ignore_companion: Optional[bool] = Form(None),
    ) -> dict[str, Any]:
        tmp_dir = service.create_temp_dir("cmp_db_")
        try:
            saved = await _save_uploads(files, tmp_dir) if files else []
            return service.compare_db(
                file_paths=saved,
                text=text,
                ignore_companion=ignore_companion,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @app.post("/api/compare/{compare_id}/import-new")
    def compare_import_new(compare_id: str) -> dict[str, Any]:
        return service.import_compare_new(compare_id)

    @app.post("/api/compare/ab")
    async def compare_ab_route(
        source_a_type: str = Form("db"),
        text_a: str = Form(""),
        files_a: list[UploadFile] = File(default=[]),
        source_b_type: str = Form("text"),
        text_b: str = Form(""),
        files_b: list[UploadFile] = File(default=[]),
        match_mode: str = Form("smart_code"),
        ignore_case: bool = Form(True),
        strip_whitespace: bool = Form(True),
        ignore_companion: Optional[bool] = Form(None),
    ) -> dict[str, Any]:
        tmp_a = service.create_temp_dir("cmp_a_")
        tmp_b = service.create_temp_dir("cmp_b_")
        try:
            saved_a = await _save_uploads(files_a, tmp_a) if files_a else []
            saved_b = await _save_uploads(files_b, tmp_b) if files_b else []
            return service.compare_ab(
                source_a_type=source_a_type,
                text_a=text_a,
                files_a=saved_a,
                source_b_type=source_b_type,
                text_b=text_b,
                files_b=saved_b,
                match_mode=match_mode,
                ignore_case=ignore_case,
                strip_whitespace=strip_whitespace,
                ignore_companion=ignore_companion,
            )
        finally:
            shutil.rmtree(tmp_a, ignore_errors=True)
            shutil.rmtree(tmp_b, ignore_errors=True)

    @app.get("/api/compare/{compare_id}/export")
    def export_compare(compare_id: str, fmt: str = "xlsx", scope: str = "all") -> FileResponse:
        ext = fmt.strip().lower()
        if ext not in ("xlsx", "csv", "txt"):
            raise ValueError(f"不支持的导出格式：{fmt}")
        tmp_dir = service.create_temp_dir("exp_cmp_")
        try:
            fname = f"compare_{scope}.{ext}"
            dest = tmp_dir / fname
            service.export_compare(compare_id, ext, scope, dest)
            return _file_response_with_cleanup(dest, fname, tmp_dir)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    # ------------------------------------------------------------------
    # Duplicates
    # ------------------------------------------------------------------

    @app.get("/api/duplicates")
    def list_duplicates(include_multipart: bool = True, search: str = "") -> dict[str, Any]:
        return service.list_duplicates(include_multipart=include_multipart, search=search)

    @app.post("/api/duplicates/plan")
    def plan_duplicates(payload: DuplicatePlanRequest) -> dict[str, Any]:
        return service.plan_duplicates(
            strategy=payload.strategy,
            protect_multipart=payload.protect_multipart,
            include_multipart=payload.include_multipart,
            search=payload.search,
        )

    @app.post("/api/duplicates/cleanup")
    def cleanup_duplicates(payload: DuplicateCleanupRequest) -> dict[str, Any]:
        return service.cleanup_duplicates(payload.delete_ids)

    @app.get("/api/duplicates/export")
    def export_duplicates(
        fmt: str = "xlsx",
        include_multipart: bool = True,
        search: str = "",
    ) -> FileResponse:
        ext = fmt.strip().lower()
        if ext not in ("xlsx", "csv"):
            raise ValueError(f"不支持的导出格式：{fmt}")
        tmp_dir = service.create_temp_dir("exp_dup_")
        try:
            fname = f"duplicates.{ext}"
            dest = tmp_dir / fname
            service.export_duplicates(ext, dest, include_multipart=include_multipart, search=search)
            return _file_response_with_cleanup(dest, fname, tmp_dir)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    # ------------------------------------------------------------------
    # Multi-Table Studio
    # ------------------------------------------------------------------

    @app.get("/api/tables")
    def list_tables() -> dict[str, Any]:
        return service.list_tables()

    @app.post("/api/tables/inspect")
    async def inspect_table(file: UploadFile = File(...)) -> dict[str, Any]:
        tmp_dir = service.create_temp_dir("tbl_ins_")
        try:
            saved = await _save_uploads([file], tmp_dir)
            if not saved:
                raise ValueError("请选择表格文件")
            return service.inspect_table_file(saved[0], file.filename or saved[0].name)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @app.post("/api/tables/upload")
    async def upload_tables(
        request: Request,
        files: list[UploadFile] = File(default=[]),
    ) -> dict[str, Any]:
        ctype = request.headers.get("content-type", "")
        if "application/json" in ctype:
            raw = await request.json()
            req = StagedTableLoadRequest.model_validate(raw)
            return service.load_staged_table(
                req.token,
                sheet_names=req.sheet_names,
                table_indices=req.table_indices,
                has_header=req.has_header,
                header_row=req.header_row,
                include_paragraphs_as_table=req.include_paragraphs_as_table,
            )
        tmp_dir = service.create_temp_dir("tbl_up_")
        try:
            saved = await _save_uploads(files, tmp_dir)
            if not saved:
                raise ValueError("请选择需要加载的表格文件")
            return service.load_files_as_tables(saved)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @app.post("/api/tables/load-db")
    def load_db_as_table() -> dict[str, Any]:
        return service.load_db_as_table()

    @app.get("/api/tables/{table_id}")
    def get_table(table_id: str, search: str = "", page: int = 1, page_size: int = 100) -> dict[str, Any]:
        return service.get_table_rows(table_id, search=search, page=page, page_size=page_size)

    @app.patch("/api/tables/{table_id}")
    def update_table(table_id: str, payload: TableUpdateRequest) -> dict[str, Any]:
        return service.update_table(
            table_id,
            name=payload.name,
            rename_column=payload.rename_column,
            drop_columns=payload.drop_columns,
            move=payload.move,
        )

    @app.post("/api/tables/{table_id}/dedup-single")
    def dedup_single_table(table_id: str, payload: SingleTableDedupRequest) -> dict[str, Any]:
        return service.dedup_single_table(
            table_id,
            mode=payload.mode,
            key_columns=payload.key_columns,
            keep_strategy=payload.keep_strategy,
            ignore_case=payload.ignore_case,
            strip_whitespace=payload.strip_whitespace,
            ignore_punctuation=payload.ignore_punctuation,
        )

    @app.delete("/api/tables/{table_id}")
    def delete_table(table_id: str) -> dict[str, Any]:
        return service.delete_table(table_id)

    @app.post("/api/tables/clear")
    def clear_tables() -> dict[str, Any]:
        return service.clear_tables()

    @app.post("/api/tables/dedup")
    def run_tables_dedup(payload: dict[str, Any]) -> dict[str, Any]:
        return service.run_tables_dedup(payload)

    @app.get("/api/tables/dedup/export")
    def export_tables_dedup(fmt: str = "xlsx") -> FileResponse:
        ext = fmt.strip().lower()
        if ext not in ("xlsx", "docx"):
            raise ValueError(f"不支持的导出格式：{fmt}")
        tmp_dir = service.create_temp_dir("exp_td_")
        try:
            fname = f"tables_dedup.{ext}"
            dest = tmp_dir / fname
            service.export_tables_dedup(ext, dest)
            return _file_response_with_cleanup(dest, fname, tmp_dir)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    @app.post("/api/tables/merge")
    def run_tables_merge(payload: dict[str, Any]) -> dict[str, Any]:
        return service.run_tables_merge(payload)

    @app.post("/api/tables/merge/import-db")
    def import_merged_to_db(payload: MergedImportRequest) -> dict[str, Any]:
        return service.import_merged_table_to_db(
            code_column=payload.code_column,
            skip_existing=payload.skip_existing,
        )

    @app.get("/api/tables/merge/export")
    def export_tables_merge(fmt: str = "xlsx", column_index: int = 0) -> FileResponse:
        ext = fmt.strip().lower()
        if ext not in ("xlsx", "docx", "csv", "txt"):
            raise ValueError(f"不支持的导出格式：{fmt}")
        tmp_dir = service.create_temp_dir("exp_tm_")
        try:
            fname = f"tables_merged.{ext}"
            dest = tmp_dir / fname
            service.export_tables_merge(ext, dest, column_index=column_index)
            return _file_response_with_cleanup(dest, fname, tmp_dir)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    # ------------------------------------------------------------------
    # Rules, Settings & Backups
    # ------------------------------------------------------------------

    @app.post("/api/settings/test-parse")
    def test_parse(payload: ParseTestRequest) -> dict[str, Any]:
        return {"rows": service.test_parse(payload.text)}

    @app.get("/api/settings/rules")
    def list_rules() -> dict[str, Any]:
        return {"rules": service.list_rules()}

    @app.post("/api/settings/rules")
    def add_rule(payload: dict[str, Any]) -> dict[str, Any]:
        return {"rules": service.add_rule(payload)}

    @app.put("/api/settings/rules/{rule_id}")
    def update_rule(rule_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"rules": service.update_rule(rule_id, payload)}

    @app.delete("/api/settings/rules/{rule_id}")
    def delete_rule(rule_id: str) -> dict[str, Any]:
        return {"rules": service.delete_rule(rule_id)}

    @app.patch("/api/settings/config")
    def update_config(payload: dict[str, Any]) -> dict[str, Any]:
        return {"config": service.update_config(payload)}

    @app.get("/api/settings/backups")
    def list_backups() -> dict[str, Any]:
        return {"backups": service.list_backups()}

    @app.post("/api/settings/backups/create")
    def create_backup() -> dict[str, Any]:
        return service.create_backup()

    @app.post("/api/settings/backups/restore")
    def restore_backup(payload: RestoreBackupRequest) -> dict[str, Any]:
        return service.restore_backup(payload.backup_name)

    # ------------------------------------------------------------------
    # CloudDrive2 Staged Intake
    # ------------------------------------------------------------------

    @app.get("/api/cd2/config")
    def get_cd2_config() -> dict[str, Any]:
        return service.get_cd2_config()

    @app.patch("/api/cd2/config")
    def update_cd2_config(payload: Cd2ConfigRequest) -> dict[str, Any]:
        return service.update_cd2_config(payload.model_dump(exclude_unset=True))

    @app.post("/api/cd2/test")
    def test_cd2_connection(payload: Cd2TestRequest) -> dict[str, Any]:
        return service.test_cd2_connection(url=payload.url, token=payload.token)

    @app.get("/api/cd2/browse")
    def browse_cd2_dirs(path: str = "/") -> dict[str, Any]:
        return service.cd2_browse_dirs(path=path)

    @app.post("/api/cd2/backfill-paths")
    def backfill_cd2_paths(payload: Cd2BackfillPathsRequest) -> dict[str, Any]:
        return service.cd2_backfill_paths(
            base_dir=payload.base_dir,
            overwrite=payload.overwrite,
        )

    @app.post("/api/cd2/sync-library")
    def sync_cd2_library(payload: Cd2SyncLibraryRequest) -> dict[str, Any]:
        return service.cd2_sync_library_once(
            library_dir=payload.library_dir,
            import_missing=payload.import_missing,
            force_refresh=payload.force_refresh,
        )

    @app.get("/api/cd2/session")
    def get_cd2_session(session_id: Optional[str] = None) -> dict[str, Any]:
        return service.cd2_get_session(session_id=session_id)

    @app.post("/api/cd2/scan-pending")
    def scan_cd2_pending(payload: Cd2ScanPendingRequest) -> dict[str, Any]:
        return service.cd2_scan_pending(
            pending_dir=payload.pending_dir,
            library_dir=payload.library_dir,
            force_refresh=payload.force_refresh,
            recursive=payload.recursive,
        )

    @app.post("/api/cd2/delete")
    def delete_cd2_files(payload: Cd2DeleteRequest) -> dict[str, Any]:
        return service.cd2_execute_delete(
            session_id=payload.session_id,
            pending_paths=payload.pending_paths,
            library_record_ids=payload.library_record_ids,
        )

    @app.post("/api/cd2/move")
    def move_cd2_files(payload: Cd2MoveRequest) -> dict[str, Any]:
        return service.cd2_execute_move(
            session_id=payload.session_id,
            pending_paths=payload.pending_paths,
            conflict_policy=payload.conflict_policy,
        )

    return app
