/**
 * 访问授权抽屉。
 *
 * 谁能看到什么：
 * - 运维（运维）：查看全部授权记录，并可处理全部尚未处理的申请。
 * - 管理员：查看全部授权记录；只能处理自己作为审批人收到的申请。
 * - 项目负责人等其他审批人：只看与自己有关的项目，并处理自己收到的申请。
 * 「按用户」视角与「直接授权」属于管理员，其他审批人看不到。
 *
 * 列表按钮：自己能处理的待审批申请显示「前往处理」，打开与审批邮件里相同的
 * 确认页；其余（已处理、或只能查看）显示「查看」，弹出这条记录的详情。
 *
 * 两个视角：
 * - 按项目：先看聚合总览（哪些项目有待审批），点进去看明细。44 个项目 × 潜在
 *   几十个协作方，平铺全部记录会让首屏又慢又难读，而首屏真正要回答的问题只是
 *   「哪里有待办」。
 * - 按用户：选一个账号，看他能访问哪些项目，并可批量补授权。
 *
 * 直接授权走的是 admin 渠道，不发审批邮件 —— 管理员本来就是审批人，让他给自己
 * 发一封信再点同意是多余的一步。
 */
import { useEffect, useState } from 'react';
import {
  Table, Tag, Button, Space, Typography, message,
  Segmented, Select, Empty, Modal, Transfer, Card, Checkbox, Input, Descriptions,
} from 'antd';
import {
  ReloadOutlined, DeleteOutlined, ArrowLeftOutlined, PlusOutlined,
} from '@ant-design/icons';
import { api } from '../api';
import { useMobile } from '../hooks/useMobile';
import ResponsiveDrawer from './ResponsiveDrawer';
import ResponsivePopconfirm from './ResponsivePopconfirm';
import { formatExact, formatRelativeTime } from '../utils/datetime';
import { openGrantApproval } from '../utils/grantApproval';
import type {
  AccountEntry, FileInfo, GrantEntry, GrantSummary,
} from '../types';

const { Text } = Typography;

interface Props {
  open: boolean;
  onClose: () => void;
  files: FileInfo[];
  /** 管理员可看全部项目，并使用「按用户」与「直接授权」；其余审批人只看与自己有关的 */
  canViewAll: boolean;
  /** 打开后直接定位到这个项目的授权记录（从消息跳转时使用） */
  focusProjectKey?: string | null;
  onChanged?: () => void;
}

const STATUS_META: Record<string, { color: string; label: string }> = {
  pending: { color: 'gold', label: '待审批' },
  approved: { color: 'green', label: '已授权' },
  rejected: { color: 'red', label: '已拒绝' },
  revoked: { color: 'default', label: '已撤销' },
};

const CHANNEL_LABEL: Record<string, string> = {
  admin: '管理员直授',
  email: '邮件审批',
};

