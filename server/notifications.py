"""持久化站内消息。

消息与用户画像分库存放：画像事件允许限频和裁剪，站内消息则必须支持稳定去重、
未读状态和分页。所有写入都是业务成功后的 best-effort；通知失败只记录 warning，
绝不能回滚已经完成的上传、审批或版本发布。
"""
import logging
import uuid
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional

import accounts
import config
import metadata
import project_grants
import user_directory
import user_events
from atomic_store import AtomicJSONStore
from permissions import Actor, STAGE_ACTIVE

logger = logging.getLogger("webapps.notifications")

SCHEMA_VERSION = 1
MAX_ITEMS_PER_USER = 500

TYPE_SYSTEM_RELEASE = "system_release"
TYPE_PROJECT_VERSION = "project_version"
TYPE_RELATED_PROJECT = "related_project"
TYPE_GRANT_REQUEST = "grant_request"
TYPE_UPLOAD_SUCCESS = "upload_success"
TYPE_VERSION_SUCCESS = "version_success"
MESSAGE_TYPES = frozenset({
    TYPE_SYSTEM_RELEASE,
    TYPE_PROJECT_VERSION,
    TYPE_RELATED_PROJECT,
    TYPE_GRANT_REQUEST,
    TYPE_UPLOAD_SUCCESS,
    TYPE_VERSION_SUCCESS,
})

ACTION_NONE = "none"
ACTION_PROJECT = "project"
ACTION_CHANGELOG = "changelog"
ACTION_GRANTS = "grants"
ACTION_TYPES = frozenset({ACTION_NONE, ACTION_PROJECT, ACTION_CHANGELOG, ACTION_GRANTS})

_EMPTY = {"schemaVersion": SCHEMA_VERSION, "users": {}}
_store = AtomicJSONStore(config.NOTIFICATIONS_FILE, empty_default=_EMPTY)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _safe_text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _users(data: Dict[str, Any]) -> Dict[str, Any]:
    data["schemaVersion"] = SCHEMA_VERSION
    if not isinstance(data.get("users"), dict):
        data["users"] = {}
    return data["users"]


def _items(users: Dict[str, Any], user_id: str) -> List[Dict[str, Any]]:
    inbox = users.setdefault(user_id, {})
    if not isinstance(inbox, dict):
        inbox = users[user_id] = {}
    if not isinstance(inbox.get("items"), list):
        inbox["items"] = []
    return inbox["items"]


def _prune(items: List[Dict[str, Any]]) -> None:
    """超过上限时优先删除最旧已读消息，最后才删除最旧未读消息。"""
    while len(items) > MAX_ITEMS_PER_USER:
        read_index = next(
            (index for index, item in enumerate(items)
             if isinstance(item, dict) and item.get("readAt")),
            None,
        )
        items.pop(read_index if read_index is not None else 0)


def _usable_recipient(user_id: str) -> bool:
    profile = accounts.get_profile(user_id)
    usable, _reason = accounts.is_usable(profile)
    return bool(profile and usable)


def _normalize_action(raw: Any) -> Dict[str, str]:
    action = raw if isinstance(raw, dict) else {}
    action_type = _safe_text(action.get("type"), 32)
    if action_type not in ACTION_TYPES:
        action_type = ACTION_NONE
    normalized = {"type": action_type}
    if action_type in (ACTION_PROJECT, ACTION_GRANTS):
        project_key = _safe_text(action.get("projectKey"), 256)
        if project_key:
            normalized["projectKey"] = project_key
    if action_type == ACTION_GRANTS:
        # 只带申请人标识，供前端「前往处理」时向服务端换取处理链接。绝不在通知里
        # 存审批令牌：notifications.json 是明文落盘，令牌一旦泄露等于一次审批权。
        applicant_id = _safe_text(action.get("applicantId"), 64)
        if applicant_id:
            normalized["applicantId"] = applicant_id
    return normalized


def create_many(messages: Iterable[Dict[str, Any]]) -> int:
    """一次事务写入多位收件人；dedupeKey 已存在时静默跳过。"""
    prepared: List[Dict[str, Any]] = []
    for raw in messages:
        if not isinstance(raw, dict):
            continue
        recipient_id = _safe_text(raw.get("recipientId"), 64)
        message_type = _safe_text(raw.get("type"), 32)
        dedupe_key = _safe_text(raw.get("dedupeKey"), 512)
        title = _safe_text(raw.get("title"), 120)
        summary = _safe_text(raw.get("summary"), 300)
        if (not recipient_id or message_type not in MESSAGE_TYPES
                or not dedupe_key or not title or not summary):
            continue
        if not _usable_recipient(recipient_id):
            continue
        prepared.append({
            "recipientId": recipient_id,
            "type": message_type,
            "dedupeKey": dedupe_key,
            "title": title,
            "summary": summary,
            "detail": _safe_text(raw.get("detail"), 1000),
            "action": _normalize_action(raw.get("action")),
        })
    if not prepared:
        return 0

    created = 0
    try:
        with _store.transaction() as data:
            users = _users(data)
            known_by_user: Dict[str, set] = {}
            for raw in prepared:
                recipient_id = raw.pop("recipientId")
                items = _items(users, recipient_id)
                known = known_by_user.setdefault(
                    recipient_id,
                    {str(item.get("dedupeKey", "")) for item in items
                     if isinstance(item, dict)},
                )
                if raw["dedupeKey"] in known:
                    continue
                stamp = _now_iso()
                items.append({
                    "id": uuid.uuid4().hex,
                    **raw,
                    "createdAt": stamp,
                    "readAt": None,
                })
                known.add(raw["dedupeKey"])
                _prune(items)
                created += 1
    except Exception as exc:  # noqa: BLE001 - 通知不得阻断业务
        logger.warning("站内消息写入失败，已忽略：%s", exc)
        return -1
    return created


