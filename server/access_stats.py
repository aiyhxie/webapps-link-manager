"""
按用户按项目的近期访问计数，服务于项目列表的默认排序。

## 为什么不复用审计日志

`logs/audit.jsonl` 里确实有 `category="access"` 的记录，但它不适合做这件事：

- 它的 `target` 存的是**项目标题**而不是项目键（见 `app.py` 的 `audit_access`）。
  标题随时可以改，按标题回推项目会在改名后把历史访问全部算丢或算错。
- 它是按时间追加的流水，没有「用户 × 项目」的聚合结构。项目列表是首屏接口，
  为了排序去全量扫一遍不断增长的流水文件，代价与收益不成比例。

所以这里维护一份专门的聚合计数。

## 为什么单独一个文件而不放 metadata.json

`metadata.json` 是全站最热的写文件（项目元数据、用户档案、管理员名单、授权、
待审队列全在里面），而它的每次写都是**整文件原子写 + 跨进程文件锁**。访问计数
是高频写入，混进去会让每一次「有人打开了一个原型」都去和项目编辑、账号续期抢
同一把锁。独立文件让这条高频路径与业务数据完全解耦，坏了也只影响排序。

## 数据形状

    {"days": {"2026-08-25": {"<user_id>": {"file:xxx/index.html": 3}}}}

按**自然日**分桶，而不是存每条访问的时间戳：
- 「近 3 天」的口径与账号有效期的日精度一致，都以本地 0 点为界，
  两处对「一天」的理解不会打架。
- 分桶天然可裁剪 —— 写入时顺手删掉窗口外的桶，文件大小有上限，
  不需要另外安排清理任务。
- 存时间戳能支持滚动 72 小时这类口径，但代价是文件随访问量线性增长，
  而排序精度上的差别用户根本感知不到。
"""
import logging
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict

_server_dir = Path(__file__).parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import config
from atomic_store import AtomicJSONStore

logger = logging.getLogger("webapps.access_stats")

_EMPTY: Dict[str, Any] = {"days": {}}

_store = AtomicJSONStore(config.ACCESS_STATS_FILE, empty_default=dict(_EMPTY))

# 多保留一天再裁剪。窗口是 3 天，但如果按 3 天裁，跨零点的那一次写入可能把
# 当天仍需参与统计的桶顺手删掉；留一天缓冲，代价只是文件里多一个桶。
_KEEP_DAYS = config.RECENT_VIEW_DAYS + 1


def _today() -> date:
    return date.today()


def _window_days(today: date = None) -> list:
    """统计窗口内的日期键，含今天，共 RECENT_VIEW_DAYS 天。"""
    current = today or _today()
    return [(current - timedelta(days=i)).isoformat()
            for i in range(config.RECENT_VIEW_DAYS)]


def _bucket(data: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(data.get("days"), dict):
        data["days"] = {}
    return data["days"]


def record(user_id: str, project_key: str) -> None:
    """
    记一次访问。缺任一标识就直接返回（匿名访问不计入任何人的排序）。

    调用方**必须**把异常兜住：这条路径挂在「打开原型」上，统计写失败的正确
    行为是少记一次，而不是让人看不了项目。这里自己也不抛，双重保险。
    """
    if not user_id or not project_key:
        return
    try:
        today = _today().isoformat()
        with _store.transaction() as data:
            days = _bucket(data)
            per_user = days.setdefault(today, {})
            if not isinstance(per_user, dict):
                per_user = days[today] = {}
            counts = per_user.setdefault(user_id, {})
            if not isinstance(counts, dict):
                counts = per_user[user_id] = {}
            counts[project_key] = int(counts.get(project_key, 0) or 0) + 1

            # 顺手裁掉窗口外的旧桶，避免文件无限增长
            keep = {(_today() - timedelta(days=i)).isoformat()
                    for i in range(_KEEP_DAYS)}
            for stale in [d for d in days if d not in keep]:
                del days[stale]
    except Exception as e:                      # noqa: BLE001 —— 见 docstring
        logger.warning("访问计数写入失败，已忽略：%s", e)


def recent_counts(user_id: str) -> Dict[str, int]:
    """
    该用户近 RECENT_VIEW_DAYS 天对各项目的访问次数，`{project_key: count}`。

    纯读，且只读一次文件 —— 项目列表接口每次请求调它一次，不能按项目逐个查。
    读失败返回空字典：排序退化成按创建时间，比让列表整个报错好得多。
    """
    if not user_id:
        return {}
    try:
        days = _bucket(_store.load())
    except Exception as e:                      # noqa: BLE001
        logger.warning("访问计数读取失败，本次排序退化为按创建时间：%s", e)
        return {}

    out: Dict[str, int] = {}
    for day in _window_days():
        per_user = days.get(day)
        if not isinstance(per_user, dict):
            continue
        counts = per_user.get(user_id)
        if not isinstance(counts, dict):
            continue
        for key, value in counts.items():
            if isinstance(value, int) and value > 0:
                out[key] = out.get(key, 0) + value
    return out


def bootstrap() -> Dict[str, int]:
    """
    启动时裁掉窗口外的旧桶，返回 {"days_kept", "days_dropped"}。

    与 `record()` 里的顺手裁剪重复是有意的：一个长期没人访问的部署不会触发
    写入，旧桶会一直躺着。启动清一次让文件状态可预期。
    """
    keep = {(_today() - timedelta(days=i)).isoformat() for i in range(_KEEP_DAYS)}
    try:
        with _store.transaction() as data:
            days = _bucket(data)
            stale = [d for d in days if d not in keep]
            for d in stale:
                del days[d]
            return {"days_kept": len(days), "days_dropped": len(stale)}
    except Exception as e:                      # noqa: BLE001
        logger.warning("访问计数初始化失败，已忽略：%s", e)
        return {"days_kept": 0, "days_dropped": 0}
