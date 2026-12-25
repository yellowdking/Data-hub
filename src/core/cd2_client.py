"""Lightweight gRPC client for CloudDrive2 (CloudDriveFileSrv).

Uses compiled stubs from the official ``clouddrive.proto`` (v1.2.0) and
authenticates via standard ``Authorization: Bearer <API Token>`` gRPC metadata.
"""

from __future__ import annotations

import logging
import posixpath
import time
from dataclasses import dataclass
from typing import Optional, Sequence
from urllib.parse import urlparse

import grpc
from google.protobuf import empty_pb2

from .cd2_proto import clouddrive_pb2, clouddrive_pb2_grpc

logger = logging.getLogger(__name__)

_DEFAULT_CD2_PORT = 19798
_BATCH_SIZE = 50
_MAX_RECURSIVE_DIRS = 500


class Cd2Error(RuntimeError):
    """Explicit error raised on CloudDrive2 connection, auth, or file-op failure."""


@dataclass
class Cd2FileEntry:
    """Single file or directory entry returned by CloudDrive2."""

    id: str = ""
    name: str = ""
    full_path: str = ""
    size: int = 0
    is_directory: bool = False


@dataclass
class Cd2ConnectionInfo:
    """Result of testing connectivity and token permissions against CloudDrive2."""

    connected: bool = False
    user_name: str = ""
    system_ready: bool = False
    token_valid: bool = False
    token_name: str = ""
    root_dir: str = "/"
    allow_list: bool = False
    allow_search: bool = False
    allow_move: bool = False
    allow_delete: bool = False
    latency_ms: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "connected": self.connected,
            "user_name": self.user_name,
            "system_ready": self.system_ready,
            "token_valid": self.token_valid,
            "token_name": self.token_name,
            "root_dir": self.root_dir,
            "allow_list": self.allow_list,
            "allow_search": self.allow_search,
            "allow_move": self.allow_move,
            "allow_delete": self.allow_delete,
            "latency_ms": self.latency_ms,
        }


def normalize_cd2_path(raw_path: str) -> str:
    """Normalize a CloudDrive2 virtual POSIX path (leading '/', no trailing '/')."""
    text = str(raw_path or "").strip().replace("\\", "/")
    if not text:
        return ""
    while "//" in text:
        text = text.replace("//", "/")
    if not text.startswith("/"):
        text = "/" + text
    if len(text) > 1 and text.endswith("/"):
        text = text.rstrip("/")
    return text


def join_cd2_path(folder_path: str, file_name: str) -> str:
    """Join a normalized CD2 folder path with a single filename segment."""
    folder = normalize_cd2_path(folder_path)
    name = str(file_name or "").strip().replace("\\", "/").split("/")[-1].strip()
    if not folder or not name:
        return ""
    if folder == "/":
        return f"/{name}"
    return f"{folder}/{name}"


def cd2_basename(full_path: str) -> str:
    """Extract the filename segment from a CD2 path."""
    norm = normalize_cd2_path(full_path)
    if not norm or norm == "/":
        return ""
    return posixpath.basename(norm)


def cd2_parent_dir(full_path: str) -> str:
    """Extract the parent directory of a CD2 path."""
    norm = normalize_cd2_path(full_path)
    if not norm or norm == "/":
        return "/"
    return posixpath.dirname(norm) or "/"


def parse_cd2_target(raw_url: str) -> tuple[str, bool]:
    """Parse a user-supplied CD2 address into ``(host:port, use_tls)``.

    Accepts ``http://192.168.1.10:19798``, ``https://cd2.example.com``,
    or ``192.168.1.10:19798``.
    """
    text = str(raw_url or "").strip()
    if not text:
        raise Cd2Error("请先填写 CloudDrive2 服务地址")

    use_tls = False
    if "://" in text:
        parsed = urlparse(text)
        scheme = (parsed.scheme or "http").lower()
        if scheme not in ("http", "https", "grpc", "grpcs"):
            raise Cd2Error(f"不支持的 CloudDrive2 协议：{scheme}")
        use_tls = scheme in ("https", "grpcs")
        host = parsed.hostname or ""
        port = parsed.port or (443 if use_tls else _DEFAULT_CD2_PORT)
    else:
        parsed = urlparse(f"http://{text}")
        host = parsed.hostname or ""
        port = parsed.port or _DEFAULT_CD2_PORT

    if not host:
        raise Cd2Error(f"无效的 CloudDrive2 服务地址：{text}")
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}", use_tls
    return f"{host}:{port}", use_tls


