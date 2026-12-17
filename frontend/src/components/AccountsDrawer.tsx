/**
 * 账号管理抽屉（仅管理员可见）。
 *
 * 列表顺序完全由服务端决定：按最后活跃时间降序，历史账号会回退到最后验证码
 * 登录时间；搜索只做筛选，不会破坏这个默认顺序。账号有效期、上传规则与 SMTP
 * 维护统一移至“设置中心”，本抽屉仅保留人员查询、资料编辑和停用/启用处置。
 */
import { useEffect, useState } from 'react';
import {
  Table, Tag, Button, Space, Typography, message,
  Form, Input, Tooltip, Input as AntInput, theme,
} from 'antd';
import { useMobile } from '../hooks/useMobile';
import ResponsiveDrawer from './ResponsiveDrawer';
import ResponsivePopconfirm from './ResponsivePopconfirm';
import UserProfileDrawer from './UserProfileDrawer';
import {
  ReloadOutlined, StopOutlined, CheckCircleOutlined, EditOutlined,
  ClockCircleOutlined, SearchOutlined, UserOutlined,
} from '@ant-design/icons';
import { api } from '../api';
import { formatDay, formatRelativeTime, formatExact } from '../utils/datetime';
import type { AccountEntry } from '../types';

const { Text } = Typography;

interface Props {
  open: boolean;
  onClose: () => void;
  currentUserId: string;
  refreshKey?: number;
}

// 日期格式统一到 utils/datetime，不再各处自己实现一份

