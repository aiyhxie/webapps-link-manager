import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert, Card, Descriptions, Empty, List, Progress, Skeleton, Space,
  Statistic, Table, Tabs, Tag, Typography, theme,
} from 'antd';
import { api } from '../api';
import { useMobile } from '../hooks/useMobile';
import ResponsiveDrawer from './ResponsiveDrawer';
import { formatExact, formatRelativeTime } from '../utils/datetime';
import type { AccountEntry, LogEntry, ProfileProject, UserProfileDetail } from '../types';

const { Text } = Typography;

const EVENT_LABELS: Record<string, string> = {
  login: '登录', active_day: '当日活跃', profile_completed: '完善资料',
  profile_updated: '更新资料',
  project_view: '浏览项目', project_created: '创建项目', version_uploaded: '上传版本',
  project_updated: '编辑项目', project_deleted: '删除项目', grant_requested: '申请授权',
  grant_approved: '授权通过', grant_rejected: '授权拒绝', grant_revoked: '授权撤销',
  upload_submitted: '提交审核', upload_approved: '上传审核通过',
  upload_rejected: '上传审核拒绝', theme_selected: '切换主题',
};

function ProjectList({ title, rows }: { title: string; rows: ProfileProject[] }) {
  return (
    <Card size="small" title={`${title}（${rows.length}）`}>
      {rows.length ? (
        <List
          size="small"
          dataSource={rows}
          renderItem={item => (
            <List.Item>
              <List.Item.Meta
                title={<Space wrap><Text strong>{item.title}</Text>{item.productLine && <Tag>{item.productLine}</Tag>}</Space>}
                description={
                  <Space wrap size={12}>
                    <Text type="secondary">{item.currentVersion}</Text>
                    {!!item.versionsUploaded && <Text type="secondary">上传版本 {item.versionsUploaded} 次</Text>}
                    <Text type="secondary">更新于 {formatRelativeTime(item.updatedAt) || '未知'}</Text>
                  </Space>
                }
              />
            </List.Item>
          )}
        />
      ) : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无数据" />}
    </Card>
  );
}

function RelationshipGraph({ detail }: { detail: UserProfileDetail }) {
  const { token } = theme.useToken();
  const graph = detail.graph;
  const visibleNodes = graph.nodes.slice(0, 15);
  const width = 720;
  const height = 380;
  const center = { x: width / 2, y: height / 2 };
  const positions = new Map<string, { x: number; y: number }>();
  visibleNodes.forEach((node, index) => {
    if (node.primary || index === 0) {
      positions.set(node.id, center);
      return;
    }
    const count = Math.max(1, visibleNodes.length - 1);
    const angle = ((index - 1) / count) * Math.PI * 2 - Math.PI / 2;
    positions.set(node.id, {
      x: center.x + Math.cos(angle) * 245,
      y: center.y + Math.sin(angle) * 135,
    });
  });
  const edges = graph.edges.filter(edge => positions.has(edge.source) && positions.has(edge.target));
  if (visibleNodes.length <= 1) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无可展示的协作关系" />;
  }
  return (
    <div style={{ overflowX: 'auto' }}>
      <svg viewBox={`0 0 ${width} ${height}`} style={{ minWidth: 620, width: '100%', height: 380 }} role="img" aria-label="平台协作关系图">
        {edges.map((edge, index) => {
          const source = positions.get(edge.source)!;
          const target = positions.get(edge.target)!;
          const x = (source.x + target.x) / 2;
          const y = (source.y + target.y) / 2;
          return (
            <g key={`${edge.source}-${edge.target}-${index}`}>
              <line x1={source.x} y1={source.y} x2={target.x} y2={target.y}
                stroke={token.colorBorder} strokeWidth="1.5" />
              <text x={x} y={y - 4} textAnchor="middle" fontSize="10" fill={token.colorTextTertiary}>
                {edge.relation}
              </text>
            </g>
          );
        })}
        {visibleNodes.map(node => {
          const point = positions.get(node.id)!;
          const primary = !!node.primary;
          const fill = primary ? token.colorPrimary : node.type === 'user' ? token.colorSuccessBg : token.colorInfoBg;
          const stroke = primary ? token.colorPrimary : node.type === 'user' ? token.colorSuccess : token.colorInfo;
          const label = node.label.length > 12 ? `${node.label.slice(0, 11)}…` : node.label;
          return (
            <g key={node.id}>
              <circle cx={point.x} cy={point.y} r={primary ? 36 : 28} fill={fill} stroke={stroke} strokeWidth={primary ? 3 : 1.5} />
              <text x={point.x} y={point.y + 4} textAnchor="middle" fontSize={primary ? 12 : 10}
                fontWeight={primary ? 600 : 400} fill={token.colorText}>{label}</text>
            </g>
          );
        })}
      </svg>
      {graph.nodes.length > visibleNodes.length && (
        <Text type="secondary">关系较多，图中仅展示前 {visibleNodes.length} 个节点；下方列表保留更多记录。</Text>
      )}
    </div>
  );
}