def _translate_rpc_error(exc: grpc.RpcError, action: str) -> Cd2Error:
    code = exc.code()
    details = (exc.details() or "").strip()
    if code == grpc.StatusCode.UNAUTHENTICATED:
        return Cd2Error(f"CloudDrive2 认证失败（Token 无效或已过期）：{details}" if details else "CloudDrive2 认证失败（Token 无效或已过期）")
    if code == grpc.StatusCode.PERMISSION_DENIED:
        return Cd2Error(f"CloudDrive2 权限不足（请检查 Token 权限）：{details}" if details else "CloudDrive2 权限不足（请检查 Token 权限）")
    if code == grpc.StatusCode.NOT_FOUND:
        return Cd2Error(f"CloudDrive2 路径不存在：{details}" if details else "CloudDrive2 路径不存在")
    if code == grpc.StatusCode.DEADLINE_EXCEEDED:
        return Cd2Error(f"CloudDrive2 {action}超时，请检查网络或服务状态")
    if code == grpc.StatusCode.UNAVAILABLE:
        return Cd2Error(f"无法连接到 CloudDrive2 服务：{details}" if details else "无法连接到 CloudDrive2 服务")
    return Cd2Error(f"CloudDrive2 {action}失败 ({code.name})：{details}" if details else f"CloudDrive2 {action}失败 ({code.name})")


def _entry_from_proto(item: clouddrive_pb2.CloudDriveFile, parent_hint: str = "") -> Cd2FileEntry:
    full_path = normalize_cd2_path(item.fullPathName)
    name = str(item.name or "").strip()
    if not full_path and parent_hint and name:
        full_path = join_cd2_path(parent_hint, name)
    if not name and full_path:
        name = cd2_basename(full_path)
    is_dir = bool(
        item.isDirectory
        or item.fileType == clouddrive_pb2.CloudDriveFile.Directory
    )
    return Cd2FileEntry(
        id=str(item.id or ""),
        name=name,
        full_path=full_path,
        size=max(0, int(item.size or 0)),
        is_directory=is_dir,
    )


