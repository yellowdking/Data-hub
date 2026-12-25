"""Unit and Web API tests for CloudDrive2 client, staged intake workflow, and path backfill."""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Sequence

import pytest
from fastapi.testclient import TestClient

from src.core.cd2_client import (
    Cd2ConnectionInfo,
    Cd2Error,
    Cd2FileEntry,
    cd2_basename,
    cd2_parent_dir,
    join_cd2_path,
    normalize_cd2_path,
    parse_cd2_target,
)
from src.core.cd2_intake import (
    execute_step_delete,
    execute_step_move,
    resolve_library_record_cd2_path,
    scan_pending_folder,
    sync_library_once,
)
from src.core.database import DatabaseRepository
from src.core.models import DataRecord
from src.core.parser import CodeParser
from src.core.rules import RuleRegistry
from src.web.app import create_app


class FakeCd2Client:
    """In-memory fake CD2 client tracking all RPC calls for strict verification."""

    def __init__(self, files: dict[str, list[Cd2FileEntry]]) -> None:
        self.files_by_dir: dict[str, list[Cd2FileEntry]] = {
            normalize_cd2_path(k): list(v) for k, v in files.items()
        }
        self.listed_dirs: list[str] = []
        self.found_paths: list[str] = []
        self.searched: list[tuple[str, str]] = []
        self.deleted_calls: list[list[str]] = []
        self.moved_calls: list[tuple[list[str], str, str]] = []

    def __enter__(self) -> "FakeCd2Client":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        pass

    def close(self) -> None:
        pass

    def test_connection(self) -> Cd2ConnectionInfo:
        return Cd2ConnectionInfo(
            connected=True,
            user_name="testuser",
            system_ready=True,
            token_valid=True,
            token_name="data-hub",
            root_dir="/",
            allow_list=True,
            allow_search=True,
            allow_move=True,
            allow_delete=True,
            latency_ms=12,
        )

    def list_files(
        self,
        folder_path: str,
        *,
        force_refresh: bool = False,
        recursive: bool = False,
        include_dirs: bool = False,
    ) -> list[Cd2FileEntry]:
        norm = normalize_cd2_path(folder_path)
        self.listed_dirs.append(norm)
        entries = list(self.files_by_dir.get(norm, []))
        if not include_dirs:
            entries = [e for e in entries if not e.is_directory]
        return entries

    def find_file(self, full_path: str) -> Optional[Cd2FileEntry]:
        norm = normalize_cd2_path(full_path)
        self.found_paths.append(norm)
        parent = cd2_parent_dir(norm)
        for entry in self.files_by_dir.get(parent, []):
            if normalize_cd2_path(entry.full_path) == norm:
                return entry
        return None

    def search_files(
        self,
        folder_path: str,
        query: str,
        *,
        fuzzy: bool = True,
        force_refresh: bool = False,
    ) -> list[Cd2FileEntry]:
        norm = normalize_cd2_path(folder_path)
        self.searched.append((norm, query))
        q_low = query.lower()
        hits: list[Cd2FileEntry] = []
        for entry in self.files_by_dir.get(norm, []):
            if not entry.is_directory and q_low in entry.name.lower():
                hits.append(entry)
        return hits

    def delete_files(self, paths: Sequence[str]) -> tuple[list[str], list[str]]:
        norm_paths = [normalize_cd2_path(p) for p in paths]
        self.deleted_calls.append(norm_paths)
        deleted: list[str] = []
        for p in norm_paths:
            parent = cd2_parent_dir(p)
            entries = self.files_by_dir.get(parent, [])
            remaining = [e for e in entries if normalize_cd2_path(e.full_path) != p]
            if len(remaining) != len(entries):
                self.files_by_dir[parent] = remaining
                deleted.append(p)
            else:
                deleted.append(p)
        return deleted, []

    def move_files(
        self,
        paths: Sequence[str],
        dest_dir: str,
        *,
        conflict_policy: str = "skip",
    ) -> tuple[list[str], list[str]]:
        norm_dest = normalize_cd2_path(dest_dir)
        norm_paths = [normalize_cd2_path(p) for p in paths]
        self.moved_calls.append((norm_paths, norm_dest, conflict_policy))
        moved: list[str] = []
        for p in norm_paths:
            parent = cd2_parent_dir(p)
            entries = self.files_by_dir.get(parent, [])
            target_entry = next((e for e in entries if normalize_cd2_path(e.full_path) == p), None)
            if target_entry is not None:
                self.files_by_dir[parent] = [e for e in entries if normalize_cd2_path(e.full_path) != p]
                new_entry = Cd2FileEntry(
                    id=target_entry.id,
                    name=target_entry.name,
                    full_path=join_cd2_path(norm_dest, target_entry.name),
                    size=target_entry.size,
                    is_directory=False,
                )
                self.files_by_dir.setdefault(norm_dest, []).append(new_entry)
            moved.append(p)
        return moved, []


