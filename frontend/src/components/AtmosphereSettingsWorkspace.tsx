import { useEffect, useRef, useState } from 'react';
import {
  Alert, Button, ConfigProvider, Modal, Segmented, Select, Slider, Space, Tag, Tooltip,
  Typography, message, theme as antdTheme,
} from 'antd';
import {
  CloseOutlined, DeleteOutlined, LeftOutlined, RightOutlined, UploadOutlined,
} from '@ant-design/icons';
import { api } from '../api';
import {
  THEME_ASSET_DEFAULT_SCALE, THEME_ASSET_SCALE_MAX, THEME_ASSET_SCALE_MIN,
  computeThemeAssetFitScale,
} from '../theme';
import type {
  ThemeAsset, ThemeAssetPositionX, ThemeAssetPositionY, ThemeAssetSlot, ThemeAssets,
  ThemePreview, ThemeScheme, ThemeSchemeCatalog,
} from '../types';

const { Text, Title } = Typography;

const ASSET_SLOTS: Array<{
  slot: ThemeAssetSlot;
  label: string;
  description: string;
  supportsPosition: boolean;
  supportsVerticalPosition: boolean;
  /** 该槛位在主页面的展示区域尺寸，用于计算「刚好完整显示」的初始缩放比例。 */
  fitBox: { width: number; height: number };
}> = [
  {
    slot: 'logo', label: '系统 Logo',
    description: '固定显示为当前导航 Logo 高度，自动等比缩放；未上传时使用系统内置 Logo。',
    supportsPosition: false, supportsVerticalPosition: false, fitBox: { width: 0, height: 28 },
  },
  {
    slot: 'navAtmosphere', label: '导航栏氛围图',
    description: '展示在搜索框与消息入口之间，左右各保留 10px 间距，支持九宫格定位。',
    supportsPosition: true, supportsVerticalPosition: true, fitBox: { width: 320, height: 66 },
  },
  {
    slot: 'uploadCardAtmosphere', label: '上传新项目卡片背景',
    description: '展示在“上传新项目”卡片区域内，支持九宫格定位与展示比例缩放。',
    supportsPosition: true, supportsVerticalPosition: true, fitBox: { width: 300, height: 140 },
  },
];

/** 读取图片文件的原始像素尺寸；用于计算「刚好完整显示」的初始等比缩放比例。 */
function readImageNaturalSize(file: File): Promise<{ width: number; height: number }> {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      const size = { width: img.naturalWidth, height: img.naturalHeight };
      URL.revokeObjectURL(url);
      resolve(size);
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error('图片解码失败'));
    };
    img.src = url;
  });
}

const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value));

/**
 * 用本地覆盖值临时替换某个槛位的渲染信息，供落盘完成前的即时预览使用：
 * - url/width/height：选中文件后立即生成的本地 blob 与其真实像素尺寸，不等
 *   服务器解码/规范化/CAS 落盘往返。width/height 必须是真实值而不能随便给
 *   1×1 占位 —— 渲染模型现在直接用 `图片原始尺寸 × scale%` 算精确像素宽高，
 *   1×1 会让预览图小到肉眼不可见，等于「看起来没有效果」。
 * - scale：拖动缩放滑块过程中的实时值，不等 onChangeComplete 才触发的服务器
 *   请求 —— 这样左侧主页面（Header/上传卡）能跟手实时反映拖动效果。
 * id 只是占位（渲染不读这个字段），从不上报服务器；未被覆盖的字段沿用当前
 * 已保存值。
 */
function withPendingAssetOverride(
  baseAssets: ThemeAssets, slot: ThemeAssetSlot,
  overrides: { url?: string; width?: number; height?: number; scale?: number },
): ThemeAssets {
  const previous = baseAssets[slot];
  const url = overrides.url ?? previous?.url;
  if (!url) return baseAssets; // 没有真实图片时不构造占位资源，避免 img src 为空
  const placeholder: ThemeAsset = {
    id: previous?.id || 'pending-preview',
    url,
    width: overrides.width ?? previous?.width ?? 1,
    height: overrides.height ?? previous?.height ?? 1,
    positionX: previous?.positionX ?? 'center',
    positionY: previous?.positionY ?? 'center',
    scale: overrides.scale ?? previous?.scale ?? THEME_ASSET_DEFAULT_SCALE,
  };
  return { ...baseAssets, [slot]: placeholder };
}

