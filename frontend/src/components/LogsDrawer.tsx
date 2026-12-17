/**
 * 系统日志右侧抽屉组件
 *
 * 功能：
 * - 展示结构化审计日志（项目、登录、注册、管理员、系统管理、访问）
 * - 支持按类别、操作者、IP、事件类型（新增/修改/删除/登录访问）筛选，以及关键字搜索
 * - 分页展示，每页 100 条
 * - 所有已登录管理员（运维/普通管理员）权限一致，均可查看全部日志
 *
 * 使用方式：
 * <LogsDrawer visible={visible} onClose={onClose} />
 */
import { useState, useEffect, useCallback } from 'react';
import { Input, Select, Table, Tag, Tooltip, Pagination, Empty, theme } from 'antd';
import type { AuditCategory, LogEntry } from '../types';
import { api } from '../api';
import { useMobile } from '../hooks/useMobile';
import ResponsiveDrawer from './ResponsiveDrawer';
import { formatRelativeTime, formatExact } from '../utils/datetime';

interface LogsDrawerProps {
  visible: boolean;
  onClose: () => void;
}

const CATEGORY_LABELS: Record<AuditCategory, { text: string; color: string }> = {
  project: { text: '项目', color: 'green' },
  login: { text: '登录', color: 'cyan' },
  register: { text: '注册', color: 'purple' },
  admin: { text: '管理员', color: 'red' },
  management: { text: '系统管理', color: 'blue' },
  access: { text: '访问', color: 'orange' },
};

const CATEGORY_OPTIONS: Array<{ label: string; value: AuditCategory | '' }> = [
  { label: '全部类别', value: '' },
  { label: '项目', value: 'project' },
  { label: '登录', value: 'login' },
  { label: '注册', value: 'register' },
  { label: '管理员', value: 'admin' },
  { label: '系统管理', value: 'management' },
  { label: '访问', value: 'access' },
];

const ACTION_TYPE_OPTIONS = [
  { label: '全部事件', value: '' },
  { label: '新增', value: 'create' },
  { label: '修改', value: 'update' },
  { label: '删除', value: 'delete' },
  { label: '登录/访问', value: 'access' },
];

const PAGE_SIZE = 100;

