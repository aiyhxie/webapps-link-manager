import { useEffect, useId, useRef } from 'react';
import type { KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent } from 'react';
import { Drawer, theme } from 'antd';
import type { DrawerProps } from 'antd';
import { useMobile } from '../hooks/useMobile';
import '../styles/responsive-drawer.css';

const openDrawerStack: string[] = [];
const DIRECTION_LOCK_DISTANCE = 8;
const CLOSE_DISTANCE_RATIO = 0.22;
const CLOSE_VELOCITY = 0.6;
const SPRING_DURATION = 220;
const HANDLE_CLICK_SUPPRESSION_MS = 500;
const DEFAULT_MOBILE_HEIGHT = typeof CSS !== 'undefined' && CSS.supports('height', '100dvh')
  ? '100dvh'
  : '100vh';
const INTERACTIVE_SELECTOR = [
  'input',
  'textarea',
  'select',
  'button',
  'a',
  '[contenteditable]:not([contenteditable="false"])',
].join(',');

type GestureDirection = 'pending' | 'horizontal' | 'up' | 'down';

interface GestureState {
  startX: number;
  startY: number;
  currentY: number;
  startTime: number;
  direction: GestureDirection;
  source: 'handle' | 'content';
  scrollContainer: HTMLElement | null;
}

interface PointerGestureState extends GestureState {
  pointerId: number;
}

interface TouchGestureState extends GestureState {
  touchId: number;
}

export interface ResponsiveDrawerProps extends Omit<DrawerProps, 'onClose'> {
  onClose?: () => void;
  mobileHeight?: number | string;
  swipeToClose?: boolean;
}

function removeFromOpenStack(id: string) {
  const index = openDrawerStack.lastIndexOf(id);
  if (index >= 0) openDrawerStack.splice(index, 1);
}

function isTopDrawer(id: string): boolean {
  return openDrawerStack[openDrawerStack.length - 1] === id;
}

function findNearestVerticalScroller(target: HTMLElement, boundary: HTMLElement): HTMLElement | null {
  let current: HTMLElement | null = target;
  while (current && current !== boundary) {
    const { overflowY } = window.getComputedStyle(current);
    if (/(auto|scroll)/.test(overflowY) && current.scrollHeight > current.clientHeight) {
      return current;
    }
    current = current.parentElement;
  }
  return null;
}

function isInteractiveTarget(target: HTMLElement, boundary: HTMLElement): boolean {
  const interactive = target.closest<HTMLElement>(INTERACTIVE_SELECTOR);
  return !!interactive && interactive !== boundary && boundary.contains(interactive);
}

function findTouch(touches: TouchList, touchId: number): Touch | null {
  for (let index = 0; index < touches.length; index += 1) {
    const touch = touches.item(index);
    if (touch?.identifier === touchId) return touch;
  }
  return null;
}