def test_cd2_path_and_url_helpers() -> None:
    assert normalize_cd2_path("115open\\本地上传\\av/") == "/115open/本地上传/av"
    assert normalize_cd2_path("//115open//embymedia/xjj//") == "/115open/embymedia/xjj"
    assert normalize_cd2_path("/") == "/"
    assert join_cd2_path("/115open/embymedia/xjj/", "ABC-123.mp4") == "/115open/embymedia/xjj/ABC-123.mp4"
    assert cd2_basename("/115open/embymedia/xjj/ABC-123.mp4") == "ABC-123.mp4"
    assert cd2_parent_dir("/115open/embymedia/xjj/ABC-123.mp4") == "/115open/embymedia/xjj"

    assert parse_cd2_target("http://192.168.1.10:19798") == ("192.168.1.10:19798", False)
    assert parse_cd2_target("192.168.1.10") == ("192.168.1.10:19798", False)
    assert parse_cd2_target("https://cd2.example.com") == ("cd2.example.com:443", True)
    with pytest.raises(Cd2Error):
        parse_cd2_target("")


def test_database_backfill_empty_paths(tmp_path: Path) -> None:
    db = DatabaseRepository(tmp_path / "lib.db")
    try:
        db.add_records(
            [
                DataRecord(canonical_code="ABC-123", file_name="ABC-123.mp4", full_path=""),
                DataRecord(
                    canonical_code="DEF-456",
                    file_name="DEF-456.mp4",
                    full_path="/115open/other/DEF-456.mp4",
                ),
            ]
        )
        assert db.count_missing_paths() == 1
        updated = db.backfill_empty_paths("/115open/embymedia/xjj")
        assert updated == 1
        assert db.count_missing_paths() == 0

        r1 = db.find_by_code("ABC-123")[0]
        r2 = db.find_by_code("DEF-456")[0]
        assert r1.full_path == "/115open/embymedia/xjj/ABC-123.mp4"
        assert r2.full_path == "/115open/other/DEF-456.mp4"
    finally:
        db.close()


