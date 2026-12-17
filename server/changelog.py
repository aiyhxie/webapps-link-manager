"""
Changelog management for WebApps Link Manager.

功能说明：
- 维护 changelog.json，作为系统版本号的唯一真相源
- 默认将变更合并到当前待发布版本；只有当前版本标记为已发布后，下一次记录才递增 patch
- add_entry(summary): 合并当前发布周期的更新记录并同步 PRD
- mark_current_released(): 显式结束当前发布周期，不提前创建空版本
- config.VERSION 始终读取 changelog.json 的最新版本，无需手动维护

数据结构中的 release_cycle_open 表示最新版本是否仍处于待发布周期；
旧数据缺少该字段时按“待发布”处理，避免未经确认自动升版。
"""
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List

# Add server directory to path for imports
_server_dir = Path(__file__).parent.resolve()
import sys
sys.path.insert(0, str(_server_dir))

from config import BASE_DIR, CHANGELOG_FILE, DEFAULT_VERSION
from atomic_store import AtomicJSONStore

_EMPTY_CHANGELOG = {
    "last_recorded_version": "",
    "release_cycle_open": True,
    "entries": [],
}
_store = AtomicJSONStore(CHANGELOG_FILE, empty_default=_EMPTY_CHANGELOG)

# Change type classification based on keywords in changelog notes
CHANGE_TYPE_KEYWORDS = {
    "security": ["密码", "安全", "bcrypt", "token", "认证", "权限", "csrf", "xss"],
    "feature": ["新增", "新功能", "支持", "增加", "特性"],
    "fix": ["修复", "bug", "问题", "错误", "fix"],
}


def _classify_change(changelog: str) -> str:
    """Classify change type based on keywords in changelog notes."""
    text = changelog.lower()
    for change_type, keywords in CHANGE_TYPE_KEYWORDS.items():
        if any(kw in text for kw in keywords):
            return change_type
    return "other"


def load_changelog() -> Dict[str, Any]:
    """Load changelog from JSON file (atomic, self-healing on corruption)."""
    return _store.load()


def save_changelog(data: Dict[str, Any]) -> None:
    """Save changelog to JSON file (atomic write with automatic backup)."""
    _store.save(data)


def get_changelog_entries() -> List[Dict[str, Any]]:
    """Get all changelog entries, newest first."""
    data = load_changelog()
    entries = data.get("entries", [])
    # Sort by version descending
    def version_key(e):
        # Parse "1.0.5" -> (1, 0, 5) for proper sorting
        parts = re.findall(r'\d+', e.get("version", ""))
        return tuple(int(p) for p in parts) if parts else (0,)
    return sorted(entries, key=version_key, reverse=True)


def get_latest_version() -> str:
    """Return the latest recorded version, or DEFAULT_VERSION if none."""
    data = load_changelog()
    recorded = data.get("last_recorded_version", "")
    if recorded:
        return recorded
    entries = data.get("entries", [])
    if entries:
        return entries[0].get("version", DEFAULT_VERSION)
    return DEFAULT_VERSION


def _bump_patch(version: str) -> str:
    """
    Increment the patch (last) component of a dotted version string.
    e.g. "1.0.6" -> "1.0.7". Falls back gracefully on malformed input.
    """
    parts = re.findall(r'\d+', version)
    if not parts:
        return DEFAULT_VERSION
    nums = [int(p) for p in parts]
    # Ensure at least major.minor.patch
    while len(nums) < 3:
        nums.append(0)
    nums[-1] += 1
    return ".".join(str(n) for n in nums)


def record_version(version: str, changelog_notes: str, change_type: str = None) -> bool:
    """
    Record a specific version in changelog.json.
    Returns True if a new entry was added, False if version already recorded.
    """
    with _store.transaction() as data:
        data.setdefault("entries", [])
        if data.get("last_recorded_version") == version:
            return False

        entry = {
            "version": version,
            "date": datetime.now().isoformat(),
            "changelog": changelog_notes,
            "type": change_type or _classify_change(changelog_notes),
        }

        data["entries"].insert(0, entry)  # Prepend (newest first)
        data["last_recorded_version"] = version
        data["release_cycle_open"] = True
        return True


def _merge_summary(existing: str, summary: str) -> str:
    """Append a concise note once while keeping a single version entry."""
    existing = (existing or "").strip().rstrip("；。")
    summary = (summary or "").strip().strip("；")
    if not existing:
        return summary
    if not summary or summary in existing:
        return existing
    return f"{existing}；{summary}"


def add_entry(
    summary: str,
    change_type: str = None,
    *,
    replace_current: bool = False,
) -> Optional[str]:
    """
    Merge a change into the current unreleased version.

    If the latest version was explicitly marked as released, the first change
    after that release opens exactly one new patch version. Further changes are
    merged into that same version until mark_current_released() is called.
    Missing release_cycle_open in legacy data is treated as True so upgrades do
    not create a version bump without an explicit production release.

    replace_current is intended for occasionally consolidating an overly long
    pending description; callers must preserve all still-relevant changes.
    Returns the pending version string, or None if summary is empty.
    """
    summary = (summary or "").strip()
    if not summary:
        return None

    with _store.transaction() as data:
        entries = data.setdefault("entries", [])
        cycle_open = data.get("release_cycle_open", True) is not False
        current = data.get("last_recorded_version") or (
            entries[0].get("version", DEFAULT_VERSION) if entries else DEFAULT_VERSION
        )
        now = datetime.now().isoformat()

        current_entry = next(
            (entry for entry in entries if entry.get("version") == current),
            None,
        )
        if cycle_open and current_entry is not None:
            merged_summary = (
                summary
                if replace_current
                else _merge_summary(current_entry.get("changelog", ""), summary)
            )
            current_entry.update({
                "date": now,
                "changelog": merged_summary,
                "type": change_type or _classify_change(merged_summary),
            })
            pending_version = current
        else:
            pending_version = current if not entries else _bump_patch(current)
            entries.insert(0, {
                "version": pending_version,
                "date": now,
                "changelog": summary,
                "type": change_type or _classify_change(summary),
            })

        data["last_recorded_version"] = pending_version
        data["release_cycle_open"] = True

    sync_prd_changelog()
    return pending_version


