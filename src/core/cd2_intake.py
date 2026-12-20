"""Staged CloudDrive2 intake workflow: scan pending -> compare DB -> delete -> move & sync DB.

Designed for flat cloud media libraries (e.g. 115 via CD2) to avoid repeated
full-library traversal:
1. Scan ONLY the pending intake folder via CD2 ``GetSubFiles`` and match against
   the local SQLite library index.
2. Delete chosen duplicate side(s) via CD2 ``DeleteFiles`` (removing deleted
   library entries from SQLite automatically) so the user can run CMS sync.
3. Move remaining pending files into the media library via CD2 ``MoveFile`` and
   record their new paths & sizes directly into SQLite.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Collection, Optional, Sequence

from .cd2_client import (
    Cd2Client,
    Cd2Error,
    Cd2FileEntry,
    cd2_basename,
    join_cd2_path,
    normalize_cd2_path,
)
from .database import (
    DatabaseRepository,
    _clean_legacy_filename,
    is_group_possible_multipart,
    normalize_part_key,
)
from .io_utils import normalize_companion_extensions
from .models import DataRecord, ImportBatch, ParseResult, ScannedItem, compute_tag_score
from .normalizer import split_known_extension
from .parser import CodeParser


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def cd2_entries_to_scanned(
    entries: Sequence[Cd2FileEntry],
    *,
    source_name: str,
    companion_extensions: Optional[Collection[str]] = None,
) -> tuple[list[ScannedItem], int]:
    """Convert CD2 file entries to ``ScannedItem`` list, filtering companion files."""
    comp_exts = normalize_companion_extensions(companion_extensions)
    scanned: list[ScannedItem] = []
    skipped = 0
    for idx, entry in enumerate(entries, start=1):
        if entry.is_directory:
            continue
        name = entry.name or cd2_basename(entry.full_path)
        if not name:
            continue
        _, ext = split_known_extension(name)
        is_comp = bool(ext and ext.lower() in comp_exts)
        if is_comp:
            skipped += 1
            continue
        scanned.append(
            ScannedItem(
                raw_text=name,
                file_name=name,
                full_path=normalize_cd2_path(entry.full_path),
                source_name=source_name,
                source_type="cd2",
                line_number=idx,
                file_size=max(0, int(entry.size or 0)),
                file_ext=ext,
                is_companion=False,
            )
        )
    return scanned, skipped


@dataclass
class PendingCd2Item:
    """Parsed file residing in the CD2 pending intake folder."""

    full_path: str
    file_name: str
    file_size: int
    file_ext: str
    canonical_code: str
    prefix: str
    number: str
    raw_code: str
    tags: list[str] = field(default_factory=list)
    part: str = ""
    matched_rule: str = ""
    confidence: float = 0.0
    recognized: bool = False

    @property
    def tag_score(self) -> int:
        return compute_tag_score(self.tags)

    def to_dict(self) -> dict[str, Any]:
        return {
            "full_path": self.full_path,
            "file_name": self.file_name,
            "file_size": self.file_size,
            "file_ext": self.file_ext,
            "canonical_code": self.canonical_code,
            "prefix": self.prefix,
            "number": self.number,
            "raw_code": self.raw_code,
            "tags": list(self.tags),
            "tags_str": ",".join(self.tags),
            "tag_score": self.tag_score,
            "part": self.part,
            "matched_rule": self.matched_rule,
            "confidence": self.confidence,
            "recognized": self.recognized,
        }

    @classmethod
    def from_parse_result(cls, item: ParseResult) -> "PendingCd2Item":
        return cls(
            full_path=normalize_cd2_path(item.full_path),
            file_name=item.file_name or cd2_basename(item.full_path) or item.raw_text,
            file_size=max(0, int(item.file_size or 0)),
            file_ext=item.file_ext,
            canonical_code=item.canonical_code,
            prefix=item.prefix,
            number=item.number,
            raw_code=item.raw_code,
            tags=list(item.tags),
            part=item.part,
            matched_rule=item.matched_rule,
            confidence=item.confidence,
            recognized=item.recognized,
        )


def _serialize_library_candidate(rec: DataRecord, library_dir: str) -> dict[str, Any]:
    stored = normalize_cd2_path(rec.full_path) if str(rec.full_path or "").strip().startswith("/") else ""
    inferred = ""
    if not stored and library_dir and rec.file_name:
        inferred = join_cd2_path(library_dir, rec.file_name)
    cd2_path = stored or inferred
    return {
        "id": rec.id,
        "canonical_code": rec.canonical_code,
        "file_name": rec.file_name or rec.raw_text,
        "full_path": rec.full_path,
        "cd2_path": cd2_path,
        "path_stored": bool(stored),
        "file_size": rec.file_size,
        "file_ext": rec.file_ext,
        "tags": list(rec.tags),
        "tags_str": rec.tags_str,
        "tag_score": rec.tag_score,
        "part": rec.part,
        "source_name": rec.source_name,
        "created_at": rec.created_at,
    }


def _group_is_multipart(pending_items: Sequence[PendingCd2Item], lib_records: Sequence[DataRecord]) -> bool:
    parts: set[str] = set()
    for p in pending_items:
        parts.add(normalize_part_key(p.part))
    for r in lib_records:
        parts.add(normalize_part_key(r.part))
    non_empty = {p for p in parts if p}
    return bool(non_empty) and len(parts) >= 2


@dataclass
class Cd2IntakeSession:
    """In-memory snapshot of a CD2 pending folder scan & comparison."""

    session_id: str
    db_path: str
    pending_dir: str
    library_dir: str
    scanned_at: str
    total_files: int
    skipped_companions: int
    pending_items: list[PendingCd2Item] = field(default_factory=list)

    def remove_pending_paths(self, removed: Collection[str]) -> None:
        drop = {normalize_cd2_path(p) for p in removed if normalize_cd2_path(p)}
        if not drop:
            return
        self.pending_items = [it for it in self.pending_items if it.full_path not in drop]

    def build_view_payload(self, db: DatabaseRepository) -> dict[str, Any]:
        """Re-evaluate current pending items against SQLite (zero CD2 calls)."""
        recognized_codes = [it.canonical_code for it in self.pending_items if it.recognized and it.canonical_code]
        db_map = db.find_by_codes(recognized_codes) if recognized_codes else {}

        pending_by_code: dict[str, list[PendingCd2Item]] = {}
        unrecognized: list[PendingCd2Item] = []
        for it in self.pending_items:
            if it.recognized and it.canonical_code:
                pending_by_code.setdefault(it.canonical_code, []).append(it)
            else:
                unrecognized.append(it)

        duplicate_groups: list[dict[str, Any]] = []
        batch_duplicate_groups: list[dict[str, Any]] = []
        new_items: list[PendingCd2Item] = []

        for code, p_list in sorted(pending_by_code.items(), key=lambda kv: kv[0]):
            lib_recs = db_map.get(code, [])
            if lib_recs:
                duplicate_groups.append(
                    {
                        "canonical_code": code,
                        "is_possible_multipart": _group_is_multipart(p_list, lib_recs),
                        "pending_items": [p.to_dict() for p in p_list],
                        "library_records": [_serialize_library_candidate(r, self.library_dir) for r in lib_recs],
                    }
                )
            elif len(p_list) > 1:
                parts = {normalize_part_key(p.part) for p in p_list}
                non_empty_parts = {p for p in parts if p}
                is_mp = bool(non_empty_parts) and len(parts) >= 2
                batch_duplicate_groups.append(
                    {
                        "canonical_code": code,
                        "is_possible_multipart": is_mp,
                        "pending_items": [p.to_dict() for p in p_list],
                    }
                )
            else:
                new_items.extend(p_list)

        return {
            "session_id": self.session_id,
            "pending_dir": self.pending_dir,
            "library_dir": self.library_dir,
            "scanned_at": self.scanned_at,
            "summary": {
                "total_files": self.total_files,
                "remaining_pending": len(self.pending_items),
                "skipped_companions": self.skipped_companions,
                "duplicate_group_count": len(duplicate_groups),
                "duplicate_pending_count": sum(len(g["pending_items"]) for g in duplicate_groups),
                "batch_duplicate_group_count": len(batch_duplicate_groups),
                "new_count": len(new_items),
                "unrecognized_count": len(unrecognized),
            },
            "duplicate_groups": duplicate_groups,
            "batch_duplicate_groups": batch_duplicate_groups,
            "new_items": [p.to_dict() for p in new_items],
            "unrecognized_items": [p.to_dict() for p in unrecognized],
            "all_pending": [p.to_dict() for p in self.pending_items],
        }


def scan_pending_folder(
    client: Cd2Client,
    parser: CodeParser,
    *,
    session_id: str,
    db_path: str,
    pending_dir: str,
    library_dir: str,
    companion_extensions: Optional[Collection[str]] = None,
    force_refresh: bool = False,
    recursive: bool = False,
) -> Cd2IntakeSession:
    """List ONLY the pending intake folder on CD2 and parse codes."""
    norm_pending = normalize_cd2_path(pending_dir)
    norm_library = normalize_cd2_path(library_dir)
    if not norm_pending:
        raise Cd2Error("请先配置待入库文件夹路径")

    entries = client.list_files(
        norm_pending,
        force_refresh=force_refresh,
        recursive=recursive,
        include_dirs=False,
    )
    scanned, skipped = cd2_entries_to_scanned(
        entries,
        source_name=f"CD2:{norm_pending}",
        companion_extensions=companion_extensions,
    )
    parsed = parser.parse_items(scanned, ignore_companions=False)
    pending_items = [PendingCd2Item.from_parse_result(p) for p in parsed]

    return Cd2IntakeSession(
        session_id=session_id,
        db_path=db_path,
        pending_dir=norm_pending,
        library_dir=norm_library,
        scanned_at=_now_iso(),
        total_files=len(entries),
        skipped_companions=skipped,
        pending_items=pending_items,
    )


def sync_library_once(
    client: Cd2Client,
    db: DatabaseRepository,
    parser: CodeParser,
    *,
    library_dir: str,
    companion_extensions: Optional[Collection[str]] = None,
    import_missing: bool = False,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Perform a single flat listing of the CD2 media library to record paths & sizes.

    Matches existing DB records first by exact filename, then unambiguously by
    canonical code, and writes their exact ``full_path`` & ``file_size`` into SQLite
    so future scans never need to traverse the media library again.
    """
    norm_library = normalize_cd2_path(library_dir)
    if not norm_library:
        raise Cd2Error("请先配置媒体库文件夹路径")

    entries = client.list_files(
        norm_library,
        force_refresh=force_refresh,
        recursive=False,
        include_dirs=False,
    )
    scanned, skipped = cd2_entries_to_scanned(
        entries,
        source_name=f"CD2:{norm_library}",
        companion_extensions=companion_extensions,
    )
    parsed = parser.parse_items(scanned, ignore_companions=False)

    by_filename: dict[str, ParseResult] = {}
    by_code: dict[str, list[ParseResult]] = {}
    for p in parsed:
        fname = (p.file_name or cd2_basename(p.full_path)).strip().lower()
        if fname and fname not in by_filename:
            by_filename[fname] = p
        if p.recognized and p.canonical_code:
            by_code.setdefault(p.canonical_code, []).append(p)

    existing_records = db.get_all_records()
    updates: list[tuple[int, str, Optional[int], str, str]] = []
    matched_paths: set[str] = set()
    matched_names: set[str] = set()

    for rec in existing_records:
        if rec.id is None:
            continue
        raw_rec_name = (rec.file_name or cd2_basename(rec.full_path) or rec.raw_text).strip()
        rec_name = _clean_legacy_filename(raw_rec_name).lower()
        if rec_name:
            matched_names.add(rec_name)
        if rec.full_path:
            matched_paths.add(normalize_cd2_path(rec.full_path))

        hit: Optional[ParseResult] = None
        if rec_name and rec_name in by_filename:
            hit = by_filename[rec_name]
        elif not str(rec.full_path or "").strip() and rec.canonical_code:
            candidates = by_code.get(rec.canonical_code, [])
            if len(candidates) == 1:
                hit = candidates[0]
            elif len(candidates) > 1:
                if rec.part:
                    part_matches = [
                        c for c in candidates if normalize_part_key(c.part) == normalize_part_key(rec.part)
                    ]
                    if len(part_matches) == 1:
                        hit = part_matches[0]
                if hit is None and rec.raw_text:
                    raw_low = rec.raw_text.lower()
                    substr_matches = [
                        c for c in candidates if c.file_name and c.file_name.lower() in raw_low
                    ]
                    if len(substr_matches) == 1:
                        hit = substr_matches[0]

        if hit is not None:
            hit_path = normalize_cd2_path(hit.full_path)
            hit_name = (hit.file_name or cd2_basename(hit_path)).strip()
            hit_ext = hit.file_ext or split_known_extension(hit_name)[1]
            matched_paths.add(hit_path)
            if hit_name:
                matched_names.add(hit_name.lower())
            needs_update = (
                normalize_cd2_path(rec.full_path) != hit_path
                or (hit.file_size > 0 and rec.file_size != hit.file_size)
                or (hit_name and rec.file_name != hit_name)
            )
            if needs_update:
                updates.append((rec.id, hit_path, hit.file_size, hit_name, hit_ext))

    updated_count = db.update_record_paths_and_sizes(updates)

    imported_count = 0
    if import_missing:
        new_records: list[DataRecord] = []
        for p in parsed:
            p_path = normalize_cd2_path(p.full_path)
            p_name = (p.file_name or cd2_basename(p_path)).strip().lower()
            if p_path in matched_paths or (p_name and p_name in matched_names):
                continue
            if not p.recognized:
                continue
            new_records.append(DataRecord.from_parse_result(p))
        if new_records:
            batch = ImportBatch(
                source_name=f"CD2:{norm_library}",
                source_type="cd2",
                total_count=len(parsed),
                added_count=len(new_records),
                duplicate_count=len(parsed) - len(new_records),
                unrecognized_count=sum(1 for p in parsed if not p.recognized),
            )
            saved, _ = db.add_records(new_records, batch=batch)
            imported_count = len(saved)

    return {
        "library_dir": norm_library,
        "scanned_files": len(entries),
        "skipped_companions": skipped,
        "updated_paths": updated_count,
        "imported_new": imported_count,
        "still_missing_paths": db.count_missing_paths(),
        "synced_at": _now_iso(),
    }


