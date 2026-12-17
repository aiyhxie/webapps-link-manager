"""用户画像事件与日聚合。

高频行为使用独立 AtomicJSONStore，避免与项目元数据争用同一把锁。写入失败只
影响统计，不得阻断登录、项目访问或审批主链路。原始事件保留 90 天，日聚合保留
24 个月；存储内容只包含稳定标识和受控枚举，不保存邮箱、IP、令牌或自由文本。
"""
import logging
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List

import config
from atomic_store import AtomicJSONStore

logger = logging.getLogger("webapps.user_events")

SCHEMA_VERSION = 1
RAW_RETENTION_DAYS = 90
AGGREGATE_RETENTION_DAYS = 730
RECENT_EVENT_LIMIT = 300
PROJECT_LIMIT = 100

EVENT_TYPES = frozenset({
    "login", "active_day", "profile_completed", "profile_updated", "project_view",
    "project_created", "version_uploaded", "project_updated", "project_deleted",
    "grant_requested", "grant_approved", "grant_rejected", "grant_revoked",
    "upload_submitted", "upload_approved", "upload_rejected", "theme_selected",
})
PROJECT_ACTIVITY_TYPES = frozenset({
    "project_view", "project_created", "version_uploaded", "project_updated",
    "project_deleted", "grant_requested", "grant_approved", "grant_rejected",
    "grant_revoked",
})
_CONTEXTS = frozenset({
    "", "email", "admin", "system", "html", "zip", "light", "dark", "auto",
})

_store = AtomicJSONStore(
    config.USER_EVENTS_FILE,
    empty_default={"schemaVersion": SCHEMA_VERSION, "users": {}},
)

_throttle_lock = threading.Lock()
_last_recorded: Dict[tuple, float] = {}
_LOW_VALUE_EVENTS = frozenset({"project_view", "theme_selected"})
_LOW_VALUE_GLOBAL_LIMIT_PER_MINUTE = 30
_THEME_MIN_INTERVAL_SECONDS = 60


class _SkipEventWrite(Exception):
    """跨进程去重或全局限频命中；退出事务且不保存文件。"""


def _allow_write(event_type: str, user_id: str, project_key: str,
                 context: str, occurred_at: str) -> bool:
    """进程内快速限制重复写；跨进程门禁在存储事务内再次执行。"""
    if occurred_at:
        return True
    interval = 10 if event_type == "project_view" else 5 if event_type == "theme_selected" else 0
    if interval == 0:
        return True
    now = time.monotonic()
    key = (event_type, user_id, project_key if event_type == "project_view" else "")
    with _throttle_lock:
        previous = _last_recorded.get(key)
        if previous is not None and now - previous < interval:
            return False
        _last_recorded[key] = now
        # 长进程定期缩表，避免攻击者用大量伪 key 撑大内存。
        if len(_last_recorded) > 10000:
            cutoff = now - 3600
            for stale in [item for item, stamp in _last_recorded.items() if stamp < cutoff]:
                del _last_recorded[stale]
        return True


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _day_from_stamp(stamp: str) -> str:
    try:
        return datetime.fromisoformat(stamp).date().isoformat()
    except (TypeError, ValueError):
        return date.today().isoformat()


def _users(data: Dict[str, Any]) -> Dict[str, Any]:
    data["schemaVersion"] = SCHEMA_VERSION
    if not isinstance(data.get("users"), dict):
        data["users"] = {}
    return data["users"]


