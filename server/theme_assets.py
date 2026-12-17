"""
主题品牌图片的私有文件存储与可信图片规范化。

这个模块只处理文件字节和受控文件名：主题方案、CAS 与授权规则仍由
system_config.py / app.py 管理。所有客户端图片都会被真实解码、限制尺寸，并
重新编码为不带 EXIF 或原始元数据的单帧 WebP，不能通过文件名或 Content-Type
绕过检查。
"""
import hashlib
import io
import os
import re
import secrets
import time
import warnings
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from PIL import Image, ImageOps, UnidentifiedImageError

import config


MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_DIMENSION = 4096
MAX_PIXELS = 16_000_000
MAX_NORMALIZED_BYTES = 5 * 1024 * 1024
STAGING_TTL_SECONDS = 60 * 60
ORPHAN_GRACE_SECONDS = 6 * 60 * 60

_ALLOWED_FORMATS = frozenset({"PNG", "JPEG", "WEBP"})
_ASSET_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_STAGED_NAME_RE = re.compile(r"^[0-9a-f]{32}\.[0-9a-f]{16}\.tmp$")
_FINAL_NAME_RE = re.compile(r"^([0-9a-f]{32})\.webp$")


class ThemeAssetError(Exception):
    """主题资源文件处理失败。"""


class ThemeAssetValidationError(ThemeAssetError):
    """客户端提交的图片不满足受控格式要求。"""


def is_valid_asset_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ASSET_ID_RE.fullmatch(value))


def new_asset_id() -> str:
    """生成不可预测、不会从客户端输入派生的资源标识。"""
    return secrets.token_hex(16)


def _assets_dir() -> Path:
    return Path(config.THEME_ASSETS_DIR)


def _staging_dir() -> Path:
    return Path(config.THEME_ASSETS_STAGING_DIR)


def _ensure_directories() -> Tuple[Path, Path]:
    assets = _assets_dir()
    staging = _staging_dir()
    assets.mkdir(parents=True, exist_ok=True)
    staging.mkdir(parents=True, exist_ok=True)
    return assets, staging


def _safe_child(root: Path, filename: str) -> Optional[Path]:
    """仅允许由服务端规则生成的直接子文件，拒绝符号链接逃逸。"""
    try:
        root = root.resolve()
        candidate = (root / filename).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return candidate if candidate.parent == root else None


def _asset_target(asset_id: str) -> Optional[Path]:
    if not is_valid_asset_id(asset_id):
        return None
    assets, _staging = _ensure_directories()
    return _safe_child(assets, f"{asset_id}.webp")


def _validate_dimensions(width: Any, height: Any) -> None:
    if (isinstance(width, bool) or isinstance(height, bool)
            or not isinstance(width, int) or not isinstance(height, int)
            or width < 1 or height < 1):
        raise ThemeAssetValidationError("图片尺寸无效")
    if width > MAX_DIMENSION or height > MAX_DIMENSION:
        raise ThemeAssetValidationError(
            f"图片宽高不能超过 {MAX_DIMENSION} 像素")
    if width * height > MAX_PIXELS:
        raise ThemeAssetValidationError(
            f"图片总像素不能超过 {MAX_PIXELS:,}")


def _read_upload_bytes(upload: Any) -> bytes:
    stream = getattr(upload, "stream", None)
    if stream is None:
        raise ThemeAssetValidationError("未收到图片文件")
    try:
        payload = stream.read(MAX_UPLOAD_BYTES + 1)
    except Exception as exc:  # noqa: BLE001
        raise ThemeAssetValidationError("读取图片失败") from exc
    if not isinstance(payload, (bytes, bytearray)):
        raise ThemeAssetValidationError("图片内容无效")
    payload = bytes(payload)
    if not payload:
        raise ThemeAssetValidationError("图片文件不能为空")
    if len(payload) > MAX_UPLOAD_BYTES:
        raise ThemeAssetValidationError("图片不能超过 5 MiB")
    return payload


def normalize_upload(upload: Any) -> Tuple[bytes, Dict[str, Any]]:
    """
    有界读取、实际解码、单帧校验并重新编码为 WebP。

    不采信客户端扩展名、MIME、原始文件名或内嵌元数据；返回的 metadata 只来自
    已规范化的输出字节，供 metadata.json 保存受控引用。
    """
    source = _read_upload_bytes(upload)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(source)) as probe:
                detected_format = (probe.format or "").upper()
                if detected_format not in _ALLOWED_FORMATS:
                    raise ThemeAssetValidationError(
                        "仅支持 PNG、JPEG 或 WebP 静态图片")
                _validate_dimensions(*probe.size)
                if (getattr(probe, "n_frames", 1) != 1
                        or bool(getattr(probe, "is_animated", False))):
                    raise ThemeAssetValidationError("不支持动画图片")
                # verify() 检查编码结构；之后重新打开并完整 load()，避免保留
                # 可能携带的惰性解码器或元数据对象。
                probe.verify()

            with Image.open(io.BytesIO(source)) as opened:
                detected_format = (opened.format or "").upper()
                if detected_format not in _ALLOWED_FORMATS:
                    raise ThemeAssetValidationError(
                        "仅支持 PNG、JPEG 或 WebP 静态图片")
                _validate_dimensions(*opened.size)
                if (getattr(opened, "n_frames", 1) != 1
                        or bool(getattr(opened, "is_animated", False))):
                    raise ThemeAssetValidationError("不支持动画图片")
                opened.load()
                oriented = ImageOps.exif_transpose(opened)
                _validate_dimensions(*oriented.size)
                if oriented.mode == "RGBA":
                    normalized = oriented.copy()
                elif "A" in oriented.getbands():
                    normalized = oriented.convert("RGBA")
                else:
                    normalized = oriented.convert("RGB")

                encoded = io.BytesIO()
                normalized.save(encoded, format="WEBP", quality=90, method=6)
                output = encoded.getvalue()
    except ThemeAssetValidationError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ThemeAssetValidationError("图片像素数量超出安全限制") from exc
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        raise ThemeAssetValidationError("图片格式无效或内容已损坏") from exc

    if not output or len(output) > MAX_NORMALIZED_BYTES:
        raise ThemeAssetValidationError("图片规范化后仍超过 5 MiB")
    width, height = normalized.size
    return output, {
        "width": width,
        "height": height,
        "bytes": len(output),
        "sha256": hashlib.sha256(output).hexdigest(),
    }