def list_for_user(user_id: str, status: str = "all", page: int = 1,
                  page_size: int = 20) -> Dict[str, Any]:
    """返回当前用户自己的消息；调用方不得传入任意目标用户。"""
    page = max(1, int(page or 1))
    page_size = min(100, max(1, int(page_size or 20)))
    try:
        data = _store.load()
        users = data.get("users", {}) if isinstance(data, dict) else {}
        inbox = users.get(user_id, {}) if isinstance(users, dict) else {}
        raw_items = inbox.get("items", []) if isinstance(inbox, dict) else []
        items = [dict(item) for item in raw_items if isinstance(item, dict)]
    except Exception as exc:  # noqa: BLE001
        logger.warning("站内消息读取失败，返回空列表：%s", exc)
        items = []
    items.sort(key=lambda item: str(item.get("createdAt", "")), reverse=True)
    unread = sum(1 for item in items if not item.get("readAt"))
    selected = [item for item in items if not item.get("readAt")] if status == "unread" else items
    start = (page - 1) * page_size
    return {
        "items": selected[start:start + page_size],
        "page": page,
        "pageSize": page_size,
        "total": len(selected),
        "unreadCount": unread,
    }


def unread_count(user_id: str) -> int:
    return int(list_for_user(user_id, page_size=1)["unreadCount"])


def mark_read(user_id: str, message_id: str) -> bool:
    if not user_id or not message_id:
        return False
    try:
        with _store.transaction() as data:
            users = _users(data)
            for item in _items(users, user_id):
                if isinstance(item, dict) and item.get("id") == message_id:
                    if not item.get("readAt"):
                        item["readAt"] = _now_iso()
                    return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("标记消息已读失败：%s", exc)
    return False


def mark_all_read(user_id: str) -> int:
    if not user_id:
        return 0
    changed = 0
    try:
        with _store.transaction() as data:
            users = _users(data)
            stamp = _now_iso()
            for item in _items(users, user_id):
                if isinstance(item, dict) and not item.get("readAt"):
                    item["readAt"] = stamp
                    changed += 1
    except Exception as exc:  # noqa: BLE001
        logger.warning("全部标记已读失败：%s", exc)
        return 0
    return changed


def _active_user_ids() -> List[str]:
    return [item["userId"] for item in accounts.list_accounts() if item.get("usable")]


def _project_title(project_key: str) -> str:
    meta = metadata.get_file_meta(project_key) or {}
    return _safe_text(meta.get("title") or project_key.removeprefix("file:"), 120)


def _project_generation(project_key: str) -> str:
    """项目删除后可复用 key，以首次上传时间区分不同代资源。"""
    meta = metadata.get_file_meta(project_key) or {}
    return _safe_text(
        meta.get("init_upload_time") or meta.get("upload_time") or "legacy", 48)


def _actor_for(user_id: str) -> Optional[Actor]:
    profile = accounts.get_profile(user_id)
    usable, _reason = accounts.is_usable(profile)
    if not profile or not usable:
        return None
    admin = user_directory.get_admin(user_id) or {}
    return Actor(
        user_id=user_id,
        name=profile.get("name", ""),
        email=profile.get("email", ""),
        department=profile.get("department", ""),
        account_kind=profile.get("account_kind", ""),
        stage=STAGE_ACTIVE,
        is_admin=bool(admin),
        is_super=admin.get("level") == user_directory.LEVEL_SUPER,
    )


def _can_access(project_key: str, user_id: str) -> bool:
    meta = metadata.get_file_meta(project_key)
    actor = _actor_for(user_id)
    return bool(meta is not None and actor
                and project_grants.has_access(meta, actor, project_key))