export default function LogsDrawer({ visible, onClose }: LogsDrawerProps) {
  const { token } = theme.useToken();
  const isMobile = useMobile();
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(false);

  const [q, setQ] = useState('');
  const [actor, setActor] = useState('');
  const [actorId, setActorId] = useState('');
  const [ip, setIp] = useState('');
  const [category, setCategory] = useState<AuditCategory | ''>('');
  const [actionType, setActionType] = useState('');

  const loadLogs = useCallback(async (targetPage: number) => {
    setLoading(true);
    try {
      const result = await api.getLogs({
        q, actor, actorId, ip, category, actionType,
        page: targetPage,
        pageSize: PAGE_SIZE,
      });
      if (result.success) {
        setLogs(result.logs || []);
        setTotal(result.total || 0);
        setPage(result.page || targetPage);
      }
    } finally {
      setLoading(false);
    }
  }, [q, actor, actorId, ip, category, actionType]);

  // Reload from page 1 whenever filters change (while the drawer is open)
  useEffect(() => {
    if (visible) {
      loadLogs(1);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visible, q, actor, actorId, ip, category, actionType]);

  /**
   * 长文本一律「单行 + 省略号 + 悬停气泡」。
   *
   * 原来只有「备注」列开了 ellipsis，其余列长内容会换行把行高撑开，于是每行
   * 高度参差不齐，一屏能看的记录数变少、纵向扫读也很难对齐列。
   */
  const ellipsisCell = (value: string, tip?: string) => (
    <Tooltip title={tip || value} placement="topLeft">
      <span style={{
        display: 'block',
        overflow: 'hidden',
        textOverflow: 'ellipsis',
        whiteSpace: 'nowrap',
      }}>
        {value || '-'}
      </span>
    </Tooltip>
  );

  const columns = [
    {
      // 时间与项目卡片同一口径（刚刚 / N分钟前 / 今天 HH:mm / M月D日 HH:mm）。
      // 排查问题时需要的精确到秒的原值放进气泡里，两种需求都不牺牲。
      title: '时间', dataIndex: 'time', key: 'time', width: 130,
      render: (t: string) => (
        <Tooltip title={formatExact(t)} placement="topLeft">
          <span style={{ whiteSpace: 'nowrap' }}>{formatRelativeTime(t) || '-'}</span>
        </Tooltip>
      ),
    },
    {
      title: '类别', dataIndex: 'category', key: 'category', width: 76,
      render: (cat: string) => {
        const info = CATEGORY_LABELS[cat as AuditCategory] || { text: cat, color: 'default' };
        return <Tag color={info.color}>{info.text}</Tag>;
      },
    },
    {
      title: '操作者', dataIndex: 'actor_name', key: 'actor_name', width: 140,
      render: (name: string, row: LogEntry) => (
        <Tooltip
          placement="topLeft"
          title={row.actor_id
            ? `${name || row.actor || '-'}（身份标识：${row.actor_id}）`
            : '改造前的历史记录，无稳定身份标识'}
        >
          <span style={{
            display: 'flex', alignItems: 'center', gap: 4,
            overflow: 'hidden', whiteSpace: 'nowrap',
          }}>
            <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>
              {name || row.actor || '-'}
            </span>
            {row.actor_id?.startsWith('emergency:') && (
              <Tag color="orange" style={{ margin: 0, flexShrink: 0 }}>应急</Tag>
            )}
          </span>
        </Tooltip>
      ),
    },
    {
      title: '来源IP', dataIndex: 'ip', key: 'ip', width: 120,
      render: (v: string) => ellipsisCell(v),
    },
    {
      title: '操作', dataIndex: 'action', key: 'action', width: 110,
      render: (action: string) => (
        <Tooltip title={action} placement="topLeft">
          <span style={{
            display: 'block',
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            whiteSpace: 'nowrap',
            color: /删除|失败/.test(action) ? token.colorError : undefined,
          }}>
            {action || '-'}
          </span>
        </Tooltip>
      ),
    },
    {
      title: '项目/对象', dataIndex: 'target', key: 'target', width: 200,
      render: (v: string) => ellipsisCell(v),
    },
    {
      title: '备注', dataIndex: 'detail', key: 'detail', width: 300,
      render: (v: string) => ellipsisCell(v),
    },
  ];

  return (
    <ResponsiveDrawer
      title="📋 系统日志"
      open={visible}
      onClose={onClose}
      width={isMobile ? '100%' : 1100}
    >
      <div style={{ display: 'flex', gap: 8, marginBottom: 12, flexWrap: 'wrap', width: '100%' }}>
        <Input
          placeholder="按关键字搜索…"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          allowClear
          style={{ width: isMobile ? '100%' : 200 }}
        />
        <Input
          placeholder="按操作者姓名筛选"
          value={actor}
          onChange={(e) => setActor(e.target.value)}
          allowClear
          style={{ width: isMobile ? '100%' : 160 }}
        />
        <Input
          placeholder="按身份标识精确筛选"
          value={actorId}
          onChange={(e) => setActorId(e.target.value)}
          allowClear
          style={{ width: isMobile ? '100%' : 180 }}
        />
        <Input
          placeholder="按IP筛选"
          value={ip}
          onChange={(e) => setIp(e.target.value)}
          allowClear
          style={{ width: isMobile ? '100%' : 160 }}
        />
        <Select
          value={category}
          onChange={(value) => setCategory(value as AuditCategory | '')}
          options={CATEGORY_OPTIONS}
          style={{ width: isMobile ? '100%' : 120 }}
        />
        <Select
          value={actionType}
          onChange={setActionType}
          options={ACTION_TYPE_OPTIONS}
          style={{ width: isMobile ? '100%' : 140 }}
        />
      </div>

      <Table
        rowKey={(r) => `${r.time}-${r.actor_id || r.actor}-${r.action}-${r.target}`}
        columns={columns}
        dataSource={logs}
        loading={loading}
        pagination={false}
        size="small"
        className="wl-drawer-table"
        scroll={{ x: 1076 }}
        locale={{ emptyText: <Empty description="暂无匹配的日志记录" /> }}
      />

      <div style={{ marginTop: 16, display: 'flex', justifyContent: isMobile ? 'center' : 'flex-end', width: '100%', overflowX: 'auto' }}>
        <Pagination
          current={page}
          pageSize={PAGE_SIZE}
          total={total}
          showSizeChanger={false}
          showLessItems={isMobile}
          responsive
          size={isMobile ? 'small' : 'default'}
          showTotal={isMobile ? undefined : (t) => `共 ${t} 条`}
          onChange={(p) => loadLogs(p)}
        />
      </div>
    </ResponsiveDrawer>
  );
}