export default function AccountsDrawer({
  open, onClose, currentUserId, refreshKey = 0,
}: Props) {
  const { token } = theme.useToken();
  const isMobile = useMobile();
  const [rows, setRows] = useState<AccountEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [keyword, setKeyword] = useState('');
  const [editing, setEditing] = useState<AccountEntry | null>(null);
  const [profileAccount, setProfileAccount] = useState<AccountEntry | null>(null);
  const [form] = Form.useForm();

  const load = async () => {
    setLoading(true);
    const accountsRes = await api.getAccounts();
    setLoading(false);
    if (accountsRes.success && accountsRes.data) setRows(accountsRes.data);
    else message.error(accountsRes.message || '加载账号列表失败');
  };

  useEffect(() => {
    if (open) void load();
  }, [open, refreshKey]);

  const closeDrawer = () => {
    setEditing(null);
    onClose();
  };

  const act = async (fn: () => Promise<{ success: boolean; message?: string }>) => {
    const res = await fn();
    if (res.success) {
      message.success(res.message || '操作成功');
      load();
    } else {
      message.error(res.message || '操作失败');
    }
  };

  const openEdit = (row: AccountEntry) => {
    setEditing(row);
    form.setFieldsValue({ name: row.name, department: row.department });
  };

  const submitEdit = async () => {
    const values = await form.validateFields();
    if (!editing) return;
    const res = await api.updateAccount(editing.userId, values);
    if (res.success) {
      message.success('已保存');
      setEditing(null);
      load();
    } else {
      message.error(res.message || '保存失败');
    }
  };

  const kw = keyword.trim().toLowerCase();
  const filtered = kw
    ? rows.filter(r =>
        r.email.toLowerCase().includes(kw)
        || r.name.toLowerCase().includes(kw)
        || r.department.toLowerCase().includes(kw))
    : rows;

  const columns = [
    {
      title: '姓名 / 邮箱',
      key: 'who',
      width: 240,
      render: (_: unknown, r: AccountEntry) => (
        <Space direction="vertical" size={0} style={{ width: '100%', minWidth: 0 }}>
          <Space size={6} wrap>
            <Text strong={!!r.name} style={{ wordBreak: 'break-word', whiteSpace: 'normal' }}>
              {r.name || <Text type="secondary">未填写姓名</Text>}
            </Text>
            {r.isAdmin && (
              <Tag color={r.adminLevel === 'super' ? 'red' : 'blue'}>
                {r.adminLevel === 'super' ? '运维' : '管理员'}
              </Tag>
            )}
          </Space>
          <Text
            type="secondary"
            style={{ fontSize: 12, wordBreak: 'break-all', whiteSpace: 'normal' }}
          >
            {r.email}
          </Text>
        </Space>
      ),
    },
    {
      title: '部门',
      dataIndex: 'department',
      width: 120,
      render: (v: string) => v || <Text type="secondary">—</Text>,
    },
    {
      title: '类型',
      dataIndex: 'accountKind',
      width: 90,
      render: (v: string) => (
        <Tag color={v === 'internal' ? 'green' : 'orange'}>
          {v === 'internal' ? '内部' : '外部'}
        </Tag>
      ),
    },
    {
      title: '有效期',
      key: 'expiry',
      width: 150,
      render: (_: unknown, r: AccountEntry) => {
        if (r.disabled) {
          return (
            <Tooltip title="已停用：连验证码都收不到，只有管理员能解除">
              <Tag icon={<StopOutlined />} color="default">已停用</Tag>
            </Tooltip>
          );
        }
        if (!r.usable) {
          // 「已过期」不是封禁：本人重新验证一次邮箱就恢复，不需要管理员动手。
          // 这句提示是为了避免管理员以为自己得做点什么。
          return (
            <Tooltip title="闲置超期，登录状态已失效。本人重新用邮箱验证码登录即可恢复，无需管理员操作">
              <Tag color="orange">已过期（可自助恢复）</Tag>
            </Tooltip>
          );
        }
        const urgent = r.daysRemaining <= 3;
        return (
          <Tooltip title={`${formatDay(r.accountExpiresAt)} 0 点失效`}>
            <Space size={4} style={{ whiteSpace: 'nowrap' }}>
              {urgent && <ClockCircleOutlined style={{ color: token.colorWarning }} />}
              <Text style={urgent ? { color: token.colorWarning, fontWeight: 500 } : undefined}>
                剩余 {r.daysRemaining} 天
              </Text>
              <Text type="secondary" style={{ fontSize: 12 }}>
                {formatDay(r.accountExpiresAt)}
              </Text>
            </Space>
          </Tooltip>
        );
      },
    },
    {
      // 显示「最后活跃」而不是「最后登录」：会话有 7 天滑动窗口，天天在用的人
      // 也可能很久不再输一次验证码，按登录时间看会误判成「这人不用了」。
      title: '最后活跃',
      key: 'lastActive',
      width: 130,
      render: (_: unknown, r: AccountEntry) => {
        const v = r.lastActiveAt || r.lastLoginAt;
        return (
          <Tooltip
            placement="topLeft"
            title={
              <>
                <div>最后活跃：{formatExact(v) || '从未访问'}</div>
                <div>最后验证码登录：{formatExact(r.lastLoginAt) || '从未登录'}</div>
              </>
            }
          >
            <Text type="secondary" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>
              {formatRelativeTime(v) || '从未访问'}
            </Text>
          </Tooltip>
        );
      },
    },
    {
      // 没有「延期」按钮：到期账号本人重新登录即恢复。这里只保留改资料与
      // 停用/启用 —— 后者才是管理员真正需要的处置手段。
      title: '操作',
      key: 'ops',
      width: 220,
      fixed: 'right' as const,
      render: (_: unknown, r: AccountEntry) => {
        const isSelf = r.userId === currentUserId;
        return (
          <Space size={4} wrap={isMobile}>
            <Button size={isMobile ? 'middle' : 'small'} icon={<UserOutlined />}
              onClick={() => setProfileAccount(r)}>
              详情
            </Button>
            <Button size={isMobile ? 'middle' : 'small'} icon={<EditOutlined />} onClick={() => openEdit(r)}>
              编辑
            </Button>
            {r.disabled ? (
              <Button size={isMobile ? 'middle' : 'small'} type="link" icon={<CheckCircleOutlined />}
                onClick={() => act(() => api.enableAccount(r.userId))}>
                启用
              </Button>
            ) : (
              <ResponsivePopconfirm
                title="停用该账号？"
                description="停用后对方立即无法登录、也收不到验证码，现有会话在下一次请求时失效。这是唯一无法自助绕过的处置。"
                onConfirm={() => act(() => api.disableAccount(r.userId))}
                disabled={isSelf}
              >
                <Tooltip title={isSelf ? '不能停用自己' : ''}>
                  <Button size={isMobile ? 'middle' : 'small'} danger type="link" icon={<StopOutlined />}
                    disabled={isSelf}>
                    停用
                  </Button>
                </Tooltip>
              </ResponsivePopconfirm>
            )}
          </Space>
        );
      },
    },
  ];

  return (
    <>
      <ResponsiveDrawer
        title="账号管理"
        open={open}
        onClose={closeDrawer}
        width={isMobile ? '100%' : 1200}
        extra={!isMobile ? (
          <Space wrap>
            <AntInput
              allowClear
              prefix={<SearchOutlined />}
              placeholder="搜索姓名 / 邮箱 / 部门"
              value={keyword}
              onChange={e => setKeyword(e.target.value)}
              style={{ width: 220 }}
            />
            <Button icon={<ReloadOutlined />} onClick={() => void load()} loading={loading}>刷新</Button>
          </Space>
        ) : undefined}
      >
        {isMobile && (
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginBottom: 12, width: '100%' }}>
            <AntInput
              allowClear
              prefix={<SearchOutlined />}
              placeholder="搜索姓名 / 邮箱 / 部门"
              value={keyword}
              onChange={e => setKeyword(e.target.value)}
              style={{ width: '100%' }}
            />
            <Button block icon={<ReloadOutlined />} onClick={() => void load()} loading={loading}>刷新</Button>
          </div>
        )}
        <Space direction="vertical" size={4} style={{ marginBottom: 12 }}>
          <Text type="secondary" style={{ fontSize: 13 }}>
            列表按最后活跃时间降序排列；历史账号没有活跃记录时会按最后验证码登录时间排序。
            搜索只筛选结果，不会改变默认顺序。
          </Text>
          <Text type="secondary" style={{ fontSize: 13 }}>
            账号有效期、内部域名和上传审核规则请在「设置中心」维护。过期只是登录状态失效，
            本人重新用邮箱验证码登录即可恢复；需要真正阻止访问请使用「停用」。
          </Text>
          <Text type="secondary" style={{ fontSize: 13 }}>
            共 {rows.length} 个账号，其中 {rows.filter(r => !r.usable).length} 个不可用。
          </Text>
        </Space>
        <Table
          rowKey="userId"
          size="small"
          className="wl-drawer-table"
          loading={loading}
          columns={columns}
          dataSource={filtered}
          pagination={{ pageSize: 20, showSizeChanger: false, responsive: true }}
          scroll={{ x: 'max-content' }}
        />

        {/* 编辑资料同样作为账号管理的二级抽屉：遮罩会阻止操作一级列表。 */}
        <ResponsiveDrawer
          title="编辑账号"
          open={!!editing}
          onClose={() => setEditing(null)}
          width={isMobile ? '100%' : 520}
          mask
          rootClassName="account-edit-drawer"
          extra={(
            <Space size={8}>
              <Button onClick={() => setEditing(null)}>取消</Button>
              <Button type="primary" onClick={submitEdit}>保存</Button>
            </Space>
          )}
        >
          <Space direction="vertical" size={16} style={{ width: '100%' }}>
            <Text type="secondary" style={{ overflowWrap: 'anywhere' }}>
              {editing?.email || ''}
            </Text>
            <Form form={form} layout="vertical" style={{ width: '100%' }}>
              <Form.Item
                name="name" label="姓名"
                rules={[{ required: true, message: '请填写姓名' },
                        { max: 32, message: '不能超过 32 个字符' }]}
              >
                <Input placeholder="真实姓名" />
              </Form.Item>
              <Form.Item
                name="department" label="部门"
                rules={[{ required: true, message: '请填写部门' },
                        { max: 64, message: '不能超过 64 个字符' }]}
              >
                <Input placeholder="如：产品部" />
              </Form.Item>
            </Form>
          </Space>
        </ResponsiveDrawer>
      </ResponsiveDrawer>

      <UserProfileDrawer
        open={!!profileAccount}
        account={profileAccount}
        onClose={() => setProfileAccount(null)}
      />
    </>
  );
}
