#!/usr/bin/env python3
"""
SMTP 连通性与限额实测脚本。

这是本方案里唯一无法用自动化测试替代的环节：163 免费邮箱的程序化发信能力
与真实日限额都没有公开文档，只能实测。**它会发出真实邮件**，因此刻意放在
pytest 收集范围之外（文件名不以 test_ 开头，也不在 server/tests/ 下）。

用法：
    python3 server/check_smtp.py --check-only
    python3 server/check_smtp.py xieyonghua@tojoy.com
    python3 server/check_smtp.py xieyonghua@tojoy.com --count 5 --interval 3

    --check-only   只连接并认证，不发信
    --count N      连发 N 封，用于摸清限额（默认 1）
    --interval S   两封之间的间隔秒数（默认 2）
    --kind         code | approval | decision，选择要发的模板（默认 code）

输出里的验证码是**本次临时生成的样例值**，不写入任何存储，也不能用于登录。
"""
import argparse
import secrets
import sys
import time
from pathlib import Path

_server_dir = Path(__file__).parent.resolve()
if str(_server_dir) not in sys.path:
    sys.path.insert(0, str(_server_dir))

import config
import mail_templates
import mailer


def _mask(email: str) -> str:
    """收件地址在终端输出里做一次遮盖，避免截图外泄。"""
    local, _, domain = email.partition("@")
    if len(local) <= 2:
        shown = local[:1] + "*"
    else:
        shown = local[:2] + "*" * (len(local) - 2)
    return f"{shown}@{domain}"


