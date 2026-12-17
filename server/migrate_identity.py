"""
一次性迁移脚本：把 metadata.json 从飞书身份切换到邮箱身份。

用法：
    python3 server/migrate_identity.py            # 执行迁移
    python3 server/migrate_identity.py --dry-run  # 只看会改什么，不写盘

做五件事：
1. 每个项目条目补 owner_id / owner_name（缺失则写空字符串）
2. 每条版本记录补同样两个字段
3. **清理飞书身份残留**：`_system_users_` 里键以 `ou_` 开头的档案、
   `_system_admin_list_` 里对应的管理员条目，一并清空（容器保留）
4. **清空飞书 open_id 形态的 owner_id**，但保留 owner_name 作为线索，
   让超管能据此重新指定负责人
5. 建立 `_system_users_`、`_system_admin_list_`、`_system_grants_` 三个空容器

三条保证：
- **幂等**：重复执行结果逐字段一致，且绝不覆盖已存在的非飞书 owner_id/owner_name
- **备份先行**：先留一份带毫秒时间戳的副本，再在单个事务里原子提交；
  中途失败则 metadata.json 保持原内容
- **字段保全**：除上述改动外不动任何既有字段（uploader_ip、访问密码哈希、
  版本归档记录一个不少）

## 执行后必须紧接着做的一件事

清理飞书残留会让管理员名单变空，**此时没有任何人是超管，系统处于无人可管理的
状态**。必须立刻用邮箱任命：

    python3 server/grant_admin.py grant-first <你的邮箱>

或者在 `.env` 里配 `BOOTSTRAP_SUPER_ADMIN_EMAILS=<你的邮箱>`，然后用该邮箱登录
一次。1.0.25 修的那个「无人能成为超级管理员」就是漏了这一步的后果，脚本结束时
会再提醒一遍。
"""
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

_server_dir = Path(__file__).parent.resolve()
sys.path.insert(0, str(_server_dir))

import config
import metadata
import project_grants
import user_directory

OWNER_FIELDS = ("owner_id", "owner_name")

# 飞书 open_id 的前缀。邮箱派生的 user_id 一律是 `u` + 31 位十六进制，
# 与 `ou_` 不会混淆，因此用前缀判断是安全的。
FEISHU_ID_PREFIX = "ou_"


def _is_feishu_id(value: Any) -> bool:
    return isinstance(value, str) and value.strip().startswith(FEISHU_ID_PREFIX)


def _backup_metadata() -> Path:
    """
    显式留一份带时间戳的副本（AtomicJSONStore 自身也会备份，这里是双保险）。

    时间戳精确到毫秒：改造前只到秒，同一秒内跑两次会互相覆盖，把第一次的
    原始内容冲掉 —— 而「跑一次发现不对、马上再跑一次」恰恰是最常见的操作序列。
    """
    src: Path = config.METADATA_FILE
    stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")[:-3]
    dest = src.parent / f"metadata.pre-email-{stamp}.json"
    if src.exists():
        shutil.copyfile(src, dest)
    return dest


def _needs_owner_fields(entry: Dict[str, Any]) -> bool:
    return any(field not in entry for field in OWNER_FIELDS)


def plan(meta: Dict[str, Any]) -> Dict[str, Any]:
    """统计将要发生的改动，不修改输入。"""
    projects = 0
    projects_to_patch = 0
    versions = 0
    versions_to_patch = 0
    ownerless = 0
    feishu_owners = 0
    for key, entry in meta.items():
        if not key.startswith("file:") or not isinstance(entry, dict):
            continue
        projects += 1
        if _needs_owner_fields(entry):
            projects_to_patch += 1
        owner = entry.get("owner_id") or ""
        if _is_feishu_id(owner):
            feishu_owners += 1
        if not str(owner).strip() or _is_feishu_id(owner):
            ownerless += 1
        for _v, record in (entry.get("versions") or {}).items():
            if not isinstance(record, dict):
                continue
            versions += 1
            if _needs_owner_fields(record):
                versions_to_patch += 1

    users = meta.get(user_directory.USERS_KEY)
    admins = meta.get(user_directory.ADMIN_LIST_KEY)
    feishu_users = sum(1 for k in users if _is_feishu_id(k)) \
        if isinstance(users, dict) else 0
    feishu_admins = sum(1 for k in admins if _is_feishu_id(k)) \
        if isinstance(admins, dict) else 0

    return {
        "projects": projects,
        "projects_to_patch": projects_to_patch,
        "versions": versions,
        "versions_to_patch": versions_to_patch,
        "ownerless": ownerless,
        "feishu_owners": feishu_owners,
        "feishu_users": feishu_users,
        "feishu_admins": feishu_admins,
        "admins_total": len(admins) if isinstance(admins, dict) else 0,
        "has_users_bucket": isinstance(users, dict),
        "has_admin_bucket": isinstance(admins, dict),
        "has_grants_bucket": isinstance(
            meta.get(project_grants.GRANTS_KEY), dict),
    }