def resolve_library_record_cd2_path(
    client: Cd2Client,
    db: DatabaseRepository,
    parser: CodeParser,
    rec: DataRecord,
    library_dir: str,
) -> tuple[Optional[str], Optional[str]]:
    """Resolve the exact CD2 path for a single DB record without full-library traversal."""
    raw_full = str(rec.full_path or "").strip()
    if raw_full.startswith("/"):
        norm = normalize_cd2_path(raw_full)
        return norm, None

    norm_lib = normalize_cd2_path(library_dir)
    if not norm_lib:
        return None, f"记录 #{rec.id} ({rec.canonical_code}) 缺少路径且未配置媒体库目录"

    clean_fname = _clean_legacy_filename(rec.file_name)
    if clean_fname and "|" not in clean_fname:
        candidate = join_cd2_path(norm_lib, clean_fname)
        found = client.find_file(candidate)
        if found and not found.is_directory and found.full_path:
            if rec.id is not None:
                found_ext = split_known_extension(found.name)[1]
                db.update_record_paths_and_sizes(
                    [(rec.id, found.full_path, found.size, found.name, found_ext)],
                    create_backup=False,
                )
            return found.full_path, None

    # Targeted search fallback (only for this single duplicate record)
    queries: list[str] = []
    if clean_fname and "|" not in clean_fname:
        queries.append(clean_fname)
    if rec.canonical_code and rec.canonical_code not in queries:
        queries.append(rec.canonical_code)

    for query in queries:
        hits = client.search_files(norm_lib, query, fuzzy=True, force_refresh=False)
        if not hits:
            continue
        if clean_fname and "|" not in clean_fname:
            exact = [h for h in hits if h.name.lower() == clean_fname.lower()]
            if len(exact) == 1:
                if rec.id is not None:
                    ext = split_known_extension(exact[0].name)[1]
                    db.update_record_paths_and_sizes(
                        [(rec.id, exact[0].full_path, exact[0].size, exact[0].name, ext)],
                        create_backup=False,
                    )
                return exact[0].full_path, None
        if rec.canonical_code:
            code_hits: list[Cd2FileEntry] = []
            for h in hits:
                parsed = parser.parse_line(h.name)
                if any(p.recognized and p.canonical_code == rec.canonical_code for p in parsed):
                    code_hits.append(h)
            if len(code_hits) == 1:
                if rec.id is not None:
                    ext = split_known_extension(code_hits[0].name)[1]
                    db.update_record_paths_and_sizes(
                        [(rec.id, code_hits[0].full_path, code_hits[0].size, code_hits[0].name, ext)],
                        create_backup=False,
                    )
                return code_hits[0].full_path, None
            if len(code_hits) > 1:
                return (
                    None,
                    f"记录 #{rec.id} ({rec.canonical_code}) 在媒体库中匹配到 {len(code_hits)} 个文件，为防误删已跳过，请先补全或同步路径",
                )

    return None, f"未在媒体库 {norm_lib} 中定位到记录 #{rec.id} ({rec.file_name or rec.canonical_code})"


