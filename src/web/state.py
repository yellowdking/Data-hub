"""Headless thread-safe service container for the Web/Docker interface."""

from __future__ import annotations

import importlib.metadata
import os
import re
import shutil
import sqlite3
import threading
import tomllib
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from src.core.cd2_client import (
    Cd2Client,
    Cd2Error,
    cd2_parent_dir,
    join_cd2_path,
    normalize_cd2_path,
)
from src.core.cd2_intake import (
    Cd2IntakeSession,
    execute_step_delete,
    execute_step_move,
    scan_pending_folder,
    sync_library_once,
)
from src.core.config import (
    APP_NAME,
    ConfigManager,
    get_app_base_dir,
    get_user_data_dir,
    normalize_extension,
)
from src.core.database import DatabaseError, DatabaseRepository
from src.core.dedup import (
    DEDUP_STRATEGY_LABELS,
    STRATEGY_KEEP_HIGHEST_TAG_SCORE,
    compare_two_sources,
    compare_with_db,
    database_records_to_parse_results,
    execute_duplicate_cleanup,
    plan_duplicate_cleanup,
    preview_import,
    commit_preview,
)
from src.core.doc_reader import (
    list_excel_sheets,
    list_word_tables_info,
    load_tables_from_file,
    read_database_as_table,
)
from src.core.exporter import (
    ExportError,
    export_checklist_csv,
    export_codes_txt,
    export_compare_result_csv,
    export_compare_result_excel,
    export_duplicate_groups_csv,
    export_duplicate_groups_excel,
    export_records_csv,
    export_records_excel,
)
from src.core.models import (
    CompareResult,
    CustomRule,
    DataRecord,
    DedupPreview,
    DuplicateGroup,
    ImportBatch,
    ParseResult,
)
from src.core.parser import CodeParser
from src.core.rules import RuleRegistry
from src.core.scanner import scan_document_file, scan_folder, scan_text
from src.core.table_data import (
    DataTable,
    TableDedupConfig,
    TableDedupReport,
    TableMergeConfig,
    TableMergeResult,
    TableRowRef,
)
from src.core.table_engine import (
    KEEP_STRATEGY_FIRST,
    MERGE_MODE_UNION_DEDUP,
    import_table_to_database,
    merge_tables,
    run_multi_table_dedup,
)
from src.core.table_exporter import (
    export_dedup_report_excel,
    export_dedup_report_word,
    export_table_csv,
    export_table_excel,
    export_table_txt,
    export_table_word,
)

_FALLBACK_VERSION = "1.0.0"
_MAX_SESSIONS = 16
_SQLITE_MAGIC = b"SQLite format 3\x00"


def resolve_app_version() -> str:
    """Resolve application version from pyproject.toml or package metadata."""
    pyproject_path = get_app_base_dir() / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            ver = str(data.get("project", {}).get("version", "")).strip()
            if ver:
                return ver
        except Exception:
            pass
    try:
        ver = importlib.metadata.version("data-hub").strip()
        if ver:
            return ver
    except Exception:
        pass
    return _FALLBACK_VERSION


def parse_scan_roots(raw: Optional[str] = None) -> list[Path]:
    """Parse ``DATA_HUB_SCAN_ROOTS`` (or legacy ``DEDUP_SCAN_ROOTS``) safely."""
    text = (
        raw
        if raw is not None
        else (os.environ.get("DATA_HUB_SCAN_ROOTS") or os.environ.get("DEDUP_SCAN_ROOTS", ""))
    )
    if not text or not text.strip():
        return []
    sep = r"[;\r\n]+" if os.name == "nt" else r"[:;\r\n]+"
    roots: list[Path] = []
    seen: set[str] = set()
    for part in re.split(sep, text):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            resolved = Path(cleaned).expanduser().resolve()
        except OSError:
            continue
        if not resolved.is_dir():
            continue
        key = os.path.normcase(str(resolved))
        if key not in seen:
            seen.add(key)
            roots.append(resolved)
    return roots


def is_within_roots(target: Path, roots: Sequence[Path]) -> bool:
    """Return True if ``target`` equals or lies inside any configured root directory."""
    try:
        resolved = target.expanduser().resolve()
    except OSError:
        return False
    for root in roots:
        try:
            r_res = root.resolve()
        except OSError:
            continue
        if resolved == r_res or r_res in resolved.parents:
            return True
    return False


def safe_filename(name: str, default: str = "upload.bin") -> str:
    """Sanitize a client-supplied filename to a single-segment safe basename."""
    base = Path(str(name or "").replace("\\", "/")).name.strip()
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base).strip(". ")
    if not base or base in {".", ".."}:
        return default
    return base[:180]


def _serialize_record(rec: DataRecord, dup_count: int = 1) -> dict[str, Any]:
    return {
        "id": rec.id,
        "canonical_code": rec.canonical_code,
        "prefix": rec.prefix,
        "number": rec.number,
        "raw_code": rec.raw_code,
        "raw_text": rec.raw_text,
        "file_name": rec.file_name,
        "full_path": rec.full_path,
        "source_name": rec.source_name,
        "source_type": rec.source_type,
        "file_size": rec.file_size,
        "file_ext": rec.file_ext,
        "tags": list(rec.tags),
        "tags_str": rec.tags_str,
        "part": rec.part,
        "matched_rule": rec.matched_rule,
        "confidence": rec.confidence,
        "batch_id": rec.batch_id,
        "created_at": rec.created_at,
        "updated_at": rec.updated_at,
        "note": rec.note,
        "duplicate_count": dup_count,
    }


def _serialize_parse_result(item: ParseResult, index: int = -1) -> dict[str, Any]:
    return {
        "index": index,
        "canonical_code": item.canonical_code,
        "prefix": item.prefix,
        "number": item.number,
        "raw_code": item.raw_code,
        "raw_text": item.raw_text,
        "file_name": item.file_name or item.raw_text,
        "full_path": item.full_path,
        "source_name": item.source_name,
        "source_type": item.source_type,
        "line_number": item.line_number,
        "file_size": item.file_size,
        "file_ext": item.file_ext,
        "tags": list(item.tags),
        "tags_str": item.tags_str,
        "part": item.part,
        "matched_rule": item.matched_rule,
        "confidence": item.confidence,
        "recognized": item.recognized,
        "note": item.note,
    }


def _serialize_batch(batch: ImportBatch) -> dict[str, Any]:
    return {
        "id": batch.id,
        "source_name": batch.source_name,
        "source_type": batch.source_type,
        "total_count": batch.total_count,
        "added_count": batch.added_count,
        "duplicate_count": batch.duplicate_count,
        "unrecognized_count": batch.unrecognized_count,
        "created_at": batch.created_at,
    }


def _serialize_rule(rule: CustomRule) -> dict[str, Any]:
    return rule.to_dict()


def _serialize_table_summary(tbl: DataTable) -> dict[str, Any]:
    return {
        "table_id": tbl.table_id,
        "name": tbl.name,
        "headers": list(tbl.headers),
        "row_count": tbl.row_count,
        "col_count": tbl.col_count,
        "source_type": tbl.source_type,
        "sheet_name": tbl.sheet_name,
        "created_at": tbl.created_at,
    }


def _serialize_row_ref(ref: TableRowRef) -> dict[str, Any]:
    return {
        "table_id": ref.table_id,
        "table_name": ref.table_name,
        "row_index": ref.row_index,
        "key_value": ref.key_value,
        "parsed_code": ref.parsed_code,
        "tags": ref.tags,
        "part": ref.part,
        "headers": list(ref.headers),
        "row_data": list(ref.row_data),
    }


@dataclass
class PreviewSession:
    preview_id: str
    db_path: str
    parsed_items: list[ParseResult]
    skipped_companions: int
    total_scanned: int
    source_name: str
    source_type: str
    preview: DedupPreview


@dataclass
class CompareSession:
    compare_id: str
    result: CompareResult


@dataclass
class StagedTableFile:
    token: str
    dir_path: Path
    file_path: Path
    file_name: str
    ext: str


