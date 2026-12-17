/**
 * 版本更新日志右侧抽屉组件
 *
 * 功能：
 * - 显示系统版本更新历史记录
 * - 按时间倒序展示所有版本
 * - 点击版本号可复制版本信息
 *
 * 使用方式：
 * <ChangelogModal visible={visible} onClose={onClose} />
 */

import { Tag, Empty, message, theme } from 'antd';
import type { ChangelogEntry } from '../types';
import { useMobile } from '../hooks/useMobile';
import ResponsiveDrawer from './ResponsiveDrawer';

interface ChangelogModalProps {
  visible: boolean;
  entries: ChangelogEntry[];
  currentVersion: string;
  onClose: () => void;
}

const TYPE_COLORS: Record<string, string> = {
  security: 'red',
  feature: 'blue',
  fix: 'orange',
  other: 'default',
};

const TYPE_LABELS: Record<string, string> = {
  security: '安全修复',
  feature: '新功能',
  fix: '问题修复',
  other: '其他',
};

export default function ChangelogModal({ visible, entries, currentVersion, onClose }: ChangelogModalProps) {
  // 用主题 token 取色，避免硬编码浅色值在深色模式下看不清
  const { token } = theme.useToken();
  const isMobile = useMobile();

  const handleCopyVersion = (entry: ChangelogEntry) => {
    const text = `[${entry.version}] ${entry.date.slice(0, 10)}\n${entry.changelog}`;
    navigator.clipboard.writeText(text).then(() => {
      message.success(`已复制 ${entry.version} 更新说明`);
    });
  };

  return (
    <ResponsiveDrawer
      title="📋 版本更新日志"
      open={visible}
      onClose={onClose}
      width={isMobile ? '100%' : 520}
    >
      {entries.length === 0 ? (
        <Empty description="暂无版本更新记录" style={{ margin: '40px 0' }} />
      ) : (
        <div style={{ marginTop: 8 }}>
          {entries.map((entry, index) => {
            const isLatest = entry.version === currentVersion;
            return (
              <div
                key={entry.version}
                style={{
                  padding: '16px 0',
                  borderBottom: index < entries.length - 1 ? `1px solid ${token.colorSplit}` : 'none',
                }}
              >
                {/* 版本号 + 日期 + 类型标签 */}
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    flexWrap: 'wrap',
                    gap: 8,
                    marginBottom: 8,
                  }}
                >
                  <button
                    type="button"
                    onClick={() => handleCopyVersion(entry)}
                    style={{
                      minHeight: isMobile ? 44 : 32,
                      padding: '0 8px',
                      margin: '0 0 0 -8px',
                      border: 0,
                      borderRadius: token.borderRadius,
                      background: 'transparent',
                      font: 'inherit',
                      fontWeight: 600,
                      fontSize: 15,
                      color: isLatest ? token.colorPrimary : token.colorText,
                      cursor: 'pointer',
                      textDecoration: isLatest ? 'underline' : 'none',
                    }}
                    title={isMobile ? undefined : '点击复制'}
                    aria-label={`复制 ${entry.version} 更新说明`}
                  >
                    v{entry.version}
                  </button>
                  {isLatest && <Tag color="blue" style={{ margin: 0 }}>最新</Tag>}
                  <Tag color={TYPE_COLORS[entry.type] || 'default'} style={{ margin: 0 }}>
                    {TYPE_LABELS[entry.type] || entry.type}
                  </Tag>
                  <span
                    style={{
                      fontSize: 12,
                      color: token.colorTextTertiary,
                      marginLeft: isMobile ? 0 : 'auto',
                      overflowWrap: 'anywhere',
                    }}
                  >
                    {entry.date.slice(0, 10)}
                  </span>
                </div>
                {/* 变更说明 */}
                <div
                  style={{
                    fontSize: 13,
                    color: token.colorTextSecondary,
                    lineHeight: 1.8,
                    whiteSpace: 'pre-wrap',
                    overflowWrap: 'anywhere',
                    wordBreak: 'break-word',
                    marginLeft: 4,
                  }}
                >
                  {entry.changelog}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </ResponsiveDrawer>
  );
}
