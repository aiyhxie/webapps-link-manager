/**
 * 管理员设置中心。
 *
 * 这里只管理可在线调整、非敏感的业务策略。SMTP 授权码、签名密钥和运行
 * 启动/网络边界不进入浏览器或 metadata；主题编辑保留为独立实时预览工作台，
 * 避免把它固定定位的预览面板嵌进普通抽屉后破坏页面布局。
 */
import { useEffect, useState } from 'react';
import {
  Alert, Button, Card, Descriptions, Form, InputNumber, Modal, Radio,
  Select, Space, Switch, Tabs, Tag, Typography, message,
} from 'antd';
import {
  CloudServerOutlined, MailOutlined, ReloadOutlined,
  SafetyCertificateOutlined, SaveOutlined, SettingOutlined,
} from '@ant-design/icons';
import ResponsiveDrawer from './ResponsiveDrawer';
import { useMobile } from '../hooks/useMobile';
import { api } from '../api';
import type { FormInstance } from 'antd';
import type {
  AccountTtlSettings, RuntimePolicyInput, RuntimePolicySettings,
  SmtpRecheckResult,
} from '../types';

const { Text, Paragraph } = Typography;

type PolicyFormValues = RuntimePolicyInput;
type TtlFormValues = { internalDays: number; externalDays: number };

interface Props {
  open: boolean;
  onClose: () => void;
  onAccountsChanged: () => void;
}

function applyPolicyToForm(
  form: FormInstance<PolicyFormValues>,
  policy: RuntimePolicySettings,
) {
  form.setFieldsValue({
    internalEmailDomains: policy.internalEmailDomains,
    grantScope: policy.grantScope,
    externalUploadReview: policy.externalUploadReview,
    pendingUploadTtlDays: policy.pendingUploadTtlDays,
    pendingUploadMaxPerUser: policy.pendingUploadMaxPerUser,
    previewSandbox: policy.previewSandbox,
    guestBrowse: policy.guestBrowse,
  });
}

