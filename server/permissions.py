"""
权限判定。

canManage 取代原来的 can_delete：判定依据从「请求来源 IP」换成「登录身份」，
IP 不再参与任何权限计算 —— uploader_ip 在这个模块里根本不出现，从结构上
保证它不可能被误用。

判定式（Property 2）：
    can_manage(p, a) == a.stage == "active" and (
        a.is_admin or (p.owner_id != "" and p.owner_id == a.user_id))

两条推论：
- owner_id 为空的项目对任意非管理员恒为假。这与改造前「uploader_ip 为空则任何
  人可编辑」的旧语义**相反**，是有意的收紧 —— 44 个存量项目在超管指定负责人
  之前，普通员工不能编辑它们。
- `profile_pending`（邮箱已验证但还没填姓名部门）阶段的会话对任何项目恒为假。
  这一层放在 can_manage 里而不是只靠路由白名单，是因为白名单漏一个路由就是
  一个洞，而判定式是所有管理操作的唯一入口。

内容访问权限（has_access）不在本模块 —— 它需要读授权表，放在
server/project_grants.py。本模块只做不需要额外查询的判定。
"""
from dataclasses import dataclass
from typing import Any, Dict, Optional

SOURCE_EMAIL = "email"
SOURCE_EMERGENCY = "emergency"

# 飞书时期的来源标识。不再产生，但盘上的老会话记录里可能还有，保留常量
# 使读取路径不会因为一个未知取值而炸掉。
SOURCE_FEISHU_LEGACY = "feishu"

STAGE_ACTIVE = "active"
STAGE_PROFILE_PENDING = "profile_pending"


@dataclass(frozen=True)
class Actor:
    """
    当前操作者。frozen 是刻意的：请求处理过程中身份不应被改写。

    `stage` 参与权限判定，因此它必须是身份的一部分而不是外部的一个旗标 ——
    放在别处就会出现「拿到 Actor 却忘了查阶段」的调用点。
    """
    user_id: str
    name: str
    email: str = ""
    department: str = ""
    account_kind: str = ""
    stage: str = STAGE_ACTIVE
    is_admin: bool = False
    is_super: bool = False
    source: str = SOURCE_EMAIL

    @property
    def display(self) -> str:
        return self.name or self.email or self.user_id

    @property
    def is_active(self) -> bool:
        """资料已完善、可以正常使用系统。"""
        return self.stage == STAGE_ACTIVE

    def to_public(self) -> Dict[str, Any]:
        """给前端的表示，不含任何内部字段。"""
        return {
            "userId": self.user_id,
            "name": self.display,
            "email": self.email,
            "department": self.department,
            "accountKind": self.account_kind,
            "stage": self.stage,
            "isAdmin": self.is_admin,
            "isSuperAdmin": self.is_super,
            "source": self.source,
        }


def owner_of(project_meta: Optional[Dict[str, Any]]) -> str:
    """取项目负责人标识；缺失或空字符串统一视为「无负责人」。"""
    if not isinstance(project_meta, dict):
        return ""
    value = project_meta.get("owner_id")
    return value.strip() if isinstance(value, str) else ""


def can_manage(project_meta: Optional[Dict[str, Any]],
               actor: Optional[Actor]) -> bool:
    """
    是否可管理该项目（编辑信息、设密码、上传新版本、恢复版本、删版本、删项目）。

    未认证一律为假；`profile_pending` 阶段一律为假；管理员（超管与普通管理员
    一视同仁）恒为真；其余情况要求项目有负责人且负责人就是当前操作者。
    """
    if actor is None or not actor.user_id:
        return False
    if not actor.is_active:
        return False
    if actor.is_admin:
        return True
    owner_id = owner_of(project_meta)
    if not owner_id:
        return False
    return owner_id == actor.user_id


def can_assign_owner(actor: Optional[Actor]) -> bool:
    """指定项目负责人：任一资料已完善的管理员。"""
    return bool(actor and actor.is_active and actor.is_admin)


def can_manage_admins(actor: Optional[Actor]) -> bool:
    """维护管理员名单：仅运维（超级管理员）。"""
    return bool(actor and actor.is_active and actor.is_super)


def can_manage_accounts(actor: Optional[Actor]) -> bool:
    """账号与系统设置管理：任一资料已完善的管理员。"""
    return bool(actor and actor.is_active and actor.is_admin)


def can_manage_grants(actor: Optional[Actor],
                      project_meta: Optional[Dict[str, Any]] = None) -> bool:
    """
    维护项目访问授权。

    任一管理员可管理全部项目的授权；项目负责人只能管自己负责的项目（需求 8.8）。
    不传 project_meta 时表示「全局视角」，此时只有管理员为真。
    """
    if actor is None or not actor.user_id or not actor.is_active:
        return False
    if actor.is_admin:
        return True
    if project_meta is None:
        return False
    owner_id = owner_of(project_meta)
    return bool(owner_id) and owner_id == actor.user_id