const STABLE_WORKSPACE_THEME = {
  algorithm: antdTheme.defaultAlgorithm,
  token: {
    colorPrimary: '#1677ff', colorBgBase: '#f4f6fb', colorBgContainer: '#ffffff',
    colorBgElevated: '#ffffff', colorText: '#141414', colorTextSecondary: '#595959',
    colorBorder: '#d9d9d9', colorSplit: '#f0f0f0', borderRadius: 8,
  },
};

interface ThemeAssetSlotEditorProps {
  slot: ThemeAssetSlot;
  label: string;
  description: string;
  asset: ThemeAsset | null;
  /** 选中文件后立即生成的本地 blob 预览，不等服务器解码/规范化/CAS 落盘的往返。 */
  pendingPreviewUrl?: string;
  supportsPosition: boolean;
  supportsVerticalPosition: boolean;
  disabled: boolean;
  busy: boolean;
  onUpload: (slot: ThemeAssetSlot, file: File) => void;
  onDelete: (slot: ThemeAssetSlot) => void;
  onPositionChange: (
    slot: Exclude<ThemeAssetSlot, 'logo'>,
    positionX: ThemeAssetPositionX,
    positionY: ThemeAssetPositionY | undefined,
  ) => void;
  /** 拖动过程中每帧触发，仅驱动主界面/本组件预览，不请求服务器。 */
  onScalePreview: (slot: Exclude<ThemeAssetSlot, 'logo'>, scale: number) => void;
  /** 松开滑块把柄时触发一次，落盘到服务器。 */
  onScaleCommit: (slot: Exclude<ThemeAssetSlot, 'logo'>, scale: number) => void;
}