def _prune_profile(profile: Dict[str, Any], today: date = None) -> None:
    """统一执行保留期，并从保留数据重建可派生聚合。"""
    current = today or date.today()
    raw_cutoff = (current - timedelta(days=RAW_RETENTION_DAYS)).isoformat()
    aggregate_cutoff = (current - timedelta(days=AGGREGATE_RETENTION_DAYS)).isoformat()

    recent = profile.get("recent", [])
    recent = recent if isinstance(recent, list) else []
    recent = [
        event for event in recent
        if isinstance(event, dict) and str(event.get("time", ""))[:10] >= raw_cutoff
    ][-RECENT_EVENT_LIMIT:]
    profile["recent"] = recent

    # 通知受众使用独立的 90 天“每用户/每项目最后活动”索引，不能复用 recent：
    # recent 为画像展示最多保留 300 条，高活跃用户可能一天就把早先浏览挤掉。
    # 索引按项目聚合，体量取决于项目数而非点击次数，能完整表达 90 天窗口。
    activity = profile.get("projectActivity", {})
    activity = activity if isinstance(activity, dict) else {}
    normalized_activity: Dict[str, Dict[str, str]] = {}
    for key, value in activity.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        last_activity = str(value.get("lastActivityAt", ""))
        last_viewed = str(value.get("lastViewedAt", ""))
        if max(last_activity, last_viewed)[:10] < raw_cutoff:
            continue
        normalized_activity[key] = {
            "lastActivityAt": last_activity,
            "lastViewedAt": last_viewed,
        }
    # 兼容升级前数据：从仍保留的 recent 事件尽可能回填索引。
    for event in recent:
        if event.get("type") not in PROJECT_ACTIVITY_TYPES or not event.get("projectKey"):
            continue
        key = str(event["projectKey"])
        stamp = str(event.get("time", ""))
        item = normalized_activity.setdefault(
            key, {"lastActivityAt": "", "lastViewedAt": ""})
        item["lastActivityAt"] = max(item["lastActivityAt"], stamp)
        if event.get("type") == "project_view":
            item["lastViewedAt"] = max(item["lastViewedAt"], stamp)
    profile["projectActivity"] = normalized_activity

    days = profile.get("days", {})
    days = days if isinstance(days, dict) else {}
    profile["days"] = {
        key: value for key, value in days.items()
        if isinstance(key, str) and key >= aggregate_cutoff and isinstance(value, dict)
    }

    # totals 由 24 个月日聚合重建，不保留超出承诺窗口的终身累计。
    totals: Dict[str, int] = {}
    for bucket in profile["days"].values():
        for event_type, count in bucket.items():
            if isinstance(count, int) and count > 0:
                totals[event_type] = totals.get(event_type, 0) + count
    profile["totals"] = totals

    # 近期浏览只从 90 天原始 project_view 重建，创建/授权不能冒充浏览。
    projects: Dict[str, Dict[str, Any]] = {}
    themes: Dict[str, int] = {}
    for event in recent:
        if event.get("type") == "project_view" and event.get("projectKey"):
            key = str(event["projectKey"])
            item = projects.setdefault(key, {"views": 0, "lastViewedAt": ""})
            item["views"] += 1
            item["lastViewedAt"] = max(item["lastViewedAt"], str(event.get("time", "")))
        if event.get("type") == "theme_selected" and event.get("context") in ("light", "dark", "auto"):
            mode = str(event["context"])
            themes[mode] = themes.get(mode, 0) + 1
    ranked = sorted(projects.items(), key=lambda pair: pair[1]["lastViewedAt"], reverse=True)
    profile["projects"] = dict(ranked[:PROJECT_LIMIT])
    profile["themes"] = themes


def _stamp_epoch(stamp: str) -> float:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError, OSError):
        return 0


def _enforce_persistent_limits(users: Dict[str, Any], profile: Dict[str, Any],
                               event_type: str, project_key: str,
                               context: str, stamp: str) -> None:
    """在跨进程事务锁内去重并限频；命中时通过异常阻止事务保存。"""
    if event_type not in _LOW_VALUE_EVENTS:
        return
    now_epoch = _stamp_epoch(stamp) or time.time()
    recent = profile.get("recent", [])
    recent = recent if isinstance(recent, list) else []

    if event_type == "theme_selected":
        for event in reversed(recent):
            if not isinstance(event, dict) or event.get("type") != "theme_selected":
                continue
            age = now_epoch - _stamp_epoch(str(event.get("time", "")))
            if event.get("context") == context or age < _THEME_MIN_INTERVAL_SECONDS:
                raise _SkipEventWrite
            break
    elif event_type == "project_view" and project_key:
        for event in reversed(recent):
            if (not isinstance(event, dict) or event.get("type") != "project_view"
                    or event.get("projectKey") != project_key):
                continue
            if now_epoch - _stamp_epoch(str(event.get("time", ""))) < 10:
                raise _SkipEventWrite
            break

    # 低价值行为跨所有 worker、所有账号共享每分钟写入预算。统计可降级，
    # 但不能让主题切换或项目刷新持续驱动整份 JSON 的备份与重写。
    cutoff = now_epoch - 60
    count = 0
    for candidate in users.values():
        if not isinstance(candidate, dict):
            continue
        events = candidate.get("recent", [])
        if not isinstance(events, list):
            continue
        for event in events:
            if (isinstance(event, dict) and event.get("type") in _LOW_VALUE_EVENTS
                    and _stamp_epoch(str(event.get("time", ""))) >= cutoff):
                count += 1
                if count >= _LOW_VALUE_GLOBAL_LIMIT_PER_MINUTE:
                    raise _SkipEventWrite