def test_staged_cd2_workflow_without_full_library_scan(tmp_path: Path) -> None:
    db = DatabaseRepository(tmp_path / "media.db")
    parser = CodeParser(RuleRegistry())
    pending_dir = "/115open/本地上传/av"
    library_dir = "/115open/embymedia/xjj"

    try:
        # Existing media library DB records (one with full_path, one without full_path)
        rec_stored = db.add_record(
            DataRecord(
                canonical_code="ABC-123",
                prefix="ABC",
                number="123",
                file_name="ABC-123.mp4",
                full_path=f"{library_dir}/ABC-123.mp4",
                file_size=1_500_000_000,
            )
        )
        rec_missing_path = db.add_record(
            DataRecord(
                canonical_code="XYZ-999",
                prefix="XYZ",
                number="999",
                file_name="XYZ-999.mp4",
                full_path="",
                file_size=0,
            )
        )

        fake = FakeCd2Client(
            {
                pending_dir: [
                    Cd2FileEntry("p1", "ABC-123-C-4K.mp4", f"{pending_dir}/ABC-123-C-4K.mp4", 4_200_000_000),
                    Cd2FileEntry("p2", "XYZ-999.mp4", f"{pending_dir}/XYZ-999.mp4", 1_000_000_000),
                    Cd2FileEntry("p3", "NEW-777.mp4", f"{pending_dir}/NEW-777.mp4", 2_500_000_000),
                    Cd2FileEntry("p4", "ABC-123.nfo", f"{pending_dir}/ABC-123.nfo", 2048),
                ],
                library_dir: [
                    Cd2FileEntry("l1", "ABC-123.mp4", f"{library_dir}/ABC-123.mp4", 1_500_000_000),
                    Cd2FileEntry("l2", "XYZ-999.mp4", f"{library_dir}/XYZ-999.mp4", 3_000_000_000),
                ],
            }
        )

        # Step 1: scan ONLY pending_dir
        session = scan_pending_folder(
            fake,
            parser,
            session_id="s1",
            db_path=db.db_path,
            pending_dir=pending_dir,
            library_dir=library_dir,
            companion_extensions={".nfo"},
        )
        assert fake.listed_dirs == [pending_dir]  # Never touched media library!

        view = session.build_view_payload(db)
        assert view["summary"]["skipped_companions"] == 1
        assert view["summary"]["duplicate_group_count"] == 2
        assert view["summary"]["new_count"] == 1
        assert view["new_items"][0]["canonical_code"] == "NEW-777"

        # Step 2: keep ABC-123 new (delete library old) + keep XYZ-999 old (delete pending)
        del_res = execute_step_delete(
            fake,
            db,
            parser,
            pending_paths=[f"{pending_dir}/XYZ-999.mp4"],
            library_record_ids=[rec_stored.id],
            library_dir=library_dir,
        )
        assert del_res["errors"] == []
        assert del_res["deleted_pending_paths"] == [f"{pending_dir}/XYZ-999.mp4"]
        assert del_res["deleted_library_paths"] == [f"{library_dir}/ABC-123.mp4"]
        assert del_res["deleted_db_records"] == 1
        assert db.find_by_code("ABC-123") == []
        assert len(db.find_by_code("XYZ-999")) == 1

        session.remove_pending_paths(del_res["deleted_pending_paths"])
        view_after_del = session.build_view_payload(db)
        # ABC-123 library version is gone -> ABC-123 pending now appears in new_items ready for Step 3!
        assert view_after_del["summary"]["duplicate_group_count"] == 0
        assert {it["canonical_code"] for it in view_after_del["new_items"]} == {"ABC-123", "NEW-777"}

        # Step 3: move remaining pending files into media library and sync SQLite
        move_res = execute_step_move(
            fake,
            db,
            items_to_move=session.pending_items,
            library_dir=library_dir,
            conflict_policy="skip",
        )
        assert move_res["errors"] == []
        assert len(move_res["moved_paths"]) == 2
        assert move_res["added_db_records"] == 2
        assert fake.listed_dirs == [pending_dir]  # Still never traversed media library!

        moved_abc = db.find_by_code("ABC-123")
        assert len(moved_abc) == 1
        assert moved_abc[0].full_path == f"{library_dir}/ABC-123-C-4K.mp4"
        assert moved_abc[0].file_size == 4_200_000_000

        # Also test targeted delete when a library record had empty full_path
        del_res2 = execute_step_delete(
            fake,
            db,
            parser,
            pending_paths=[],
            library_record_ids=[rec_missing_path.id],
            library_dir=library_dir,
        )
        assert del_res2["errors"] == []
        assert del_res2["deleted_library_paths"] == [f"{library_dir}/XYZ-999.mp4"]
        assert fake.found_paths == [f"{library_dir}/XYZ-999.mp4"]
        assert db.find_by_code("XYZ-999") == []
    finally:
        db.close()


def test_sync_library_once(tmp_path: Path) -> None:
    db = DatabaseRepository(tmp_path / "sync.db")
    parser = CodeParser(RuleRegistry())
    library_dir = "/115open/embymedia/xjj"
    try:
        db.add_record(DataRecord(canonical_code="SSIS-001", file_name="SSIS-001.mp4", full_path=""))
        fake = FakeCd2Client(
            {
                library_dir: [
                    Cd2FileEntry("1", "SSIS-001.mp4", f"{library_dir}/SSIS-001.mp4", 2_000_000_000),
                    Cd2FileEntry("2", "SSIS-002.mp4", f"{library_dir}/SSIS-002.mp4", 3_000_000_000),
                ]
            }
        )
        res = sync_library_once(
            fake,
            db,
            parser,
            library_dir=library_dir,
            import_missing=True,
        )
        assert res["updated_paths"] == 1
        assert res["imported_new"] == 1
        assert res["still_missing_paths"] == 0
        assert db.find_by_code("SSIS-001")[0].full_path == f"{library_dir}/SSIS-001.mp4"
        assert db.find_by_code("SSIS-001")[0].file_size == 2_000_000_000
        assert db.find_by_code("SSIS-002")[0].full_path == f"{library_dir}/SSIS-002.mp4"
    finally:
        db.close()