class Cd2Client:
    """Synchronous CloudDrive2 gRPC client."""

    def __init__(
        self,
        url: str,
        token: str = "",
        *,
        timeout: float = 30.0,
    ) -> None:
        self.url = str(url or "").strip()
        self.token = str(token or "").strip()
        self.timeout = max(3.0, float(timeout))
        target, use_tls = parse_cd2_target(self.url)
        options = [
            ("grpc.max_receive_message_length", 64 * 1024 * 1024),
            ("grpc.max_send_message_length", 16 * 1024 * 1024),
        ]
        if use_tls:
            self._channel = grpc.secure_channel(
                target,
                grpc.ssl_channel_credentials(),
                options=options,
            )
        else:
            self._channel = grpc.insecure_channel(target, options=options)
        self._stub = clouddrive_pb2_grpc.CloudDriveFileSrvStub(self._channel)

    def __enter__(self) -> "Cd2Client":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._channel.close()
        except Exception:
            pass

    def _metadata(self) -> list[tuple[str, str]]:
        if not self.token:
            return []
        return [("authorization", f"Bearer {self.token}")]

    def test_connection(self) -> Cd2ConnectionInfo:
        """Verify reachability, system status, and API token permissions."""
        t0 = time.monotonic()
        try:
            sys_info = self._stub.GetSystemInfo(
                empty_pb2.Empty(),
                timeout=min(self.timeout, 15.0),
                metadata=self._metadata(),
            )
        except grpc.RpcError as exc:
            raise _translate_rpc_error(exc, "连通测试") from exc
        latency_ms = max(1, int((time.monotonic() - t0) * 1000))

        info = Cd2ConnectionInfo(
            connected=True,
            user_name=str(sys_info.UserName or ""),
            system_ready=bool(sys_info.SystemReady),
            latency_ms=latency_ms,
        )

        if not self.token:
            return info

        try:
            tok = self._stub.GetApiTokenInfo(
                clouddrive_pb2.StringValue(value=self.token),
                timeout=min(self.timeout, 15.0),
                metadata=self._metadata(),
            )
            info.token_valid = True
            info.token_name = str(tok.friendly_name or "")
            info.root_dir = normalize_cd2_path(tok.rootDir) or "/"
            perms = tok.permissions
            info.allow_list = bool(perms.allow_list)
            info.allow_search = bool(perms.allow_search)
            info.allow_move = bool(perms.allow_move)
            info.allow_delete = bool(perms.allow_delete)
        except grpc.RpcError as exc:
            if exc.code() in (grpc.StatusCode.UNIMPLEMENTED, grpc.StatusCode.NOT_FOUND):
                # Fallback for JWT tokens or older CD2 builds without GetApiTokenInfo
                try:
                    stream = self._stub.GetSubFiles(
                        clouddrive_pb2.ListSubFileRequest(path="/", forceRefresh=False),
                        timeout=min(self.timeout, 15.0),
                        metadata=self._metadata(),
                    )
                    for _ in stream:
                        break
                    info.token_valid = True
                    info.allow_list = True
                    info.allow_search = True
                    info.allow_move = True
                    info.allow_delete = True
                except grpc.RpcError as inner:
                    raise _translate_rpc_error(inner, "Token 验证") from inner
            else:
                raise _translate_rpc_error(exc, "Token 验证") from exc

        return info

    def list_files(
        self,
        folder_path: str,
        *,
        force_refresh: bool = False,
        recursive: bool = False,
        include_dirs: bool = False,
    ) -> list[Cd2FileEntry]:
        """List files under a CD2 directory.

        Defaults to single-level listing (``recursive=False``) to minimize
        cloud API calls and avoid rate-limiting.
        """
        root = normalize_cd2_path(folder_path)
        if not root:
            raise Cd2Error("CloudDrive2 目录路径不能为空")

        results: list[Cd2FileEntry] = []
        seen_paths: set[str] = set()
        queue: list[str] = [root]
        visited_dirs: set[str] = set()

        while queue:
            cur_dir = queue.pop(0)
            if cur_dir in visited_dirs:
                continue
            visited_dirs.add(cur_dir)
            if len(visited_dirs) > _MAX_RECURSIVE_DIRS:
                logger.warning("CD2 递归扫描达到目录上限 %d，停止继续下钻", _MAX_RECURSIVE_DIRS)
                break

            req = clouddrive_pb2.ListSubFileRequest(
                path=cur_dir,
                forceRefresh=bool(force_refresh),
            )
            try:
                stream = self._stub.GetSubFiles(
                    req,
                    timeout=self.timeout,
                    metadata=self._metadata(),
                )
                for reply in stream:
                    for raw_item in reply.subFiles:
                        entry = _entry_from_proto(raw_item, parent_hint=cur_dir)
                        if not entry.full_path or entry.full_path in seen_paths:
                            continue
                        seen_paths.add(entry.full_path)
                        if entry.is_directory:
                            if include_dirs:
                                results.append(entry)
                            if recursive and entry.full_path != cur_dir:
                                queue.append(entry.full_path)
                        else:
                            results.append(entry)
            except grpc.RpcError as exc:
                raise _translate_rpc_error(exc, f"读取目录 {cur_dir}") from exc

        results.sort(key=lambda e: (e.is_directory, e.name.lower()))
        return results

    def find_file(self, full_path: str) -> Optional[Cd2FileEntry]:
        """Locate a single file by exact CD2 path; returns ``None`` if absent."""
        norm = normalize_cd2_path(full_path)
        if not norm:
            return None
        try:
            raw = self._stub.FindFileByPath(
                clouddrive_pb2.FindFileByPathRequest(parentPath="", path=norm),
                timeout=min(self.timeout, 15.0),
                metadata=self._metadata(),
            )
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.NOT_FOUND:
                return None
            raise _translate_rpc_error(exc, f"查找文件 {norm}") from exc

        if not raw or (not raw.name and not raw.fullPathName and not raw.id):
            return None
        return _entry_from_proto(raw, parent_hint=cd2_parent_dir(norm))

    def search_files(
        self,
        folder_path: str,
        query: str,
        *,
        fuzzy: bool = True,
        force_refresh: bool = False,
    ) -> list[Cd2FileEntry]:
        """Search files under a CD2 directory on demand (targeted fallback)."""
        root = normalize_cd2_path(folder_path)
        term = str(query or "").strip()
        if not root or not term:
            return []

        req = clouddrive_pb2.SearchRequest(
            path=root,
            searchFor=term,
            forceRefresh=bool(force_refresh),
            fuzzyMatch=bool(fuzzy),
        )
        entries: list[Cd2FileEntry] = []
        seen: set[str] = set()
        try:
            stream = self._stub.GetSearchResults(
                req,
                timeout=self.timeout,
                metadata=self._metadata(),
            )
            for reply in stream:
                for raw_item in reply.subFiles:
                    entry = _entry_from_proto(raw_item)
                    if not entry.is_directory and entry.full_path and entry.full_path not in seen:
                        seen.add(entry.full_path)
                        entries.append(entry)
        except grpc.RpcError as exc:
            raise _translate_rpc_error(exc, f"搜索 {term}") from exc
        return entries

    def delete_files(self, paths: Sequence[str]) -> tuple[list[str], list[str]]:
        """Batch-delete files via CD2 ``DeleteFiles``.

        Returns ``(deleted_paths, errors)``.
        """
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            p = normalize_cd2_path(raw)
            if not p or p == "/":
                raise Cd2Error(f"拒绝删除非法路径：{raw!r}")
            if p not in seen:
                seen.add(p)
                cleaned.append(p)
        if not cleaned:
            return [], []

        deleted: list[str] = []
        errors: list[str] = []
        for idx in range(0, len(cleaned), _BATCH_SIZE):
            batch = cleaned[idx : idx + _BATCH_SIZE]
            try:
                res = self._stub.DeleteFiles(
                    clouddrive_pb2.MultiFileRequest(path=batch),
                    timeout=max(self.timeout, 60.0),
                    metadata=self._metadata(),
                )
            except grpc.RpcError as exc:
                err = _translate_rpc_error(exc, "删除文件")
                errors.append(str(err))
                continue

            if res.success:
                reported = [normalize_cd2_path(p) for p in res.resultFilePaths if normalize_cd2_path(p)]
                deleted.extend(reported if reported else batch)
            else:
                msg = (res.errorMessage or "").strip() or "CloudDrive2 返回删除失败"
                errors.append(msg)
                if res.resultFilePaths:
                    deleted.extend(
                        normalize_cd2_path(p) for p in res.resultFilePaths if normalize_cd2_path(p)
                    )

        return list(dict.fromkeys(deleted)), errors

    def move_files(
        self,
        paths: Sequence[str],
        dest_dir: str,
        *,
        conflict_policy: str = "skip",
    ) -> tuple[list[str], list[str]]:
        """Batch-move files into ``dest_dir`` via CD2 ``MoveFile``.

        Returns ``(moved_source_paths, errors)``.
        """
        dest = normalize_cd2_path(dest_dir)
        if not dest or dest == "/":
            raise Cd2Error("目标媒体库路径不能为空或根目录")

        policy_map = {
            "overwrite": clouddrive_pb2.MoveFileRequest.Overwrite,
            "rename": clouddrive_pb2.MoveFileRequest.Rename,
            "skip": clouddrive_pb2.MoveFileRequest.Skip,
        }
        policy = policy_map.get(str(conflict_policy or "skip").strip().lower(), clouddrive_pb2.MoveFileRequest.Skip)

        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            p = normalize_cd2_path(raw)
            if not p or p == "/":
                raise Cd2Error(f"拒绝移动非法路径：{raw!r}")
            if cd2_parent_dir(p) == dest:
                continue
            if p not in seen:
                seen.add(p)
                cleaned.append(p)
        if not cleaned:
            return [], []

        moved: list[str] = []
        errors: list[str] = []
        for idx in range(0, len(cleaned), _BATCH_SIZE):
            batch = cleaned[idx : idx + _BATCH_SIZE]
            try:
                res = self._stub.MoveFile(
                    clouddrive_pb2.MoveFileRequest(
                        theFilePaths=batch,
                        destPath=dest,
                        conflictPolicy=policy,
                    ),
                    timeout=max(self.timeout, 120.0),
                    metadata=self._metadata(),
                )
            except grpc.RpcError as exc:
                err = _translate_rpc_error(exc, "移动文件")
                errors.append(str(err))
                continue

            if res.success:
                moved.extend(batch)
            else:
                msg = (res.errorMessage or "").strip() or "CloudDrive2 返回移动失败"
                errors.append(msg)
                if res.resultFilePaths:
                    # resultFilePaths may contain destination paths or source paths
                    result_names = {cd2_basename(p).lower() for p in res.resultFilePaths if p}
                    for src_p in batch:
                        if cd2_basename(src_p).lower() in result_names or normalize_cd2_path(src_p) in {
                            normalize_cd2_path(r) for r in res.resultFilePaths
                        }:
                            moved.append(src_p)

        return list(dict.fromkeys(moved)), errors
