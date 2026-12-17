/**
 * 密码设置右侧抽屉组件
 *
 * 功能：
 * - 为文件设置访问密码
 * - 修改已有密码
 * - 清除密码保护
 *
 * 使用方式：
 * <PasswordModal visible={visible} currentPassword={pwd} onClose={onClose} onSubmit={onSubmit} onClearPassword={onClear} />
 */

import { Form, Input, Button, Space, message } from 'antd';
import { LockOutlined } from '@ant-design/icons';
import { useMobile } from '../hooks/useMobile';
import ResponsiveDrawer from './ResponsiveDrawer';

// Props 接口
interface PasswordModalProps {
  visible: boolean;
  currentPassword: string | null;
  onClose: () => void;
  onSubmit: (password: string) => void;
  onClearPassword: () => void;
}

export default function PasswordModal({ visible, currentPassword, onClose, onSubmit, onClearPassword }: PasswordModalProps) {
  const [form] = Form.useForm();
  const isMobile = useMobile();

  const handleSubmit = () => {
    form.validateFields().then((values) => {
      if (values.password && values.password.length < 4) {
        message.error('密码至少4位');
        return;
      }
      onSubmit(values.password || '');
    });
  };

  const handleAfterOpenChange = (open: boolean) => {
    if (open) {
      form.setFieldsValue({ password: currentPassword || '' });
    } else {
      form.resetFields();
    }
  };

  return (
    <ResponsiveDrawer
      title={
        <span style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <LockOutlined />
          {currentPassword ? '修改密码' : '设置密码'}
        </span>
      }
      open={visible}
      onClose={onClose}
      afterOpenChange={handleAfterOpenChange}
      width={isMobile ? '100%' : 420}
      /* 桌面端按钮上移到标题栏右侧；手机端保留底部（顶部空间与拇指可达性都不够）*/
      extra={!isMobile ? (
        <Space>
          {currentPassword && (
            <Button danger onClick={onClearPassword}>清除密码</Button>
          )}
          <Button onClick={onClose}>取消</Button>
          <Button type="primary" onClick={handleSubmit}>保存</Button>
        </Space>
      ) : undefined}
      footer={isMobile ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8, width: '100%' }}>
          <Button type="primary" onClick={handleSubmit} block style={{ minHeight: 44 }}>保存</Button>
          <Button onClick={onClose} block style={{ minHeight: 44 }}>取消</Button>
          {currentPassword && (
            <Button danger onClick={onClearPassword} block style={{ minHeight: 44 }}>
              清除密码
            </Button>
          )}
        </div>
      ) : undefined}
    >
      <Form form={form} layout="vertical" style={{ marginTop: 16 }}>
        <Form.Item
          name="password"
          label="访问密码"
          tooltip="设置后，访问者需要输入密码才能查看此链接"
        >
          <Input.Password placeholder="请输入密码（至少4位，留空则清除密码）" />
        </Form.Item>
      </Form>
    </ResponsiveDrawer>
  );
}
