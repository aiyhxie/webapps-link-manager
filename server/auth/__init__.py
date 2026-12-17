"""
认证子包（邮箱验证码登录）。

模块划分：
- signing.py       签名凭证的签发与校验（HMAC-SHA256，标准库实现）
- session_store.py 会话、验证码、发信配额、审批令牌、跳转凭证的持久化
- email_code.py    邮箱规范化、user_id 派生、验证码签发与校验
- identity.py      身份解析中间件（含 WSGI 层剥离 X-Auth-* 头）
- errors.py        统一错误页
- routes.py        认证路由 Blueprint
- emergency.py     应急管理员通道（绑定回环地址的独立端口）

飞书客户端 feishu.py 已随身份提供方切换删除。邮件发送在上一层的
server/mailer.py，账号生命周期在 server/accounts.py —— 它们被认证之外的
路径（授权审批、账号管理）同样使用，放在本包里会造成反向依赖。

本包不引入任何第三方依赖，项目运行依赖保持 flask + bcrypt 两项。
"""