def execute_step_delete(
    client: Cd2Client,
    db: DatabaseRepository,
    parser: CodeParser,
    *,
    pending_paths: Sequence[str],
    library_record_ids: Sequence[int],
    library_dir: str,
) -> dict[str, Any]:
    """Step 2: delete selected pending and/or library files via CD2, syncing SQLite for deleted library items."""
    norm_pending = list(dict.fromkeys(normalize_cd2_path(p) for p in pending_paths if normalize_cd2_path(p)))
    unique_lib_ids = [int(i) for i in dict.fromkeys(library_record_ids)]

    errors: list[str] = []
    lib_path_to_ids: dict[str, list[int]] = {}

    if unique_lib_ids:
        records = db.get_records_by_ids(unique_lib_ids)
        found_ids = {r.id for r in records if r.id is not None}
        for rid in unique_lib_ids:
            if rid not in found_ids:
                errors.append(f"总库中未找到记录 #{rid}")
        for rec in records:
            resolved_path, err = resolve_library_record_cd2_path(client, db, parser, rec, library_dir)
            if err or not resolved_path:
                errors.append(err or f"无法定位记录 #{rec.id}")
                continue
            if rec.id is not None:
                lib_path_to_ids.setdefault(resolved_path, []).append(rec.id)

    all_delete_paths = list(dict.fromkeys([*norm_pending, *lib_path_to_ids.keys()]))
    if not all_delete_paths:
        return {
            "deleted_pending_paths": [],
            "deleted_library_paths": [],
            "deleted_library_record_ids": [],
            "deleted_db_records": 0,
            "errors": errors,
        }

    deleted_paths, rpc_errors = client.delete_files(all_delete_paths)
    errors.extend(rpc_errors)
    deleted_set = {normalize_cd2_path(p) for p in deleted_paths}

    deleted_pending = [p for p in norm_pending if p in deleted_set]
    deleted_lib_paths = [p for p in lib_path_to_ids if p in deleted_set]
    deleted_lib_ids: list[int] = []
    for p in deleted_lib_paths:
        deleted_lib_ids.extend(lib_path_to_ids[p])

    deleted_db_records = db.delete_records(deleted_lib_ids) if deleted_lib_ids else 0

    return {
        "deleted_pending_paths": deleted_pending,
        "deleted_library_paths": deleted_lib_paths,
        "deleted_library_record_ids": deleted_lib_ids,
        "deleted_db_records": deleted_db_records,
        "errors": errors,
    }