def notify_system_release(version: str) -> int:
    version = _safe_text(version, 40)
    if not version:
        return 0
    return create_many({
        "recipientId": user_id,
        "type": TYPE_SYSTEM_RELEASE,
        "dedupeKey": f"system-release:{version}",
        "title": f"系统已更新至 v{version}",
        "summary": "平台有新版本发布，点击查看本次更新内容。",
        "detail": f"原型极速分享平台 v{version} 已正式发布。",
        "action": {"type": ACTION_CHANGELOG},
    } for user_id in _active_user_ids())


def notify_project_created(uploader_id: str, project_keys: Iterable[str]) -> int:
    """通知上传者本人，以及近 90 天共同活动项目达到阈值的用户。"""
    keys = list(dict.fromkeys(_safe_text(key, 256) for key in project_keys if key))
    if not uploader_id or not keys:
        return 0
    uploader_name = user_directory.get_display_name(uploader_id)
    related = user_events.frequent_collaborators(
        uploader_id, days=90, min_shared_projects=2)
    messages: List[Dict[str, Any]] = []
    for key in keys:
        title = _project_title(key)
        generation = _project_generation(key)
        messages.append({
            "recipientId": uploader_id,
            "type": TYPE_UPLOAD_SUCCESS,
            "dedupeKey": f"upload-success:{key}:{generation}:{uploader_id}",
            "title": "项目上传成功",
            "summary": f"「{title}」已发布，可以开始分享和预览。",
            "detail": f"你上传的项目「{title}」已经成功发布。",
            "action": {"type": ACTION_PROJECT, "projectKey": key},
        })
        for recipient_id in related:
            if recipient_id == uploader_id:
                continue
            messages.append({
                "recipientId": recipient_id,
                "type": TYPE_RELATED_PROJECT,
                "dedupeKey": f"project-created:{key}:{generation}:{recipient_id}",
                "title": "常协作的人上传了新项目",
                "summary": f"{uploader_name} 上传了「{title}」。",
                "detail": (f"你与 {uploader_name} 在近 90 天内共同活动过至少两个项目，"
                           f"现在对方发布了新项目「{title}」。"),
                "action": {"type": ACTION_PROJECT, "projectKey": key},
            })
    return create_many(messages)


def notify_version_uploaded(uploader_id: str, project_key: str, version: str) -> int:
    project_key = _safe_text(project_key, 256)
    version = _safe_text(version, 40)
    if not uploader_id or not project_key or not version:
        return 0
    title = _project_title(project_key)
    generation = _project_generation(project_key)
    uploader_name = user_directory.get_display_name(uploader_id)
    messages: List[Dict[str, Any]] = [{
        "recipientId": uploader_id,
        "type": TYPE_VERSION_SUCCESS,
        "dedupeKey": (f"version-success:{project_key}:{generation}:"
                      f"{version}:{uploader_id}"),
        "title": "项目版本更新成功",
        "summary": f"「{title}」已更新至 {version}。",
        "detail": f"你上传的新版本 {version} 已经成功应用到「{title}」。",
        "action": {"type": ACTION_PROJECT, "projectKey": project_key},
    }]
    for recipient_id in user_events.recent_project_viewers(project_key, days=90):
        if recipient_id == uploader_id or not _can_access(project_key, recipient_id):
            continue
        messages.append({
            "recipientId": recipient_id,
            "type": TYPE_PROJECT_VERSION,
            "dedupeKey": (f"project-version:{project_key}:{generation}:"
                          f"{version}:{recipient_id}"),
            "title": "你查看过的项目有新版本",
            "summary": f"「{title}」已由 {uploader_name} 更新至 {version}。",
            "detail": f"你近 90 天查看过「{title}」，该项目现在已有新版本 {version}。",
            "action": {"type": ACTION_PROJECT, "projectKey": project_key},
        })
    return create_many(messages)


def notify_grant_request(project_key: str, applicant_id: str,
                         approver_ids: Iterable[str], requested_at: str) -> int:
    project_key = _safe_text(project_key, 256)
    applicant_id = _safe_text(applicant_id, 64)
    requested_at = _safe_text(requested_at, 40) or _now_iso()
    if not project_key or not applicant_id:
        return 0
    title = _project_title(project_key)
    profile = accounts.get_profile(applicant_id) or {}
    applicant_name = profile.get("name") or profile.get("email") or applicant_id
    applicant_email = profile.get("email", "")
    return create_many({
        "recipientId": recipient_id,
        "type": TYPE_GRANT_REQUEST,
        "dedupeKey": (f"grant-request:{project_key}:{applicant_id}:"
                      f"{requested_at}:{recipient_id}"),
        "title": "项目收到外部访问申请",
        "summary": f"{applicant_name} 申请访问「{title}」。",
        "detail": (f"申请人：{applicant_name}"
                   + (f"（{applicant_email}）" if applicant_email else "")
                   + f"\n项目：{title}\n申请时间：{requested_at}"),
        "action": {"type": ACTION_GRANTS, "projectKey": project_key,
                   "applicantId": applicant_id},
    } for recipient_id in dict.fromkeys(approver_ids) if recipient_id)
