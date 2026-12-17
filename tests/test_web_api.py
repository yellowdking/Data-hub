"""End-to-end API tests for the FastAPI Web UI backend."""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path

import docx
import openpyxl
import pytest
from fastapi.testclient import TestClient

from src.web.app import create_app


@pytest.fixture()
def web_env(tmp_path: Path):
    data_dir = tmp_path / "data"
    scan_dir = tmp_path / "scan_root"
    sub_dir = scan_dir / "nested"
    sub_dir.mkdir(parents=True)
    (sub_dir / "ABC-101_4K.mp4").write_bytes(b"video1")
    (sub_dir / "ABC-101_4K.nfo").write_bytes(b"nfo")
    (sub_dir / "XYZ-202.mkv").write_bytes(b"video2")

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "SECRET-999.mp4").write_bytes(b"secret")

    app = create_app(data_dir=data_dir, scan_roots=str(scan_dir), app_password="")
    with TestClient(app) as client:
        yield {
            "client": client,
            "data_dir": data_dir,
            "scan_dir": scan_dir,
            "outside_dir": outside_dir,
            "tmp_path": tmp_path,
        }


def _make_xlsx_bytes(rows: list[list[str]], sheet_name: str = "Sheet1") -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_docx_bytes(lines: list[str], table_rows: list[list[str]] | None = None) -> bytes:
    doc = docx.Document()
    for ln in lines:
        doc.add_paragraph(ln)
    if table_rows:
        tbl = doc.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_idx, row in enumerate(table_rows):
            for c_idx, val in enumerate(row):
                tbl.cell(r_idx, c_idx).text = val
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_health_bootstrap_and_static(web_env):
    client: TestClient = web_env["client"]
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"

    r_boot = client.get("/api/bootstrap")
    assert r_boot.status_code == 200
    boot = r_boot.json()
    assert boot["active_db"]["name"] == "默认总库"
    assert boot["stats"]["total_records"] == 0

    assert client.get("/").status_code == 200
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/views.js").status_code == 200


def test_multi_database_lifecycle(web_env):
    client: TestClient = web_env["client"]

    # Create second DB
    r_create = client.post(
        "/api/databases/create",
        json={"name": "work_lib", "display_name": "工作库"},
    )
    assert r_create.status_code == 200
    assert r_create.json()["active_db"]["name"] == "工作库"

    # Rename DB
    r_ren = client.post("/api/databases/rename", json={"new_name": "工作库2"})
    assert r_ren.status_code == 200
    assert r_ren.json()["active_db"]["name"] == "工作库2"

    # Download snapshot
    r_dl = client.get("/api/databases/download")
    assert r_dl.status_code == 200
    assert r_dl.content.startswith(b"SQLite format 3\x00")

    # Switch back to default.db
    r_sw = client.post("/api/databases/switch", json={"key": "default.db"})
    assert r_sw.status_code == 200
    assert r_sw.json()["active_db"]["file_name"] == "default.db"

    # Upload snapshot as a new managed DB
    r_up = client.post(
        "/api/databases/upload",
        files={"file": ("uploaded_copy.db", r_dl.content, "application/octet-stream")},
    )
    assert r_up.status_code == 200
    assert r_up.json()["active_db"]["file_name"].startswith("uploaded_copy")