def record(event_type: str, user_id: str, *, actor_user_id: str = "",
           project_key: str = "", context: str = "", occurred_at: str = "") -> None:
    """记录一次受控事件。任何异常均降级为 warning。"""
    if event_type not in EVENT_TYPES or not user_id:
        return
    safe_context = context if context in _CONTEXTS else ""
    if not _allow_write(event_type, user_id, project_key, safe_context, occurred_at):
        return
    stamp = occurred_at or _now_iso()
    day_key = _day_from_stamp(stamp)
    try:
        with _store.transaction() as data:
            users = _users(data)
            profile = users.setdefault(user_id[:64], {})
            if not isinstance(profile, dict):
                profile = users[user_id[:64]] = {}
            if not occurred_at:
                _enforce_persistent_limits(
                    users, profile, event_type, project_key[:256], safe_context, stamp)

            totals = profile.setdefault("totals", {})
            if not isinstance(totals, dict):
                totals = profile["totals"] = {}
            totals[event_type] = int(totals.get(event_type, 0) or 0) + 1

            days = profile.setdefault("days", {})
            if not isinstance(days, dict):
                days = profile["days"] = {}
            day = days.setdefault(day_key, {})
            if not isinstance(day, dict):
                day = days[day_key] = {}
            day[event_type] = int(day.get(event_type, 0) or 0) + 1

            event = {"time": stamp, "type": event_type}
            if actor_user_id and actor_user_id != user_id:
                event["actorUserId"] = actor_user_id[:64]
            if project_key:
                event["projectKey"] = project_key[:256]
            if safe_context:
                event["context"] = safe_context
            recent = profile.setdefault("recent", [])
            if not isinstance(recent, list):
                recent = profile["recent"] = []
            recent.append(event)

            if project_key and event_type in PROJECT_ACTIVITY_TYPES:
                activity = profile.setdefault("projectActivity", {})
                if not isinstance(activity, dict):
                    activity = profile["projectActivity"] = {}
                project = activity.setdefault(
                    project_key[:256], {"lastActivityAt": "", "lastViewedAt": ""})
                if not isinstance(project, dict):
                    project = activity[project_key[:256]] = {
                        "lastActivityAt": "", "lastViewedAt": ""}
                project["lastActivityAt"] = max(
                    str(project.get("lastActivityAt", "")), stamp)
                if event_type == "project_view":
                    project["lastViewedAt"] = max(
                        str(project.get("lastViewedAt", "")), stamp)

            _prune_profile(profile)
    except _SkipEventWrite:
        return
    except Exception as exc:  # noqa: BLE001 - 统计不得阻断业务
        logger.warning("用户画像事件写入失败，已忽略：%s", exc)


def _window(days: Dict[str, Any], size: int) -> Dict[str, int]:
    start = date.today() - timedelta(days=size - 1)
    selected = {
        key: value for key, value in days.items()
        if isinstance(key, str) and key >= start.isoformat() and isinstance(value, dict)
    }
    return {
        "activeDays": len(selected),
        "events": sum(
            int(count or 0)
            for bucket in selected.values()
            for count in bucket.values()
            if isinstance(count, int)
        ),
        "views": sum(int(bucket.get("project_view", 0) or 0)
                     for bucket in selected.values()),
        "uploads": sum(int(bucket.get("project_created", 0) or 0)
                       + int(bucket.get("version_uploaded", 0) or 0)
                       for bucket in selected.values()),
    }