def _fsync_directory(directory: Path) -> None:
    """尽力持久化目录项；部分文件系统不支持时不阻断正常请求。"""
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def stage_normalized_asset(payload: bytes, asset_id: str) -> Path:
    """将已规范化字节私有地写入同卷暂存区，尚未建立任何 metadata 引用。"""
    if not is_valid_asset_id(asset_id):
        raise ThemeAssetError("资源标识无效")
    if not isinstance(payload, bytes) or not payload or len(payload) > MAX_NORMALIZED_BYTES:
        raise ThemeAssetError("待暂存的图片内容无效")
    _assets, staging = _ensure_directories()
    filename = f"{asset_id}.{secrets.token_hex(8)}.tmp"
    target = _safe_child(staging, filename)
    if target is None:
        raise ThemeAssetError("无法创建安全的暂存路径")

    fd = -1
    try:
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        return target
    except OSError as exc:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise ThemeAssetError("图片暂存失败") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def _validated_staging_path(path: Any) -> Optional[Path]:
    if not isinstance(path, Path):
        return None
    _assets, staging = _ensure_directories()
    try:
        resolved_staging = staging.resolve()
        resolved_path = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if (resolved_path.parent != resolved_staging
            or not _STAGED_NAME_RE.fullmatch(resolved_path.name)):
        return None
    return resolved_path


def publish_staged_asset(staged_path: Path, asset_id: str) -> Path:
    """把服务端暂存文件原子发布为不可变 WebP 对象。"""
    staged = _validated_staging_path(staged_path)
    final = _asset_target(asset_id)
    if staged is None or final is None or not staged.is_file() or staged.is_symlink():
        raise ThemeAssetError("主题图片暂存状态无效")
    if final.exists():
        raise ThemeAssetError("主题图片资源标识冲突")
    try:
        os.replace(staged, final)
        os.chmod(final, 0o600)
        _fsync_directory(final.parent)
    except OSError as exc:
        raise ThemeAssetError("主题图片发布失败") from exc
    return final


def discard_staged_asset(staged_path: Any) -> bool:
    """失败路径只可删除受规则约束的暂存文件。"""
    staged = _validated_staging_path(staged_path)
    if staged is None:
        return False
    try:
        staged.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def get_asset_path(asset_id: Any) -> Optional[Path]:
    """返回现存的受控 final 文件；符号链接和异常路径一律拒绝。"""
    final = _asset_target(asset_id)
    if final is None:
        return None
    try:
        if final.is_symlink() or not final.is_file():
            return None
    except OSError:
        return None
    return final


def remove_asset(asset_id: Any) -> bool:
    """删除一个受服务器 ID 约束的 final 文件，不接受客户端路径。"""
    final = _asset_target(asset_id)
    if final is None:
        return False
    try:
        if final.is_symlink():
            return False
        final.unlink(missing_ok=True)
        _fsync_directory(final.parent)
        return True
    except OSError:
        return False


def cleanup_stale_staging(now: Optional[float] = None) -> int:
    """清理长时间未发布的服务端暂存文件；不会递归或触及 final 对象。"""
    _assets, staging = _ensure_directories()
    cutoff = (time.time() if now is None else now) - STAGING_TTL_SECONDS
    removed = 0
    try:
        candidates = list(staging.iterdir())
    except OSError:
        return 0
    for candidate in candidates:
        try:
            if (candidate.is_symlink() or not candidate.is_file()
                    or not _STAGED_NAME_RE.fullmatch(candidate.name)
                    or candidate.stat().st_mtime > cutoff):
                continue
            candidate.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def list_final_asset_ids_older_than(minimum_age_seconds: int,
                                    now: Optional[float] = None) -> Tuple[str, ...]:
    """枚举足够老的 final 对象，调用方仍须在 metadata 锁内确认无引用后才能删。"""
    if minimum_age_seconds < 0:
        return ()
    assets, _staging = _ensure_directories()
    cutoff = (time.time() if now is None else now) - minimum_age_seconds
    found = []
    try:
        candidates = list(assets.iterdir())
    except OSError:
        return ()
    for candidate in candidates:
        try:
            match = _FINAL_NAME_RE.fullmatch(candidate.name)
            if (match is None or candidate.is_symlink() or not candidate.is_file()
                    or candidate.stat().st_mtime > cutoff):
                continue
            found.append(match.group(1))
        except OSError:
            continue
    return tuple(found)