def test_web_api_cd2_endpoints_and_manual_base_path(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data")
    pending_dir = "/115open/本地上传/av"
    library_dir = "/115open/embymedia/xjj"

    fake = FakeCd2Client(
        {
            "/": [Cd2FileEntry("r1", "115open", "/115open", 0, is_directory=True)],
            pending_dir: [
                Cd2FileEntry("p1", "MIDV-100-4K.mp4", f"{pending_dir}/MIDV-100-4K.mp4", 4_000_000_000),
                Cd2FileEntry("p2", "MIDV-200.mp4", f"{pending_dir}/MIDV-200.mp4", 2_000_000_000),
            ],
            library_dir: [
                Cd2FileEntry("l1", "MIDV-100.mp4", f"{library_dir}/MIDV-100.mp4", 1_800_000_000),
            ],
        }
    )
    app.state.service._cd2_client_factory = lambda url, token: fake

    with TestClient(app) as client:
        # 1. Manual import with base_path sets full_path automatically
        pv = client.post(
            "/api/import/preview-text",
            json={"text": "MIDV-100.mp4\nMIDV-300.mp4", "base_path": library_dir},
        )
        assert pv.status_code == 200
        pv_data = pv.json()
        assert pv_data["new_items"][0]["full_path"] == f"{library_dir}/MIDV-100.mp4"
        commit = client.post(f"/api/import/preview/{pv_data['preview_id']}/commit", json={})
        assert commit.status_code == 200
        assert commit.json()["added_count"] == 2

        # 2. Save CloudDrive2 config & verify both url and token are hidden (never returned raw or hinted)
        secret_tok = "11111111-2222-3333-4444-555555555555"
        cfg_resp = client.patch(
            "/api/cd2/config",
            json={
                "url": "http://127.0.0.1:19798",
                "token": secret_tok,
                "pending_dir": pending_dir,
                "library_dir": library_dir,
            },
        )
        assert cfg_resp.status_code == 200
        cfg_data = cfg_resp.json()
        assert cfg_data["has_url"] is True
        assert cfg_data["has_token"] is True
        assert "url" not in cfg_data
        assert "token_hint" not in cfg_data
        assert "127.0.0.1" not in str(cfg_data)
        assert secret_tok not in str(cfg_data)
        assert "1111" not in str(cfg_data)

        # Updating paths with empty url/token preserves saved credentials
        cfg_resp2 = client.patch(
            "/api/cd2/config",
            json={"pending_dir": pending_dir, "url": "", "token": ""},
        )
        assert cfg_resp2.status_code == 200
        assert cfg_resp2.json()["has_url"] is True
        assert cfg_resp2.json()["has_token"] is True

        # 3. Test connection & browse
        test_resp = client.post("/api/cd2/test", json={})
        assert test_resp.status_code == 200
        assert test_resp.json()["connected"] is True

        browse_resp = client.get("/api/cd2/browse?path=/")
        assert browse_resp.status_code == 200
        assert browse_resp.json()["dirs"][0]["path"] == "/115open"

        # 4. Scan pending -> compare against SQLite
        scan_resp = client.post("/api/cd2/scan-pending", json={})
        assert scan_resp.status_code == 200
        sess = scan_resp.json()
        assert sess["summary"]["duplicate_group_count"] == 1
        assert sess["summary"]["new_count"] == 1
        lib_rec_id = sess["duplicate_groups"][0]["library_records"][0]["id"]

        # 5. Step 2: delete library old version
        del_resp = client.post(
            "/api/cd2/delete",
            json={
                "session_id": sess["session_id"],
                "pending_paths": [],
                "library_record_ids": [lib_rec_id],
            },
        )
        assert del_resp.status_code == 200
        del_data = del_resp.json()
        assert del_data["deleted_db_records"] == 1
        assert del_data["session"]["summary"]["duplicate_group_count"] == 0
        assert del_data["session"]["summary"]["new_count"] == 2

        # 6. Step 3: move pending files into media library
        move_paths = [it["full_path"] for it in del_data["session"]["new_items"]]
        move_resp = client.post(
            "/api/cd2/move",
            json={
                "session_id": sess["session_id"],
                "pending_paths": move_paths,
                "conflict_policy": "skip",
            },
        )
        assert move_resp.status_code == 200
        move_data = move_resp.json()
        assert len(move_data["moved_paths"]) == 2
        assert move_data["added_db_records"] == 2
        assert move_data["session"]["summary"]["remaining_pending"] == 0

        # 7. Verify index & static assets load cleanly (including vps-jsq theme & cd2.js)
        idx = client.get("/")
        assert idx.status_code == 200
        assert "/static/cd2.js" in idx.text
        assert "theme-icon-moon" in idx.text
        assert 'rel="icon"' in idx.text
        cd2_js = client.get("/static/cd2.js")
        assert cd2_js.status_code == 200
        assert "dropdown-menu align-left" in cd2_js.text
        assert "CloudDrive2 地址" in cd2_js.text
        assert "CD2 地址" not in cd2_js.text


def test_legacy_polluted_filenames_sync_backfill_and_resolve(tmp_path: Path) -> None:
    db = DatabaseRepository(tmp_path / "legacy.db")
    parser = CodeParser(RuleRegistry())
    library_dir = "/115open/embymedia/xjj"
    try:
        r_pipe = db.add_record(
            DataRecord(
                canonical_code="PPPE-459",
                file_name="PPPE-459 | PPPE | 459 | 1 | | |-PPPE-459.mp4 | av_目录树.txt | txt",
                raw_text="PPPE-459 | PPPE | 459 | 1 | | |-PPPE-459.mp4 | av_目录树.txt | txt",
                full_path="",
            )
        )
        r_tree = db.add_record(
            DataRecord(
                canonical_code="JUQ-358",
                file_name="| |-JUQ-358.mp4",
                raw_text="| |-JUQ-358.mp4",
                full_path="",
            )
        )
        r_search = db.add_record(
            DataRecord(
                canonical_code="ATID-637",
                file_name="ATID-637 | ATID | 637 | invalid_no_ext | av_目录树.txt",
                raw_text="ATID-637 | ATID | 637 | invalid_no_ext | av_目录树.txt",
                full_path="",
            )
        )

        # 1. sync_library_once repairs polluted file_name, file_ext, full_path, file_size
        fake = FakeCd2Client(
            {
                library_dir: [
                    Cd2FileEntry("1", "PPPE-459.mp4", f"{library_dir}/PPPE-459.mp4", 4_500_000_000),
                    Cd2FileEntry("2", "JUQ-358.mp4", f"{library_dir}/JUQ-358.mp4", 3_200_000_000),
                    Cd2FileEntry("3", "ATID-637.mkv", f"{library_dir}/ATID-637.mkv", 5_100_000_000),
                ]
            }
        )
        res = sync_library_once(fake, db, parser, library_dir=library_dir, import_missing=False)
        assert res["updated_paths"] == 3
        assert res["still_missing_paths"] == 0

        rec1 = db.get_record(r_pipe.id)
        rec2 = db.get_record(r_tree.id)
        assert rec1 is not None and rec1.file_name == "PPPE-459.mp4" and rec1.file_ext == ".mp4"
        assert rec1.full_path == f"{library_dir}/PPPE-459.mp4" and rec1.file_size == 4_500_000_000
        assert rec2 is not None and rec2.file_name == "JUQ-358.mp4" and rec2.file_ext == ".mp4"
        assert rec2.full_path == f"{library_dir}/JUQ-358.mp4" and rec2.file_size == 3_200_000_000

        # 2. backfill_empty_paths cleans tree-prefixed and pipe-delimited rows
        r_bf1 = db.add_record(DataRecord(canonical_code="ABW-108", file_name="| |-ABW-108.mp4", full_path=""))
        r_bf2 = db.add_record(
            DataRecord(
                canonical_code="ABW-187",
                file_name="ABW-187 | ABW | 187 | |-ABW-187.mp4 | tree.txt",
                full_path="",
            )
        )
        updated_bf = db.backfill_empty_paths(library_dir)
        assert updated_bf == 2
        assert db.get_record(r_bf1.id).full_path == f"{library_dir}/ABW-108.mp4"
        assert db.get_record(r_bf2.id).full_path == f"{library_dir}/ABW-187.mp4"

        # 3. resolve_library_record_cd2_path falls back to canonical_code search when file_name is polluted
        r_fallback = db.add_record(
            DataRecord(
                canonical_code="ATID-637",
                file_name="ATID-637 | ATID | 637 | no_media_here | txt",
                full_path="",
            )
        )
        resolved, err = resolve_library_record_cd2_path(fake, db, parser, r_fallback, library_dir)
        assert err is None
        assert resolved == f"{library_dir}/ATID-637.mkv"
        assert (library_dir, "ATID-637") in fake.searched
        assert db.get_record(r_fallback.id).file_name == "ATID-637.mkv"
    finally:
        db.close()