export default function GrantsDrawer({
  open, onClose, files, canViewAll, focusProjectKey, onChanged,
}: Props) {
  const isMobile = useMobile();
  const [view, setView] = useState<'project' | 'user'>('project');
  const [loading, setLoading] = useState(false);

  const [summary, setSummary] = useState<GrantSummary[]>([]);
  const [activeProject, setActiveProject] = useState<GrantSummary | null>(null);
  const [projectGrants, setProjectGrants] = useState<GrantEntry[]>([]);

  const [accounts, setAccounts] = useState<AccountEntry[]>([]);
  const [activeUser, setActiveUser] = useState<string>('');
  const [userGrants, setUserGrants] = useState<GrantEntry[]>([]);

  const [addOpen, setAddOpen] = useState(false);
  const [addTargets, setAddTargets] = useState<string[]>([]);
  const [projectSearch, setProjectSearch] = useState('');

  const [detail, setDetail] = useState<GrantEntry | null>(null);
  const [processingKey, setProcessingKey] = useState('');

  const loadSummary = async (): Promise<GrantSummary[]> => {
    setLoading(true);
    const res = await api.getGrantSummary();
    setLoading(false);
    if (res.success && res.data) {
      setSummary(res.data);
      return res.data;
    }
    message.error(res.message || '加载授权总览失败');
    return [];
  };

  const loadProject = async (row: GrantSummary) => {
    setActiveProject(row);
    setLoading(true);
    const res = await api.getGrantsByProject(row.projectKey);
    setLoading(false);
    if (res.success && res.data) setProjectGrants(res.data);
    else message.error(res.message || '加载授权明细失败');
  };

  const loadAccounts = async () => {
    const res = await api.getAccounts();
    if (res.success && res.data) setAccounts(res.data);
  };

  const loadUser = async (userId: string) => {
    setActiveUser(userId);
    if (!userId) { setUserGrants([]); return; }
    setLoading(true);
    const res = await api.getGrantsByUser(userId);
    setLoading(false);
    if (res.success && res.data) setUserGrants(res.data);
    else message.error(res.message || '加载失败');
  };

  useEffect(() => {
    if (!open) return;
    setActiveProject(null);
    // 非管理员没有「按用户」视角；从消息跳转时则必须落在「按项目」
    if (!canViewAll || focusProjectKey) setView('project');
    void (async () => {
      const rows = await loadSummary();
      if (focusProjectKey) {
        const hit = rows.find(row => row.projectKey === focusProjectKey);
        if (hit) await loadProject(hit);
      }
    })();
    // 账号列表只服务于「按用户」视角，仅管理员有权读取
    if (canViewAll) void loadAccounts();
    // 只在打开、定位目标或权限范围变化时重新加载
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, focusProjectKey, canViewAll]);

  // 用户在处理页批准/拒绝后切回本页，列表和待办状态要跟着刷新，
  // 否则「前往处理」按钮会停留在已经处理过的申请上。
  useEffect(() => {
    if (!open) return undefined;
    const refresh = () => {
      if (document.visibilityState !== 'visible') return;
      void (async () => {
        const rows = await loadSummary();
        if (view === 'project' && activeProject) {
          const fresh = rows.find(row => row.projectKey === activeProject.projectKey);
          await loadProject(fresh || activeProject);
        } else if (view === 'user' && activeUser) {
          await loadUser(activeUser);
        }
      })();
    };
    window.addEventListener('focus', refresh);
    return () => window.removeEventListener('focus', refresh);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, view, activeProject, activeUser]);

  const reloadCurrent = () => {
    onChanged?.();
    if (view === 'project' && activeProject) loadProject(activeProject);
    else if (activeUser) loadUser(activeUser);
    loadSummary();
  };

  const revoke = async (key: string, userId: string) => {
    const res = await api.revokeGrant(key, userId);
    if (!res.success) { message.error(res.message || '撤销失败'); return; }
    message.success('已撤销');
    reloadCurrent();
  };

  const processRequest = async (record: GrantEntry) => {
    const key = `${record.projectKey}:${record.userId}`;
    setProcessingKey(key);
    const result = await openGrantApproval(record.projectKey, record.userId);
    setProcessingKey('');
    // 已被别人处理：刷新一次，让按钮立刻变成「查看」
    if (result.handled) reloadCurrent();
  };

  const submitAdd = async () => {
    if (!activeUser || addTargets.length === 0) return;
    if (addTargets.length > 100) {
      message.warning('单次最多授权 100 个项目，请分批操作');
      return;
    }
    const res = await api.addGrants(activeUser, addTargets);
    if (!res.success) { message.error(res.message || '授权失败'); return; }
    message.success(res.message || '已授权');
    setAddOpen(false);
    setAddTargets([]);
    onChanged?.();
    loadUser(activeUser);
    loadSummary();
  };

  // 撤销权限沿用原规则（管理员或项目负责人）；用户视角的旧接口没有该字段时按管理员处理
  const mayRevoke = (record: GrantEntry) => record.canRevoke ?? canViewAll;

  const renderRecordActions = (record: GrantEntry, block = false) => {
    const actionable = record.status === 'pending' && !!record.canDecide;
    const key = `${record.projectKey}:${record.userId}`;
    const buttonStyle = { minHeight: isMobile ? 44 : undefined };
    return (
      <Space
        size={block ? 8 : 0}
        direction={block ? 'vertical' : 'horizontal'}
        style={{ width: block ? '100%' : undefined }}
      >
        {actionable ? (
          <Button
            block={block}
            type="primary"
            size={block ? 'middle' : 'small'}
            loading={processingKey === key}
            style={buttonStyle}
            onClick={() => processRequest(record)}
          >
            前往处理
          </Button>
        ) : (
          <Button
            block={block}
            type={block ? 'default' : 'link'}
            size={block ? 'middle' : 'small'}
            style={buttonStyle}
            onClick={() => setDetail(record)}
          >
            查看
          </Button>
        )}
        {record.status === 'approved' && mayRevoke(record) && (
          <ResponsivePopconfirm
            title="撤销该授权？"
            description="撤销后对方在下一次请求时即被拒绝访问。"
            onConfirm={() => revoke(record.projectKey, record.userId)}
          >
            <Button
              block={block}
              size={block ? 'middle' : 'small'}
              danger
              type={block ? 'default' : 'link'}
              icon={<DeleteOutlined />}
              style={buttonStyle}
            >
              撤销
            </Button>
          </ResponsivePopconfirm>
        )}
      </Space>
    );
  };

  const grantColumns = (showProject: boolean) => [
    ...(showProject ? [{
      title: '项目',
      dataIndex: 'projectTitle',
      render: (v: string) => <Text style={{ wordBreak: 'break-word' }}>{v}</Text>,
    }] : [{
      title: '申请人',
      key: 'who',
      render: (_: unknown, r: GrantEntry) => (
        <Space direction="vertical" size={0}>
          <Space size={6} wrap>
            <Text style={{ wordBreak: 'break-word' }}>{r.name}</Text>
            <Tag color={r.accountKind === 'internal' ? 'green' : 'orange'}>
              {r.accountKind === 'internal' ? '内部' : '外部'}
            </Tag>
          </Space>
          <Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-all' }}>
            {r.email}{r.department ? ` · ${r.department}` : ''}
          </Text>
        </Space>
      ),
    }]),
    {
      title: '状态',
      key: 'status',
      width: 100,
      render: (_: unknown, r: GrantEntry) => {
        const meta = STATUS_META[r.status] || { color: 'default', label: r.status };
        return <Tag color={meta.color}>{meta.label}</Tag>;
      },
    },
    {
      title: '渠道',
      dataIndex: 'channel',
      width: 90,
      render: (v: string) => (
        <Text type="secondary" style={{ fontSize: 12 }}>
          {CHANNEL_LABEL[v] || '—'}
        </Text>
      ),
    },
    {
      title: '申请 / 处理时间',
      key: 'time',
      width: 190,
      render: (_: unknown, r: GrantEntry) => (
        <Space direction="vertical" size={0}>
          <Text type="secondary" style={{ fontSize: 12 }}>
            申请 {formatRelativeTime(r.requestedAt) || '—'}
          </Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            处理 {formatRelativeTime(r.decidedAt) || '—'}
            {r.decidedBy ? ` · ${r.decidedBy}` : ''}
          </Text>
        </Space>
      ),
    },
    {
      title: '操作',
      key: 'ops',
      width: 150,
      render: (_: unknown, r: GrantEntry) => renderRecordActions(r),
    },
  ];

  const summaryColumns = [
    {
      title: '项目',
      key: 'project',
      render: (_: unknown, r: GrantSummary) => (
        <Space direction="vertical" size={0}>
          <Text strong style={{ wordBreak: 'break-word' }}>{r.projectTitle}</Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            负责人：{r.ownerName || '未指定'}
          </Text>
        </Space>
      ),
    },
    {
      title: '待审批',
      dataIndex: 'pending',
      width: 130,
      render: (v: number, r: GrantSummary) => v > 0 ? (
        <Space direction="vertical" size={0}>
          <Tag color="gold" style={{ marginInlineEnd: 0 }}>{v}</Tag>
          {(r.myPending ?? 0) !== v && (
            <Text type="secondary" style={{ fontSize: 12 }}>
              我可处理 {r.myPending ?? 0}
            </Text>
          )}
        </Space>
      ) : <Text type="secondary">—</Text>,
    },
    {
      title: '已授权',
      dataIndex: 'approved',
      width: 100,
      render: (v: number) => v > 0
        ? <Tag color="green">{v}</Tag>
        : <Text type="secondary">—</Text>,
    },
    { title: '记录总数', dataIndex: 'total', width: 100 },
    {
      title: '',
      key: 'ops',
      width: 110,
      render: (_: unknown, r: GrantSummary) => {
        const actionable = (r.myPending ?? 0) > 0;
        return (
          <Button
            size="small"
            type={actionable ? 'primary' : 'link'}
            style={{ minHeight: isMobile ? 44 : undefined }}
            onClick={() => loadProject(r)}
          >
            {actionable ? '前往处理' : '查看'}
          </Button>
        );
      },
    },
  ];

  const alreadyGranted = new Set(
    userGrants.filter(g => g.effective).map(g => g.projectKey));
  const transferData = files.map(f => ({
    key: f.key,
    title: f.title,
    description: f.ownerName || '未指定负责人',
    disabled: alreadyGranted.has(f.key),
  }));
  const normalizedProjectSearch = projectSearch.trim().toLowerCase();
  const filteredProjectData = transferData.filter(item =>
    !normalizedProjectSearch
    || item.title.toLowerCase().includes(normalizedProjectSearch)
    || item.description.toLowerCase().includes(normalizedProjectSearch));

  const updateAddTargets = (keys: string[]) => {
    if (keys.length > 100) {
      message.warning('单次最多授权 100 个项目，请分批操作');
      return;
    }
    setAddTargets(keys);
  };

  const renderTopControls = () => (
    <Space
      direction={isMobile ? 'vertical' : 'horizontal'}
      size={isMobile ? 8 : 8}
      style={{ width: isMobile ? '100%' : undefined }}
    >
      {canViewAll && (
        <Segmented
          block={isMobile}
          style={{ width: isMobile ? '100%' : undefined }}
          value={view}
          onChange={v => {
            setView(v as 'project' | 'user');
            setActiveProject(null);
          }}
          options={[
            { label: '按项目', value: 'project' },
            { label: '按用户', value: 'user' },
          ]}
        />
      )}
      <Button
        block={isMobile}
        icon={<ReloadOutlined />}
        loading={loading}
        style={{ minHeight: isMobile ? 44 : undefined }}
        onClick={() => {
          loadSummary();
          if (activeProject) loadProject(activeProject);
          if (activeUser) loadUser(activeUser);
        }}
      >
        刷新
      </Button>
    </Space>
  );

  const renderGrantCards = (records: GrantEntry[], showProject: boolean) => {
    if (!loading && records.length === 0) {
      return <Empty description={showProject ? '该账号还没有任何项目授权记录' : '暂无授权记录'} />;
    }
    return (
      <Space direction="vertical" size={12} style={{ width: '100%' }}>
        {loading && <Text type="secondary">加载中…</Text>}
        {records.map((grant, index) => {
          const meta = STATUS_META[grant.status]
            || { color: 'default', label: grant.status };
          return (
            <Card key={`${grant.projectKey}:${grant.userId}:${index}`} size="small">
              <Space direction="vertical" size={8} style={{ width: '100%' }}>
                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', justifyContent: 'space-between' }}>
                  <Text strong style={{ flex: '1 1 180px', wordBreak: 'break-word' }}>
                    {showProject ? grant.projectTitle : grant.name}
                  </Text>
                  <Tag color={meta.color} style={{ marginInlineEnd: 0 }}>{meta.label}</Tag>
                </div>
                {!showProject && (
                  <Space size={6} wrap>
                    <Tag color={grant.accountKind === 'internal' ? 'green' : 'orange'}>
                      {grant.accountKind === 'internal' ? '内部' : '外部'}
                    </Tag>
                    <Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-all' }}>
                      {grant.email}{grant.department ? ` · ${grant.department}` : ''}
                    </Text>
                  </Space>
                )}
                <Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-word' }}>
                  渠道：{CHANNEL_LABEL[grant.channel] || '—'}
                </Text>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  申请：{formatRelativeTime(grant.requestedAt) || '—'}
                </Text>
                <Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-word' }}>
                  处理：{formatRelativeTime(grant.decidedAt) || '—'}
                  {grant.decidedBy ? ` · ${grant.decidedBy}` : ''}
                </Text>
                {renderRecordActions(grant, true)}
              </Space>
            </Card>
          );
        })}
      </Space>
    );
  };

  const renderSummaryCards = () => {
    if (summary.length === 0) return <Empty description="还没有任何授权记录" />;
    return (
      <Space direction="vertical" size={12} style={{ width: '100%' }}>
        {summary.map(item => {
          const actionable = (item.myPending ?? 0) > 0;
          return (
            <Card key={item.projectKey} size="small">
              <Space direction="vertical" size={8} style={{ width: '100%' }}>
                <Text strong style={{ wordBreak: 'break-word' }}>{item.projectTitle}</Text>
                <Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-word' }}>
                  负责人：{item.ownerName || '未指定'}
                </Text>
                <Space wrap>
                  <Tag color="gold">待审批 {item.pending}</Tag>
                  {item.pending > 0 && (item.myPending ?? 0) !== item.pending && (
                    <Tag>我可处理 {item.myPending ?? 0}</Tag>
                  )}
                  <Tag color="green">已授权 {item.approved}</Tag>
                  <Text type="secondary">共 {item.total} 条</Text>
                </Space>
                <Button
                  block
                  type={actionable ? 'primary' : 'default'}
                  style={{ minHeight: 44 }}
                  onClick={() => loadProject(item)}
                >
                  {actionable ? '前往处理' : '查看'}
                </Button>
              </Space>
            </Card>
          );
        })}
      </Space>
    );
  };

  return (
    <>
      <ResponsiveDrawer
        title="访问授权"
        open={open}
        onClose={onClose}
        width={isMobile ? '100%' : 1000}
        styles={{ body: { padding: isMobile ? 12 : 24 } }}
        extra={isMobile ? undefined : renderTopControls()}
      >
        {isMobile && (
          <div style={{ width: '100%', marginBottom: 16 }}>
            {renderTopControls()}
          </div>
        )}
        {view === 'project' ? (
          activeProject ? (
            <>
              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center', marginBottom: 12 }}>
                <Button
                  icon={<ArrowLeftOutlined />}
                  size={isMobile ? 'middle' : 'small'}
                  style={{ minHeight: isMobile ? 44 : undefined }}
                  onClick={() => setActiveProject(null)}
                >
                  返回总览
                </Button>
                <Text strong style={{ wordBreak: 'break-word' }}>{activeProject.projectTitle}</Text>
                <Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-word' }}>
                  负责人：{activeProject.ownerName || '未指定'}
                </Text>
              </div>
              {isMobile ? renderGrantCards(projectGrants, false) : (
                <Table
                  rowKey={r => `${r.projectKey}:${r.userId}`}
                  size="small"
                  loading={loading}
                  columns={grantColumns(false)}
                  dataSource={projectGrants}
                  scroll={{ x: isMobile ? 'max-content' : 760 }}
                  pagination={{ pageSize: 20, showSizeChanger: false }}
                />
              )}
            </>
          ) : (
            <>
              <Text type="secondary" style={{ fontSize: 13, display: 'block', marginBottom: 12 }}>
                {canViewAll
                  ? '只列出有授权记录的项目。待审批的排在最前面 —— 那是唯一需要动作的一批。'
                  : '这里只显示与你有关的项目：你负责的项目，或曾向你发出访问申请的项目。'}
              </Text>
              {isMobile ? renderSummaryCards() : (
                summary.length === 0 ? (
                  <Empty description="还没有任何授权记录" />
                ) : (
                  <Table
                    rowKey="projectKey"
                    size="small"
                    loading={loading}
                    columns={summaryColumns}
                    dataSource={summary}
                    scroll={{ x: isMobile ? 'max-content' : 620 }}
                    pagination={{ pageSize: 20, showSizeChanger: false }}
                  />
                )
              )}
            </>
          )
        ) : (
          <>
            <Space
              direction={isMobile ? 'vertical' : 'horizontal'}
              size={8}
              style={{ width: isMobile ? '100%' : undefined, marginBottom: 12 }}
            >
              <Select
                showSearch
                style={{ width: isMobile ? '100%' : 340 }}
                placeholder="选择账号（可搜索姓名或邮箱）"
                value={activeUser || undefined}
                onChange={loadUser}
                optionFilterProp="label"
                options={accounts.map(a => ({
                  value: a.userId,
                  label: `${a.name || '未填写姓名'} · ${a.email}`,
                }))}
              />
              <Button
                block={isMobile}
                type="primary"
                icon={<PlusOutlined />}
                disabled={!activeUser}
                style={{ minHeight: isMobile ? 44 : undefined }}
                onClick={() => {
                  setAddTargets([]);
                  setProjectSearch('');
                  setAddOpen(true);
                }}
              >
                直接授权项目
              </Button>
            </Space>
            {!activeUser ? (
              <Empty description="选择一个账号查看他能访问哪些项目" />
            ) : isMobile ? (
              renderGrantCards(userGrants, true)
            ) : (
              <Table
                rowKey={r => `${r.projectKey}:${r.userId}`}
                size="small"
                loading={loading}
                columns={grantColumns(true)}
                dataSource={userGrants}
                scroll={{ x: isMobile ? 'max-content' : 820 }}
                pagination={{ pageSize: 20, showSizeChanger: false }}
                locale={{ emptyText: '该账号还没有任何项目授权记录' }}
              />
            )}
          </>
        )}
      </ResponsiveDrawer>

      <Modal
        open={detail !== null}
        title="授权记录详情"
        footer={(
          <Button type="primary" style={{ minHeight: isMobile ? 44 : undefined }} onClick={() => setDetail(null)}>
            关闭
          </Button>
        )}
        onCancel={() => setDetail(null)}
        width={isMobile ? 'calc(100vw - 24px)' : 560}
        style={{ top: isMobile ? 12 : undefined, maxWidth: '100%' }}
      >
        {detail && (
          <Descriptions
            size="small"
            column={1}
            bordered
            labelStyle={{ width: 96, whiteSpace: 'nowrap' }}
            contentStyle={{ wordBreak: 'break-word' }}
          >
            <Descriptions.Item label="项目">
              {detail.projectTitle
                || files.find(f => f.key === detail.projectKey)?.title
                || activeProject?.projectTitle
                || detail.projectKey}
            </Descriptions.Item>
            <Descriptions.Item label="申请人">
              {detail.name}
              <Tag
                color={detail.accountKind === 'internal' ? 'green' : 'orange'}
                style={{ marginInlineStart: 8 }}
              >
                {detail.accountKind === 'internal' ? '内部' : '外部'}
              </Tag>
            </Descriptions.Item>
            <Descriptions.Item label="邮箱">{detail.email || '—'}</Descriptions.Item>
            <Descriptions.Item label="部门">{detail.department || '—'}</Descriptions.Item>
            <Descriptions.Item label="状态">
              <Tag color={(STATUS_META[detail.status] || { color: 'default' }).color}>
                {(STATUS_META[detail.status] || { label: detail.status }).label}
              </Tag>
              {detail.status === 'pending' && !detail.canDecide && (
                <Text type="secondary" style={{ fontSize: 12 }}>
                  待其他审批人处理
                </Text>
              )}
            </Descriptions.Item>
            <Descriptions.Item label="渠道">{CHANNEL_LABEL[detail.channel] || '—'}</Descriptions.Item>
            <Descriptions.Item label="申请时间">{formatExact(detail.requestedAt) || '—'}</Descriptions.Item>
            <Descriptions.Item label="处理时间">{formatExact(detail.decidedAt) || '—'}</Descriptions.Item>
            <Descriptions.Item label="处理人">{detail.decidedBy || '—'}</Descriptions.Item>
          </Descriptions>
        )}
      </Modal>

      <Modal
        open={addOpen}
        title="直接授权项目"
        onCancel={() => {
          setAddOpen(false);
          setProjectSearch('');
        }}
        onOk={submitAdd}
        okText={`授权 ${addTargets.length} 个项目`}
        okButtonProps={{
          disabled: addTargets.length === 0 || addTargets.length > 100,
          style: { minHeight: isMobile ? 44 : undefined },
        }}
        cancelButtonProps={{ style: { minHeight: isMobile ? 44 : undefined } }}
        width={isMobile ? 'calc(100vw - 24px)' : 680}
        style={{ top: isMobile ? 12 : undefined, maxWidth: '100%' }}
        styles={{
          body: {
            maxHeight: isMobile ? 'calc(100vh - 190px)' : undefined,
            overflowY: isMobile ? 'auto' : undefined,
          },
        }}
      >
        <Text type="secondary" style={{ fontSize: 13, display: 'block', marginBottom: 12 }}>
          直接授权不发审批邮件，立即生效。已有有效授权的项目显示为不可选。
          单次最多 100 个。
        </Text>
        {isMobile ? (
          <>
            <Input.Search
              allowClear
              value={projectSearch}
              onChange={event => setProjectSearch(event.target.value)}
              placeholder="搜索项目名或负责人"
              style={{ marginBottom: 12 }}
            />
            <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, marginBottom: 8 }}>
              <Text strong>已选 {addTargets.length} / 100</Text>
              <Text type="secondary">共 {filteredProjectData.length} 个结果</Text>
            </div>
            <div
              role="list"
              style={{
                maxHeight: 'min(52vh, 420px)',
                overflowY: 'auto',
                border: '1px solid #f0f0f0',
                borderRadius: 8,
              }}
            >
              {filteredProjectData.length === 0 ? (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配的项目" />
              ) : filteredProjectData.map(item => {
                const checked = addTargets.includes(item.key);
                const disabledByLimit = addTargets.length >= 100 && !checked;
                return (
                  <div
                    role="listitem"
                    key={item.key}
                    style={{ padding: '12px', borderBottom: '1px solid #f0f0f0' }}
                  >
                    <Checkbox
                      checked={checked}
                      disabled={item.disabled || disabledByLimit}
                      onChange={event => updateAddTargets(
                        event.target.checked
                          ? [...addTargets, item.key]
                          : addTargets.filter(key => key !== item.key),
                      )}
                      style={{ width: '100%', minHeight: 44, alignItems: 'flex-start' }}
                    >
                      <span style={{ display: 'inline-flex', flexDirection: 'column', gap: 2, minWidth: 0 }}>
                        <span style={{ whiteSpace: 'normal', wordBreak: 'break-word' }}>
                          {item.title}
                          {item.disabled && <Tag color="green" style={{ marginInlineStart: 8 }}>已有授权</Tag>}
                        </span>
                        <Text type="secondary" style={{ fontSize: 12, whiteSpace: 'normal', wordBreak: 'break-word' }}>
                          {item.description}
                        </Text>
                      </span>
                    </Checkbox>
                  </div>
                );
              })}
            </div>
          </>
        ) : (
          <Transfer
            dataSource={transferData}
            targetKeys={addTargets}
            onChange={keys => updateAddTargets(keys as string[])}
            render={item => (
              <span style={{ whiteSpace: 'normal', wordBreak: 'break-word' }}>
                {item.title}
                <Text type="secondary" style={{ fontSize: 12, marginLeft: 8 }}>
                  {item.description}
                </Text>
              </span>
            )}
            showSearch
            filterOption={(kw, item) =>
              (item.title || '').toLowerCase().includes(kw.toLowerCase())}
            listStyle={{ width: 290, height: 340 }}
            titles={['可选项目', '将授权']}
          />
        )}
        {addTargets.length > 100 && (
          <Text type="danger" style={{ fontSize: 13 }}>
            单次最多 100 个项目，请分批操作。
          </Text>
        )}
      </Modal>
    </>
  );
}
