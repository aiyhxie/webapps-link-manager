/**
 * 新项目上传审核抽屉。
 *
 * 两种视角共用一个抽屉：
 * - 运维：看全部待审，可下载查看、通过、拒绝
 * - 上传者（外部账号）：只看自己提交的，知道批没批
 *
 * 服务端按角色裁剪数据并返回 isReviewer，前端据此决定要不要显示操作列 ——
 * 权限判定不放在前端，这里只做呈现。
 */
import { useEffect, useState } from 'react';
import {
  Table, Tag, Button, Space, Typography, message,
  Empty, Modal, Input, Tooltip, theme,
} from 'antd';
import { useMobile } from '../hooks/useMobile';
import ResponsiveDrawer from './ResponsiveDrawer';
import ResponsivePopconfirm from './ResponsivePopconfirm';
import {
  ReloadOutlined, DownloadOutlined, CheckOutlined, CloseOutlined,
  ClockCircleOutlined, WarningOutlined,
} from '@ant-design/icons';
import { api } from '../api';
import { formatRelativeTime } from '../utils/datetime';
import type { PendingUpload } from '../types';

const { Text, Paragraph } = Typography;

interface Props {
  open: boolean;
  onClose: () => void;
  onChanged?: () => void;
}

const STATUS_META: Record<string, { color: string; label: string }> = {
  pending: { color: 'gold', label: '待审核' },
  processing: { color: 'blue', label: '处理中' },
  approved: { color: 'green', label: '已发布' },
  rejected: { color: 'red', label: '已拒绝' },
  expired: { color: 'default', label: '超时自动拒绝' },
};