export default function SettingsCenterDrawer({
  open, onClose, onAccountsChanged,
}: Props) {
  const isMobile = useMobile();
  const [policyForm] = Form.useForm<PolicyFormValues>();
  const [ttlForm] = Form.useForm<TtlFormValues>();
  const [policy, setPolicy] = useState<RuntimePolicySettings | null>(null);
  const [ttl, setTtl] = useState<AccountTtlSettings | null>(null);
  const [loading, setLoading] = useState(false);
  const [policySaving, setPolicySaving] = useState(false);
  const [ttlSaving, setTtlSaving] = useState(false);
  const [smtpChecking, setSmtpChecking] = useState(false);
  const [smtpResult, setSmtpResult] = useState<SmtpRecheckResult | null>(null);

  const load = async () => {
    setLoading(true);
    try {
      const [policyRes, ttlRes] = await Promise.all([
        api.getRuntimePolicy(),
        api.getAccountTtl(),
      ]);
      if (policyRes.success && policyRes.data) {
        setPolicy(policyRes.data);
        if (!policyForm.isFieldsTouched()) applyPolicyToForm(policyForm, policyRes.data);
      } else {
        message.error(policyRes.message || '加载运行策略失败');
      }
      if (ttlRes.success && ttlRes.data) {
        setTtl(ttlRes.data);
        if (!ttlForm.isFieldsTouched()) {
          ttlForm.setFieldsValue({
            internalDays: ttlRes.data.internalDays,
            externalDays: ttlRes.data.externalDays,
          });
        }
      } else {
        message.error(ttlRes.message || '加载账号有效期失败');
      }
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (open) {
      policyForm.resetFields();
      ttlForm.resetFields();
      void load();
    }
  // open 是设置中心的一次独立会话；表单对象由 Ant Design 保持稳定。
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const savePolicy = async () => {
    if (!policy) return;
    try {
      const values = await policyForm.validateFields();
      setPolicySaving(true);
      const res = await api.setRuntimePolicy({
        ...values,
        expectedRevision: policy.revision,
      });
      if (!res.success || !res.data) {
        if (res.data) {
          setPolicy(res.data);
          applyPolicyToForm(policyForm, res.data);
        }
        message.error(res.message || '保存运行策略失败');
        return;
      }
      setPolicy(res.data);
      applyPolicyToForm(policyForm, res.data);
      message.success(res.message || '运行策略已保存并立即生效');
      onAccountsChanged();
    } catch {
      // Form 会自行在字段下显示校验提示；网络异常由 api 统一转成失败响应。
    } finally {
      setPolicySaving(false);
    }
  };

  const commitTtl = async (values: TtlFormValues) => {
    setTtlSaving(true);
    try {
      const res = await api.setAccountTtl(values);
      if (!res.success || !res.data) {
        message.error(res.message || '保存账号有效期失败');
        return;
      }
      setTtl(res.data);
      ttlForm.setFieldsValue(values);
      message.success(`已生效，重算 ${res.data.recalculated ?? 0} 个账号的到期时间`);
      onAccountsChanged();
    } finally {
      setTtlSaving(false);
    }
  };

  const saveTtl = async () => {
    try {
      const values = await ttlForm.validateFields();
      setTtlSaving(true);
      const probe = await api.getAccountTtl(values);
      setTtlSaving(false);
      if (!probe.success) {
        message.error(probe.message || '有效期影响试算失败');
        return;
      }
      const affected = probe.data?.impact?.affected ?? 0;
      if (affected <= 0) {
        await commitTtl(values);
        return;
      }
      const samples = (probe.data?.impact?.samples ?? [])
        .map(item => item.name || item.email).join('、');
      Modal.confirm({
        title: `将有 ${affected} 个账号立即失效`,
        content: (
          <Space direction="vertical" size={4}>
            <Text>
              缩短有效期后，这些账号距上次访问已超过新天数，保存后需要重新用邮箱验证码登录才能恢复。
            </Text>
            {samples && <Text type="secondary" style={{ fontSize: 12 }}>
              例如：{samples}{affected > 10 ? ' 等' : ''}
            </Text>}
          </Space>
        ),
        okText: '确认保存',
        okButtonProps: { danger: true },
        cancelText: '再改改',
        onOk: () => commitTtl(values),
      });
    } catch {
      // 无效输入已由 Form 处理。
    }
  };

  const recheckSmtp = () => {
    Modal.confirm({
      title: '重新检测 SMTP 发件帐号？',
      content: (
        <Space direction="vertical" size={4}>
          <Text>将逐个连接并认证当前容器已加载的发件帐号，不会发送邮件。</Text>
          <Text type="secondary">
            只有认证成功的帐号会解除 SMTP 停用标记；每日发信额度不会重置。
          </Text>
        </Space>
      ),
      okText: '开始检测',
      cancelText: '取消',
      onOk: async () => {
        setSmtpChecking(true);
        try {
          const res = await api.recheckSmtpAccounts();
          if (!res.success || !res.data) {
            message.error(res.message || '重新检测失败');
            return;
          }
          setSmtpResult(res.data);
          const summary = `检测 ${res.data.checked} 个；认证通过 ${res.data.passed} 个；认证未通过 ${res.data.failed} 个；解除停用 ${res.data.cleared} 个`;
          if (res.data.failed) message.warning(summary);
          else message.success(summary);
        } finally {
          setSmtpChecking(false);
        }
      },
    });
  };

  const policyPane = (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Alert
        type="info"
        showIcon
        message="保存后立即生效，并持久化到 NAS data/metadata.json"
        description="未保存过的部署会先使用旧环境变量作为初始默认值；首次保存后，镜像升级或容器重启不会覆盖这里的策略。SMTP、密钥和网络身份边界不在此处保存。"
      />
      <Form form={policyForm} layout="vertical" disabled={loading}>
        <Card size="small" title="登录方式" style={{ marginBottom: 12 }}>
          <Form.Item
            name="guestBrowse"
            valuePropName="checked"
            label="后登录模式：未登录也能浏览项目列表"
            extra={policy && !policy.guestBrowseAvailable
              ? '当前 gateway 部署由 Nginx 在应用之前统一要求登录，此开关不会生效。'
              : '开启后，访客可直接查看首页、项目标题、负责人和更新时间；打开项目内容、上传、查看版本历史等操作前再登录。关闭则必须先登录才能进入系统。'}
          >
            <Switch
              checkedChildren="开启"
              unCheckedChildren="关闭"
              disabled={policy ? !policy.guestBrowseAvailable : false}
            />
          </Form.Item>
          <Alert
            type="warning"
            showIcon
            message="开启后，能访问本站地址的任何人都能看到项目清单"
            description="项目内容仍需登录并按项目授权规则访问；访客看不到上传来源 IP 和服务器地址。如果本站对公网开放，请确认项目标题与负责人姓名可以公开。"
          />
        </Card>

        <Card size="small" title="账号与项目访问" style={{ marginBottom: 12 }}>
          <Form.Item
            name="internalEmailDomains"
            label="内部邮箱域名"
            extra={`输入完整域名后按回车或逗号确认；最多 ${policy?.limits.maxInternalEmailDomains ?? 50} 个。留空表示所有账号均按外部账号处理。`}
            rules={[{
              validator: (_rule, value) => (Array.isArray(value)
                ? Promise.resolve()
                : Promise.reject(new Error('内部邮箱域名必须是列表'))),
            }]}
          >
            <Select
              mode="tags"
              tokenSeparators={[',', ' ', '\n']}
              placeholder="例如：example.com"
              open={false}
            />
          </Form.Item>
          <Form.Item
            name="grantScope"
            label="项目授权适用范围"
            rules={[{ required: true, message: '请选择授权适用范围' }]}
          >
            <Radio.Group>
              <Space direction="vertical">
                <Radio value="external">仅外部账号：内部员工默认可读，外部协作方需逐项目获批</Radio>
                <Radio value="all">所有非管理员、非负责人账号：均需逐项目获批</Radio>
              </Space>
            </Radio.Group>
          </Form.Item>
          <Alert
            type="warning"
            showIcon
            message="切换为“所有账号”会立即收紧内部员工的项目读取权限"
            description="管理员、项目负责人和已有有效授权不受此规则影响。请先确认需要保留读取权限的人员已拥有项目授权。"
          />
        </Card>

        <Card size="small" title="外部账号上传审核" style={{ marginBottom: 12 }}>
          <Form.Item
            name="externalUploadReview"
            valuePropName="checked"
            label="外部账号新项目进入审核队列"
            extra="关闭后，外部非管理员的新 HTML 或 ZIP 会直接发布；已有待审记录不会被自动发布。"
          >
            <Switch checkedChildren="开启" unCheckedChildren="关闭" />
          </Form.Item>
          <Space size={12} wrap style={{ width: '100%' }}>
            <Form.Item
              name="pendingUploadTtlDays"
              label="待审保留期（天）"
              rules={[{ required: true, message: '请填写待审保留期' }]}
              style={{ minWidth: isMobile ? '100%' : 220, marginBottom: 0 }}
            >
              <InputNumber
                min={policy?.limits.pendingUploadTtlDays.min ?? 1}
                max={policy?.limits.pendingUploadTtlDays.max ?? 30}
                precision={0}
                addonAfter="天"
                style={{ width: '100%' }}
              />
            </Form.Item>
            <Form.Item
              name="pendingUploadMaxPerUser"
              label="单用户待审上限"
              rules={[{ required: true, message: '请填写单用户待审上限' }]}
              style={{ minWidth: isMobile ? '100%' : 220, marginBottom: 0 }}
            >
              <InputNumber
                min={policy?.limits.pendingUploadMaxPerUser.min ?? 1}
                max={policy?.limits.pendingUploadMaxPerUser.max ?? 50}
                precision={0}
                addonAfter="个"
                style={{ width: '100%' }}
              />
            </Form.Item>
          </Space>
          <Paragraph type="secondary" style={{ margin: '12px 0 0', fontSize: 12 }}>
            这两个值只影响之后的新提交；现有待审记录和已发出的审核链接保留创建时的绝对到期时间。
          </Paragraph>
        </Card>

        <Card size="small" title="嵌入式预览防护">
          <Form.Item
            name="previewSandbox"
            valuePropName="checked"
            label="为 HTML 原型附加浏览器 sandbox CSP"
            extra={policy?.previewSandboxAvailable
              ? '仅适用于直连嵌入式部署。它会增强隔离，但可能使依赖 localStorage、Cookie 或同源 fetch 的原型异常。'
              : '当前 gateway 双域名部署已有更强隔离，此开关不会生效。'}
          >
            <Switch
              checkedChildren="开启"
              unCheckedChildren="关闭"
              disabled={policy ? !policy.previewSandboxAvailable : false}
            />
          </Form.Item>
          {policy?.previewSandboxAvailable && (
            <Alert
              type="warning"
              showIcon
              message="启用前请逐个验证原型"
              description="sandbox 不授予 allow-same-origin；需要浏览器同源存储或同源接口的原型可能白屏或功能异常。"
            />
          )}
        </Card>
      </Form>
      <Space wrap>
        <Button type="primary" icon={<SaveOutlined />} loading={policySaving} onClick={savePolicy}>
          保存运行策略
        </Button>
        <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void load()}>
          重新载入
        </Button>
        {policy && <Text type="secondary" style={{ fontSize: 12 }}>
          版本 {policy.revision}{policy.updatedAt ? ` · 最近保存 ${policy.updatedAt.replace('T', ' ')}` : ''}
        </Text>}
      </Space>
    </Space>
  );

  const ttlPane = (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Alert
        type="info"
        showIcon
        message="账号有效期采用“访问即续期”的滑动窗口"
        description="账号在有效期内每日至少成功访问一次即可续满；到期后本人重新用邮箱验证码登录即可恢复。缩短天数前会先显示受影响账号。"
      />
      <Form form={ttlForm} layout="vertical" disabled={loading}>
        <Form.Item
          name="internalDays"
          label="内部邮箱账号有效期（天）"
          extra="内部域名的员工账号，日常在用会一直自动续期"
          rules={[{ required: true, message: '请填写天数' }]}
        >
          <InputNumber
            min={ttl?.minDays ?? 1}
            max={ttl?.maxDays ?? 30}
            precision={0}
            addonAfter="天"
            style={{ width: '100%' }}
          />
        </Form.Item>
        <Form.Item
          name="externalDays"
          label="外部邮箱账号有效期（天）"
          extra="外部协作方长时间不使用会自然失效；若仍需使用，可自行重新验证邮箱"
          rules={[{ required: true, message: '请填写天数' }]}
        >
          <InputNumber
            min={ttl?.minDays ?? 1}
            max={ttl?.maxDays ?? 30}
            precision={0}
            addonAfter="天"
            style={{ width: '100%' }}
          />
        </Form.Item>
      </Form>
      <Space wrap>
        <Button type="primary" icon={<SaveOutlined />} loading={ttlSaving} onClick={saveTtl}>
          试算并保存
        </Button>
        {ttl && <Text type="secondary" style={{ fontSize: 12 }}>
          部署初始默认：内部 {ttl.envDefaults.internalDays} 天，外部 {ttl.envDefaults.externalDays} 天
        </Text>}
      </Space>
    </Space>
  );

  const smtpPane = (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Alert
        type="info"
        showIcon
        message="邮件服务只由运行环境变量提供"
        description="出于安全原因，设置中心不会读取、显示或保存 SMTP 主机、邮箱地址、授权码或任何密钥。请在 Mac 本机的环境变量或私有 .env 文件中维护它们。"
      />
      <Button icon={<MailOutlined />} loading={smtpChecking} onClick={recheckSmtp}>
        重新检测 SMTP 发件帐号
      </Button>
      {smtpResult && (
        <Card size="small" title="最近一次检测结果">
          <Space direction="vertical" size={8} style={{ width: '100%' }}>
            <Text>
              检测 {smtpResult.checked} 个；通过 {smtpResult.passed} 个；未通过 {smtpResult.failed} 个；解除停用 {smtpResult.cleared} 个。
            </Text>
            {(smtpResult.accounts ?? []).map(item => (
              <Space key={item.slot} size={8}>
                <Tag color={item.authentication === 'passed' ? 'success' : 'error'}>
                  {item.role}
                </Tag>
                <Text>{item.authentication === 'passed' ? '认证通过' : '认证未通过'}</Text>
                <Text type="secondary">{item.accountState === 'cleared' ? '已解除停用' : '状态未变更'}</Text>
              </Space>
            ))}
          </Space>
        </Card>
      )}
    </Space>
  );

  const deploymentPane = (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Alert
        type="success"
        showIcon
        message="可在此管理的配置"
        description="后登录模式、内部邮箱域名、项目授权范围、账号有效期、外部上传审核、待审队列规则和嵌入式预览 sandbox。它们存入持久化数据，不需要重启服务。"
      />
      <Descriptions bordered size="small" column={1}>
        <Descriptions.Item label="必须保留在运行环境变量">
          SMTP_*、AUTH_SIGNING_SECRET，以及首次初始化前使用的 BOOTSTRAP_SUPER_ADMIN_EMAILS。它们属于凭据或启动前置条件，绝不会写入设置中心。
        </Descriptions.Item>
        <Descriptions.Item label="由应用启动或部署层固定">
          APP_DATA_DIR、TZ、AUTH_MODE、DEPLOY_ENV、可信代理/网关列表、CSRF 来源、应急监听和外部访问地址。这些决定数据位置、身份信任或网络安全边界，不能作为普通热修改配置。
        </Descriptions.Item>
      </Descriptions>
    </Space>
  );

  return (
    <ResponsiveDrawer
      title="设置中心"
      open={open}
      onClose={onClose}
      width={isMobile ? '100%' : 760}
      rootClassName="settings-center-drawer"
    >
      <Tabs
        defaultActiveKey="policy"
        items={[
          { key: 'policy', label: <span><SafetyCertificateOutlined /> 运行策略</span>, children: policyPane },
          { key: 'ttl', label: <span><SettingOutlined /> 账号有效期</span>, children: ttlPane },
          { key: 'smtp', label: <span><MailOutlined /> 邮件服务</span>, children: smtpPane },
          { key: 'deployment', label: <span><CloudServerOutlined /> 部署说明</span>, children: deploymentPane },
        ]}
      />
    </ResponsiveDrawer>
  );
}