def execute_step_move(
    client: Cd2Client,
    db: DatabaseRepository,
    *,
    items_to_move: Sequence[PendingCd2Item],
    library_dir: str,
    conflict_policy: str = "skip",
) -> dict[str, Any]:
    """Step 3: move pending files into ``library_dir`` via CD2 and record them in SQLite."""
    norm_lib = normalize_cd2_path(library_dir)
    if not norm_lib or norm_lib == "/":
        raise Cd2Error("请先配置有效的媒体库路径")

    by_path: dict[str, PendingCd2Item] = {}
    ordered_paths: list[str] = []
    for it in items_to_move:
        p = normalize_cd2_path(it.full_path)
        if p and p not in by_path:
            by_path[p] = it
            ordered_paths.append(p)

    if not ordered_paths:
        return {
            "moved_paths": [],
            "added_db_records": 0,
            "batch": None,
            "errors": [],
        }

    moved_paths, errors = client.move_files(
        ordered_paths,
        norm_lib,
        conflict_policy=conflict_policy,
    )

    records_to_add: list[DataRecord] = []
    for src_path in moved_paths:
        item = by_path.get(normalize_cd2_path(src_path))
        if item is None:
            continue
        new_full_path = join_cd2_path(norm_lib, item.file_name)
        records_to_add.append(
            DataRecord(
                canonical_code=item.canonical_code,
                prefix=item.prefix,
                number=item.number,
                raw_code=item.raw_code,
                raw_text=item.file_name,
                file_name=item.file_name,
                full_path=new_full_path,
                source_name=f"CD2:{norm_lib}",
                source_type="cd2",
                file_size=item.file_size,
                file_ext=item.file_ext,
                tags=list(item.tags),
                part=item.part,
                matched_rule=item.matched_rule,
                confidence=item.confidence,
            )
        )

    batch_info: Optional[dict[str, Any]] = None
    added_count = 0
    if records_to_add:
        batch = ImportBatch(
            source_name=f"CD2:{norm_lib}",
            source_type="cd2",
            total_count=len(ordered_paths),
            added_count=len(records_to_add),
            duplicate_count=0,
            unrecognized_count=sum(1 for r in records_to_add if not r.canonical_code),
        )
        saved, saved_batch = db.add_records(records_to_add, batch=batch)
        added_count = len(saved)
        if saved_batch is not None:
            batch_info = {
                "id": saved_batch.id,
                "source_name": saved_batch.source_name,
                "added_count": saved_batch.added_count,
                "created_at": saved_batch.created_at,
            }

    return {
        "moved_paths": moved_paths,
        "added_db_records": added_count,
        "batch": batch_info,
        "errors": errors,
    }