function ThemeAssetSlotEditor({
  slot, label, description, asset, pendingPreviewUrl, supportsPosition,
  supportsVerticalPosition, disabled, busy, onUpload, onDelete, onPositionChange,
  onScalePreview, onScaleCommit,
}: ThemeAssetSlotEditorProps) {
  const inputRef = useRef<HTMLInputElement>(null);
  const positionX = asset?.positionX ?? 'center';
  const positionY = asset?.positionY ?? 'center';
  const previewUrl = pendingPreviewUrl || asset?.url;
  // 滑块本地态：拖动中显示的数值必须跟手，不能等服务器确认后才刷新，否则拖动
  // 时会有明显的“回弹”感。资产切换（比如换了新图或方案）时需要重新对齐服务
  // 器已保存的值，用 asset?.id 作为依赖信号。
  const savedScale = asset?.scale ?? THEME_ASSET_DEFAULT_SCALE;
  const [draftScale, setDraftScale] = useState(savedScale);
  useEffect(() => setDraftScale(savedScale), [savedScale, asset?.id]);

  return (
    <section className="theme-workspace-asset-slot" aria-label={label}>
      <div className="theme-workspace-asset-heading">
        <div>
          <Text strong>{label}</Text>
          <Text type="secondary">{description}</Text>
        </div>
        <Tag color={asset ? 'green' : 'default'}>{asset ? '已上传' : '使用默认/未设置'}</Tag>
      </div>

      {previewUrl && (
        <div className="theme-workspace-asset-preview">
          <img src={previewUrl} alt="" aria-hidden="true" draggable={false} />
          <Text type="secondary">
            {pendingPreviewUrl
              ? '本地预览中，正在保存到服务器…'
              : `${asset!.width} × ${asset!.height}px · 已规范化为 WebP`}
          </Text>
        </div>
      )}

      <input
        ref={inputRef}
        type="file"
        accept="image/png,image/jpeg,image/webp"
        tabIndex={-1}
        style={{ display: 'none' }}
        onChange={(event) => {
          const file = event.target.files?.[0];
          event.target.value = '';
          if (file) onUpload(slot, file);
        }}
      />
      <Space wrap className="theme-workspace-asset-actions">
        <Button
          icon={<UploadOutlined />}
          loading={busy}
          disabled={disabled}
          onClick={() => inputRef.current?.click()}
        >
          {asset ? '替换图片' : '上传图片'}
        </Button>
        {asset && (
          <Button danger icon={<DeleteOutlined />} disabled={disabled} onClick={() => onDelete(slot)}>
            删除图片
          </Button>
        )}
      </Space>

      {supportsPosition && (
        <>
          <div className="theme-workspace-asset-scale">
            <div className="theme-workspace-asset-scale-label">
              <Text type="secondary">展示比例</Text>
              <Text type="secondary">{draftScale}%</Text>
            </div>
            <Slider
              min={THEME_ASSET_SCALE_MIN}
              max={THEME_ASSET_SCALE_MAX}
              value={draftScale}
              disabled={disabled || !asset}
              tooltip={{ formatter: (value) => `${value}%` }}
              onChange={(value) => {
                setDraftScale(value);
                onScalePreview(slot as Exclude<ThemeAssetSlot, 'logo'>, value);
              }}
              onChangeComplete={(value) => onScaleCommit(slot as Exclude<ThemeAssetSlot, 'logo'>, value)}
            />
            <Text className="theme-workspace-asset-hint" type="secondary">
              100% 为图片原始像素尺寸，0~200% 直接按此百分比缩放；初始值已按展示区域自动算好合适比例，超出展示区域的部分会被裁切。
            </Text>
          </div>
          <div className="theme-workspace-asset-position">
            <Text type="secondary">展示位置</Text>
            <div className="theme-workspace-asset-position-row">
              <Text>横向</Text>
              <Segmented
                size="small"
                value={positionX}
                disabled={disabled || !asset}
                options={[
                  { value: 'left', label: '左' },
                  { value: 'center', label: '中' },
                  { value: 'right', label: '右' },
                ]}
                onChange={(value) => onPositionChange(
                  slot as Exclude<ThemeAssetSlot, 'logo'>,
                  value as ThemeAssetPositionX,
                  supportsVerticalPosition ? positionY : undefined,
                )}
              />
            </div>
            {supportsVerticalPosition && (
              <div className="theme-workspace-asset-position-row">
                <Text>纵向</Text>
                <Segmented
                  size="small"
                  value={positionY}
                  disabled={disabled || !asset}
                  options={[
                    { value: 'top', label: '上' },
                    { value: 'center', label: '中' },
                    { value: 'bottom', label: '下' },
                  ]}
                  onChange={(value) => onPositionChange(
                    slot as Exclude<ThemeAssetSlot, 'logo'>,
                    positionX,
                    value as ThemeAssetPositionY,
                  )}
                />
              </div>
            )}
          </div>
        </>
      )}
      <Text className="theme-workspace-asset-hint" type="secondary" aria-live="polite">
        {asset ? '图片、替换、删除、展示位置与比例会立即保存到当前方案。' : '仅支持 PNG、JPEG、WebP 静态图片，最大 5 MiB。'}
      </Text>
    </section>
  );
}

interface Props {
  catalog: ThemeSchemeCatalog;
  collapsed: boolean;
  onCollapsedChange: (collapsed: boolean) => void;
  onClose: () => void;
  onPreview: (value: ThemePreview) => void;
  onCatalogChanged: (catalog: ThemeSchemeCatalog) => void;
}

function schemeFrom(catalog: ThemeSchemeCatalog, schemeId: string): ThemeScheme {
  return catalog.schemes.find(scheme => scheme.id === schemeId)
    || catalog.schemes.find(scheme => scheme.id === catalog.activeSchemeId)
    || catalog.schemes[0];
}

/**
 * 氛围图配置工作台：只负责三张图片资源（Logo/导航栏氛围图/上传新项目卡片背景），
 * 不涉及配色草稿，所以不存在“未保存修改”的概念 —— 每次上传/调整位置/删除都是
 * 独立的即时保存操作，直接对当前选中方案的 CAS revision 生效。
 */