interface Props {
  open: boolean;
  account: AccountEntry | null;
  onClose: () => void;
}

export default function UserProfileDrawer({ open, account, onClose }: Props) {
  const isMobile = useMobile();
  const [loading, setLoading] = useState(false);
  const [detail, setDetail] = useState<UserProfileDetail | null>(null);
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const requestSequence = useRef(0);

  useEffect(() => {
    if (!open || !account) return;
    const sequence = ++requestSequence.current;
    setLoading(true);
    setDetail(null);
    setLogs([]);
    Promise.all([
      api.getAccountDetail(account.userId),
      api.getLogs({ actorId: account.userId, page: 1, pageSize: 20 }),
    ]).then(([profileRes, logsRes]) => {
      if (sequence !== requestSequence.current) return;
      if (profileRes.success && profileRes.data) setDetail(profileRes.data);
      setLogs(logsRes.logs || []);
    }).finally(() => {
      if (sequence === requestSequence.current) setLoading(false);
    });
    return () => {
      if (sequence === requestSequence.current) requestSequence.current += 1;
    };
  }, [open, account]);

  const projectTitles = useMemo(() => {
    const map = new Map<string, string>();
    if (!detail) return map;
    [...detail.ownedProjects, ...detail.createdProjects, ...detail.maintainedProjects,
      ...detail.recentViews].forEach(project => map.set(project.key, project.title));
    return map;
  }, [detail]);

  const title = account?.name || account?.email || '用户画像';
  return (
    <ResponsiveDrawer title={`用户画像 · ${title}`} open={open} onClose={onClose}
      width={isMobile ? '100%' : 920} destroyOnHidden>
      {loading && <Skeleton active paragraph={{ rows: 10 }} />}
      {!loading && !detail && <Empty description="画像加载失败" />}
      {!loading && detail && (
        <Tabs
          defaultActiveKey="overview"
          items={[
            {
              key: 'overview', label: '概览',
              children: (
                <Space direction="vertical" size={16} style={{ width: '100%' }}>
                  {detail.persona.incomplete && (
                    <Alert showIcon type="warning" message="长期画像数据仍在积累"
                      description={`原始事件保留 ${detail.persona.retention.rawDays} 天，日聚合保留 ${detail.persona.retention.aggregateDays} 天；上线前的浏览历史无法补齐。`} />
                  )}
                  <Descriptions bordered size="small" column={isMobile ? 1 : 2}>
                    <Descriptions.Item label="姓名">{detail.account.name || '未填写'}</Descriptions.Item>
                    <Descriptions.Item label="部门">{detail.account.department || '未填写'}</Descriptions.Item>
                    <Descriptions.Item label="邮箱">{detail.account.email}</Descriptions.Item>
                    <Descriptions.Item label="账号类型">{detail.account.accountKind === 'internal' ? '内部' : '外部'}</Descriptions.Item>
                    <Descriptions.Item label="首次登录">{formatExact(detail.account.firstLoginAt) || '未知'}</Descriptions.Item>
                    <Descriptions.Item label="最后活跃">{formatExact(detail.account.lastActiveAt) || '未知'}</Descriptions.Item>
                  </Descriptions>
                  <div style={{ display: 'grid', gridTemplateColumns: `repeat(${isMobile ? 2 : 5}, minmax(0, 1fr))`, gap: 12 }}>
                    <Card size="small"><Statistic title="负责项目" value={detail.summary.ownedProjects} /></Card>
                    <Card size="small"><Statistic title="创建项目" value={detail.summary.createdProjects} /></Card>
                    <Card size="small"><Statistic title="维护项目" value={detail.summary.maintainedProjects} /></Card>
                    <Card size="small"><Statistic title="授权记录" value={detail.summary.grants} /></Card>
                    <Card size="small"><Statistic title="30 天活跃" value={detail.persona.windows['30d']?.activeDays || 0} suffix="天" /></Card>
                  </div>
                  <Card size="small" title="可能身份（仅辅助判断）">
                    {detail.possibleRoles.map(role => (
                      <div key={role.role} style={{ marginBottom: 12 }}>
                        <Space wrap><Tag color={role.role === '未知' ? 'default' : 'blue'}>{role.role}</Tag>
                          {role.confidence > 0 && <Text type="secondary">置信度 {Math.round(role.confidence * 100)}%</Text>}
                        </Space>
                        {role.confidence > 0 && <Progress percent={Math.round(role.confidence * 100)} showInfo={false} size="small" />}
                        <Text type="secondary" style={{ fontSize: 12 }}>{role.evidence.join('；')}</Text>
                      </div>
                    ))}
                    <Text type="secondary" style={{ fontSize: 12 }}>该结果来自可解释规则，不用于权限或绩效判断。</Text>
                  </Card>
                </Space>
              ),
            },
            {
              key: 'projects', label: '项目与版本',
              children: <Space direction="vertical" size={12} style={{ width: '100%' }}>
                <ProjectList title="当前负责" rows={detail.ownedProjects} />
                <ProjectList title="创建过" rows={detail.createdProjects} />
                <ProjectList title="参与维护" rows={detail.maintainedProjects} />
              </Space>,
            },
            {
              key: 'usage', label: '使用与偏好',
              children: <Space direction="vertical" size={16} style={{ width: '100%' }}>
                <Card size="small" title="使用窗口">
                  <div style={{ display: 'grid', gridTemplateColumns: `repeat(${isMobile ? 1 : 3}, minmax(0, 1fr))`, gap: 12 }}>
                    {(['7d', '30d', '90d'] as const).map(key => (
                      <Card size="small" key={key}>
                        <Statistic title={`${key.replace('d', '')} 天活跃天数`} value={detail.persona.windows[key]?.activeDays || 0} suffix="天" />
                        <Text type="secondary">浏览 {detail.persona.windows[key]?.views || 0} 次 · 上传 {detail.persona.windows[key]?.uploads || 0} 次</Text>
                      </Card>
                    ))}
                  </div>
                </Card>
                <Card size="small" title="主题喜好">
                  <Space wrap>
                    <Tag color="purple">{detail.persona.themePreference.mode === 'unknown' ? '暂无数据' : detail.persona.themePreference.mode}</Tag>
                    {Object.entries(detail.persona.themePreference.counts).map(([mode, count]) => <Text key={mode}>{mode}：{count} 次</Text>)}
                  </Space>
                </Card>
                <ProjectList title="近期浏览项目" rows={detail.recentViews} />
              </Space>,
            },
            {
              key: 'graph', label: '平台协作关系',
              children: <Space direction="vertical" size={16} style={{ width: '100%' }}>
                <Alert type="info" showIcon message="仅表示平台内协作"
                  description="关系来自项目负责、创建、维护、授权申请和审批记录，不代表现实组织或私人关系。" />
                <Card size="small"><RelationshipGraph detail={detail} /></Card>
                <Table size="small" rowKey={(_, index) => String(index)} pagination={{ pageSize: 10 }}
                  dataSource={detail.graph.edges}
                  columns={[
                    { title: '关系', dataIndex: 'relation' },
                    { title: '状态', dataIndex: 'status', render: (value: string) => value || '—' },
                    { title: '项目', dataIndex: 'projectKey', render: (value: string) => projectTitles.get(value) || value || '—' },
                  ]} />
              </Space>,
            },
            {
              key: 'records', label: '授权 / 审核 / 活动',
              children: <Space direction="vertical" size={16} style={{ width: '100%' }}>
                <Card size="small" title={`授权记录（${detail.grants.length}）`}>
                  <List size="small" dataSource={detail.grants.slice(0, 30)} locale={{ emptyText: '暂无授权记录' }}
                    renderItem={item => <List.Item><Space wrap><Text>{item.projectTitle}</Text><Tag>{item.status}</Tag><Text type="secondary">{item.channel}</Text></Space></List.Item>} />
                </Card>
                <Card size="small" title={`上传审核（${detail.uploadReviews.length}）`}>
                  <List size="small" dataSource={detail.uploadReviews.slice(0, 30)} locale={{ emptyText: '暂无上传审核' }}
                    renderItem={item => <List.Item><Space wrap><Text>{item.title || item.originalName}</Text><Tag>{item.status}</Tag><Text type="secondary">{formatRelativeTime(item.createdAt)}</Text></Space></List.Item>} />
                </Card>
                <Card size="small" title="最近审计活动">
                  <List size="small" dataSource={logs} locale={{ emptyText: '暂无活动日志' }}
                    renderItem={item => <List.Item><Space direction="vertical" size={0}><Text>{item.action}</Text><Text type="secondary" style={{ fontSize: 12 }}>{formatExact(item.time)} · {item.target}</Text></Space></List.Item>} />
                </Card>
                <Card size="small" title="最近画像事件">
                  <List size="small" dataSource={detail.persona.recentEvents} locale={{ emptyText: '暂无画像事件' }}
                    renderItem={item => <List.Item><Space wrap><Tag>{EVENT_LABELS[item.type] || item.type}</Tag><Text>{item.projectKey ? projectTitles.get(item.projectKey) || item.projectKey : ''}</Text><Text type="secondary">{formatExact(item.time)}</Text></Space></List.Item>} />
                </Card>
              </Space>,
            },
          ]}
        />
      )}
    </ResponsiveDrawer>
  );
}
