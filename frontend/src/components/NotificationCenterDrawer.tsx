import { useEffect } from 'react';
import {
  Badge, Button, Empty, List, Pagination, Space, Spin, Tag, Typography,
} from 'antd';
import { CheckOutlined, ReloadOutlined } from '@ant-design/icons';
import { useMobile } from '../hooks/useMobile';
import ResponsiveDrawer from './ResponsiveDrawer';
import { formatExact } from '../utils/datetime';
import type { NotificationEntry } from '../types';

const { Text, Paragraph } = Typography;

const TYPE_META: Record<NotificationEntry['type'], { label: string; color: string }> = {
  system_release: { label: '系统版本', color: 'blue' },
  project_version: { label: '项目更新', color: 'purple' },
  related_project: { label: '协作动态', color: 'cyan' },
  grant_request: { label: '访问申请', color: 'orange' },
  upload_success: { label: '上传成功', color: 'green' },
  version_success: { label: '版本成功', color: 'geekblue' },
};

interface Props {
  open: boolean;
  items: NotificationEntry[];
  unreadCount: number;
  loading: boolean;
  selectedId: string | null;
  page: number;
  pageSize: number;
  total: number;
  onClose: () => void;
  onRefresh: () => void;
  onSelect: (item: NotificationEntry) => void;
  onReadAll: () => void;
  onAction: (item: NotificationEntry) => void;
  onPageChange: (page: number) => void;
}

export default function NotificationCenterDrawer({
  open, items, unreadCount, loading, selectedId, page, pageSize, total,
  onClose, onRefresh, onSelect, onReadAll, onAction, onPageChange,
}: Props) {
  const isMobile = useMobile();

  useEffect(() => {
    if (!open || !selectedId) return;
    const timer = window.setTimeout(() => {
      document.getElementById(`notification-${selectedId}`)
        ?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    }, 80);
    return () => window.clearTimeout(timer);
  }, [open, selectedId]);

  return (
    <ResponsiveDrawer
      title={(
        <Space size={8}>
          <span>消息中心</span>
          <Badge count={unreadCount} size="small" />
        </Space>
      )}
      open={open}
      onClose={onClose}
      width={isMobile ? '100%' : 520}
      rootClassName="notification-center-drawer"
      extra={(
        <Space size={4}>
          <Button
            type="text"
            icon={<CheckOutlined />}
            disabled={unreadCount === 0}
            onClick={onReadAll}
          >
            {!isMobile && '全部已读'}
          </Button>
          <Button type="text" icon={<ReloadOutlined />} loading={loading} onClick={onRefresh}>
            {!isMobile && '刷新'}
          </Button>
        </Space>
      )}
    >
      <Spin spinning={loading && items.length === 0}>
        {items.length === 0 ? (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无消息" />
        ) : (
          <>
            <List
              split={false}
              dataSource={items}
              renderItem={(item) => {
                const selected = selectedId === item.id;
                const meta = TYPE_META[item.type];
                const hasAction = item.action.type !== 'none';
                // 访问申请与审批邮件一致：直接给出「前往处理」，不必先展开消息。
                const isGrantRequest = item.type === 'grant_request'
                  && item.action.type === 'grants';
                const actionLabel = isGrantRequest
                  ? '前往处理'
                  : item.action.type === 'project'
                    ? '查看项目'
                    : item.action.type === 'changelog'
                      ? '查看更新日志'
                      : item.action.type === 'grants'
                        ? '查看访问申请'
                        : '查看';
                return (
                  <List.Item style={{ padding: 0, marginBottom: 10 }}>
                    <div
                      id={`notification-${item.id}`}
                      className={`notification-item${selected ? ' is-selected' : ''}${item.readAt ? '' : ' is-unread'}`}
                      role="button"
                      tabIndex={0}
                      onClick={() => onSelect(item)}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter' || event.key === ' ') {
                          event.preventDefault();
                          onSelect(item);
                        }
                      }}
                    >
                      <div className="notification-item-heading">
                        <Space size={6} wrap>
                          {!item.readAt && <Badge status="processing" />}
                          <Text strong={!item.readAt}>{item.title}</Text>
                          <Tag color={meta.color}>{meta.label}</Tag>
                        </Space>
                        <Text type="secondary" className="notification-item-time">
                          {formatExact(item.createdAt)}
                        </Text>
                      </div>
                      <Paragraph className="notification-item-summary" ellipsis={selected ? false : { rows: 2 }}>
                        {item.summary}
                      </Paragraph>
                      {isGrantRequest && (
                        <Button
                          type="primary"
                          size="small"
                          style={{ marginTop: 4 }}
                          onClick={(event) => {
                            event.stopPropagation();
                            onAction(item);
                          }}
                        >
                          {actionLabel}
                        </Button>
                      )}
                      {selected && (
                        <div className="notification-item-detail">
                          <Paragraph style={{ whiteSpace: 'pre-line', marginBottom: hasAction && !isGrantRequest ? 12 : 0 }}>
                            {item.detail || item.summary}
                          </Paragraph>
                          {hasAction && !isGrantRequest && (
                            <Button
                              type="primary"
                              size="small"
                              onClick={(event) => {
                                event.stopPropagation();
                                onAction(item);
                              }}
                            >
                              {actionLabel}
                            </Button>
                          )}
                        </div>
                      )}
                    </div>
                  </List.Item>
                );
              }}
            />
            {total > pageSize && (
              <Pagination
                current={page}
                pageSize={pageSize}
                total={total}
                showSizeChanger={false}
                hideOnSinglePage
                responsive
                onChange={onPageChange}
                style={{ display: 'flex', justifyContent: 'center', marginTop: 16 }}
              />
            )}
          </>
        )}
      </Spin>
    </ResponsiveDrawer>
  );
}
