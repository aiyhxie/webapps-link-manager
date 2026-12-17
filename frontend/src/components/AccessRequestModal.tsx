/**
 * 无访问授权时的提示弹窗。
 *
 * 出现时机：点击一个 hasAccess 为 false 的项目卡片。列表对所有已登录账号可见
 * （标题、负责人、更新时间），但打开内容需要授权 —— 这个弹窗是申请授权的唯一
 * 入口，所以文案必须把「找谁批」说清楚。
 *
 * 三种状态：
 * - 可申请：展示「发送申请授权邮件」按钮
 * - 已提交：按钮禁用，提示等待审批（重复点击不会给审批人再发一封信）
 * - 已发送（本次操作刚成功）：同上，但文案确认这次动作生效了
 */
import { useEffect, useState } from 'react';
import { Modal, Button, Typography, Space, Alert, theme } from 'antd';
import { MailOutlined, ClockCircleOutlined } from '@ant-design/icons';
import { api } from '../api';
import type { AccessDenial } from '../types';
import { useMobile } from '../hooks/useMobile';

const { Text, Paragraph } = Typography;

interface Props {
  open: boolean;
  denial: AccessDenial | null;
  onClose: () => void;
  /** 申请成功后通知外层刷新列表（服务端可能已把状态改为 pending） */
  onRequested?: () => void;
}

export default function AccessRequestModal({ open, denial, onClose, onRequested }: Props) {
  const { token } = theme.useToken();
  const isMobile = useMobile();
  const [sending, setSending] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; message: string } | null>(null);

  // 每次打开都重置，否则上一次的结果会残留到下一个项目的弹窗里
  useEffect(() => {
    if (open) {
      setResult(null);
      setSending(false);
    }
  }, [open, denial?.projectKey]);

  if (!denial) return null;

  const pending = denial.requestStatus === 'pending' || (result?.ok ?? false);

  const handleRequest = async () => {
    setSending(true);
    const res = await api.requestProjectAccess(denial.projectKey);
    setSending(false);
    setResult({ ok: !!res.success, message: res.message || '' });
    if (res.success) onRequested?.();
  };

  return (
    <Modal
      open={open}
      onCancel={onClose}
      title="无访问权限"
      footer={
        <div
          style={{
            display: 'flex',
            flexDirection: isMobile ? 'column' : 'row',
            justifyContent: 'flex-end',
            gap: 8,
          }}
        >
          <Button onClick={onClose} block={isMobile}>关闭</Button>
          <Button
            type="primary"
            icon={pending ? <ClockCircleOutlined /> : <MailOutlined />}
            loading={sending}
            disabled={pending || !denial.canRequest}
            onClick={handleRequest}
            block={isMobile}
          >
            {pending ? '已发送，等待审批' : '发送申请授权邮件'}
          </Button>
        </div>
      }
      width={isMobile ? 'calc(100vw - 24px)' : 460}
      style={{ maxWidth: 'calc(100vw - 24px)' }}
      styles={{
        body: {
          overflowWrap: 'anywhere',
          wordBreak: 'break-word',
        },
      }}
    >
      <Paragraph style={{ marginBottom: 16 }}>
        暂无访问 <Text strong>{denial.projectTitle}</Text> 项目权限，
        需要 <Text strong>{denial.approverName}</Text> 同意后方可访问。
      </Paragraph>

      {pending ? (
        <Alert
          type="info"
          showIcon
          message="申请已提交，等待审批"
          description={`审批邮件已发给 ${denial.approverName}。对方同意后你即可访问，无需重新申请。`}
        />
      ) : (
        <Space direction="vertical" size={4} style={{ width: '100%' }}>
          <Text type="secondary" style={{ fontSize: 13 }}>
            点击下方按钮会给 {denial.approverName} 发一封审批邮件，
            包含你的姓名、部门与邮箱。
          </Text>
          <Text type="secondary" style={{ fontSize: 13, color: token.colorTextDescription }}>
            获得授权后，该项目后续上传的新版本你也能看到，不需要重复申请。
          </Text>
        </Space>
      )}

      {result && !result.ok && (
        <Alert
          type="error"
          showIcon
          style={{ marginTop: 12 }}
          message={result.message || '申请发送失败，请稍后再试'}
        />
      )}
      {result?.ok && result.message && !denial.canRequest && (
        <Alert type="success" showIcon style={{ marginTop: 12 }} message={result.message} />
      )}
    </Modal>
  );
}