def _build(kind: str) -> dict:
    if kind == "approval":
        return mail_templates.approval_email(
            applicant_name="测试申请人",
            applicant_dept="外部协作方",
            applicant_email="tester@example.com",
            project_title="连通性测试项目",
            requested_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            confirm_url=f"{config.ADMIN_ORIGIN or 'http://localhost'}"
                        f"/grants/approve?t=SAMPLE_TOKEN_NOT_VALID",
        )
    if kind == "decision":
        return mail_templates.decision_email(
            project_title="连通性测试项目",
            approved=True,
            approver_name="测试审批人",
        )
    code = f"{secrets.randbelow(1000000):06d}"
    built = mail_templates.code_email(code, config.EMAIL_CODE_TTL // 60)
    built["_sample_code"] = code
    return built


def main() -> int:
    parser = argparse.ArgumentParser(description="SMTP 连通性与限额实测")
    parser.add_argument("to", nargs="?", help="收件邮箱地址")
    parser.add_argument("--check-only", action="store_true", help="只连接认证，不发信")
    parser.add_argument("--count", type=int, default=1, help="连发封数")
    parser.add_argument("--interval", type=float, default=2.0, help="间隔秒数")
    parser.add_argument("--kind", default="code",
                        choices=("code", "approval", "decision"), help="邮件模板")
    parser.add_argument("--account", type=int, default=0,
                        help="用第几个账号发（1=主用，2=备用1…）。默认按可用性自动选，"
                             "指定后强制使用该账号，用于单独验证备用账号的送达")
    args = parser.parse_args()

    print("── SMTP 配置 ──")
    print(f"  发件人姓名: {config.SMTP_FROM_NAME}")
    print(f"  超时      : {config.SMTP_TIMEOUT}s")
    print(f"  全站日限额: {config.SMTP_DAILY_LIMIT} 封")
    print(f"  单账号日限: {config.SMTP_ACCOUNT_DAILY_LIMIT} 封")
    print(f"  故障停用  : {config.SMTP_ACCOUNT_COOLDOWN} 秒")
    print(f"  发件账号  : {len(config.SMTP_ACCOUNTS)} 个（顺序即优先级）")
    for i, acc in enumerate(config.SMTP_ACCOUNTS, 1):
        role = "主用" if i == 1 else f"备用{i - 1}"
        print(f"    [{role}] {_mask(acc['user'])} @ {acc['host']}:{acc['port']}"
              f"  授权码{'已设置' if acc['password'] else '未设置'}")
    print()

    if not mailer.is_configured():
        print("✗ SMTP 配置不完整，请检查 .env 中的 SMTP_HOST / SMTP_USER / SMTP_PASSWORD")
        return 1

    # 今日用量与停用状态：排查「为什么发信走了备用账号」时第一眼要看的东西
    try:
        from auth import session_store
        state = session_store.account_states()
        print("── 今日用量 ──")
        print(f"  日期 {state['day']}  全站合计 {state['total']} 封")
        for acc in config.SMTP_ACCOUNTS:
            user = acc["user"]
            used = state["per_account"].get(user, 0)
            bench = state["account_state"].get(user)
            status = "可用"
            if bench:
                scope = bench.get("scope")
                status = ("停用至今日结束" if scope == "today"
                          else f"停用中（至 {bench.get('until')}）")
                if bench.get("reason"):
                    status += f" 原因：{str(bench['reason'])[:60]}"
            elif used >= config.SMTP_ACCOUNT_DAILY_LIMIT:
                status = "已达单账号上限"
            print(f"  {_mask(user):<24} {used:>4} 封  {status}")
        print()
    except Exception as e:
        print(f"  （读取用量失败：{type(e).__name__}，不影响后续检查）\n")

    print("── 逐账号连接与认证 ──")
    all_ok = True
    for i, acc in enumerate(config.SMTP_ACCOUNTS, 1):
        role = "主用" if i == 1 else f"备用{i - 1}"
        started = time.monotonic()
        ok, message = mailer.check_connection(acc)
        all_ok = all_ok and ok
        print(f"  {'✓' if ok else '✗'} [{role}] {_mask(acc['user'])}  "
              f"{message}（{time.monotonic() - started:.2f}s）")
    print()
    if not all_ok:
        print("  有账号认证失败。该账号会被自动跳过，但备用容量随之减少，请尽快处理。")
    if args.check_only:
        return 0 if all_ok else 1
    if not all_ok and not config.SMTP_ACCOUNTS:
        return 1

    if not args.to:
        print("✗ 未指定收件地址。加上收件邮箱，或用 --check-only 只做认证检查。")
        return 1

    chosen = None
    if args.account:
        if not 1 <= args.account <= len(config.SMTP_ACCOUNTS):
            print(f"✗ --account 超出范围，当前共 {len(config.SMTP_ACCOUNTS)} 个账号")
            return 1
        chosen = config.SMTP_ACCOUNTS[args.account - 1]
        role = "主用" if args.account == 1 else f"备用{args.account - 1}"
        print(f"── 发信测试（{args.kind} × {args.count}，强制用 [{role}] "
              f"{_mask(chosen['user'])}）──")
    else:
        print(f"── 发信测试（{args.kind} × {args.count}，主账号）──")

    succeeded, failed = 0, 0
    for index in range(1, args.count + 1):
        built = _build(args.kind)
        sample = built.get("_sample_code")
        label = f"  [{index}/{args.count}] → {_mask(args.to)}"
        if sample:
            label += f"  样例验证码={sample}"
        try:
            elapsed = mailer.send(args.to, built["subject"],
                                  built["text"], built["html"], account=chosen)
            print(f"{label}  ✓ {elapsed:.2f}s")
            succeeded += 1
        except mailer.MailError as e:
            print(f"{label}  ✗ 环节={e.stage} 详情={e.detail}")
            failed += 1
            # 限额类拒绝会持续存在，继续发只是浪费额度
            if e.stage in (mailer.STAGE_AUTH, mailer.STAGE_CONFIG):
                print("  认证类失败不会自行恢复，停止后续发送。")
                break
        if index < args.count:
            time.sleep(args.interval)

    print()
    print(f"── 结果：成功 {succeeded} 封，失败 {failed} 封 ──")
    if failed:
        print("  若失败信息里出现频率/限额相关的拒绝码，把观测到的数值回填到")
        print("  .env 的 SMTP_DAILY_LIMIT，并在 spec 的 Open Risks 里记录。")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