def test_import_preview_fix_commit_undo_and_folder_security(web_env):
    client: TestClient = web_env["client"]
    scan_dir: Path = web_env["scan_dir"]
    outside_dir: Path = web_env["outside_dir"]

    # 1. Paste text with recognized & unrecognized lines
    r_pv = client.post(
        "/api/import/preview-text",
        json={"text": "ABC-001 4K\nunknown_item_without_code\nABC-001", "ignore_companion": True},
    )
    assert r_pv.status_code == 200
    pv = r_pv.json()
    assert pv["summary"]["new_count"] == 1
    assert pv["summary"]["batch_duplicate_count"] == 1
    assert pv["summary"]["unrecognized_count"] == 1

    # Fix unrecognized inline
    unrec_idx = pv["unrecognized"][0]["index"]
    r_fix = client.patch(
        f"/api/import/preview/{pv['preview_id']}/fix",
        json={"parsed_index": unrec_idx, "canonical_code": "DEF-777"},
    )
    assert r_fix.status_code == 200
    assert r_fix.json()["summary"]["new_count"] == 2
    assert r_fix.json()["summary"]["unrecognized_count"] == 0

    # Commit
    r_commit = client.post(
        f"/api/import/preview/{pv['preview_id']}/commit",
        json={"include_multiparts": True, "include_db_duplicates": False, "include_batch_duplicates": False},
    )
    assert r_commit.status_code == 200
    assert r_commit.json()["added_count"] == 2
    batch_id = r_commit.json()["batch"]["id"]

    # Undo batch
    r_undo = client.post(f"/api/library/batches/{batch_id}/undo")
    assert r_undo.status_code == 200
    assert r_undo.json()["deleted"] == 2

    # 2. Upload multi-format files (.txt, .xlsx, .docx)
    xlsx_bytes = _make_xlsx_bytes([["名称"], ["XLSX-301"], ["XLSX-302"]])
    docx_bytes = _make_docx_bytes(["DOCX-401"])
    r_files = client.post(
        "/api/import/preview-files",
        files=[
            ("files", ("list.txt", b"TXT-501\nTXT-501\n", "text/plain")),
            ("files", ("sheet.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
            ("files", ("doc.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")),
        ],
    )
    assert r_files.status_code == 200
    assert r_files.json()["summary"]["new_count"] == 4
    assert r_files.json()["summary"]["batch_duplicate_count"] == 1

    # 3. Browse & scan allowed folder, reject outside traversal
    r_browse = client.get("/api/fs/browse")
    assert r_browse.status_code == 200
    assert len(r_browse.json()["dirs"]) == 1

    r_bad = client.post("/api/import/preview-folder", json={"folder_path": str(outside_dir)})
    assert r_bad.status_code == 400

    r_folder = client.post(
        "/api/import/preview-folder",
        json={"folder_path": str(scan_dir), "recursive": True, "ignore_companion": True},
    )
    assert r_folder.status_code == 200
    f_pv = r_folder.json()
    assert f_pv["summary"]["skipped_companions"] == 1
    assert f_pv["summary"]["new_count"] == 2


def test_library_duplicates_and_exports(web_env):
    client: TestClient = web_env["client"]

    # Seed duplicates
    r_pv = client.post(
        "/api/import/preview-text",
        json={"text": "DUP-100 4K\nDUP-100\nUNQ-200"},
    )
    pv_id = r_pv.json()["preview_id"]
    client.post(
        f"/api/import/preview/{pv_id}/commit",
        json={"include_multiparts": True, "include_db_duplicates": True, "include_batch_duplicates": True},
    )

    # Query library & codes
    r_lib = client.get("/api/library/records", params={"search": "DUP"})
    assert r_lib.status_code == 200
    assert r_lib.json()["total_matching"] == 2
    rec_id = r_lib.json()["records"][0]["id"]

    r_codes = client.get("/api/library/codes")
    assert set(r_codes.json()["codes"]) == {"DUP-100", "UNQ-200"}

    # Edit record
    r_edit = client.put(f"/api/library/records/{rec_id}", json={"note": "edited"})
    assert r_edit.status_code == 200
    assert r_edit.json()["note"] == "edited"

    # Library exports
    for fmt, magic in (("xlsx", b"PK"), ("csv", b"\xef\xbb\xbf"), ("txt", b"DUP-100")):
        r_exp = client.get("/api/library/export", params={"fmt": fmt})
        assert r_exp.status_code == 200
        assert magic in r_exp.content

    # Duplicates list, smart plan, export, cleanup
    r_dup = client.get("/api/duplicates")
    assert r_dup.status_code == 200
    assert r_dup.json()["group_count"] == 1

    r_plan = client.post(
        "/api/duplicates/plan",
        json={"strategy": "keep_highest_tag_score", "protect_multipart": True},
    )
    assert r_plan.status_code == 200
    assert len(r_plan.json()["delete_ids"]) == 1

    assert client.get("/api/duplicates/export", params={"fmt": "xlsx"}).status_code == 200
    assert client.get("/api/duplicates/export", params={"fmt": "csv"}).status_code == 200

    r_clean = client.post("/api/duplicates/cleanup", json={"delete_ids": r_plan.json()["delete_ids"]})
    assert r_clean.status_code == 200
    assert r_clean.json()["deleted"] == 1


def test_compare_db_and_ab(web_env):
    client: TestClient = web_env["client"]

    # Seed DB
    pv = client.post("/api/import/preview-text", json={"text": "AAA-001\nBBB-002"}).json()
    client.post(f"/api/import/preview/{pv['preview_id']}/commit", json={})

    # DB compare + import new
    r_cmp = client.post("/api/compare/db", data={"text": "AAA-001\nCCC-003"})
    assert r_cmp.status_code == 200
    cmp_data = r_cmp.json()
    assert cmp_data["summary"]["matched_count"] == 1
    assert cmp_data["summary"]["new_count"] == 1

    r_imp = client.post(f"/api/compare/{cmp_data['compare_id']}/import-new")
    assert r_imp.status_code == 200
    assert r_imp.json()["added_count"] == 1

    # A vs B compare (DB vs text) + 5-sheet Excel export
    r_ab = client.post(
        "/api/compare/ab",
        data={
            "source_a_type": "db",
            "source_b_type": "text",
            "text_b": "AAA-001\nCCC-003\nDDD-004",
            "match_mode": "smart_code",
        },
    )
    assert r_ab.status_code == 200
    ab = r_ab.json()
    assert ab["summary"]["hit_b_count"] == 2
    assert ab["summary"]["missing_b_count"] == 1
    assert ab["missing_b_codes"] == ["DDD-004"]

    r_xlsx = client.get(f"/api/compare/{ab['compare_id']}/export", params={"fmt": "xlsx"})
    assert r_xlsx.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.content))
    assert len(wb.sheetnames) == 5

    r_txt = client.get(f"/api/compare/{ab['compare_id']}/export", params={"fmt": "txt", "scope": "missing"})
    assert r_txt.status_code == 200
    assert "DDD-004" in r_txt.text