def migrate(dry_run: bool = False) -> Dict[str, Any]:
    before = plan(metadata.load_metadata())
    if dry_run:
        return {"dry_run": True, "before": before, "backup": None}

    backup = _backup_metadata()
    changed = {"projects": 0, "versions": 0, "buckets": 0,
               "feishu_owners_cleared": 0, "feishu_users_removed": 0,
               "feishu_admins_removed": 0}

    with metadata._store.transaction() as meta:
        for key, entry in meta.items():
            if not key.startswith("file:") or not isinstance(entry, dict):
                continue
            touched = False
            for field in OWNER_FIELDS:
                if field not in entry:
                    entry[field] = ""          # 只补缺失，绝不覆盖已有非空值
                    touched = True
            # 飞书 open_id 形态的负责人清空，但保留 owner_name ——
            # 那是超管重新指定负责人时唯一的线索
            if _is_feishu_id(entry.get("owner_id")):
                entry["owner_id"] = ""
                changed["feishu_owners_cleared"] += 1
                touched = True
            if touched:
                changed["projects"] += 1

            for _v, record in (entry.get("versions") or {}).items():
                if not isinstance(record, dict):
                    continue
                vtouched = False
                for field in OWNER_FIELDS:
                    if field not in record:
                        record[field] = ""
                        vtouched = True
                # 版本记录里的上传者标识同样清理，但保留姓名快照
                if _is_feishu_id(record.get("owner_id")):
                    record["owner_id"] = ""
                    vtouched = True
                if vtouched:
                    changed["versions"] += 1

        # 三个容器：缺失则建空
        for bucket in (user_directory.USERS_KEY, user_directory.ADMIN_LIST_KEY,
                       project_grants.GRANTS_KEY):
            if not isinstance(meta.get(bucket), dict):
                meta[bucket] = {}
                changed["buckets"] += 1

        # 清理飞书身份档案与对应的管理员条目。
        # 保留容器本身：删掉容器会让下一次读取走「缺失则补上」的兼容路径，
        # 虽然结果一样，但会让 plan() 的前后对比失去意义。
        users = meta[user_directory.USERS_KEY]
        for uid in [k for k in users if _is_feishu_id(k)]:
            del users[uid]
            changed["feishu_users_removed"] += 1
        admins = meta[user_directory.ADMIN_LIST_KEY]
        for uid in [k for k in admins if _is_feishu_id(k)]:
            del admins[uid]
            changed["feishu_admins_removed"] += 1

    after = plan(metadata.load_metadata())
    return {"dry_run": False, "before": before, "after": after,
            "changed": changed, "backup": str(backup)}


def main() -> int:
    dry_run = "--dry-run" in sys.argv
    print("=" * 64)
    print("metadata.json 身份迁移：飞书 → 邮箱"
          + ("（试运行，不写盘）" if dry_run else ""))
    print("=" * 64)
    print(f"目标文件：{config.METADATA_FILE}")

    result = migrate(dry_run=dry_run)
    before = result["before"]
    print("\n迁移前：")
    print(f"  项目条目              {before['projects']}")
    print(f"  待补字段的项目        {before['projects_to_patch']}")
    print(f"  版本记录              {before['versions']}")
    print(f"  待补字段的版本记录    {before['versions_to_patch']}")
    print(f"  飞书 open_id 负责人   {before['feishu_owners']}")
    print(f"  飞书用户档案          {before['feishu_users']}")
    print(f"  飞书管理员条目        {before['feishu_admins']}（共 {before['admins_total']} 名管理员）")
    print(f"  授权容器已存在        {before['has_grants_bucket']}")

    if dry_run:
        print("\n试运行结束，未写入任何内容。")
        return 0

    changed = result["changed"]
    after = result["after"]
    print("\n本次改动：")
    print(f"  补齐字段的项目        {changed['projects']}")
    print(f"  补齐字段的版本记录    {changed['versions']}")
    print(f"  清空的飞书负责人      {changed['feishu_owners_cleared']}")
    print(f"  清理的飞书用户档案    {changed['feishu_users_removed']}")
    print(f"  清理的飞书管理员条目  {changed['feishu_admins_removed']}")
    print(f"  新建容器              {changed['buckets']}")
    print(f"  备份文件              {result['backup']}")
    print("\n迁移后：")
    print(f"  项目条目              {after['projects']}")
    print(f"  仍待补字段            {after['projects_to_patch']}（应为 0）")
    print(f"  残留飞书标识          {after['feishu_owners'] + after['feishu_users'] + after['feishu_admins']}（应为 0）")
    print(f"  管理员数量            {after['admins_total']}")
    print(f"  **待指定负责人的项目  {after['ownerless']}**")

    if after["admins_total"] == 0:
        print("\n" + "!" * 64)
        print("警告：管理员名单为空，当前没有任何人能管理这个系统。")
        print("请立刻执行（二选一）：")
        print("  1) python3 server/grant_admin.py grant-first <你的邮箱>")
        print("  2) 在 .env 配 BOOTSTRAP_SUPER_ADMIN_EMAILS=<你的邮箱> 后用它登录一次")
        print("!" * 64)
    if after["ownerless"]:
        print("\n提示：有项目当前无负责人，普通员工不能编辑它们，")
        print("      并且它们的授权申请会发给管理员。")
        print("      运维登录后可在「未指定负责人」筛选里批量指定。")
    print("=" * 64)

    residual = (after["feishu_owners"] + after["feishu_users"]
                + after["feishu_admins"])
    return 0 if (after["projects_to_patch"] == 0 and residual == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
