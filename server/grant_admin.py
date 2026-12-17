#!/usr/bin/env python3
"""
管理员名单命令行工具（按邮箱操作）。

用途：解决「谁来任命第一个超级管理员」这个鸡生蛋问题，以及在界面进不去时
从服务器本机直接维护名单。

为什么必须有它：`BOOTSTRAP_SUPER_ADMIN_EMAILS` 白名单只在管理员名单为空时于
登录成功后生效，一旦名单非空就完全忽略。如果名单被清空（比如身份迁移清掉了
飞书残留）而白名单又没配，系统会进入「没人能管理」的死锁 —— 1.0.25 修的正是
这个问题。本工具是不依赖任何配置、也不依赖能否登录的确定性路径。

用法：
    python3 server/grant_admin.py list                       # 列出档案与名单
    python3 server/grant_admin.py grant <邮箱>               # 授予普通管理员
    python3 server/grant_admin.py grant <邮箱> --super       # 授予超级管理员
    python3 server/grant_admin.py revoke <邮箱>              # 移除管理员
    python3 server/grant_admin.py grant-first [<邮箱>]       # 任命首个超管

参数是**邮箱地址**，内部转成 user_id（`u` + sha256 前 31 位）。
所有操作都会写审计日志，actor 记为 cli:<系统用户名>。

一个限制：目标必须**已经登录过一次**。没有任何通讯录数据源，账号是在首次登录
时由「收到发往该地址的验证码」建立的，给一个从未登录的邮箱授权没有落点。
grant-first 允许在档案为空时预先登记 —— 那是死锁恢复场景，见该子命令的说明。
"""
import argparse
import getpass
import sys
from pathlib import Path

_server_dir = Path(__file__).parent.resolve()
sys.path.insert(0, str(_server_dir))

import audit
import metadata
import user_directory as ud
from auth.email_code import is_valid_email, normalize_email, user_id_for


def _audit(action: str, target: str, detail: str) -> None:
    operator = f"cli:{getpass.getuser()}"
    audit.log("management", action, ip="127.0.0.1", target=target, detail=detail,
              actor_id=operator, actor_name=operator)


def _resolve(email: str):
    """邮箱 → (规范化邮箱, user_id)；格式非法则返回 (None, None)。"""
    normalized = normalize_email(email)
    if not is_valid_email(normalized):
        print(f"[失败] 邮箱格式不正确：{email}")
        return None, None
    return normalized, user_id_for(normalized)


def cmd_list() -> int:
    users = ud.list_users()
    admins = {a["userId"]: a for a in ud.list_admins()}

    print("=" * 78)
    print("用户档案（登录过本系统的人，是指定负责人/加管理员的候选池）")
    print("=" * 78)
    if not users:
        print("  （空）还没有人登录过。让同事先用邮箱验证码登录一次。")
    for u in users:
        role = ""
        if u["userId"] in admins:
            role = ("  [超级管理员]" if admins[u["userId"]]["level"] == "super"
                    else "  [普通管理员]")
        disabled = "  (已停用)" if u.get("disabled") else ""
        print(f"  {u['name']:<12} {u['email']:<30} {u['userId']}{role}{disabled}")

    print()
    print("=" * 78)
    print("管理员名单")
    print("=" * 78)
    if not admins:
        print("  （空）当前没有任何管理员 —— 谁都无法维护名单、指定负责人或管理授权。")
        print("        用 `grant-first <邮箱>` 任命第一个超管。")
    for a in admins.values():
        level = "超级管理员" if a["level"] == "super" else "普通管理员"
        print(f"  {a['name']:<12} {a.get('email', ''):<30} {level}")

    meta = metadata.load_metadata()
    projects = {k: v for k, v in meta.items() if k.startswith("file:")}
    ownerless = [k for k, v in projects.items()
                 if not (v.get("owner_id") or "").strip()]
    print()
    print(f"项目共 {len(projects)} 个，其中 {len(ownerless)} 个待指定负责人")
    return 0