def test_tables_studio_and_settings(web_env):
    client: TestClient = web_env["client"]

    # Multi-sheet xlsx inspect + staged upload
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "S1"
    ws1.append(["编码", "标题"])
    ws1.append(["TBL-001", "Item 1"])
    ws1.append(["TBL-002", "Item 2"])
    ws2 = wb.create_sheet("S2")
    ws2.append(["编码", "备注"])
    ws2.append(["TBL-002", "Note 2"])
    ws2.append(["TBL-003", "Note 3"])
    buf = io.BytesIO()
    wb.save(buf)

    r_ins = client.post(
        "/api/tables/inspect",
        files={"file": ("multi.xlsx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r_ins.status_code == 200
    ins = r_ins.json()
    assert ins["needs_options"] is True
    assert ins["sheets"] == ["S1", "S2"]

    r_load = client.post(
        "/api/tables/upload",
        json={"token": ins["token"], "sheet_names": ["S1", "S2"], "has_header": True},
    )
    assert r_load.status_code == 200
    assert len(r_load.json()["tables"]) == 2

    # Cross-table dedup & merge & import to DB
    r_td = client.post("/api/tables/dedup", json={"mode": "smart_code"})
    assert r_td.status_code == 200
    assert r_td.json()["summary"]["cross_group_count"] == 1
    assert client.get("/api/tables/dedup/export", params={"fmt": "xlsx"}).status_code == 200

    r_tm = client.post("/api/tables/merge", json={"mode": "union_dedup", "keep_strategy": "coalesce"})
    assert r_tm.status_code == 200
    assert r_tm.json()["stats"]["output_rows"] == 3
    assert client.get("/api/tables/merge/export", params={"fmt": "docx"}).status_code == 200

    r_imp = client.post("/api/tables/merge/import-db", json={"skip_existing": True})
    assert r_imp.status_code == 200
    assert r_imp.json()["added"] == 3

    # Settings: parse test, custom rule CRUD, backups
    r_pt = client.post("/api/settings/test-parse", json={"text": "CUSTOM-8888"})
    assert r_pt.status_code == 200
    assert len(r_pt.json()["rows"]) == 1

    r_rule = client.post(
        "/api/settings/rules",
        json={"name": "测试规则", "pattern": r"MY([0-9]{4})", "format_template": "MY-{1}", "priority": 4},
    )
    assert r_rule.status_code == 200
    custom = [r for r in r_rule.json()["rules"] if not r["is_builtin"]]
    assert len(custom) == 1

    r_bak = client.post("/api/settings/backups/create")
    assert r_bak.status_code == 200
    bak_name = r_bak.json()["created"]
    assert bak_name.endswith(".db.bak")

    r_rest = client.post("/api/settings/backups/restore", json={"backup_name": bak_name})
    assert r_rest.status_code == 200
    assert r_rest.json()["restored"] == bak_name


def test_optional_password_auth(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "auth_data", app_password="secret-pass")
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/bootstrap").status_code == 401
        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
        r_ok = client.post("/api/auth/login", json={"password": "secret-pass"})
        assert r_ok.status_code == 200
        assert client.get("/api/bootstrap").status_code == 200
        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/bootstrap").status_code == 401


def test_import_default_include_duplicates_and_duplicates_ui_copy(web_env):
    client: TestClient = web_env["client"]

    # Static JS exposes default checked import duplicate options & duplicates copy UI
    r_js = client.get("/static/app.js")
    assert r_js.status_code == 200
    js = r_js.text
    assert "includeDbDup: true" in js
    assert "includeBatchDup: true" in js
    assert 'id="dupCopyMenu"' in js
    assert 'data-copy-fmt="filenames"' in js
    assert "data-copy-code" in js
    assert "data-copy-name" in js

    # Seed initial record
    pv1 = client.post("/api/import/preview-text", json={"text": "DUP-001"}).json()
    c1 = client.post(f"/api/import/preview/{pv1['preview_id']}/commit", json={})
    assert c1.status_code == 200
    assert c1.json()["added_count"] == 1

    # Preview text containing 1 DB duplicate + 1 batch duplicate + 1 new item
    pv2 = client.post(
        "/api/import/preview-text",
        json={"text": "DUP-001\nNEW-002\nNEW-002"},
    ).json()
    assert pv2["summary"]["new_count"] == 1
    assert pv2["summary"]["db_duplicate_count"] == 1
    assert pv2["summary"]["batch_duplicate_count"] == 1

    # Commit with default payload {} includes both DB and batch duplicates
    c2 = client.post(f"/api/import/preview/{pv2['preview_id']}/commit", json={})
    assert c2.status_code == 200
    assert c2.json()["added_count"] == 3
    assert c2.json()["stats"]["total_records"] == 4
    assert c2.json()["stats"]["duplicate_groups"] == 2