def profile(user_id: str) -> Dict[str, Any]:
    """返回单用户画像聚合；读取失败时返回结构完整的空画像。"""
    empty = {
        "totals": {}, "windows": {"7d": _window({}, 7), "30d": _window({}, 30),
                                   "90d": _window({}, 90)},
        "trend": [], "recentEvents": [], "recentProjects": [],
        "themePreference": {"mode": "unknown", "counts": {}},
        "retention": {"rawDays": RAW_RETENTION_DAYS,
                      "aggregateDays": AGGREGATE_RETENTION_DAYS},
        "incomplete": True,
    }
    if not user_id:
        return empty
    try:
        data = _store.load()
        users = data.get("users", {}) if isinstance(data, dict) else {}
        item = users.get(user_id, {}) if isinstance(users, dict) else {}
        if not isinstance(item, dict):
            return empty
        days = item.get("days", {}) if isinstance(item.get("days"), dict) else {}
        recent = item.get("recent", []) if isinstance(item.get("recent"), list) else []
        projects = item.get("projects", {}) if isinstance(item.get("projects"), dict) else {}
        themes = item.get("themes", {}) if isinstance(item.get("themes"), dict) else {}
        theme_mode = max(themes, key=themes.get) if themes else "unknown"
        trend: List[Dict[str, Any]] = []
        for offset in range(29, -1, -1):
            key = (date.today() - timedelta(days=offset)).isoformat()
            bucket = days.get(key, {}) if isinstance(days.get(key), dict) else {}
            trend.append({
                "date": key,
                "events": sum(v for v in bucket.values() if isinstance(v, int)),
                "views": int(bucket.get("project_view", 0) or 0),
                "uploads": int(bucket.get("project_created", 0) or 0)
                           + int(bucket.get("version_uploaded", 0) or 0),
            })
        recent_projects = [
            {"projectKey": key, **value}
            for key, value in projects.items()
            if isinstance(value, dict) and int(value.get("views", 0) or 0) > 0
        ]
        recent_projects.sort(
            key=lambda value: value.get("lastViewedAt", ""), reverse=True)
        return {
            "totals": dict(item.get("totals", {}))
                      if isinstance(item.get("totals"), dict) else {},
            "windows": {"7d": _window(days, 7), "30d": _window(days, 30),
                        "90d": _window(days, 90)},
            "trend": trend,
            "recentEvents": list(reversed(recent[-50:])),
            "recentProjects": recent_projects[:50],
            "themePreference": {"mode": theme_mode, "counts": dict(themes)},
            "retention": empty["retention"],
            "incomplete": not bool(days),
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("用户画像读取失败，返回空画像：%s", exc)
        return empty


def recent_project_viewers(project_key: str, days: int = 90) -> List[str]:
    """近 N 天真实浏览过指定项目的用户标识。"""
    if not project_key:
        return []
    cutoff = (date.today() - timedelta(days=max(1, days) - 1)).isoformat()
    try:
        data = _store.load()
        users = data.get("users", {}) if isinstance(data, dict) else {}
        viewers = []
        for user_id, item in users.items() if isinstance(users, dict) else []:
            activity = item.get("projectActivity", {}) if isinstance(item, dict) else {}
            project = activity.get(project_key, {}) if isinstance(activity, dict) else {}
            if (isinstance(project, dict)
                    and str(project.get("lastViewedAt", ""))[:10] >= cutoff):
                viewers.append(str(user_id))
        return sorted(set(viewers))
    except Exception as exc:  # noqa: BLE001
        logger.warning("近期项目浏览者读取失败，返回空列表：%s", exc)
        return []


def frequent_collaborators(user_id: str, days: int = 90,
                           min_shared_projects: int = 2) -> List[str]:
    """近 N 天与目标用户共同活动过至少指定数量项目的用户。"""
    if not user_id:
        return []
    cutoff = (date.today() - timedelta(days=max(1, days) - 1)).isoformat()
    try:
        data = _store.load()
        users = data.get("users", {}) if isinstance(data, dict) else {}
        projects_by_user: Dict[str, set] = {}
        for candidate_id, item in users.items() if isinstance(users, dict) else []:
            activity = item.get("projectActivity", {}) if isinstance(item, dict) else {}
            projects_by_user[str(candidate_id)] = {
                str(project_key)
                for project_key, value in activity.items()
                if isinstance(value, dict)
                and str(value.get("lastActivityAt", ""))[:10] >= cutoff
            } if isinstance(activity, dict) else set()
        mine = projects_by_user.get(user_id, set())
        if len(mine) < min_shared_projects:
            return []
        return sorted(
            candidate_id
            for candidate_id, projects in projects_by_user.items()
            if candidate_id != user_id
            and len(mine.intersection(projects)) >= min_shared_projects
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("频繁交集用户读取失败，返回空列表：%s", exc)
        return []


def bootstrap() -> Dict[str, int]:
    """启动时清理全部用户，确保停止使用的账号也遵守保留期。"""
    if not _store.path.exists():
        return {"users": 0, "pruned": 0}
    try:
        pruned = 0
        with _store.transaction() as data:
            users = _users(data)
            for item in users.values():
                if not isinstance(item, dict):
                    continue
                before = (len(item.get("recent", [])) if isinstance(item.get("recent"), list) else 0,
                          len(item.get("days", {})) if isinstance(item.get("days"), dict) else 0)
                _prune_profile(item)
                after = (len(item["recent"]), len(item["days"]))
                pruned += (before[0] - after[0]) + (before[1] - after[1])
            count = len(users)
        # 启动清理前 AtomicJSONStore 会留下含过期行为的备份。画像属于可重建
        # 统计，隐私保留期优先于灾难恢复，因此清理成功后删除这些旧快照。
        try:
            if _store._backup_dir.exists():
                for path in _store._backup_dir.glob("*.json"):
                    path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("用户画像过期备份清理失败：%s", exc)
        return {"users": count, "pruned": pruned}
    except Exception as exc:  # noqa: BLE001
        logger.warning("用户画像存储初始化失败，已忽略：%s", exc)
        return {"users": 0, "pruned": 0}