def mark_current_released() -> Optional[str]:
    """Mark the latest version as production-released without creating a new one."""
    released_version: Optional[str] = None
    with _store.transaction() as data:
        entries = data.setdefault("entries", [])
        current = data.get("last_recorded_version") or (
            entries[0].get("version", "") if entries else ""
        )
        if not current:
            return None

        released_at = datetime.now().isoformat()
        data["release_cycle_open"] = False
        data["last_released_version"] = current
        for entry in entries:
            if entry.get("version") == current:
                entry["releasedAt"] = released_at
                break
        released_version = current

    # 只有显式 --release 会走到这里。通知写入失败不能改变版本已经发布的事实；
    # dedupeKey 也保证重复执行 --release 不会重复骚扰用户。
    try:
        import notifications
        notified = notifications.notify_system_release(released_version)
        if notified < 0:
            print("Warning: Release was recorded, but notification broadcast failed; retry is safe")
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: Failed to broadcast release notification: {exc}")
    return released_version


def sync_prd_changelog() -> bool:
    """
    Sync changelog entries to PRD.md under ## 6. 版本信息 chapter.
    Returns True if PRD was updated.
    """
    prd_path = BASE_DIR / "PRD.md"
    if not prd_path.exists():
        return False

    entries = get_changelog_entries()
    if not entries:
        return False

    # Build the new section content
    lines = [
        "### 6.1 版本更新记录\n",
        "| 版本 | 日期 | 类型 | 变更说明 |",
        "|------|------|------|---------|",
    ]
    for e in entries:
        version = e.get("version", "")
        date = e.get("date", "")[:10]  # YYYY-MM-DD
        change_type = e.get("type", "other")
        changelog_text = e.get("changelog", "")
        # Escape pipes in changelog text
        changelog_text = changelog_text.replace("|", "\\|")
        lines.append(f"| {version} | {date} | {change_type} | {changelog_text} |")

    new_section = "\n".join(lines) + "\n"

    try:
        content = prd_path.read_text(encoding="utf-8")

        # Check if section already exists
        section_start_pattern = r'### 6\.1 版本更新记录'
        if re.search(section_start_pattern, content):
            # Replace existing section - find the next ## (not ###) heading
            start_match = re.search(section_start_pattern, content)
            rest = content[start_match.end():]
            # Only match top-level ## headings, not ### sub-headings
            next_section_match = re.search(r'\n## [A-Za-z一-鿿]', rest)
            if next_section_match:
                end_pos = start_match.end() + next_section_match.start()
            else:
                end_pos = len(content)
            new_content = content[:start_match.start()] + new_section + content[end_pos:]
        else:
            # Insert new section before ## 7. 附录 (or at end of doc)
            sec7_match = re.search(r'\n## 7\.', content)
            if sec7_match:
                new_content = content[:sec7_match.start()] + "\n" + new_section + content[sec7_match.start():]
            else:
                new_content = content.rstrip() + "\n\n" + new_section

        prd_path.write_text(new_content, encoding="utf-8")
        return True
    except Exception as e:
        print(f"Warning: Failed to sync PRD.md: {e}")
        return False


def main():
    """
    CLI for pending-version updates and explicit production releases.

    Usage:
        python3 changelog.py "简要变更摘要" [change_type]
        python3 changelog.py --replace "当前版本累计简述" [change_type]
        python3 changelog.py --release

    The default command merges into the current pending version. --replace
    consolidates its description. --release closes the cycle; only the first
    subsequent change opens the next patch version.
    """
    args = sys.argv[1:]
    if args == ["--release"]:
        released_version = mark_current_released()
        if released_version:
            print(f"已标记生产发布 {released_version}；下一次变更将开启新版本")
            return
        print("未标记发布（当前没有版本记录）")
        sys.exit(1)

    replace_current = False
    if args and args[0] == "--replace":
        replace_current = True
        args = args[1:]

    if not args or not args[0].strip() or len(args) > 2:
        print("用法: python3 changelog.py [--replace] \"变更摘要\" [类型]")
        print("      python3 changelog.py --release")
        print("  类型可选: security | feature | fix | other（省略则自动判断）")
        sys.exit(1)

    summary = args[0]
    change_type = args[1] if len(args) > 1 else None
    pending_version = add_entry(
        summary,
        change_type,
        replace_current=replace_current,
    )
    if pending_version:
        action = "已整合" if replace_current else "已合并"
        print(f"{action}到待发布版本 {pending_version}: {summary}")
    else:
        print("未记录（摘要为空）")
        sys.exit(1)


if __name__ == "__main__":
    main()