export default function AtmosphereSettingsWorkspace({
  catalog, collapsed, onCollapsedChange, onClose, onPreview, onCatalogChanged,
}: Props) {
  const [modal, contextHolder] = Modal.useModal();
  const initialScheme = schemeFrom(catalog, catalog.activeSchemeId);
  const [selectedSchemeId, setSelectedSchemeId] = useState(initialScheme.id);
  const [assetBusySlot, setAssetBusySlot] = useState<ThemeAssetSlot | null>(null);
  const [saveError, setSaveError] = useState('');
  // 选中文件后立即生成的本地 blob 预览：key 为槛位，value 为 URL.createObjectURL
  // 结果。不等服务器解码/规范化/CAS 落盘的往返，图片选中即可在画布与缩略图上
  // 看到效果；服务器返回真实资源后立刻回收 blob 并切回受控 URL。
  const [pendingPreviewUrls, setPendingPreviewUrls] = useState<Partial<Record<ThemeAssetSlot, string>>>({});
  const pendingPreviewUrlsRef = useRef(pendingPreviewUrls);
  pendingPreviewUrlsRef.current = pendingPreviewUrls;
  // 本地 blob 的真实像素尺寸；渲染模型用「图片原始尺寸 × scale%」算精确
  // 像素宽高，缺这个信息会让预览图缩成 1×1 不可见。
  const pendingPreviewSizesRef = useRef<Partial<Record<ThemeAssetSlot, { width: number; height: number }>>>({});
  // 拖动缩放滑块过程中的临时值：只驱动预览，never 提交请求。onChangeComplete
  // 落盘成功后清空，交回到方案里已保存的 scale。
  const [scalePreviewOverrides, setScalePreviewOverrides] = useState<Partial<Record<ThemeAssetSlot, number>>>({});
  const scalePreviewOverridesRef = useRef(scalePreviewOverrides);
  scalePreviewOverridesRef.current = scalePreviewOverrides;

  // 组件卸载（关闭工作台）时统一回收所有尚未清理的 blob，避免内存泄漏。
  useEffect(() => () => {
    Object.values(pendingPreviewUrlsRef.current).forEach((url) => {
      if (url) URL.revokeObjectURL(url);
    });
  }, []);

  const selectedScheme = schemeFrom(catalog, selectedSchemeId);
  const assetActionBusy = assetBusySlot !== null;

  const preview = (assets: ThemeAssets = selectedScheme.assets) => {
    // 任何一次 preview 调用都要叠加当前所有「本地待落盘」的覆盖值（blob URL
    // 和/或拖动中的缩放比例），这样 adoptCatalog 等原本就会覆盖 assets 的调用
    // 不会把刚选中、尚未保存成功的图片或正在拖动的缩放效果从主界面预览里冲掉。
    const slots = new Set<ThemeAssetSlot>([
      ...Object.keys(pendingPreviewUrlsRef.current) as ThemeAssetSlot[],
      ...Object.keys(scalePreviewOverridesRef.current) as ThemeAssetSlot[],
    ]);
    const overlaid = Array.from(slots).reduce((acc, slot) => withPendingAssetOverride(acc, slot, {
      url: pendingPreviewUrlsRef.current[slot],
      width: pendingPreviewSizesRef.current[slot]?.width,
      height: pendingPreviewSizesRef.current[slot]?.height,
      scale: scalePreviewOverridesRef.current[slot],
    }), assets);
    onPreview({ settings: selectedScheme.settings, assets: clone(overlaid) });
  };

  /** 选中文件后立即生效：本地 blob 同时驱动侧栏缩略图与主界面实时预览。 */
  const setPendingAssetPreview = (
    slot: ThemeAssetSlot, url: string, naturalSize: { width: number; height: number },
  ) => {
    pendingPreviewUrlsRef.current = { ...pendingPreviewUrlsRef.current, [slot]: url };
    pendingPreviewSizesRef.current = { ...pendingPreviewSizesRef.current, [slot]: naturalSize };
    setPendingPreviewUrls(pendingPreviewUrlsRef.current);
    preview();
  };

  /** 服务器落盘完成（成功/失败均需要）或用户取消操作后，回收本地 blob。 */
  const clearPendingAssetPreview = (slot: ThemeAssetSlot) => {
    const current = pendingPreviewUrlsRef.current[slot];
    if (!current) return;
    URL.revokeObjectURL(current);
    const next = { ...pendingPreviewUrlsRef.current };
    delete next[slot];
    pendingPreviewUrlsRef.current = next;
    const nextSizes = { ...pendingPreviewSizesRef.current };
    delete nextSizes[slot];
    pendingPreviewSizesRef.current = nextSizes;
    setPendingPreviewUrls(next);
    preview();
  };

  /** 拖动滑块过程中每帧调用：只更新本地预览，不发请求。 */
  const setScalePreview = (slot: ThemeAssetSlot, scale: number) => {
    scalePreviewOverridesRef.current = { ...scalePreviewOverridesRef.current, [slot]: scale };
    setScalePreviewOverrides(scalePreviewOverridesRef.current);
    preview();
  };

  /** 服务器落盘完成（成功/失败均需要）后清空临时缩放覆盖，交回已保存的值。 */
  const clearScalePreview = (slot: ThemeAssetSlot) => {
    if (!(slot in scalePreviewOverridesRef.current)) return;
    const next = { ...scalePreviewOverridesRef.current };
    delete next[slot];
    scalePreviewOverridesRef.current = next;
    setScalePreviewOverrides(next);
    preview();
  };

  const adoptCatalog = (nextCatalog: ThemeSchemeCatalog, preferredSchemeId = selectedScheme.id) => {
    const nextScheme = schemeFrom(nextCatalog, preferredSchemeId);
    setSelectedSchemeId(nextScheme.id);
    setSaveError('');
    onCatalogChanged(nextCatalog);
    preview(nextScheme.assets);
  };

  const selectScheme = (schemeId: string) => {
    if (schemeId === selectedScheme.id || assetActionBusy) return;
    const nextScheme = schemeFrom(catalog, schemeId);
    setSelectedSchemeId(nextScheme.id);
    setSaveError('');
    preview(nextScheme.assets);
  };

  const requestClose = () => {
    onClose();
  };

  const handleCatalogFailure = (
    response: { message?: string; data?: ThemeSchemeCatalog },
    fallback: string,
  ) => {
    const error = response.message || fallback;
    setSaveError(error);
    if (response.data && error.includes('其他管理员')) {
      modal.confirm({
        title: '外观方案已被其他管理员更新',
        content: '重新载入会显示管理员最新保存的方案。',
        okText: '重新载入',
        cancelText: '取消',
        onOk: () => adoptCatalog(response.data!, selectedScheme.id),
      });
    } else {
      message.error(error);
    }
  };

  const uploadAsset = async (slot: ThemeAssetSlot, file: File) => {
    const previous = selectedScheme.assets[slot];
    const definition = ASSET_SLOTS.find(item => item.slot === slot);
    const supportsVertical = definition?.supportsVerticalPosition;
    // 每次上传/替换都是一张新图，先按其真实像素尺寸与该槛位的展示区域计算
    // 「刚好完整显示」的等比缩放值作为初始比例，而不是不分尺寸统一给 100%——
    // 100% 只是「原始像素」，对一张远大于展示区域的图片来说初始效果是被
    // 严重裁切，不直观。读取失败（极少见，比如浏览器不支持该编码）时回退到
    // THEME_ASSET_DEFAULT_SCALE，不阻断上传流程；同一份读取结果也用于本地
    // blob 预览的真实尺寸（渲染模型需要真实像素宽高才能正确显示，不能给
    // 1×1 占位）。
    let initialScale = THEME_ASSET_DEFAULT_SCALE;
    let naturalSize = { width: 1, height: 1 };
    if (definition && slot !== 'logo') {
      try {
        naturalSize = await readImageNaturalSize(file);
        initialScale = computeThemeAssetFitScale(
          naturalSize.width, naturalSize.height, definition.fitBox.width, definition.fitBox.height);
      } catch {
        // 保留默认 100%，不影响上传继续进行。
      }
    }
    const position = slot === 'logo' ? undefined : {
      positionX: previous?.positionX ?? 'center',
      positionY: supportsVertical ? (previous?.positionY ?? 'center') : undefined,
      scale: initialScale,
    };
    // 选中文件立即生效：本地 blob 不等服务器解码/规范化/CAS 落盘的往返即可
    // 驱动侧栏缩略图与主界面（Header/卡片）预览。它只是临时占位，从不上报
    // 服务器；真实展示效果（含服务端裁剪/重编码后的实际比例）以落盘结果为准。
    // 同步把刚计算出的初始等比缩放值推入缩放预览叠加层，否则主页面预览会在
    // 服务器确认前短暂显示旧值（或首次上传时的默认 100%），造成「等一下才
    // 跳到正确大小」的闪烁。
    const localPreviewUrl = URL.createObjectURL(file);
    setPendingAssetPreview(slot, localPreviewUrl, naturalSize);
    if (slot !== 'logo') setScalePreview(slot, initialScale);
    setAssetBusySlot(slot);
    setSaveError('');
    try {
      const res = await api.uploadThemeSchemeAsset(
        selectedScheme.id, slot, file, catalog.revision, position);
      if (!res.success || !res.data) {
        handleCatalogFailure(res, '上传外观图片失败');
        return;
      }
      adoptCatalog(res.data, selectedScheme.id);
      message.success(`${ASSET_SLOTS.find(item => item.slot === slot)?.label || '外观图片'}已保存`);
    } catch {
      const error = '上传图片请求异常，请检查网络后重试';
      setSaveError(error);
      message.error(error);
    } finally {
      // 成功或失败都要回收本地 blob 与临时缩放覆盖：成功时 adoptCatalog 已经
      // 带来了服务器返回的真实 URL/scale，失败时继续显示未落盘的本地预览会
      // 误导用户以为已经保存。
      clearPendingAssetPreview(slot);
      if (slot !== 'logo') clearScalePreview(slot);
      setAssetBusySlot(null);
    }
  };

  const updateAssetPosition = async (
    slot: Exclude<ThemeAssetSlot, 'logo'>,
    positionX: ThemeAssetPositionX,
    positionY: ThemeAssetPositionY | undefined,
  ) => {
    setAssetBusySlot(slot);
    setSaveError('');
    try {
      // 只改九宫格定位时不传 scale：后端会保留该槛位当前已保存的比例值不变。
      const res = await api.updateThemeSchemeAssetPosition(
        selectedScheme.id, slot, positionX, positionY, catalog.revision);
      if (!res.success || !res.data) {
        handleCatalogFailure(res, '保存图片展示位置失败');
        return;
      }
      adoptCatalog(res.data, selectedScheme.id);
      message.success('图片展示位置已保存');
    } catch {
      const error = '保存图片展示位置请求异常，请检查网络后重试';
      setSaveError(error);
      message.error(error);
    } finally {
      setAssetBusySlot(null);
    }
  };

  const updateAssetScale = async (slot: Exclude<ThemeAssetSlot, 'logo'>, scale: number) => {
    const asset = selectedScheme.assets[slot];
    if (!asset) return;
    setAssetBusySlot(slot);
    setSaveError('');
    try {
      const res = await api.updateThemeSchemeAssetPosition(
        selectedScheme.id, slot, asset.positionX ?? 'center', asset.positionY, catalog.revision, scale);
      if (!res.success || !res.data) {
        handleCatalogFailure(res, '保存展示比例失败');
        return;
      }
      adoptCatalog(res.data, selectedScheme.id);
      message.success('展示比例已保存');
    } catch {
      const error = '保存展示比例请求异常，请检查网络后重试';
      setSaveError(error);
      message.error(error);
    } finally {
      // 成功或失败都要清空拖动预览覆盖：成功时 adoptCatalog 带来了服务器确认
      // 的真实值，失败时继续显示未落盘的拖动结果会误导用户以为已经保存。
      clearScalePreview(slot);
      setAssetBusySlot(null);
    }
  };

  const deleteAsset = async (slot: ThemeAssetSlot) => {
    setAssetBusySlot(slot);
    setSaveError('');
    try {
      const res = await api.deleteThemeSchemeAsset(selectedScheme.id, slot, catalog.revision);
      if (!res.success || !res.data) {
        handleCatalogFailure(res, '删除外观图片失败');
        return;
      }
      adoptCatalog(res.data, selectedScheme.id);
      message.success('外观图片已删除，已恢复默认/空槽显示');
    } catch {
      const error = '删除图片请求异常，请检查网络后重试';
      setSaveError(error);
      message.error(error);
    } finally {
      setAssetBusySlot(null);
    }
  };

  const requestUploadAsset = (slot: ThemeAssetSlot, file: File) => {
    void uploadAsset(slot, file);
  };

  const requestPositionChange = (
    slot: Exclude<ThemeAssetSlot, 'logo'>,
    positionX: ThemeAssetPositionX,
    positionY: ThemeAssetPositionY | undefined,
  ) => {
    void updateAssetPosition(slot, positionX, positionY);
  };

  const requestScalePreview = (slot: Exclude<ThemeAssetSlot, 'logo'>, scale: number) => {
    setScalePreview(slot, scale);
  };

  const requestScaleCommit = (slot: Exclude<ThemeAssetSlot, 'logo'>, scale: number) => {
    void updateAssetScale(slot, scale);
  };

  const requestDeleteAsset = (slot: ThemeAssetSlot) => {
    if (!selectedScheme.assets[slot]) return;
    modal.confirm({
      title: '删除当前图片？',
      content: '删除后会解除当前方案的引用并恢复默认/空槽显示，无法恢复。',
      okText: '删除图片',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: () => deleteAsset(slot),
    });
  };

  const assetEditors = (
    <div className="theme-workspace-asset-list">
      {ASSET_SLOTS.map(definition => (
        <ThemeAssetSlotEditor
          key={definition.slot}
          {...definition}
          asset={selectedScheme.assets[definition.slot]}
          pendingPreviewUrl={pendingPreviewUrls[definition.slot]}
          busy={assetBusySlot === definition.slot}
          disabled={assetActionBusy}
          onUpload={requestUploadAsset}
          onDelete={requestDeleteAsset}
          onPositionChange={requestPositionChange}
          onScalePreview={requestScalePreview}
          onScaleCommit={requestScaleCommit}
        />
      ))}
    </div>
  );

  if (collapsed) {
    return (
      <ConfigProvider theme={STABLE_WORKSPACE_THEME}>
        {contextHolder}
        <aside className="theme-workspace-panel is-collapsed" aria-label="氛围图配置工作台">
          <Tooltip title="展开氛围图配置" placement="left">
            <Button type="text" icon={<LeftOutlined />} onClick={() => onCollapsedChange(false)} />
          </Tooltip>
          <Tooltip title="关闭" placement="left">
            <Button type="text" danger icon={<CloseOutlined />} disabled={assetActionBusy} onClick={requestClose} />
          </Tooltip>
        </aside>
      </ConfigProvider>
    );
  }

  return (
    <ConfigProvider theme={STABLE_WORKSPACE_THEME}>
      {contextHolder}
      <aside className="theme-workspace-panel" aria-label="氛围图配置工作台">
        <header className="theme-workspace-header">
          <div className="theme-workspace-header-copy">
            <Title level={4}>氛围图配置工作台</Title>
            <Text>{assetActionBusy ? '正在保存图片…' : '图片操作会立即保存到当前选中方案'}</Text>
          </div>
          <Space className="theme-workspace-header-actions" size={4}>
            <Tooltip title="收起配置栏">
              <Button type="text" icon={<RightOutlined />} disabled={assetActionBusy} onClick={() => onCollapsedChange(true)} />
            </Tooltip>
            <Tooltip title="关闭工作台">
              <Button type="text" icon={<CloseOutlined />} disabled={assetActionBusy} onClick={requestClose} />
            </Tooltip>
          </Space>
        </header>

        <div className="theme-workspace-body">
          {saveError && (
            <Alert
              type="error"
              showIcon
              message="氛围图操作失败"
              description={saveError}
              style={{ marginBottom: 12 }}
            />
          )}
          <div style={{ marginBottom: 16, paddingBottom: 14, borderBottom: '1px solid #f0f0f0' }}>
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              <Space wrap style={{ width: '100%' }}>
                <Text strong>所属外观方案</Text>
                <Select
                  aria-label="选择要编辑图片的外观方案"
                  value={selectedScheme.id}
                  style={{ minWidth: 180, flex: 1 }}
                  disabled={assetActionBusy}
                  options={catalog.schemes.map(scheme => ({
                    value: scheme.id,
                    label: scheme.id === catalog.activeSchemeId ? `${scheme.name}（当前）` : scheme.name,
                  }))}
                  onChange={selectScheme}
                />
                {selectedScheme.id === catalog.activeSchemeId && <Tag color="green">当前外观</Tag>}
              </Space>
              <Text type="secondary" style={{ fontSize: 12 }}>
                每套外观方案的图片都是独立存储的，不会互相共享；配色和方案的新建/重命名/启用/删除请到“外观配置”。
              </Text>
            </Space>
          </div>
          {assetEditors}
        </div>
      </aside>
    </ConfigProvider>
  );
}
