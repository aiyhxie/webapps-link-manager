import type { MouseEvent as ReactMouseEvent, ReactNode } from 'react';
import { Modal, Popconfirm } from 'antd';
import type { PopconfirmProps } from 'antd';
import { useMobile } from '../hooks/useMobile';

export type ResponsivePopconfirmProps = Pick<
  PopconfirmProps,
  | 'children'
  | 'title'
  | 'description'
  | 'okText'
  | 'cancelText'
  | 'okButtonProps'
  | 'onConfirm'
  | 'onCancel'
  | 'disabled'
>;

function resolveContent(content: ReactNode | (() => ReactNode)): ReactNode {
  return typeof content === 'function' ? content() : content;
}

export default function ResponsivePopconfirm({
  children,
  title,
  description,
  okText,
  cancelText,
  okButtonProps,
  onConfirm,
  onCancel,
  disabled,
}: ResponsivePopconfirmProps) {
  const isMobile = useMobile();
  const [modal, contextHolder] = Modal.useModal();

  if (!isMobile) {
    return (
      <>
        {contextHolder}
        <Popconfirm
          title={title}
          description={description}
          okText={okText}
          cancelText={cancelText}
          okButtonProps={okButtonProps}
          onConfirm={onConfirm}
          onCancel={onCancel}
          disabled={disabled}
        >
          {children}
        </Popconfirm>
      </>
    );
  }

  if (disabled) return <>{contextHolder}{children}</>;

  const handleClickCapture = (event: ReactMouseEvent<HTMLSpanElement>) => {
    event.preventDefault();
    event.stopPropagation();
    modal.confirm({
      title: resolveContent(title),
      content: description === undefined ? undefined : resolveContent(description),
      okText,
      cancelText,
      okButtonProps,
      onOk: () => onConfirm?.(),
      onCancel: () => onCancel?.(),
    });
  };

  return (
    <>
      {contextHolder}
      <span
        className="responsive-popconfirm-trigger"
        style={{ display: 'contents' }}
        onClickCapture={handleClickCapture}
      >
        {children}
      </span>
    </>
  );
}