class WebAppService:
    """Thread-safe service wrapping core engines for the FastAPI web layer."""

    def __init__(
        self,
        data_dir: Optional[str | Path] = None,
        scan_roots: Optional[str] = None,
    ) -> None:
        self._lock = threading.RLock()
        resolved_dir = self._resolve_data_dir(data_dir)
        self.data_dir: Path = resolved_dir
        self.tmp_dir: Path = self.data_dir / "tmp"
        self._cleanup_stale_tmp()
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

        self.config_manager = ConfigManager(data_dir=self.data_dir)
        cfg = self.config_manager.config
        self.config_manager.get_managed_db_dir().mkdir(parents=True, exist_ok=True)

        db_path = Path(cfg.current_db_path)
        self.config_manager.add_recent_db(db_path, set_current=True)
        self.config_manager.save()

        self.db = DatabaseRepository(
            db_path,
            auto_backup=cfg.auto_backup,
            backup_keep_count=cfg.backup_keep_count,
        )
        self.rule_registry = RuleRegistry(cfg.custom_rules_path)
        self.parser = CodeParser(self.rule_registry)
        self._scan_roots_override = scan_roots

        self._preview_sessions: OrderedDict[str, PreviewSession] = OrderedDict()
        self._compare_sessions: OrderedDict[str, CompareSession] = OrderedDict()
        self._staged_tables: OrderedDict[str, StagedTableFile] = OrderedDict()
        self._cd2_sessions: OrderedDict[str, Cd2IntakeSession] = OrderedDict()
        self._cd2_client_factory: Callable[[str, str], Cd2Client] = lambda u, t: Cd2Client(u, t)

        self._tables: list[DataTable] = []
        self._tables_by_id: dict[str, DataTable] = {}
        self._last_dedup_report: Optional[TableDedupReport] = None
        self._last_merge_result: Optional[TableMergeResult] = None

    @staticmethod
    def _resolve_data_dir(data_dir: Optional[str | Path]) -> Path:
        if data_dir is not None and str(data_dir).strip():
            return Path(str(data_dir)).expanduser().resolve()
        env_dir = (os.environ.get("DATA_HUB_DATA_DIR") or os.environ.get("DEDUP_DATA_DIR", "")).strip()
        if env_dir:
            return Path(env_dir).expanduser().resolve()
        if os.name != "nt" and Path("/data").is_dir():
            return Path("/data").resolve()
        return get_user_data_dir().resolve()

    def _cleanup_stale_tmp(self) -> None:
        if self.tmp_dir.is_dir():
            for entry in self.tmp_dir.iterdir():
                try:
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            self._cleanup_stale_tmp()
            try:
                self.config_manager.save()
            finally:
                self.db.close()

    @property
    def version(self) -> str:
        return resolve_app_version()

    def get_scan_roots(self) -> list[Path]:
        return parse_scan_roots(self._scan_roots_override)

    def create_temp_dir(self, prefix: str = "req_") -> Path:
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        path = self.tmp_dir / f"{prefix}{uuid.uuid4().hex[:12]}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _store_bounded(self, store: OrderedDict[str, Any], key: str, value: Any) -> None:
        if key in store:
            store.move_to_end(key)
        store[key] = value
        while len(store) > _MAX_SESSIONS:
            _, evicted = store.popitem(last=False)
            if isinstance(evicted, StagedTableFile):
                shutil.rmtree(evicted.dir_path, ignore_errors=True)

    # ------------------------------------------------------------------
    # Bootstrap & Configuration
    # ------------------------------------------------------------------

    def get_bootstrap_state(self) -> dict[str, Any]:
        with self._lock:
            cfg = self.config_manager.config
            stats = self.db.get_stats()
            active_path = str(Path(self.db.db_path).resolve()) if not self.db.is_memory else ":memory:"
            return {
                "app_name": APP_NAME,
                "version": self.version,
                "active_db": {
                    "key": self._db_key_for_path(active_path),
                    "name": self.config_manager.get_db_display_name(active_path),
                    "file_name": Path(active_path).name if active_path != ":memory:" else ":memory:",
                },
                "databases": self.list_databases(),
                "stats": {
                    "total_records": stats.total_records,
                    "unique_codes": stats.unique_codes,
                    "duplicate_groups": stats.duplicate_groups,
                    "duplicate_records": stats.duplicate_records,
                    "possible_multipart_groups": stats.possible_multipart_groups,
                },
                "prefixes": self.db.get_distinct_prefixes(),
                "sources": self.db.get_distinct_sources(),
                "config": {
                    "theme": cfg.theme,
                    "table_density": cfg.table_density,
                    "ignore_companion_files": cfg.ignore_companion_files,
                    "companion_extensions": list(cfg.companion_extensions),
                    "auto_backup": cfg.auto_backup,
                    "backup_keep_count": cfg.backup_keep_count,
                    "default_dedup_strategy": cfg.default_dedup_strategy,
                    "duplicates_view_mode": cfg.duplicates_view_mode,
                    "show_advanced_fields": cfg.show_advanced_fields,
                },
                "cd2": self.get_cd2_config(),
                "scan_roots": [str(p) for p in self.get_scan_roots()],
            }

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cfg = self.config_manager.config
            if "theme" in updates and updates["theme"] in ("light", "dark"):
                cfg.theme = str(updates["theme"])
            if "table_density" in updates and updates["table_density"] in ("comfortable", "compact"):
                cfg.table_density = str(updates["table_density"])
            if "ignore_companion_files" in updates:
                cfg.ignore_companion_files = bool(updates["ignore_companion_files"])
            if "companion_extensions" in updates:
                raw_exts = updates["companion_extensions"]
                if isinstance(raw_exts, str):
                    items = [s.strip() for s in re.split(r"[,，\s]+", raw_exts) if s.strip()]
                elif isinstance(raw_exts, list):
                    items = [str(s) for s in raw_exts]
                else:
                    items = list(cfg.companion_extensions)
                self.config_manager.set_companion_extensions(items)
            if "auto_backup" in updates:
                cfg.auto_backup = bool(updates["auto_backup"])
                self.db.auto_backup = cfg.auto_backup
            if "backup_keep_count" in updates:
                try:
                    cnt = max(1, min(50, int(updates["backup_keep_count"])))
                except (TypeError, ValueError):
                    cnt = cfg.backup_keep_count
                cfg.backup_keep_count = cnt
                self.db.backup_keep_count = cnt
            if "default_dedup_strategy" in updates and updates["default_dedup_strategy"] in DEDUP_STRATEGY_LABELS:
                cfg.default_dedup_strategy = str(updates["default_dedup_strategy"])
            if "duplicates_view_mode" in updates and updates["duplicates_view_mode"] in ("flat", "grouped"):
                cfg.duplicates_view_mode = str(updates["duplicates_view_mode"])
            if "show_advanced_fields" in updates:
                cfg.show_advanced_fields = bool(updates["show_advanced_fields"])

            self.config_manager.save()
            return self.get_bootstrap_state()["config"]

    # ------------------------------------------------------------------
    # Multi-Database Management
    # ------------------------------------------------------------------

    def _db_key_for_path(self, db_path: str | Path) -> str:
        raw = str(db_path)
        if raw == ":memory:":
            return raw
        p = Path(raw).resolve()
        managed = self.config_manager.get_managed_db_dir()
        try:
            rel = p.relative_to(managed)
            return rel.as_posix()
        except ValueError:
            return str(p)

    def _collect_known_db_paths(self) -> list[Path]:
        managed_dir = self.config_manager.get_managed_db_dir()
        managed_dir.mkdir(parents=True, exist_ok=True)
        paths: list[Path] = []
        seen: set[str] = set()

        def _add(p: Path) -> None:
            try:
                res = p.resolve()
            except OSError:
                return
            norm = os.path.normcase(str(res))
            if norm not in seen:
                seen.add(norm)
                paths.append(res)

        if not self.db.is_memory:
            _add(Path(self.db.db_path))
        for entry in sorted(managed_dir.iterdir(), key=lambda x: x.name.lower()):
            if entry.is_file() and entry.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
                _add(entry)
        for rec in self.config_manager.get_recent_dbs(existing_only=True):
            _add(Path(rec))
        return paths

    def _resolve_known_db(self, key: str) -> Path:
        cleaned = str(key or "").strip()
        if not cleaned:
            raise ValueError("数据库标识不能为空")
        for path in self._collect_known_db_paths():
            if self._db_key_for_path(path) == cleaned or os.path.normcase(str(path)) == os.path.normcase(cleaned):
                return path
        raise ValueError(f"未找到指定的数据库：{cleaned}")

    def list_databases(self) -> list[dict[str, Any]]:
        with self._lock:
            active_norm = (
                ""
                if self.db.is_memory
                else os.path.normcase(str(Path(self.db.db_path).resolve()))
            )
            result: list[dict[str, Any]] = []
            for p in self._collect_known_db_paths():
                try:
                    size = p.stat().st_size if p.is_file() else 0
                except OSError:
                    size = 0
                result.append(
                    {
                        "key": self._db_key_for_path(p),
                        "name": self.config_manager.get_db_display_name(p),
                        "file_name": p.name,
                        "size": size,
                        "active": os.path.normcase(str(p)) == active_norm,
                    }
                )
            return result

    def create_database(self, name: str, display_name: str = "") -> dict[str, Any]:
        with self._lock:
            valid, err = self.config_manager.validate_db_filename(name)
            if not valid:
                raise ValueError(err)
            stem = self.config_manager._strip_single_db_suffix(name.strip())
            managed_dir = self.config_manager.get_managed_db_dir()
            managed_dir.mkdir(parents=True, exist_ok=True)
            target = (managed_dir / f"{stem}.db").resolve()
            self.db.create_database(target, overwrite=False)
            self.config_manager.add_recent_db(target, set_current=True)
            alias = str(display_name or "").strip()
            self.config_manager.set_db_display_name(target, None)
            if alias and alias != self.config_manager.get_db_display_name(target):
                self.config_manager.set_db_display_name(target, alias)
            self.config_manager.save()
            return self.get_bootstrap_state()

    def switch_database(self, key: str) -> dict[str, Any]:
        with self._lock:
            target = self._resolve_known_db(key)
            self.db.switch_database(target)
            self.config_manager.add_recent_db(target, set_current=True)
            self.config_manager.save()
            return self.get_bootstrap_state()

    def rename_database(self, new_name: str) -> dict[str, Any]:
        with self._lock:
            cleaned = str(new_name or "").strip()
            if not cleaned:
                raise ValueError("数据库名称不能为空")
            if self.db.is_memory:
                raise ValueError("内存数据库不支持重命名")
            raw_target = Path(self.db.db_path)
            resolved_target = raw_target.parent.resolve() / raw_target.name
            valid_name, _ = self.config_manager.validate_db_filename(cleaned)
            candidate: Optional[Path] = None
            if valid_name and self.config_manager.is_managed_db_path(resolved_target):
                stem = self.config_manager._strip_single_db_suffix(cleaned)
                ext = (
                    resolved_target.suffix
                    if resolved_target.suffix.lower() in (".db", ".sqlite", ".sqlite3")
                    else ".db"
                )
                maybe = resolved_target.parent / f"{stem}{ext}"
                same_norm = os.path.normcase(str(maybe)) == os.path.normcase(str(resolved_target))
                if same_norm:
                    if str(maybe) != str(resolved_target):
                        candidate = maybe
                else:
                    if not any(Path(f"{maybe}{sfx}").exists() for sfx in ("", "-wal", "-shm")):
                        candidate = maybe

            if candidate is not None:
                final_path = self.db.rename_database_file(candidate)
                self.config_manager.update_db_path_references(
                    resolved_target, final_path, new_display_name=""
                )
            else:
                self.config_manager.set_db_display_name(resolved_target, None)
                default_name = self.config_manager.get_db_display_name(resolved_target)
                if cleaned != default_name:
                    self.config_manager.set_db_display_name(resolved_target, cleaned)

            self.config_manager.save()
            return self.get_bootstrap_state()

    def import_uploaded_database(self, src_path: Path, original_name: str) -> dict[str, Any]:
        with self._lock:
            if not src_path.is_file() or src_path.stat().st_size < len(_SQLITE_MAGIC):
                raise ValueError("上传的文件不是有效的 SQLite 数据库")
            with open(src_path, "rb") as fh:
                header = fh.read(len(_SQLITE_MAGIC))
            if header != _SQLITE_MAGIC:
                raise ValueError("上传的文件不是有效的 SQLite 数据库")

            # Validate schema before copying into managed dir
            self.db._validate_backup_file(src_path)

            stem = self.config_manager.sanitize_db_filename(original_name) or f"imported_{uuid.uuid4().hex[:6]}"
            managed_dir = self.config_manager.get_managed_db_dir()
            managed_dir.mkdir(parents=True, exist_ok=True)
            dest = managed_dir / f"{stem}.db"
            idx = 1
            while dest.exists():
                idx += 1
                dest = managed_dir / f"{stem}_{idx}.db"

            shutil.copy2(src_path, dest)
            try:
                self.db.switch_database(dest)
            except Exception:
                self.db._remove_db_files(dest)
                raise
            self.config_manager.add_recent_db(dest, set_current=True)
            self.config_manager.save()
            return self.get_bootstrap_state()

    def export_active_db_snapshot(self, dest_path: Path) -> Path:
        with self._lock:
            if self.db.is_memory:
                raise DatabaseError("内存数据库不支持下载")
            conn = self.db._require_conn()
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dst_conn = sqlite3.connect(str(dest_path))
            try:
                conn.backup(dst_conn)
            finally:
                dst_conn.close()
            return dest_path

    # ------------------------------------------------------------------
    # Library (数据总库)
    # ------------------------------------------------------------------

    def query_library(
        self,
        *,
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
        with self._lock:
            eff_size = max(10, min(500, int(page_size)))
            total_matching = self.db.count_records(
                search=search,
                filter_mode=filter_mode,
                prefix=prefix,
                source_name=source_name,
                batch_id=batch_id,
            )
            total_pages = max(1, (total_matching + eff_size - 1) // eff_size)
            eff_page = max(1, min(int(page), total_pages))
            offset = (eff_page - 1) * eff_size

            records = self.db.query_records(
                search=search,
                filter_mode=filter_mode,
                prefix=prefix,
                source_name=source_name,
                batch_id=batch_id,
                sort_by=sort_by,
                sort_desc=sort_desc,
                limit=eff_size,
                offset=offset,
            )
            counts = self.db.get_code_counts_for_codes(
                r.canonical_code for r in records if r.canonical_code
            )
            stats = self.db.get_stats()
            return {
                "records": [
                    _serialize_record(r, counts.get(r.canonical_code, 1 if r.canonical_code else 0))
                    for r in records
                ],
                "total_matching": total_matching,
                "page": eff_page,
                "page_size": eff_size,
                "total_pages": total_pages,
                "stats": {
                    "total_records": stats.total_records,
                    "unique_codes": stats.unique_codes,
                    "duplicate_groups": stats.duplicate_groups,
                    "duplicate_records": stats.duplicate_records,
                    "possible_multipart_groups": stats.possible_multipart_groups,
                },
                "prefixes": self.db.get_distinct_prefixes(),
                "sources": self.db.get_distinct_sources(),
            }

    def query_library_codes(
        self,
        *,
        search: str = "",
        filter_mode: str = "all",
        prefix: str = "",
        source_name: str = "",
        batch_id: Optional[int] = None,
        sort_by: str = "id",
        sort_desc: bool = True,
    ) -> list[str]:
        with self._lock:
            records = self.db.query_records(
                search=search,
                filter_mode=filter_mode,
                prefix=prefix,
                source_name=source_name,
                batch_id=batch_id,
                sort_by=sort_by,
                sort_desc=sort_desc,
            )
            seen: set[str] = set()
            codes: list[str] = []
            for r in records:
                code = r.canonical_code.strip()
                if code and code not in seen:
                    seen.add(code)
                    codes.append(code)
            return codes

    def update_record(
        self,
        record_id: int,
        *,
        canonical_code: Optional[str] = None,
        file_name: Optional[str] = None,
        full_path: Optional[str] = None,
        tags: Optional[list[str] | str] = None,
        part: Optional[str] = None,
        note: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._lock:
            rec = self.db.get_record(record_id)
            if rec is None:
                raise ValueError(f"未找到记录 ID={record_id}")
            if canonical_code is not None:
                cleaned_code, prefix, number = self.parser.normalize_manual_code(canonical_code)
                if not cleaned_code:
                    raise ValueError("标准编码不能为空")
                rec.canonical_code = cleaned_code
                rec.prefix = prefix
                rec.number = number
            if file_name is not None:
                rec.file_name = str(file_name).strip()
            if full_path is not None:
                raw_fp = str(full_path).strip()
                rec.full_path = normalize_cd2_path(raw_fp) if raw_fp.startswith("/") else raw_fp
            if tags is not None:
                if isinstance(tags, str):
                    rec.tags = [t.strip() for t in re.split(r"[,，;/|]+", tags) if t.strip()]
                else:
                    rec.tags = [str(t).strip() for t in tags if str(t).strip()]
            if part is not None:
                rec.part = str(part).strip().upper()
            if note is not None:
                rec.note = str(note).strip()
            self.db.update_record(rec)
            counts = self.db.get_code_counts_for_codes([rec.canonical_code])
            return _serialize_record(rec, counts.get(rec.canonical_code, 1))

    def delete_records(self, record_ids: Sequence[int]) -> dict[str, Any]:
        with self._lock:
            deleted = self.db.delete_records([int(i) for i in record_ids])
            return {"deleted": deleted, "stats": self.get_bootstrap_state()["stats"]}

    def clear_library(self) -> dict[str, Any]:
        with self._lock:
            deleted = self.db.clear_all_records()
            return {"deleted": deleted, "stats": self.get_bootstrap_state()["stats"]}

    def list_batches(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            return [_serialize_batch(b) for b in self.db.get_batches(limit=limit)]

    def undo_batch(self, batch_id: int) -> dict[str, Any]:
        with self._lock:
            deleted = self.db.delete_by_batch(batch_id)
            return {"deleted": deleted, "stats": self.get_bootstrap_state()["stats"]}

    def export_library(
        self,
        fmt: str,
        dest_path: Path,
        *,
        search: str = "",
        filter_mode: str = "all",
        prefix: str = "",
        source_name: str = "",
        batch_id: Optional[int] = None,
        sort_by: str = "id",
        sort_desc: bool = True,
    ) -> Path:
        with self._lock:
            records = self.db.query_records(
                search=search,
                filter_mode=filter_mode,
                prefix=prefix,
                source_name=source_name,
                batch_id=batch_id,
                sort_by=sort_by,
                sort_desc=sort_desc,
            )
            counts = self.db.get_code_counts()
            stats = self.db.get_stats()
            fmt_low = fmt.strip().lower()
            if fmt_low == "xlsx":
                return export_records_excel(records, dest_path, code_counts=counts, stats=stats)
            if fmt_low == "csv":
                return export_records_csv(records, dest_path, code_counts=counts)
            if fmt_low == "txt":
                return export_codes_txt(records, dest_path, unique=True)
            raise ValueError(f"不支持的导出格式：{fmt}")

    # ------------------------------------------------------------------
    # Server Folder Browser & Batch Import (批量导入)
    # ------------------------------------------------------------------

    def browse_fs(self, path_str: Optional[str] = None) -> dict[str, Any]:
        roots = self.get_scan_roots()
        if not roots:
            return {"roots": [], "current": "", "parent": "", "dirs": [], "file_count": 0}
        if not path_str or not path_str.strip():
            return {
                "roots": [str(r) for r in roots],
                "current": "",
                "parent": "",
                "dirs": [{"name": r.name or str(r), "path": str(r)} for r in roots],
                "file_count": 0,
            }
        target = Path(path_str).expanduser().resolve()
        if not is_within_roots(target, roots):
            raise ValueError("目录不在允许的扫描根路径范围内")
        if not target.is_dir():
            raise ValueError(f"目录不存在：{target}")

        dirs: list[dict[str, str]] = []
        file_count = 0
        try:
            with os.scandir(target) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not entry.name.startswith("."):
                                dirs.append({"name": entry.name, "path": str(Path(entry.path).resolve())})
                        elif entry.is_file(follow_symlinks=False):
                            file_count += 1
                    except OSError:
                        continue
        except OSError as exc:
            raise ValueError(f"无法读取目录：{exc}") from exc

        dirs.sort(key=lambda d: d["name"].lower())
        parent_str = ""
        if target.parent != target and is_within_roots(target.parent, roots):
            parent_str = str(target.parent)
        return {
            "roots": [str(r) for r in roots],
            "current": str(target),
            "parent": parent_str,
            "dirs": dirs,
            "file_count": file_count,
        }

    def _effective_companion_exts(self, ignore_companion: Optional[bool]) -> Optional[set[str]]:
        flag = self.config_manager.config.ignore_companion_files if ignore_companion is None else bool(ignore_companion)
        if not flag:
            return set()
        return {
            normalize_extension(ext)
            for ext in self.config_manager.config.companion_extensions
            if normalize_extension(ext)
        }

    def _build_preview_response(self, session: PreviewSession) -> dict[str, Any]:
        pv = session.preview
        item_idx_map = {id(it): idx for idx, it in enumerate(session.parsed_items)}

        def _row_new(it: ParseResult) -> dict[str, Any]:
            return _serialize_parse_result(it, item_idx_map.get(id(it), -1))

        db_dup_rows = []
        for it, existing in pv.db_duplicates:
            d = _row_new(it)
            d["existing_count"] = len(existing)
            d["existing_names"] = " | ".join((r.file_name or r.raw_text) for r in existing[:5])
            db_dup_rows.append(d)

        return {
            "preview_id": session.preview_id,
            "source_name": session.source_name,
            "source_type": session.source_type,
            "summary": {
                "total_scanned": pv.total_scanned,
                "skipped_companions": pv.skipped_companions,
                "new_count": len(pv.new_items),
                "possible_multipart_count": len(pv.possible_multiparts),
                "db_duplicate_count": len(pv.db_duplicates),
                "batch_duplicate_count": len(pv.batch_duplicates),
                "unrecognized_count": len(pv.unrecognized),
            },
            "new_items": [_row_new(i) for i in pv.new_items],
            "possible_multiparts": [_row_new(i) for i in pv.possible_multiparts],
            "db_duplicates": db_dup_rows,
            "batch_duplicates": [_row_new(i) for i in pv.batch_duplicates],
            "unrecognized": [_row_new(i) for i in pv.unrecognized],
        }

    def _create_preview_session(
        self,
        scanned: list[Any],
        *,
        source_name: str,
        source_type: str,
        ignore_companion: Optional[bool],
    ) -> dict[str, Any]:
        flag = self.config_manager.config.ignore_companion_files if ignore_companion is None else bool(ignore_companion)
        non_comp = [it for it in scanned if not (flag and it.is_companion)]
        skipped = len(scanned) - len(non_comp)
        parsed = self.parser.parse_items(non_comp, ignore_companions=False)
        preview = preview_import(
            parsed,
            self.db,
            skipped_companions=skipped,
            total_scanned=len(scanned),
        )
        sid = uuid.uuid4().hex[:16]
        session = PreviewSession(
            preview_id=sid,
            db_path=self.db.db_path,
            parsed_items=parsed,
            skipped_companions=skipped,
            total_scanned=len(scanned),
            source_name=source_name,
            source_type=source_type,
            preview=preview,
        )
        self._store_bounded(self._preview_sessions, sid, session)
        return self._build_preview_response(session)

    @staticmethod
    def _apply_base_path(scanned: Sequence[Any], base_path: str) -> None:
        norm_base = normalize_cd2_path(base_path)
        if not norm_base:
            return
        for item in scanned:
            existing = str(getattr(item, "full_path", "") or "").strip()
            if existing.startswith("/"):
                continue
            fname = str(getattr(item, "file_name", "") or getattr(item, "raw_text", "")).strip()
            if fname:
                item.full_path = join_cd2_path(norm_base, fname)

    def preview_files(
        self,
        file_paths: Sequence[Path],
        *,
        ignore_companion: Optional[bool] = None,
        base_path: str = "",
    ) -> dict[str, Any]:
        if not file_paths:
            raise ValueError("请先选择需要导入的文件")
        with self._lock:
            comp_exts = self._effective_companion_exts(ignore_companion)
            scanned = []
            for fp in file_paths:
                scanned.extend(scan_document_file(fp, companion_extensions=comp_exts))
            self._apply_base_path(scanned, base_path)
            src_name = file_paths[0].name if len(file_paths) == 1 else f"{file_paths[0].name} 等 {len(file_paths)} 个文件"
            src_type = Path(file_paths[0]).suffix.lstrip(".").lower() or "txt"
            return self._create_preview_session(
                scanned,
                source_name=src_name,
                source_type=src_type,
                ignore_companion=ignore_companion,
            )

    def preview_text(
        self,
        text: str,
        *,
        source_name: str = "粘贴文本",
        ignore_companion: Optional[bool] = None,
        base_path: str = "",
    ) -> dict[str, Any]:
        if not str(text or "").strip():
            raise ValueError("输入文本不能为空")
        with self._lock:
            comp_exts = self._effective_companion_exts(ignore_companion)
            scanned = scan_text(
                text,
                source_name=source_name or "粘贴文本",
                source_type="paste",
                companion_extensions=comp_exts,
            )
            self._apply_base_path(scanned, base_path)
            return self._create_preview_session(
                scanned,
                source_name=source_name or "粘贴文本",
                source_type="paste",
                ignore_companion=ignore_companion,
            )

    def preview_folder(
        self,
        folder_path: str,
        *,
        recursive: bool = True,
        ignore_companion: Optional[bool] = None,
    ) -> dict[str, Any]:
        roots = self.get_scan_roots()
        if not roots:
            raise ValueError("未配置服务器扫描根目录 (DATA_HUB_SCAN_ROOTS)")
        target = Path(folder_path).expanduser().resolve()
        if not is_within_roots(target, roots):
            raise ValueError("目录不在允许的扫描根路径范围内")
        if not target.is_dir():
            raise ValueError(f"目录不存在：{target}")
        with self._lock:
            comp_exts = self._effective_companion_exts(ignore_companion)
            scanned = scan_folder(target, recursive=recursive, companion_extensions=comp_exts)
            return self._create_preview_session(
                scanned,
                source_name=str(target),
                source_type="folder",
                ignore_companion=ignore_companion,
            )

    def fix_preview_item(
        self,
        preview_id: str,
        parsed_index: int,
        canonical_code: str,
    ) -> dict[str, Any]:
        with self._lock:
            session = self._preview_sessions.get(preview_id)
            if session is None:
                raise ValueError("导入预览会话已过期，请重新解析")
            if not (0 <= parsed_index < len(session.parsed_items)):
                raise ValueError("无效的记录索引")
            item = session.parsed_items[parsed_index]
            cleaned, prefix, number = self.parser.normalize_manual_code(canonical_code)
            if not cleaned:
                item.canonical_code = ""
                item.prefix = ""
                item.number = ""
                item.recognized = False
                item.matched_rule = ""
                item.confidence = 0.0
            else:
                item.canonical_code = cleaned
                item.prefix = prefix
                item.number = number
                item.raw_code = cleaned
                item.recognized = True
                item.matched_rule = "manual"
                item.confidence = 1.0

            session.preview = preview_import(
                session.parsed_items,
                self.db,
                skipped_companions=session.skipped_companions,
                total_scanned=session.total_scanned,
            )
            return self._build_preview_response(session)

    def commit_preview_session(
        self,
        preview_id: str,
        *,
        include_multiparts: bool = True,
        include_db_duplicates: bool = True,
        include_batch_duplicates: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            session = self._preview_sessions.get(preview_id)
            if session is None:
                raise ValueError("导入预览会话已过期，请重新解析")
            if session.db_path != self.db.db_path:
                session.preview = preview_import(
                    session.parsed_items,
                    self.db,
                    skipped_companions=session.skipped_companions,
                    total_scanned=session.total_scanned,
                )
                session.db_path = self.db.db_path

            saved, batch = commit_preview(
                session.preview,
                self.db,
                include_multiparts=include_multiparts,
                include_db_duplicates=include_db_duplicates,
                include_batch_duplicates=include_batch_duplicates,
                source_name=session.source_name,
                source_type=session.source_type,
            )
            return {
                "added_count": len(saved),
                "batch": _serialize_batch(batch),
                "stats": self.get_bootstrap_state()["stats"],
            }

    # ------------------------------------------------------------------
    # Compare (查重与对比)
    # ------------------------------------------------------------------

    def _parse_compare_input(
        self,
        *,
        source_type: str,
        text: str = "",
        file_paths: Sequence[Path] = (),
        ignore_companion: Optional[bool] = None,
        default_name: str = "输入清单",
    ) -> tuple[list[ParseResult], str]:
        comp_exts = self._effective_companion_exts(ignore_companion)
        st = (source_type or "text").strip().lower()
        if st == "db":
            items = database_records_to_parse_results(self.db)
            name = self.config_manager.get_db_display_name(self.db.db_path)
            return items, name
        if st == "files":
            if not file_paths:
                raise ValueError(f"{default_name}未选择文件")
            scanned = []
            for fp in file_paths:
                scanned.extend(scan_document_file(fp, companion_extensions=comp_exts))
            flag = self.config_manager.config.ignore_companion_files if ignore_companion is None else bool(ignore_companion)
            parsed = self.parser.parse_items(scanned, ignore_companions=flag)
            src_name = file_paths[0].name if len(file_paths) == 1 else f"{file_paths[0].name} 等 {len(file_paths)} 个文件"
            return parsed, src_name
        # text (or mixed)
        items_scanned = []
        if file_paths:
            for fp in file_paths:
                items_scanned.extend(scan_document_file(fp, companion_extensions=comp_exts))
        if str(text or "").strip():
            items_scanned.extend(
                scan_text(text, source_name=default_name, source_type="paste", companion_extensions=comp_exts)
            )
        if not items_scanned:
            raise ValueError(f"{default_name}内容为空")
        flag = self.config_manager.config.ignore_companion_files if ignore_companion is None else bool(ignore_companion)
        parsed = self.parser.parse_items(items_scanned, ignore_companions=flag)
        src_name = (
            file_paths[0].name
            if len(file_paths) == 1 and not str(text or "").strip()
            else default_name
        )
        return parsed, src_name

    def compare_db(
        self,
        *,
        file_paths: Sequence[Path] = (),
        text: str = "",
        ignore_companion: Optional[bool] = None,
    ) -> dict[str, Any]:
        with self._lock:
            parsed, src_name = self._parse_compare_input(
                source_type="mixed",
                text=text,
                file_paths=file_paths,
                ignore_companion=ignore_companion,
                default_name="待查清单",
            )
            res = compare_with_db(parsed, self.db, source_name=src_name)
            cid = uuid.uuid4().hex[:16]
            self._store_bounded(self._compare_sessions, cid, CompareSession(compare_id=cid, result=res))

            matched_rows = []
            for item, db_recs in res.matched_in_db:
                row = _serialize_parse_result(item)
                row["db_count"] = len(db_recs)
                row["db_names"] = " | ".join((r.file_name or r.raw_text) for r in db_recs[:5])
                row["db_sources"] = " | ".join(sorted({r.source_name for r in db_recs if r.source_name}))
                matched_rows.append(row)

            return {
                "compare_id": cid,
                "mode": "db",
                "source_name": src_name,
                "summary": {
                    "matched_count": len(res.matched_in_db),
                    "new_count": len(res.not_in_db),
                    "unrecognized_count": len(res.unrecognized_a),
                },
                "matched_in_db": matched_rows,
                "not_in_db": [_serialize_parse_result(i) for i in res.not_in_db],
                "unrecognized": [_serialize_parse_result(i) for i in res.unrecognized_a],
            }

    def import_compare_new(self, compare_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._compare_sessions.get(compare_id)
            if session is None or session.result.mode != "db":
                raise ValueError("对比会话已过期，请重新执行比对")
            items = session.result.not_in_db
            if not items:
                return {"added_count": 0, "batch": None, "stats": self.get_bootstrap_state()["stats"]}
            records = [DataRecord.from_parse_result(it) for it in items]
            batch = ImportBatch(
                source_name=session.result.source_a_name or "比对新数据导入",
                source_type="compare",
                total_count=len(items),
                added_count=len(records),
                duplicate_count=0,
                unrecognized_count=0,
            )
            saved, saved_batch = self.db.add_records(records, batch=batch)
            return {
                "added_count": len(saved),
                "batch": _serialize_batch(saved_batch) if saved_batch else None,
                "stats": self.get_bootstrap_state()["stats"],
            }

    def compare_ab(
        self,
        *,
        source_a_type: str = "db",
        text_a: str = "",
        files_a: Sequence[Path] = (),
        source_b_type: str = "text",
        text_b: str = "",
        files_b: Sequence[Path] = (),
        match_mode: str = "smart_code",
        ignore_case: bool = True,
        strip_whitespace: bool = True,
        ignore_companion: Optional[bool] = None,
    ) -> dict[str, Any]:
        with self._lock:
            if match_mode == "exact_line":
                items_a, name_a = self._extract_exact_lines(source_a_type, text_a, files_a, "基准清单A")
                items_b, name_b = self._extract_exact_lines(source_b_type, text_b, files_b, "目标清单B")
            else:
                items_a, name_a = self._parse_compare_input(
                    source_type=source_a_type,
                    text=text_a,
                    file_paths=files_a,
                    ignore_companion=ignore_companion,
                    default_name="基准清单A",
                )
                items_b, name_b = self._parse_compare_input(
                    source_type=source_b_type,
                    text=text_b,
                    file_paths=files_b,
                    ignore_companion=ignore_companion,
                    default_name="目标清单B",
                )

            res = compare_two_sources(
                items_a,
                items_b,
                source_a_name=name_a,
                source_b_name=name_b,
                match_mode=match_mode,
                ignore_case=ignore_case,
                strip_whitespace=strip_whitespace,
            )
            cid = uuid.uuid4().hex[:16]
            self._store_bounded(self._compare_sessions, cid, CompareSession(compare_id=cid, result=res))

            checklist = [
                {
                    "order_index": e.order_index,
                    "canonical_code": e.canonical_code,
                    "status": e.status,
                    "target_text": e.target_text,
                    "matched_a_count": e.matched_a_count,
                    "matched_a_names": " | ".join(e.matched_a_names),
                    "matched_a_tags": e.matched_a_tags,
                }
                for e in res.target_checklist
            ]
            return {
                "compare_id": cid,
                "mode": "ab",
                "match_mode": res.match_mode,
                "source_a_name": res.source_a_name,
                "source_b_name": res.source_b_name,
                "summary": {
                    "unique_a_count": res.unique_a_count,
                    "unique_b_count": res.unique_b_count,
                    "hit_b_count": res.hit_b_count,
                    "missing_b_count": res.missing_b_count,
                    "coverage_rate": round(res.coverage_rate, 2),
                    "only_in_a_count": len(res.only_in_a),
                    "unrecognized_a_count": len(res.unrecognized_a),
                    "unrecognized_b_count": len(res.unrecognized_b),
                },
                "checklist": checklist,
                "missing_b_codes": list(res.missing_b_codes),
                "matched_b_codes": list(res.matched_b_codes),
                "only_in_a": [_serialize_parse_result(i) for i in res.only_in_a],
            }

    def _extract_exact_lines(
        self,
        source_type: str,
        text: str,
        file_paths: Sequence[Path],
        default_name: str,
    ) -> tuple[list[ParseResult | str], str]:
        st = (source_type or "text").strip().lower()
        if st == "db":
            return (
                database_records_to_parse_results(self.db),
                self.config_manager.get_db_display_name(self.db.db_path),
            )
        if st == "files":
            if not file_paths:
                raise ValueError(f"{default_name}未选择文件")
            from src.core.doc_reader import read_document_lines

            lines: list[str] = []
            for fp in file_paths:
                lines.extend(read_document_lines(fp))
            if not lines:
                raise ValueError(f"{default_name}内容为空")
            src_name = file_paths[0].name if len(file_paths) == 1 else f"{file_paths[0].name} 等 {len(file_paths)} 个文件"
            return lines, src_name
        lines = [ln for ln in str(text or "").splitlines() if ln.strip()]
        if not lines:
            raise ValueError(f"{default_name}内容为空")
        return lines, default_name

    def export_compare(
        self,
        compare_id: str,
        fmt: str,
        scope: str,
        dest_path: Path,
    ) -> Path:
        with self._lock:
            session = self._compare_sessions.get(compare_id)
            if session is None:
                raise ValueError("对比会话已过期，请重新执行比对")
            res = session.result
            fmt_low = fmt.strip().lower()
            scope_low = scope.strip().lower()
            if fmt_low == "xlsx":
                return export_compare_result_excel(res, dest_path)
            if fmt_low == "csv":
                if res.mode == "ab":
                    return export_checklist_csv(
                        res.target_checklist,
                        dest_path,
                        only_missing=(scope_low == "missing"),
                        source_b_name=res.source_b_name,
                    )
                return export_compare_result_csv(res, dest_path)
            if fmt_low == "txt":
                if res.mode == "ab":
                    codes = res.matched_b_codes if scope_low == "matched" else res.missing_b_codes
                    return export_codes_txt(
                        codes,
                        dest_path,
                        unique=True,
                        uppercase=(res.match_mode != "exact_line"),
                    )
                items = (
                    [it for it, _ in res.matched_in_db]
                    if scope_low == "matched"
                    else res.not_in_db
                )
                return export_codes_txt(items, dest_path, unique=True)
            raise ValueError(f"不支持的导出格式：{fmt}")

    # ------------------------------------------------------------------
    # Duplicates Center (重复项中心)
    # ------------------------------------------------------------------

    def _filter_duplicate_groups(
        self,
        groups: list[DuplicateGroup],
        search: str,
    ) -> list[DuplicateGroup]:
        q = (search or "").strip().lower()
        if not q:
            return groups
        matched: list[DuplicateGroup] = []
        for grp in groups:
            if q in grp.canonical_code.lower() or any(
                q in (r.file_name or "").lower()
                or q in (r.source_name or "").lower()
                or q in (r.tags_str or "").lower()
                for r in grp.records
            ):
                matched.append(grp)
        return matched

    def list_duplicates(
        self,
        *,
        include_multipart: bool = True,
        search: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            groups = self._filter_duplicate_groups(
                self.db.get_duplicate_groups(include_multipart=include_multipart),
                search,
            )
            serialized = []
            total_records = 0
            for grp in groups:
                total_records += grp.count
                serialized.append(
                    {
                        "canonical_code": grp.canonical_code,
                        "count": grp.count,
                        "is_possible_multipart": grp.is_possible_multipart,
                        "records": [_serialize_record(r, grp.count) for r in grp.records],
                    }
                )
            return {
                "group_count": len(groups),
                "record_count": total_records,
                "groups": serialized,
            }

    def plan_duplicates(
        self,
        *,
        strategy: str = STRATEGY_KEEP_HIGHEST_TAG_SCORE,
        protect_multipart: bool = True,
        include_multipart: bool = True,
        search: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            groups = self._filter_duplicate_groups(
                self.db.get_duplicate_groups(include_multipart=include_multipart),
                search,
            )
            plan = plan_duplicate_cleanup(
                groups,
                strategy=strategy,
                protect_multipart=protect_multipart,
            )
            return {
                "strategy": plan.strategy,
                "protect_multipart": plan.protect_multipart,
                "keep_ids": list(plan.keep_ids),
                "delete_ids": list(plan.delete_ids),
                "protected_groups": list(plan.protected_groups),
            }

    def cleanup_duplicates(self, delete_ids: Sequence[int]) -> dict[str, Any]:
        with self._lock:
            deleted = execute_duplicate_cleanup(
                self.db,
                [int(i) for i in delete_ids],
                create_backup=self.config_manager.config.auto_backup,
            )
            return {"deleted": deleted, "stats": self.get_bootstrap_state()["stats"]}

    def export_duplicates(
        self,
        fmt: str,
        dest_path: Path,
        *,
        include_multipart: bool = True,
        search: str = "",
    ) -> Path:
        with self._lock:
            groups = self._filter_duplicate_groups(
                self.db.get_duplicate_groups(include_multipart=include_multipart),
                search,
            )
            fmt_low = fmt.strip().lower()
            if fmt_low == "xlsx":
                return export_duplicate_groups_excel(groups, dest_path)
            if fmt_low == "csv":
                return export_duplicate_groups_csv(groups, dest_path)
            raise ValueError(f"不支持的导出格式：{fmt}")

    # ------------------------------------------------------------------
    # Multi-Table Studio (多表工作台)
    # ------------------------------------------------------------------

    def list_tables(self) -> dict[str, Any]:
        with self._lock:
            return {
                "tables": [_serialize_table_summary(t) for t in self._tables],
                "has_dedup_report": self._last_dedup_report is not None,
                "has_merge_result": self._last_merge_result is not None,
            }

    def _add_tables(self, new_tables: Sequence[DataTable]) -> list[dict[str, Any]]:
        added: list[dict[str, Any]] = []
        for tbl in new_tables:
            self._tables.append(tbl)
            self._tables_by_id[tbl.table_id] = tbl
            added.append(_serialize_table_summary(tbl))
        return added

    def inspect_table_file(self, src_path: Path, original_name: str) -> dict[str, Any]:
        with self._lock:
            ext = Path(original_name).suffix.lower()
            needs_options = False
            sheets: list[str] = []
            word_tables: list[dict[str, Any]] = []
            if ext in {".xlsx", ".xlsm"}:
                sheets = list_excel_sheets(src_path)
                needs_options = len(sheets) > 1
            elif ext == ".docx":
                word_tables = list_word_tables_info(src_path)
                needs_options = len(word_tables) > 1 or len(word_tables) == 0

            if not needs_options:
                tables = load_tables_from_file(src_path, parser_engine=self.parser)
                added = self._add_tables(tables)
                return {"needs_options": False, "added": added, "tables": self.list_tables()["tables"]}

            token = uuid.uuid4().hex[:14]
            stage_dir = self.create_temp_dir("tbl_")
            staged_path = stage_dir / safe_filename(original_name, "table" + ext)
            shutil.copy2(src_path, staged_path)
            self._store_bounded(
                self._staged_tables,
                token,
                StagedTableFile(
                    token=token,
                    dir_path=stage_dir,
                    file_path=staged_path,
                    file_name=original_name,
                    ext=ext,
                ),
            )
            return {
                "needs_options": True,
                "token": token,
                "file_name": original_name,
                "ext": ext,
                "sheets": sheets,
                "word_tables": word_tables,
            }

    def load_staged_table(
        self,
        token: str,
        *,
        sheet_names: Optional[list[str]] = None,
        table_indices: Optional[list[int]] = None,
        has_header: bool = True,
        header_row: int = 0,
        include_paragraphs_as_table: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            staged = self._staged_tables.pop(token, None)
            if staged is None or not staged.file_path.is_file():
                raise ValueError("待导入的表格文件已过期，请重新上传")
            try:
                tables = load_tables_from_file(
                    staged.file_path,
                    sheet_names=sheet_names or None,
                    has_header=has_header,
                    header_row=max(0, int(header_row)),
                    include_paragraphs_as_table=include_paragraphs_as_table,
                    table_indices=table_indices or None,
                    parser_engine=self.parser,
                )
                added = self._add_tables(tables)
                return {"added": added, "tables": self.list_tables()["tables"]}
            finally:
                shutil.rmtree(staged.dir_path, ignore_errors=True)

    def load_files_as_tables(self, file_paths: Sequence[Path]) -> dict[str, Any]:
        with self._lock:
            added_all: list[dict[str, Any]] = []
            for fp in file_paths:
                tables = load_tables_from_file(fp, parser_engine=self.parser)
                added_all.extend(self._add_tables(tables))
            return {"added": added_all, "tables": self.list_tables()["tables"]}

    def load_db_as_table(self) -> dict[str, Any]:
        with self._lock:
            name = self.config_manager.get_db_display_name(self.db.db_path)
            tbl = read_database_as_table(self.db, name=f"总库 - {name}")
            added = self._add_tables([tbl])
            return {"added": added, "tables": self.list_tables()["tables"]}

    def _require_table(self, table_id: str) -> DataTable:
        tbl = self._tables_by_id.get(table_id)
        if tbl is None:
            raise ValueError(f"未找到表格：{table_id}")
        return tbl

    def get_table_rows(
        self,
        table_id: str,
        *,
        search: str = "",
        page: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        with self._lock:
            tbl = self._require_table(table_id)
            q = (search or "").strip().lower()
            if q:
                filtered = [
                    (idx + 1, row)
                    for idx, row in enumerate(tbl.rows)
                    if any(q in str(cell).lower() for cell in row)
                ]
            else:
                filtered = [(idx + 1, row) for idx, row in enumerate(tbl.rows)]

            eff_size = max(10, min(500, int(page_size)))
            total_matching = len(filtered)
            total_pages = max(1, (total_matching + eff_size - 1) // eff_size)
            eff_page = max(1, min(int(page), total_pages))
            start = (eff_page - 1) * eff_size
            slice_rows = filtered[start : start + eff_size]
            return {
                "table": _serialize_table_summary(tbl),
                "rows": [{"row_index": r_idx, "cells": list(r)} for r_idx, r in slice_rows],
                "total_matching": total_matching,
                "page": eff_page,
                "page_size": eff_size,
                "total_pages": total_pages,
            }

    def update_table(
        self,
        table_id: str,
        *,
        name: Optional[str] = None,
        rename_column: Optional[dict[str, str]] = None,
        drop_columns: Optional[list[str]] = None,
        move: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._lock:
            tbl = self._require_table(table_id)
            if name is not None and str(name).strip():
                tbl.rename(str(name).strip())
            if rename_column:
                old_col = str(rename_column.get("old", "")).strip()
                new_col = str(rename_column.get("new", "")).strip()
                idx = tbl.get_column_index(old_col)
                if idx < 0:
                    raise ValueError(f"未找到列名：{old_col}")
                if not new_col:
                    raise ValueError("新列名不能为空")
                if new_col != old_col and new_col in tbl.headers:
                    raise ValueError(f"列名已存在：{new_col}")
                tbl.headers[idx] = new_col
            if drop_columns:
                drop_set = set(drop_columns)
                keep_indices = [i for i, h in enumerate(tbl.headers) if h not in drop_set]
                if not keep_indices:
                    raise ValueError("至少保留一列")
                tbl.headers = [tbl.headers[i] for i in keep_indices]
                tbl.rows = [[row[i] if i < len(row) else "" for i in keep_indices] for row in tbl.rows]
            if move in ("up", "down"):
                idx = next((i for i, t in enumerate(self._tables) if t.table_id == table_id), -1)
                if idx >= 0:
                    if move == "up" and idx > 0:
                        self._tables[idx - 1], self._tables[idx] = self._tables[idx], self._tables[idx - 1]
                    elif move == "down" and idx < len(self._tables) - 1:
                        self._tables[idx + 1], self._tables[idx] = self._tables[idx], self._tables[idx + 1]
            return {"table": _serialize_table_summary(tbl), "tables": self.list_tables()["tables"]}

    def dedup_single_table(
        self,
        table_id: str,
        *,
        mode: str = "smart_code",
        key_columns: Optional[list[str]] = None,
        keep_strategy: str = KEEP_STRATEGY_FIRST,
        ignore_case: bool = True,
        strip_whitespace: bool = True,
        ignore_punctuation: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            tbl = self._require_table(table_id)
            cfg = TableMergeConfig(
                mode=MERGE_MODE_UNION_DEDUP,
                dedup_mode=mode,
                key_columns={tbl.table_id: list(key_columns)} if key_columns else {},
                keep_strategy=keep_strategy,
                add_source_column=False,
                ignore_case=ignore_case,
                strip_whitespace=strip_whitespace,
                ignore_punctuation=ignore_punctuation,
            )
            res = merge_tables([tbl], config=cfg, parser_engine=self.parser)
            cleaned = res.merged_table
            cleaned.rename(f"{tbl.name} (去重)")
            added = self._add_tables([cleaned])
            return {
                "stats": res.stats,
                "table": added[0],
                "tables": self.list_tables()["tables"],
            }

    def delete_table(self, table_id: str) -> dict[str, Any]:
        with self._lock:
            if table_id not in self._tables_by_id:
                raise ValueError(f"未找到表格：{table_id}")
            self._tables_by_id.pop(table_id, None)
            self._tables = [t for t in self._tables if t.table_id != table_id]
            return self.list_tables()

    def clear_tables(self) -> dict[str, Any]:
        with self._lock:
            self._tables.clear()
            self._tables_by_id.clear()
            self._last_dedup_report = None
            self._last_merge_result = None
            return self.list_tables()

    def run_tables_dedup(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if not self._tables:
                raise ValueError("请先加载至少一张表格")
            cfg = TableDedupConfig(
                mode=str(payload.get("mode", "smart_code")),
                key_columns=dict(payload.get("key_columns") or {}),
                ignore_case=bool(payload.get("ignore_case", True)),
                strip_whitespace=bool(payload.get("strip_whitespace", True)),
                ignore_punctuation=bool(payload.get("ignore_punctuation", False)),
                include_intra_table=bool(payload.get("include_intra_table", True)),
                include_cross_table=bool(payload.get("include_cross_table", True)),
                scan_all_columns_for_code=bool(payload.get("scan_all_columns_for_code", True)),
            )
            report = run_multi_table_dedup(self._tables, config=cfg, parser_engine=self.parser)
            self._last_dedup_report = report

            def _ser_group(g: Any) -> dict[str, Any]:
                return {
                    "key_value": g.key_value,
                    "is_cross_table": g.is_cross_table,
                    "table_names": list(g.table_names),
                    "table_count": g.table_count,
                    "total_rows": g.total_rows,
                    "rows": [_serialize_row_ref(r) for r in g.rows[:200]],
                }

            return {
                "summary": {
                    "total_rows": report.total_rows,
                    "unique_key_count": report.unique_key_count,
                    "cross_group_count": len(report.cross_table_groups),
                    "intra_group_count": len(report.intra_table_groups),
                    "intersection_count": len(report.intersection_keys),
                    "unrecognized_count": len(report.unrecognized_rows),
                },
                "table_stats": report.table_stats,
                "cross_table_groups": [_ser_group(g) for g in report.cross_table_groups[:500]],
                "intra_table_groups": [_ser_group(g) for g in report.intra_table_groups[:500]],
                "intersection_rows": [_serialize_row_ref(r) for r in report.intersection_rows[:500]],
                "unique_by_table": {
                    k: [_serialize_row_ref(r) for r in v[:300]]
                    for k, v in report.unique_by_table.items()
                },
                "unrecognized_rows": [_serialize_row_ref(r) for r in report.unrecognized_rows[:500]],
            }

    def export_tables_dedup(self, fmt: str, dest_path: Path) -> Path:
        with self._lock:
            if self._last_dedup_report is None:
                raise ValueError("尚未运行多表查重")
            fmt_low = fmt.strip().lower()
            if fmt_low == "xlsx":
                merged = self._last_merge_result.merged_table if self._last_merge_result else None
                return export_dedup_report_excel(self._last_dedup_report, dest_path, merged_table=merged)
            if fmt_low == "docx":
                return export_dedup_report_word(self._last_dedup_report, dest_path)
            raise ValueError(f"不支持的导出格式：{fmt}")

    def run_tables_merge(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if not self._tables:
                raise ValueError("请先加载至少一张表格")
            cfg = TableMergeConfig(
                mode=str(payload.get("mode", MERGE_MODE_UNION_DEDUP)),
                align_mode=str(payload.get("align_mode", "by_header")),
                dedup_mode=str(payload.get("dedup_mode", "smart_code")),
                key_columns=dict(payload.get("key_columns") or {}),
                keep_strategy=str(payload.get("keep_strategy", KEEP_STRATEGY_FIRST)),
                join_type=str(payload.get("join_type", "left")),
                primary_table_id=str(payload.get("primary_table_id", "")),
                add_source_column=bool(payload.get("add_source_column", True)),
                add_row_index_column=bool(payload.get("add_row_index_column", False)),
                add_extracted_code_column=bool(payload.get("add_extracted_code_column", False)),
                ignore_case=bool(payload.get("ignore_case", True)),
                strip_whitespace=bool(payload.get("strip_whitespace", True)),
                ignore_punctuation=bool(payload.get("ignore_punctuation", False)),
                scan_all_columns_for_code=bool(payload.get("scan_all_columns_for_code", True)),
                join_match_mode=str(payload.get("join_match_mode", "all")),
            )
            result = merge_tables(self._tables, config=cfg, parser_engine=self.parser)
            self._last_merge_result = result
            tbl = result.merged_table
            return {
                "stats": result.stats,
                "merged_table": _serialize_table_summary(tbl),
                "preview_rows": [list(r) for r in tbl.rows[:200]],
                "dropped_count": len(result.dropped_rows),
                "dropped_rows": [_serialize_row_ref(r) for r in result.dropped_rows[:200]],
            }

    def import_merged_table_to_db(
        self,
        *,
        code_column: Optional[str] = None,
        skip_existing: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            if self._last_merge_result is None:
                raise ValueError("尚未生成合并结果")
            res = import_table_to_database(
                self._last_merge_result.merged_table,
                self.db,
                parser_engine=self.parser,
                code_column=code_column,
                skip_existing=skip_existing,
            )
            res["stats"] = self.get_bootstrap_state()["stats"]
            return res

    def export_tables_merge(
        self,
        fmt: str,
        dest_path: Path,
        *,
        column_index: int = 0,
    ) -> Path:
        with self._lock:
            if self._last_merge_result is None:
                raise ValueError("尚未生成合并结果")
            tbl = self._last_merge_result.merged_table
            fmt_low = fmt.strip().lower()
            if fmt_low == "xlsx":
                return export_table_excel(tbl, dest_path)
            if fmt_low == "docx":
                return export_table_word(tbl, dest_path, title=tbl.name)
            if fmt_low == "csv":
                return export_table_csv(tbl, dest_path)
            if fmt_low == "txt":
                return export_table_txt(tbl, dest_path, column_index=max(0, int(column_index)))
            raise ValueError(f"不支持的导出格式：{fmt}")

    # ------------------------------------------------------------------
    # Rules & Backups (规则与备份)
    # ------------------------------------------------------------------

    def test_parse(self, text: str) -> list[dict[str, Any]]:
        with self._lock:
            lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()][:500]
            rows: list[dict[str, Any]] = []
            for idx, ln in enumerate(lines, start=1):
                results = self.parser.parse_line(ln, source_name="测试", line_number=idx)
                for res in results:
                    rows.append(_serialize_parse_result(res, idx))
            return rows

    def list_rules(self) -> list[dict[str, Any]]:
        with self._lock:
            return [_serialize_rule(r) for r in self.rule_registry.get_all_rules()]

    def add_rule(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        with self._lock:
            name = str(payload.get("name", "")).strip()
            pattern = str(payload.get("pattern", "")).strip()
            if not name:
                raise ValueError("规则名称不能为空")
            ok, err = RuleRegistry.validate_pattern(pattern)
            if not ok:
                raise ValueError(err)
            rule = CustomRule(
                id=f"custom_{uuid.uuid4().hex[:10]}",
                name=name,
                pattern=pattern,
                format_template=str(payload.get("format_template", "") or "").strip(),
                priority=max(1, min(999, int(payload.get("priority", 5)))),
                enabled=bool(payload.get("enabled", True)),
                is_builtin=False,
                category=str(payload.get("category", "自定义") or "自定义").strip(),
                description=str(payload.get("description", "") or "").strip(),
                example=str(payload.get("example", "") or "").strip(),
            )
            self.rule_registry.add_rule(rule)
            self.rule_registry.save_custom_rules(self.config_manager.config.custom_rules_path)
            return self.list_rules()

    def update_rule(self, rule_id: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
        with self._lock:
            existing = next((r for r in self.rule_registry.get_all_rules() if r.id == rule_id), None)
            if existing is None:
                raise ValueError(f"未找到规则：{rule_id}")
            if existing.is_builtin:
                if "enabled" in payload:
                    self.rule_registry.set_rule_enabled(rule_id, bool(payload["enabled"]))
            else:
                if "pattern" in payload:
                    ok, err = RuleRegistry.validate_pattern(str(payload["pattern"]))
                    if not ok:
                        raise ValueError(err)
                updated = CustomRule(
                    id=existing.id,
                    name=str(payload.get("name", existing.name)).strip() or existing.name,
                    pattern=str(payload.get("pattern", existing.pattern)).strip() or existing.pattern,
                    format_template=str(payload.get("format_template", existing.format_template)).strip(),
                    priority=max(1, min(999, int(payload.get("priority", existing.priority)))),
                    enabled=bool(payload.get("enabled", existing.enabled)),
                    is_builtin=False,
                    category=str(payload.get("category", existing.category)).strip() or "自定义",
                    description=str(payload.get("description", existing.description)).strip(),
                    example=str(payload.get("example", existing.example)).strip(),
                )
                self.rule_registry.update_rule(updated)
            self.rule_registry.save_custom_rules(self.config_manager.config.custom_rules_path)
            return self.list_rules()

    def delete_rule(self, rule_id: str) -> list[dict[str, Any]]:
        with self._lock:
            existing = next((r for r in self.rule_registry.get_all_rules() if r.id == rule_id), None)
            if existing is None:
                raise ValueError(f"未找到规则：{rule_id}")
            if existing.is_builtin:
                raise ValueError("内置规则不可删除，仅可禁用")
            self.rule_registry.delete_rule(rule_id)
            self.rule_registry.save_custom_rules(self.config_manager.config.custom_rules_path)
            return self.list_rules()

    def list_backups(self) -> list[dict[str, Any]]:
        with self._lock:
            items: list[dict[str, Any]] = []
            for p in self.db.list_backups():
                try:
                    st = p.stat()
                    mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                    size = st.st_size
                except OSError:
                    mtime = ""
                    size = 0
                items.append({"name": p.name, "size": size, "modified_at": mtime})
            return items

    def create_backup(self) -> dict[str, Any]:
        with self._lock:
            bak = self.db.create_backup(reason="manual")
            return {
                "created": bak.name if bak else "",
                "backups": self.list_backups(),
            }

    def restore_backup(self, backup_name: str) -> dict[str, Any]:
        with self._lock:
            backup_dir = self.db.get_backup_dir()
            if backup_dir is None:
                raise DatabaseError("当前数据库不支持备份恢复")
            cleaned = Path(str(backup_name or "")).name
            if not cleaned or cleaned != str(backup_name or "").strip():
                raise ValueError("无效的备份文件名")
            target = (backup_dir / cleaned).resolve()
            if target.parent != backup_dir.resolve() or not target.is_file():
                raise ValueError(f"未找到备份文件：{cleaned}")
            self.db.restore_backup(target)
            return {
                "restored": cleaned,
                "bootstrap": self.get_bootstrap_state(),
                "backups": self.list_backups(),
            }

    # ------------------------------------------------------------------
    # CloudDrive2 Staged Intake (网盘入库)
    # ------------------------------------------------------------------

    @staticmethod
    def _mask_token(token: str) -> str:
        t = str(token or "").strip()
        if not t:
            return ""
        if len(t) <= 8:
            return "*" * len(t)
        return f"{t[:4]}...{t[-4:]}"

    def _effective_cd2_credentials(
        self,
        url: Optional[str] = None,
        token: Optional[str] = None,
    ) -> tuple[str, str]:
        cfg = self.config_manager.config
        eff_url = (
            str(url).strip()
            if url is not None and str(url).strip()
            else (cfg.cd2_url or os.environ.get("CD2_URL", "").strip())
        )
        eff_token = (
            str(token).strip()
            if token is not None and str(token).strip()
            else (cfg.cd2_token or os.environ.get("CD2_TOKEN", "").strip())
        )
        return eff_url, eff_token

    def get_cd2_config(self) -> dict[str, Any]:
        with self._lock:
            cfg = self.config_manager.config
            env_url = os.environ.get("CD2_URL", "").strip()
            env_token = os.environ.get("CD2_TOKEN", "").strip()
            eff_url = cfg.cd2_url or env_url
            eff_token = cfg.cd2_token or env_token
            stats = self.db.get_stats()
            return {
                "url": eff_url,
                "has_token": bool(eff_token),
                "token_hint": self._mask_token(eff_token),
                "pending_dir": cfg.cd2_pending_dir,
                "library_dir": cfg.cd2_library_dir,
                "library_synced_at": cfg.cd2_library_synced_at,
                "missing_path_count": self.db.count_missing_paths(),
                "total_records": stats.total_records,
                "token_from_env": bool(not cfg.cd2_token and env_token),
            }

    def update_cd2_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cfg = self.config_manager.config
            if "url" in payload:
                cfg.cd2_url = str(payload.get("url") or "").strip()
            if payload.get("clear_token"):
                cfg.cd2_token = ""
            elif "token" in payload:
                tok = str(payload.get("token") or "").strip()
                if tok:
                    cfg.cd2_token = tok
            if "pending_dir" in payload:
                raw_p = str(payload.get("pending_dir") or "").strip()
                cfg.cd2_pending_dir = normalize_cd2_path(raw_p) if raw_p else ""
            if "library_dir" in payload:
                raw_l = str(payload.get("library_dir") or "").strip()
                cfg.cd2_library_dir = normalize_cd2_path(raw_l) if raw_l else ""
            self.config_manager.save()
            return self.get_cd2_config()

    def test_cd2_connection(
        self,
        *,
        url: Optional[str] = None,
        token: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._lock:
            eff_url, eff_token = self._effective_cd2_credentials(url=url, token=token)
        with self._cd2_client_factory(eff_url, eff_token) as client:
            return client.test_connection().to_dict()

    def cd2_browse_dirs(
        self,
        path: str = "/",
        *,
        url: Optional[str] = None,
        token: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._lock:
            eff_url, eff_token = self._effective_cd2_credentials(url=url, token=token)
        norm = normalize_cd2_path(path) or "/"
        with self._cd2_client_factory(eff_url, eff_token) as client:
            entries = client.list_files(norm, force_refresh=False, recursive=False, include_dirs=True)
        dirs = [
            {"name": e.name, "path": e.full_path}
            for e in entries
            if e.is_directory and e.full_path
        ]
        file_count = sum(1 for e in entries if not e.is_directory)
        parent = "" if norm == "/" else cd2_parent_dir(norm)
        return {
            "current": norm,
            "parent": parent,
            "dirs": dirs,
            "file_count": file_count,
        }

    def cd2_backfill_paths(
        self,
        *,
        base_dir: Optional[str] = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            eff_dir = normalize_cd2_path(
                base_dir if base_dir is not None and str(base_dir).strip() else self.config_manager.config.cd2_library_dir
            )
            if not eff_dir:
                raise ValueError("请先填写媒体库文件夹路径")
            updated = self.db.backfill_empty_paths(eff_dir, overwrite=overwrite)
            return {
                "updated": updated,
                "base_dir": eff_dir,
                "cd2": self.get_cd2_config(),
            }

    def cd2_sync_library_once(
        self,
        *,
        library_dir: Optional[str] = None,
        import_missing: bool = False,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            eff_url, eff_token = self._effective_cd2_credentials()
            eff_lib = normalize_cd2_path(
                library_dir if library_dir is not None and str(library_dir).strip() else self.config_manager.config.cd2_library_dir
            )
            comp_exts = self._effective_companion_exts(None)
        if not eff_lib:
            raise Cd2Error("请先配置媒体库文件夹路径")

        with self._cd2_client_factory(eff_url, eff_token) as client:
            with self._lock:
                res = sync_library_once(
                    client,
                    self.db,
                    self.parser,
                    library_dir=eff_lib,
                    companion_extensions=comp_exts,
                    import_missing=import_missing,
                    force_refresh=force_refresh,
                )
                self.config_manager.config.cd2_library_dir = eff_lib
                self.config_manager.config.cd2_library_synced_at = res["synced_at"]
                self.config_manager.save()
                res["cd2"] = self.get_cd2_config()
                res["stats"] = self.get_bootstrap_state()["stats"]
                return res

    def cd2_scan_pending(
        self,
        *,
        pending_dir: Optional[str] = None,
        library_dir: Optional[str] = None,
        force_refresh: bool = False,
        recursive: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            eff_url, eff_token = self._effective_cd2_credentials()
            eff_pending = normalize_cd2_path(
                pending_dir if pending_dir is not None and str(pending_dir).strip() else self.config_manager.config.cd2_pending_dir
            )
            eff_lib = normalize_cd2_path(
                library_dir if library_dir is not None and str(library_dir).strip() else self.config_manager.config.cd2_library_dir
            )
            comp_exts = self._effective_companion_exts(None)
            db_path = self.db.db_path
        if not eff_pending:
            raise Cd2Error("请先配置待入库文件夹路径")

        sid = uuid.uuid4().hex[:16]
        with self._cd2_client_factory(eff_url, eff_token) as client:
            session = scan_pending_folder(
                client,
                self.parser,
                session_id=sid,
                db_path=db_path,
                pending_dir=eff_pending,
                library_dir=eff_lib,
                companion_extensions=comp_exts,
                force_refresh=force_refresh,
                recursive=recursive,
            )

        with self._lock:
            self._store_bounded(self._cd2_sessions, sid, session)
            payload = session.build_view_payload(self.db)
            payload["cd2"] = self.get_cd2_config()
            return payload

    def _require_cd2_session(self, session_id: Optional[str] = None) -> Cd2IntakeSession:
        if session_id:
            session = self._cd2_sessions.get(session_id)
            if session is None:
                raise ValueError("当前扫描会话已失效，请重新扫描待入库目录")
            return session
        if not self._cd2_sessions:
            raise ValueError("尚未扫描待入库目录")
        return next(reversed(self._cd2_sessions.values()))

    def cd2_get_session(self, session_id: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            if not self._cd2_sessions:
                return {"session": None, "cd2": self.get_cd2_config()}
            session = self._require_cd2_session(session_id)
            if session.db_path != self.db.db_path:
                return {"session": None, "cd2": self.get_cd2_config()}
            payload = session.build_view_payload(self.db)
            payload["cd2"] = self.get_cd2_config()
            return {"session": payload, "cd2": payload["cd2"]}

    def cd2_execute_delete(
        self,
        *,
        session_id: str,
        pending_paths: Sequence[str],
        library_record_ids: Sequence[int],
    ) -> dict[str, Any]:
        with self._lock:
            session = self._require_cd2_session(session_id)
            if session.db_path != self.db.db_path:
                raise ValueError("当前数据库已切换，请重新扫描待入库目录")
            eff_url, eff_token = self._effective_cd2_credentials()
            eff_lib = session.library_dir or self.config_manager.config.cd2_library_dir

        with self._cd2_client_factory(eff_url, eff_token) as client:
            with self._lock:
                res = execute_step_delete(
                    client,
                    self.db,
                    self.parser,
                    pending_paths=pending_paths,
                    library_record_ids=library_record_ids,
                    library_dir=eff_lib,
                )
                session.remove_pending_paths(res["deleted_pending_paths"])
                res["session"] = session.build_view_payload(self.db)
                res["cd2"] = self.get_cd2_config()
                res["stats"] = self.get_bootstrap_state()["stats"]
                return res

    def cd2_execute_move(
        self,
        *,
        session_id: str,
        pending_paths: Sequence[str],
        conflict_policy: str = "skip",
    ) -> dict[str, Any]:
        with self._lock:
            session = self._require_cd2_session(session_id)
            if session.db_path != self.db.db_path:
                raise ValueError("当前数据库已切换，请重新扫描待入库目录")
            eff_url, eff_token = self._effective_cd2_credentials()
            eff_lib = session.library_dir or self.config_manager.config.cd2_library_dir
            wanted = {normalize_cd2_path(p) for p in pending_paths if normalize_cd2_path(p)}
            items_to_move = [it for it in session.pending_items if it.full_path in wanted]

        if not items_to_move:
            raise ValueError("请先勾选需要移入媒体库的待入库文件")

        with self._cd2_client_factory(eff_url, eff_token) as client:
            with self._lock:
                res = execute_step_move(
                    client,
                    self.db,
                    items_to_move=items_to_move,
                    library_dir=eff_lib,
                    conflict_policy=conflict_policy,
                )
                session.remove_pending_paths(res["moved_paths"])
                res["session"] = session.build_view_payload(self.db)
                res["cd2"] = self.get_cd2_config()
                res["stats"] = self.get_bootstrap_state()["stats"]
                return res