export default function PendingUploadsDrawer({ open, onClose, onChanged }: Props) {
  const { token } = theme.useToken();
  const isMobile = useMobile();
  const [rows, setRows] = useState<PendingUpload[]>([]);
  const [isReviewer, setIsReviewer] = useState(false);
  const [loading, setLoading] = useState(false);
  const [rejecting, setRejecting] = useState<PendingUpload | null>(null);
  const [reason, setReason] = useState('');

  const load = async () => {
    setLoading(true);
    const res = await api.getPendingUploads();
    setLoading(false);
    if (res.success && res.data) {
      setRows(res.data);
      setIsReviewer(!!res.isReviewer);
    } else {
      message.error(res.message || '加载待审列表失败');
    }
  };

  useEffect(() => {
    if (open) load();
  }, [open]);

  const approve = async (row: PendingUpload) => {
    const res = await api.approvePendingUpload(row.pendingId);
    if (res.success) {
      message.success(res.message || '已通过并发布');
      load();
      onChanged?.();
    } else {
      message.error(res.message || '操作失败');
    }
  };

  const submitReject = async () => {
    if (!rejecting) return;
    const res = await api.rejectPendingUpload(rejecting.pendingId, reason);
    if (res.success) {
      message.success(res.message || '已拒绝');
      setRejecting(null);
      setReason('');
      load();
      onChanged?.();
    } else {
      message.error(res.message || '操作失败');
    }
  };

  const columns = [
    {
      title: '项目',
      key: 'project',
      width: 300,
      render: (_: unknown, r: PendingUpload) => (
        <Space direction="vertical" size={0} style={{ width: '100%', minWidth: 0 }}>
          <Space size={6} wrap>
            <Text strong style={{ wordBreak: 'break-word', whiteSpace: 'normal' }}>
              {r.title || r.originalName}
            </Text>
            <Tag>{r.kind === 'zip' ? `ZIP · ${r.entryCount} 文件` : 'HTML'}</Tag>
            {r.invalidZip && (
              <Tooltip title="这个 ZIP 无法解析，很可能不是有效压缩包，建议拒绝">
                <WarningOutlined style={{ color: token.colorWarning }} />
              </Tooltip>
            )}
          </Space>
          <Text
            type="secondary"
            style={{ fontSize: 12, wordBreak: 'break-all', whiteSpace: 'normal' }}
          >
            {r.originalName} · {Math.max(1, Math.round(r.size / 1024))} KB
          </Text>
          {r.description && (
            <Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-word', whiteSpace: 'normal' }}>
              {r.description}
            </Text>
          )}
        </Space>
      ),
    },
    {
      title: '上传者',
      key: 'uploader',
      width: 190,
      render: (_: unknown, r: PendingUpload) => (
        <Space direction="vertical" size={0}>
          <Text>{r.uploaderName}</Text>
          <Text type="secondary" style={{ fontSize: 12, wordBreak: 'break-all', whiteSpace: 'normal' }}>
            {r.uploaderEmail}
          </Text>
          {r.uploaderDepartment && (
            <Text type="secondary" style={{ fontSize: 12 }}>
              {r.uploaderDepartment}
            </Text>
          )}
        </Space>
      ),
    },
    {
      title: '状态',
      key: 'status',
      width: 150,
      render: (_: unknown, r: PendingUpload) => {
        const meta = STATUS_META[r.status] || { color: 'default', label: r.status };
        return (
          <Space direction="vertical" size={2}>
            <Tag color={meta.color}>{meta.label}</Tag>
            {r.status === 'pending' && (
              <Text type="secondary" style={{ fontSize: 11 }}>
                <ClockCircleOutlined /> 剩 {r.daysRemaining} 天自动拒绝
              </Text>
            )}
            {r.rejectReason && (
              <Text type="secondary" style={{ fontSize: 11 }}>
                {r.rejectReason}
              </Text>
            )}
          </Space>
        );
      },
    },
    {
      title: '提交时间',
      dataIndex: 'createdAt',
      width: 130,
      render: (v: string) => (
        <Text type="secondary" style={{ fontSize: 12 }}>
          {formatRelativeTime(v) || '—'}
        </Text>
      ),
    },
    ...(isReviewer ? [{
      title: '操作',
      key: 'ops',
      width: 220,
      fixed: 'right' as const,
      render: (_: unknown, r: PendingUpload) => {
        if (r.status !== 'pending') return <Text type="secondary">—</Text>;
        return (
          <Space size={4} wrap={isMobile}>
            <Tooltip title="下载到本地查看。刻意不做在线预览：待审内容是未经审核的任意 HTML，在本站内联渲染会让它有机会读到你的登录凭据">
              <Button size={isMobile ? 'middle' : 'small'} icon={<DownloadOutlined />}
                href={api.pendingUploadDownloadUrl(r.pendingId)}>
                下载
              </Button>
            </Tooltip>
            <ResponsivePopconfirm
              title="通过并发布？"
              description="发布后以上传者为项目负责人，立即对全站可见。"
              onConfirm={() => approve(r)}
            >
              <Button size={isMobile ? 'middle' : 'small'} type="primary" icon={<CheckOutlined />}>通过</Button>
            </ResponsivePopconfirm>
            <Button size={isMobile ? 'middle' : 'small'} danger type="link" icon={<CloseOutlined />}
              onClick={() => { setRejecting(r); setReason(''); }}>
              拒绝
            </Button>
          </Space>
        );
      },
    }] : []),
  ];

  const pendingCount = rows.filter(r => r.status === 'pending').length;

  return (
    <>
      <ResponsiveDrawer
        title={isReviewer ? '上传审核' : '我提交的项目'}
        open={open}
        onClose={onClose}
        width={isMobile ? '100%' : 1020}
        extra={!isMobile ? <Button icon={<ReloadOutlined />} onClick={load} loading={loading}>刷新</Button> : undefined}
      >
        {isMobile && (
          <Button block icon={<ReloadOutlined />} onClick={load} loading={loading} style={{ marginBottom: 12 }}>
            刷新
          </Button>
        )}
        <Paragraph type="secondary" style={{ fontSize: 13 }}>
          {isReviewer ? (
            <>
              外部邮箱账号上传的新项目会先进隔离区，不发布、不生成访问链接、
              项目列表里也看不到，通过审核后才正式发布。
              当前有 <Text strong>{pendingCount}</Text> 条待处理，
              超过保留期未处理会自动拒绝并删除文件。
            </>
          ) : (
            <>
              你使用的是外部邮箱账号，上传的新项目需要管理员审核后才会发布。
              审核结果会通过邮件通知你。
            </>
          )}
        </Paragraph>

        <Table
          rowKey="pendingId"
          size="small"
          loading={loading}
          columns={columns}
          dataSource={rows}
          pagination={{ pageSize: 20, showSizeChanger: false, responsive: true }}
          scroll={{ x: 'max-content' }}
          locale={{
            emptyText: <Empty description={isReviewer ? '没有待审核的上传' : '你还没有提交过项目'} />,
          }}
        />
      </ResponsiveDrawer>

      <Modal
        open={!!rejecting}
        title="拒绝这个上传"
        onCancel={() => setRejecting(null)}
        onOk={submitReject}
        okText="拒绝并删除"
        okButtonProps={{ danger: true }}
        width={isMobile ? 'calc(100vw - 32px)' : 420}
      >
        <Paragraph type="secondary" style={{ fontSize: 13 }}>
          拒绝后隔离区里的文件会立即删除，上传者会收到邮件通知。
          填写原因有助于对方修改后重新提交。
        </Paragraph>
        <Input.TextArea
          rows={3}
          maxLength={200}
          showCount
          placeholder="拒绝原因（可留空）"
          value={reason}
          onChange={e => setReason(e.target.value)}
        />
      </Modal>
    </>
  );
}
