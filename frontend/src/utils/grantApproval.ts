import { message } from 'antd';
import { api } from '../api';

export interface OpenApprovalResult {
  /** 处理页面是否已经打开 */
  opened: boolean;
  /** 申请已经被别人处理过：调用方通常应改为打开记录供查看 */
  handled: boolean;
}

/**
 * 站内「前往处理」：向服务端换取这条申请的处理链接，并在新标签页打开。
 *
 * 打开的是与审批邮件里「前往处理」完全相同的确认页（先只读展示，再由审批人
 * 点击批准或拒绝），所以站内入口与邮件入口的行为、审计记录保持一致。
 *
 * 先同步打开一个空白标签、拿到链接后再跳转：如果等异步请求返回之后才
 * window.open，浏览器会把它当成脱离用户操作的弹窗而拦截。空白标签被拦截时，
 * 退回到在当前页面打开。
 */
export async function openGrantApproval(
  projectKey: string,
  applicantId: string,
): Promise<OpenApprovalResult> {
  const popup = window.open('about:blank', '_blank');
  const res = await api.getGrantApprovalLink(projectKey, applicantId);
  if (res.success && res.path) {
    if (popup) {
      popup.opener = null;
      popup.location.href = res.path;
    } else {
      window.location.href = res.path;
    }
    return { opened: true, handled: false };
  }
  popup?.close();
  const reason = res.message || '无法打开处理页面';
  message.warning(reason);
  return { opened: false, handled: reason.includes('已被处理') };
}