export default function ResponsiveDrawer({
  onClose,
  mobileHeight = DEFAULT_MOBILE_HEIGHT,
  swipeToClose = true,
  placement,
  width,
  height,
  push,
  rootClassName,
  drawerRender,
  afterOpenChange,
  open,
  ...drawerProps
}: ResponsiveDrawerProps) {
  const isMobile = useMobile();
  const { token } = theme.useToken();
  const drawerId = useId();
  const surfaceRef = useRef<HTMLDivElement>(null);
  const pointerGestureRef = useRef<PointerGestureState | null>(null);
  const touchGestureRef = useRef<TouchGestureState | null>(null);
  const resetTimerRef = useRef<number | undefined>(undefined);
  const lastHandleDragAtRef = useRef(0);

  const clearResetTimer = () => {
    if (resetTimerRef.current !== undefined) {
      window.clearTimeout(resetTimerRef.current);
      resetTimerRef.current = undefined;
    }
  };

  const resetSurface = (animate: boolean) => {
    const surface = surfaceRef.current;
    if (!surface) return;
    clearResetTimer();
    surface.style.transition = animate ? `transform ${SPRING_DURATION}ms cubic-bezier(0.2, 0.8, 0.2, 1)` : 'none';
    surface.style.transform = 'translate3d(0, 0, 0)';
    if (animate) {
      resetTimerRef.current = window.setTimeout(() => {
        if (surfaceRef.current === surface) surface.style.transition = '';
        resetTimerRef.current = undefined;
      }, SPRING_DURATION);
    } else {
      surface.style.transition = '';
    }
  };

  const canStartGesture = () => (
    isMobile && swipeToClose && !!open && isTopDrawer(drawerId)
  );

  const createGesture = (
    target: HTMLElement,
    startX: number,
    startY: number,
    startTime: number,
  ): GestureState | null => {
    const surface = surfaceRef.current;
    if (!surface || !canStartGesture()) return null;

    const fromHandle = !!target.closest('.responsive-drawer-handle');
    if (!fromHandle && isInteractiveTarget(target, surface)) return null;

    const scrollContainer = fromHandle ? null : findNearestVerticalScroller(target, surface);
    if (!fromHandle && scrollContainer && scrollContainer.scrollTop > 0) return null;

    clearResetTimer();
    return {
      startX,
      startY,
      currentY: startY,
      startTime,
      direction: 'pending',
      source: fromHandle ? 'handle' : 'content',
      scrollContainer,
    };
  };

  const updateGesture = (gesture: GestureState, currentX: number, currentY: number): boolean => {
    const surface = surfaceRef.current;
    if (!surface || !isTopDrawer(drawerId)) return false;

    const deltaX = currentX - gesture.startX;
    const deltaY = currentY - gesture.startY;
    gesture.currentY = currentY;

    if (gesture.direction === 'pending') {
      if (Math.max(Math.abs(deltaX), Math.abs(deltaY)) < DIRECTION_LOCK_DISTANCE) return false;
      if (Math.abs(deltaX) > Math.abs(deltaY)) {
        gesture.direction = 'horizontal';
        if (gesture.source === 'handle') lastHandleDragAtRef.current = Date.now();
        return false;
      }
      if (deltaY <= 0) {
        gesture.direction = 'up';
        if (gesture.source === 'handle') lastHandleDragAtRef.current = Date.now();
        return false;
      }
      if (gesture.source === 'content' && gesture.scrollContainer && gesture.scrollContainer.scrollTop > 0) {
        gesture.direction = 'up';
        return false;
      }
      gesture.direction = 'down';
      if (gesture.source === 'handle') lastHandleDragAtRef.current = Date.now();
    }

    if (gesture.direction !== 'down') return false;
    surface.style.transition = 'none';
    surface.style.transform = `translate3d(0, ${Math.max(0, deltaY)}px, 0)`;
    return true;
  };

  const completeGesture = (gesture: GestureState, endTime: number, cancelled: boolean) => {
    const surface = surfaceRef.current;
    if (!surface) return;
    if (gesture.source === 'handle' && gesture.direction === 'down') {
      lastHandleDragAtRef.current = Date.now();
    }
    if (gesture.direction !== 'down' || cancelled) {
      resetSurface(gesture.direction === 'down');
      return;
    }

    const distance = Math.max(0, gesture.currentY - gesture.startY);
    const elapsed = Math.max(1, endTime - gesture.startTime);
    const velocity = distance / elapsed;
    const shouldClose = distance >= surface.getBoundingClientRect().height * CLOSE_DISTANCE_RATIO
      || velocity >= CLOSE_VELOCITY;

    if (!shouldClose) {
      resetSurface(true);
      return;
    }

    clearResetTimer();
    surface.style.transition = `transform ${SPRING_DURATION}ms ease-out`;
    surface.style.transform = `translate3d(0, ${surface.getBoundingClientRect().height}px, 0)`;
    onClose?.();
  };

  useEffect(() => {
    if (!open) {
      removeFromOpenStack(drawerId);
      return;
    }
    removeFromOpenStack(drawerId);
    openDrawerStack.push(drawerId);
    return () => removeFromOpenStack(drawerId);
  }, [drawerId, open]);

  useEffect(() => () => {
    clearResetTimer();
    removeFromOpenStack(drawerId);
  }, [drawerId]);

  useEffect(() => {
    const surface = surfaceRef.current;
    if (!surface || !isMobile || !swipeToClose || !open) return;

    const handleTouchStart = (event: TouchEvent) => {
      if (event.touches.length !== 1) return;
      const touch = event.touches.item(0);
      const target = event.target as HTMLElement | null;
      if (!touch || !target) return;
      const gesture = createGesture(target, touch.clientX, touch.clientY, event.timeStamp);
      touchGestureRef.current = gesture ? { ...gesture, touchId: touch.identifier } : null;
    };

    const handleTouchMove = (event: TouchEvent) => {
      const gesture = touchGestureRef.current;
      if (!gesture) return;
      const touch = findTouch(event.touches, gesture.touchId);
      if (!touch) return;
      const claimed = updateGesture(gesture, touch.clientX, touch.clientY);
      if (gesture.direction === 'horizontal' || gesture.direction === 'up') {
        touchGestureRef.current = null;
        return;
      }
      if (claimed) event.preventDefault();
    };

    const finishTouch = (event: TouchEvent, cancelled: boolean) => {
      const gesture = touchGestureRef.current;
      if (!gesture) return;
      const touch = findTouch(event.changedTouches, gesture.touchId);
      if (!touch && !cancelled) return;
      if (touch) gesture.currentY = touch.clientY;
      touchGestureRef.current = null;
      completeGesture(gesture, event.timeStamp, cancelled);
    };

    const handleTouchEnd = (event: TouchEvent) => finishTouch(event, false);
    const handleTouchCancel = (event: TouchEvent) => finishTouch(event, true);
    surface.addEventListener('touchstart', handleTouchStart, { passive: true });
    surface.addEventListener('touchmove', handleTouchMove, { passive: false });
    surface.addEventListener('touchend', handleTouchEnd, { passive: true });
    surface.addEventListener('touchcancel', handleTouchCancel, { passive: true });
    return () => {
      surface.removeEventListener('touchstart', handleTouchStart);
      surface.removeEventListener('touchmove', handleTouchMove);
      surface.removeEventListener('touchend', handleTouchEnd);
      surface.removeEventListener('touchcancel', handleTouchCancel);
      touchGestureRef.current = null;
    };
  }, [drawerId, isMobile, open, swipeToClose]);

  const handlePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.pointerType === 'touch' || !event.isPrimary || event.button !== 0) return;
    const target = event.target as HTMLElement;
    const gesture = createGesture(target, event.clientX, event.clientY, event.timeStamp);
    pointerGestureRef.current = gesture ? { ...gesture, pointerId: event.pointerId } : null;
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const gesture = pointerGestureRef.current;
    const surface = surfaceRef.current;
    if (!gesture || !surface || event.pointerId !== gesture.pointerId) return;
    const claimed = updateGesture(gesture, event.clientX, event.clientY);
    if (gesture.direction === 'horizontal' || gesture.direction === 'up') {
      pointerGestureRef.current = null;
      return;
    }
    if (claimed) {
      event.preventDefault();
      if (!surface.hasPointerCapture(event.pointerId)) surface.setPointerCapture(event.pointerId);
    }
  };

  const finishPointerGesture = (event: ReactPointerEvent<HTMLDivElement>, cancelled = false) => {
    const gesture = pointerGestureRef.current;
    const surface = surfaceRef.current;
    if (!gesture || !surface || event.pointerId !== gesture.pointerId) return;
    pointerGestureRef.current = null;
    if (surface.hasPointerCapture(event.pointerId)) surface.releasePointerCapture(event.pointerId);
    gesture.currentY = event.clientY;
    completeGesture(gesture, event.timeStamp, cancelled);
  };

  const handleAfterOpenChange = (nextOpen: boolean) => {
    if (!nextOpen) resetSurface(false);
    afterOpenChange?.(nextOpen);
  };

  const handleHandleClick = () => {
    if (Date.now() - lastHandleDragAtRef.current < HANDLE_CLICK_SUPPRESSION_MS) return;
    if (canStartGesture()) onClose?.();
  };

  const handleHandleKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      if (canStartGesture()) onClose?.();
    }
  };

  const combinedRootClassName = isMobile
    ? [rootClassName, 'responsive-drawer', 'responsive-drawer-mobile'].filter(Boolean).join(' ')
    : rootClassName;

  const renderPanel: DrawerProps['drawerRender'] = (panel) => {
    const callerPanel = drawerRender ? drawerRender(panel) : panel;
    return (
      <div
        ref={surfaceRef}
        className="responsive-drawer-surface"
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={finishPointerGesture}
        onPointerCancel={(event) => finishPointerGesture(event, true)}
      >
        {isMobile && (
          <div
            className="responsive-drawer-handle"
            role="button"
            tabIndex={0}
            aria-label="下拉关闭抽屉"
            onClick={handleHandleClick}
            onKeyDown={handleHandleKeyDown}
            style={{ background: token.colorBgElevated, color: token.colorTextQuaternary }}
          >
            <span aria-hidden="true" />
          </div>
        )}
        <div className="responsive-drawer-panel">{callerPanel}</div>
      </div>
    );
  };

  return (
    <Drawer
      {...drawerProps}
      open={open}
      onClose={() => onClose?.()}
      placement={isMobile ? 'bottom' : (placement ?? 'right')}
      {...(isMobile
        ? { height: mobileHeight, push: false }
        : { width, height, push })}
      rootClassName={combinedRootClassName || undefined}
      drawerRender={renderPanel}
      afterOpenChange={handleAfterOpenChange}
    />
  );
}