def cmd_grant(email: str, as_super: bool) -> int:
    normalized, user_id = _resolve(email)
    if not user_id:
        return 1

    if not ud.user_exists(user_id):
        print(f"[失败] {normalized} 不在用户档案里。")
        print("       没有通讯录数据源，只能从登录过的人里选。")
        print("       让对方先用邮箱验证码登录一次，再执行本命令。")
        print("       用 `list` 子命令可以看到当前候选池。")
        print(f"       如果这是死锁恢复场景（名单为空），用："
              f"\n         python3 server/grant_admin.py grant-first {normalized}")
        return 1

    record = ud.get_user(user_id)
    name = record.get("name") or normalized
    level = ud.LEVEL_SUPER if as_super else ud.LEVEL_NORMAL
    level_label = "超级管理员" if as_super else "普通管理员"

    existing = ud.get_admin(user_id)
    if existing:
        if existing.get("level") == level:
            print(f"[跳过] {name}（{normalized}）已经是{level_label}")
            return 0
        with metadata._store.transaction() as meta:
            meta[ud.ADMIN_LIST_KEY][user_id]["level"] = level
            meta[ud.ADMIN_LIST_KEY][user_id]["email"] = normalized
        _audit("变更管理员级别", normalized,
               f"{existing.get('level')} -> {level}（命令行）")
        print(f"[成功] {name} 的级别已改为{level_label}")
        return 0

    if as_super:
        # bootstrap_super_admin 只在名单为空时生效，这里要支持追加超管
        with metadata._store.transaction() as meta:
            admins = meta.setdefault(ud.ADMIN_LIST_KEY, {})
            if not isinstance(admins, dict):
                admins = meta[ud.ADMIN_LIST_KEY] = {}
            admins[user_id] = {
                "name": name[:ud.NAME_MAX],
                "email": normalized,
                "level": ud.LEVEL_SUPER,
                "created_at": ud._now_iso(),
            }
        ok, message = True, "已添加超级管理员"
    else:
        ok, message = ud.add_admin(user_id)

    if not ok:
        print(f"[失败] {message}")
        return 1
    _audit("添加管理员", normalized, f"{level_label}（命令行）")
    print(f"[成功] {name}（{normalized}）已成为{level_label}")
    return 0


def cmd_revoke(email: str) -> int:
    normalized, user_id = _resolve(email)
    if not user_id:
        return 1
    record = ud.get_admin(user_id)
    if not record:
        print(f"[失败] {normalized} 不在管理员名单里")
        return 1
    name = record.get("name") or normalized
    # 命令行场景没有「当前操作者」，用一个不可能相等的占位值绕过自我移除守卫，
    # 但仍然保留「不得把超管清零」这条守卫 —— 那条守卫存在的意义就是防止
    # 把系统锁死，命令行同样不该有这个权力。
    ok, message, _status = ud.remove_admin(user_id, operator_id="__cli__")
    if not ok:
        print(f"[失败] {message}")
        return 1
    _audit("删除管理员", normalized, "命令行")
    print(f"[成功] 已移除 {name} 的管理员身份")
    return 0


def cmd_grant_first(email: str = "") -> int:
    """
    任命首个超管。这是死锁恢复入口，因此比 grant 宽松一处：
    **允许目标尚未登录过**，此时先在档案里登记一条最小记录。

    为什么必须允许：身份迁移之后名单为空、档案也为空，而「先登录一次」本身
    在某些配置下会失败（比如 SMTP 还没配好）。要求先登录等于把恢复路径也堵上了。
    这样登记的账号有效期按邮箱域名正常计算，登录后会补全姓名与部门。
    """
    if ud.admin_count() > 0:
        print("[跳过] 管理员名单已非空，无需 bootstrap。用 grant 子命令按需增删。")
        return cmd_list()

    if email:
        normalized, user_id = _resolve(email)
        if not user_id:
            return 1
        if not ud.user_exists(user_id):
            # 预先登记一条最小档案。姓名留空，登录后走资料完善流程补齐。
            import accounts
            accounts.ensure_on_login(normalized)
            print(f"[提示] {normalized} 尚未登录过，已为其预先建立账号。")
            print("       首次登录时需要填写姓名与部门。")
        return cmd_grant(normalized, as_super=True)

    users = ud.list_users()
    if len(users) == 0:
        print("[失败] 还没有人登录过，且未指定邮箱。请显式给出邮箱：")
        print("         python3 server/grant_admin.py grant-first <你的邮箱>")
        return 1
    if len(users) > 1:
        print("[失败] 用户档案里有多个人，请显式指定要任命谁：")
        for u in users:
            print(f"         python3 server/grant_admin.py grant-first {u['email']}"
                  f"    # {u['name']}")
        return 1
    return cmd_grant(users[0]["email"] or users[0]["userId"], as_super=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="管理员名单命令行工具（按邮箱操作，不依赖能否登录）")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("list", help="列出用户档案与管理员名单")

    p_grant = sub.add_parser("grant", help="授予管理员")
    p_grant.add_argument("email")
    p_grant.add_argument("--super", action="store_true", dest="as_super",
                         help="授予超级管理员（默认为普通管理员）")

    p_revoke = sub.add_parser("revoke", help="移除管理员")
    p_revoke.add_argument("email")

    p_first = sub.add_parser("grant-first", help="任命首个超管（死锁恢复入口）")
    p_first.add_argument("email", nargs="?", default="",
                         help="留空则自动选择唯一已登录用户")

    args = parser.parse_args()
    if args.cmd == "list" or args.cmd is None:
        return cmd_list()
    if args.cmd == "grant":
        return cmd_grant(args.email, args.as_super)
    if args.cmd == "revoke":
        return cmd_revoke(args.email)
    if args.cmd == "grant-first":
        return cmd_grant_first(args.email)
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
