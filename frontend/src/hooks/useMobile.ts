import { useSyncExternalStore } from 'react';

const MOBILE_MEDIA_QUERY = '(max-width: 768px)';

function subscribe(callback: () => void): () => void {
  const media = window.matchMedia(MOBILE_MEDIA_QUERY);
  media.addEventListener('change', callback);
  return () => media.removeEventListener('change', callback);
}

function getSnapshot(): boolean {
  return window.matchMedia(MOBILE_MEDIA_QUERY).matches;
}

/** 与 CSS 的 768px 主布局断点完全一致。服务端快照按桌面处理。 */
export function useMobile(): boolean {
  return useSyncExternalStore(subscribe, getSnapshot, () => false);
}
