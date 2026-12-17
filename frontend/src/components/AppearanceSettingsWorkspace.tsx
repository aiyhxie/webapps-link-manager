import { useEffect, useRef, useState } from 'react';
import {
  Alert, Button, Collapse, ColorPicker, ConfigProvider, Divider, Input, InputNumber, Modal,
  Segmented, Select, Space, Tag, Tooltip, Typography, message, theme as antdTheme,
} from 'antd';
import {
  CloseOutlined, CopyOutlined, DeleteOutlined, EditOutlined, LeftOutlined, ReloadOutlined,
  RightOutlined, SaveOutlined, UndoOutlined,
} from '@ant-design/icons';
import { api } from '../api';
import { DEFAULT_THEME_SETTINGS } from '../theme';
import type {
  ThemePalette, ThemePreview, ThemeScheme, ThemeSchemeCatalog, ThemeSettings,
} from '../types';
import { normalizeThemeColor } from '../utils/color';

const { Text, Title } = Typography;
type Mode = 'light' | 'dark';
type ArrayField = 'introGradientColors' | 'streamerColors' | 'headerGlowColors';

const COLOR_FIELDS: { key: keyof ThemePalette; label: string }[] = [
  { key: 'primary', label: '品牌主色' },
  { key: 'pageBg', label: '页面背景' },
  { key: 'headerBg', label: '顶部导航' },
  { key: 'headerTitleColor', label: '系统名称文字' },
  { key: 'siderBg', label: '侧栏背景' },
  { key: 'cardBg', label: '卡片背景' },
  { key: 'elevatedBg', label: '浮层背景' },
  { key: 'inputBg', label: '输入框背景' },
  { key: 'textPrimary', label: '主要文字' },
  { key: 'textSecondary', label: '次要文字' },
  { key: 'textTertiary', label: '辅助文字' },
  { key: 'border', label: '边框' },
  { key: 'split', label: '分割线' },
  { key: 'accentSoft', label: '弱强调背景' },
  { key: 'accentStrong', label: '强强调色' },
  { key: 'urlText', label: '链接文字' },
  { key: 'urlBg', label: '链接背景' },
  { key: 'cardTitle', label: '卡片标题' },
  { key: 'cardMeta', label: '卡片辅助信息' },
  { key: 'versionChipBg', label: '版本标签背景' },
  { key: 'versionChipText', label: '版本标签文字' },
  { key: 'textOnBrand', label: '欢迎区文字' },
];

const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value));
const paletteState = (value: ThemeSettings) => JSON.stringify({ light: value.light, dark: value.dark });

const STABLE_WORKSPACE_THEME = {
  algorithm: antdTheme.defaultAlgorithm,
  token: {
    colorPrimary: '#1677ff', colorBgBase: '#f4f6fb', colorBgContainer: '#ffffff',
    colorBgElevated: '#ffffff', colorText: '#141414', colorTextSecondary: '#595959',
    colorBorder: '#d9d9d9', colorSplit: '#f0f0f0', borderRadius: 8,
  },
};

interface ThemeColorEditorProps {
  label: string;
  value: string;
  onValueChange: (value: string, immediate: boolean) => void;
}

function ThemeColorEditor({ label, value, onValueChange }: ThemeColorEditorProps) {
  const [text, setText] = useState(value);

  useEffect(() => setText(value), [value]);

  const applyText = (raw: string, immediate: boolean) => {
    const normalized = normalizeThemeColor(raw);
    if (!normalized) {
      if (immediate) setText(value);
      return;
    }
    setText(normalized);
    onValueChange(normalized, immediate);
  };

  return (
    <div className="theme-workspace-color-editor">
      <Input
        aria-label={`${label}色值`}
        value={text}
        maxLength={32}
        status={normalizeThemeColor(text) ? undefined : 'error'}
        prefix={(
          <ColorPicker
            aria-label={`${label}颜色选择器`}
            value={value}
            format="hex"
            disabledAlpha={false}
            onChange={(color) => applyText(`#${color.toHex()}`, false)}
            onChangeComplete={(color) => applyText(`#${color.toHex()}`, true)}
          />
        )}
        onChange={(event) => {
          const raw = event.target.value;
          setText(raw);
          if (normalizeThemeColor(raw)) applyText(raw, false);
        }}
        onBlur={() => applyText(text, true)}
        onPressEnter={(event) => event.currentTarget.blur()}
      />
    </div>
  );
}

interface Props {
  catalog: ThemeSchemeCatalog;
  initialMode: Mode;
  collapsed: boolean;
  onCollapsedChange: (collapsed: boolean) => void;
  onModeChange: (mode: Mode) => void;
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
 * 外观配置工作台：只负责浅色/深色配色与外观方案（新建/重命名/设为当前/删除）。
 * 品牌 Logo、导航栏氛围图、上传新项目卡片背景等图片资源已独立到
 * AtmosphereSettingsWorkspace，这里的方案切换/保存不会触碰 assets 字段。
 */
export default function AppearanceSettingsWorkspace({
  catalog, initialMode, collapsed, onCollapsedChange, onModeChange,
  onClose, onPreview, onCatalogChanged,
}: Props) {
  const [modal, contextHolder] = Modal.useModal();
  const initialScheme = schemeFrom(catalog, catalog.activeSchemeId);
  const [selectedSchemeId, setSelectedSchemeId] = useState(initialScheme.id);
  const [mode, setMode] = useState<Mode>(initialMode);
  const [baseline, setBaseline] = useState<ThemeSettings>(() => clone(initialScheme.settings));
  const [draft, setDraft] = useState<ThemeSettings>(() => clone(initialScheme.settings));
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState('');
  const draftRef = useRef(draft);

  const selectedScheme = schemeFrom(catalog, selectedSchemeId);
  const selectedIsActive = selectedScheme.id === catalog.activeSchemeId;
  const dirty = paletteState(draft) !== paletteState(baseline);
  const changedCount = (() => {
    let count = 0;
    (['light', 'dark'] as Mode[]).forEach((themeMode) => {
      (Object.keys(draft[themeMode]) as (keyof ThemePalette)[]).forEach((key) => {
        if (JSON.stringify(draft[themeMode][key]) !== JSON.stringify(baseline[themeMode][key])) count += 1;
      });
    });
    return count;
  })();

  const preview = (settings: ThemeSettings, assets = selectedScheme.assets) => {
    onPreview({ settings, assets: clone(assets) });
  };

  const resetDraft = (scheme: ThemeScheme, nextCatalog = catalog) => {
    const next = clone(scheme.settings);
    draftRef.current = next;
    setBaseline(next);
    setDraft(clone(next));
    setSelectedSchemeId(scheme.id);
    setSaveError('');
    onCatalogChanged(nextCatalog);
    preview(next, scheme.assets);
  };

  const adoptCatalog = (nextCatalog: ThemeSchemeCatalog, preferredSchemeId = selectedScheme.id) => {
    const nextScheme = schemeFrom(nextCatalog, preferredSchemeId);
    resetDraft(nextScheme, nextCatalog);
  };

  const publishPreview = (next: ThemeSettings, shouldPreview = true) => {
    setSaveError('');
    draftRef.current = next;
    setDraft(next);
    if (shouldPreview) preview(next);
  };

  const updatePalette = (patch: Partial<ThemePalette>, shouldPreview = true) => {
    const current = draftRef.current;
    const next = { ...current, [mode]: { ...current[mode], ...patch } };
    publishPreview(next, shouldPreview);
  };

  const restoreField = (key: keyof ThemePalette) => {
    const current = draftRef.current;
    const nextPalette = { ...current[mode] };
    (nextPalette as unknown as Record<string, unknown>)[key] = clone(baseline[mode][key]);
    publishPreview({ ...current, [mode]: nextPalette }, true);
  };

  const restoreArrayColor = (key: ArrayField, index: number) => {
    const colors = [...draftRef.current[mode][key]];
    colors[index] = baseline[mode][key][index];
    updatePalette({ [key]: colors }, true);
  };

  const fieldChanged = (key: keyof ThemePalette) =>
    JSON.stringify(draft[mode][key]) !== JSON.stringify(baseline[mode][key]);

  const setColor = (key: keyof ThemePalette, color: string, immediate: boolean) => {
    const normalized = normalizeThemeColor(color);
    if (!normalized) return;
    updatePalette({ [key]: normalized } as Partial<ThemePalette>, immediate);
  };

  const setArrayColor = (key: ArrayField, index: number, color: string, immediate: boolean) => {
    const normalized = normalizeThemeColor(color);
    if (!normalized) return;
    const colors = [...draftRef.current[mode][key]];
    colors[index] = normalized;
    updatePalette({ [key]: colors }, immediate);
  };

  const switchMode = (next: Mode) => {
    preview(draftRef.current);
    setMode(next);
    onModeChange(next);
  };

  const discardOrContinue = (title: string, content: string, onContinue: () => void) => {
    if (!dirty) {
      onContinue();
      return;
    }
    modal.confirm({
      title,
      content,
      okText: '放弃修改并继续',
      okButtonProps: { danger: true },
      cancelText: '继续编辑',
      onOk: onContinue,
    });
  };

  const selectScheme = (schemeId: string) => {
    if (schemeId === selectedScheme.id) return;
    const nextScheme = schemeFrom(catalog, schemeId);
    discardOrContinue(
      '切换外观方案并放弃当前草稿？',
      '当前未保存的深色和浅色设置只在本页预览，切换后会被丢弃。',
      () => resetDraft(nextScheme),
    );
  };

  const requestClose = () => {
    discardOrContinue(
      '放弃未保存的外观修改？',
      '退出后会恢复当前已启用的外观。本次草稿不会保留。',
      onClose,
    );
  };

  const loadDefaults = () => {
    modal.confirm({
      title: '将系统默认值载入当前方案草稿？',
      content: '只会更新当前预览，不会立即影响其他用户。确认效果后仍需点击“保存方案”。',
      okText: '载入并预览',
      cancelText: '取消',
      onOk: () => {
        const current = draftRef.current;
        publishPreview({
          ...current,
          light: clone(DEFAULT_THEME_SETTINGS.light),
          dark: clone(DEFAULT_THEME_SETTINGS.dark),
        }, true);
      },
    });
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
        content: '重新载入会放弃当前草稿，并显示管理员最新保存的方案。',
        okText: '重新载入',
        cancelText: '保留当前草稿',
        onOk: () => adoptCatalog(response.data!, selectedScheme.id),
      });
    } else {
      message.error(error);
    }
  };

  const save = async () => {
    if (!dirty) return;
    const currentDraft = draftRef.current;
    preview(currentDraft);
    setSaving(true);
    setSaveError('');
    try {
      const res = await api.updateThemeSchemeSettings(
        selectedScheme.id, currentDraft, catalog.revision);
      if (!res.success || !res.data) {
        handleCatalogFailure(res, '保存方案失败，请稍后重试');
        return;
      }
      adoptCatalog(res.data, selectedScheme.id);
      message.success(selectedIsActive
        ? '当前外观方案已保存并应用'
        : '外观方案已保存；点击“设为当前外观”后才会应用给所有用户');
    } catch {
      const error = '保存请求异常，请检查网络后重试';
      setSaveError(error);
      message.error(error);
    } finally {
      setSaving(false);
    }
  };

  const openNameModal = (
    title: string,
    initialName: string,
    onSubmit: (name: string) => Promise<void>,
  ) => {
    let name = initialName;
    modal.confirm({
      title,
      content: (
        <Input
          autoFocus
          defaultValue={initialName}
          maxLength={40}
          placeholder="例如：品牌蓝深浅配色"
          onChange={event => { name = event.target.value; }}
          onPressEnter={event => event.currentTarget.blur()}
        />
      ),
      okText: '保存',
      cancelText: '取消',
      onOk: () => onSubmit(name),
    });
  };

  const createScheme = () => {
    openNameModal('新建外观方案副本', `${selectedScheme.name} 副本`, async (name) => {
      const res = await api.createThemeScheme({
        name,
        copyFromId: selectedScheme.id,
        expectedRevision: catalog.revision,
      });
      if (!res.success || !res.data) {
        handleCatalogFailure(res, '新建外观方案失败');
        return;
      }
      const previousIds = new Set(catalog.schemes.map(scheme => scheme.id));
      const created = res.data.schemes.find(scheme => !previousIds.has(scheme.id));
      adoptCatalog(res.data, created?.id || selectedScheme.id);
      message.success('已创建一套浅色和深色设置副本；品牌图片需到“氛围图配置”单独上传');
    });
  };

  const renameScheme = () => {
    openNameModal('重命名外观方案', selectedScheme.name, async (name) => {
      const res = await api.renameThemeScheme(selectedScheme.id, name, catalog.revision);
      if (!res.success || !res.data) {
        handleCatalogFailure(res, '重命名外观方案失败');
        return;
      }
      adoptCatalog(res.data, selectedScheme.id);
      message.success('外观方案名称已保存');
    });
  };

  const activateScheme = () => {
    if (selectedIsActive) return;
    if (dirty) {
      message.warning('请先保存当前方案，或切换方案时放弃草稿后再设为当前外观');
      return;
    }
    modal.confirm({
      title: `设“${selectedScheme.name}”为当前外观？`,
      content: '该方案的浅色、深色、标题颜色和品牌图片会立即成为平台当前外观；用户自己的浅色、深色或自动模式选择保持不变。',
      okText: '设为当前外观',
      cancelText: '取消',
      onOk: async () => {
        const res = await api.activateThemeScheme(selectedScheme.id, catalog.revision);
        if (!res.success || !res.data) {
          handleCatalogFailure(res, '启用外观方案失败');
          return;
        }
        adoptCatalog(res.data, selectedScheme.id);
        message.success('已设为当前外观方案');
      },
    });
  };

  const deleteScheme = () => {
    if (selectedIsActive || catalog.schemes.length <= 1) return;
    modal.confirm({
      title: `删除“${selectedScheme.name}”？`,
      content: '删除后无法恢复。该方案的独立品牌图片会一并解除引用并安全回收。',
      okText: '删除方案',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: async () => {
        const res = await api.deleteThemeScheme(selectedScheme.id, catalog.revision);
        if (!res.success || !res.data) {
          handleCatalogFailure(res, '删除外观方案失败');
          return;
        }
        adoptCatalog(res.data, res.data.activeSchemeId);
        message.success('外观方案已删除');
      },
    });
  };

  const restoreButton = (key: keyof ThemePalette, label: string) => (
    <Tooltip title={`恢复“${label}”到本次编辑初始值`}>
      <Button
        type="text"
        size="small"
        aria-label={`恢复${label}`}
        icon={<UndoOutlined />}
        disabled={!fieldChanged(key)}
        onClick={() => restoreField(key)}
      />
    </Tooltip>
  );

  const palette = draft[mode];
  const colorRows = COLOR_FIELDS.map(({ key, label }) => {
    const color = palette[key] as string;
    return (
      <div key={String(key)} className="theme-workspace-field-row">
        <Text className="theme-workspace-field-label">{label}</Text>
        <ThemeColorEditor
          label={label}
          value={color}
          onValueChange={(next, immediate) => setColor(key, next, immediate)}
        />
        {restoreButton(key, label)}
      </div>
    );
  });

  const renderColorArray = (key: ArrayField, title: string) => (
    <div className="theme-workspace-array-field">
      <div className="theme-workspace-array-title">
        <Text strong>{title}</Text>
        {restoreButton(key, title)}
      </div>
      <div className="theme-workspace-color-grid">
        {palette[key].map((color, index) => {
          const changed = color !== baseline[mode][key][index];
          return (
            <div key={`${key}-${index}`} className="theme-workspace-color-stop">
              <ThemeColorEditor
                label={`${title}${index + 1}`}
                value={color}
                onValueChange={(next, immediate) => setArrayColor(key, index, next, immediate)}
              />
              <Tooltip title={`恢复色标 ${index + 1}`}>
                <Button
                  type="text"
                  size="small"
                  aria-label={`恢复${title}色标${index + 1}`}
                  icon={<UndoOutlined />}
                  disabled={!changed}
                  onClick={() => restoreArrayColor(key, index)}
                />
              </Tooltip>
            </div>
          );
        })}
      </div>
    </div>
  );

  const numericRow = (
    key: 'cardRadius' | 'controlRadius' | 'shadowStrength' | 'streamerSpeed',
    label: string,
    input: React.ReactNode,
  ) => (
    <div className="theme-workspace-number-row">
      <Text className="theme-workspace-field-label">{label}</Text>
      {input}
      {restoreButton(key, label)}
    </div>
  );

  const schemeControls = (
    <div style={{ marginBottom: 16, paddingBottom: 14, borderBottom: '1px solid #f0f0f0' }}>
      <Space direction="vertical" size={8} style={{ width: '100%' }}>
        <Space wrap style={{ width: '100%' }}>
          <Text strong>外观方案</Text>
          <Select
            aria-label="选择外观方案"
            value={selectedScheme.id}
            style={{ minWidth: 180, flex: 1 }}
            disabled={saving}
            options={catalog.schemes.map(scheme => ({
              value: scheme.id,
              label: scheme.id === catalog.activeSchemeId ? `${scheme.name}（当前）` : scheme.name,
            }))}
            onChange={selectScheme}
          />
          {selectedIsActive && <Tag color="green">当前外观</Tag>}
        </Space>
        <Space wrap>
          <Button size="small" icon={<CopyOutlined />} disabled={saving} onClick={createScheme}>新建副本</Button>
          <Button size="small" icon={<EditOutlined />} disabled={saving} onClick={renameScheme}>重命名</Button>
          {!selectedIsActive && (
            <Button size="small" type="primary" disabled={saving} onClick={activateScheme}>设为当前外观</Button>
          )}
          <Tooltip title={selectedIsActive
            ? '当前外观方案不能删除，请先启用另一套方案'
            : catalog.schemes.length <= 1 ? '至少保留一套外观方案' : undefined}
          >
            <Button
              size="small"
              danger
              icon={<DeleteOutlined />}
              disabled={selectedIsActive || catalog.schemes.length <= 1 || saving}
              onClick={deleteScheme}
            >
              删除
            </Button>
          </Tooltip>
        </Space>
        <Text type="secondary" style={{ fontSize: 12 }}>
          每套方案都包含浅色和深色设置；Logo、导航栏和上传卡片氛围图请到“氛围图配置”按方案单独设置。
        </Text>
      </Space>
    </div>
  );

  if (collapsed) {
    return (
      <ConfigProvider theme={STABLE_WORKSPACE_THEME}>
        {contextHolder}
        <aside className="theme-workspace-panel is-collapsed" aria-label="外观配置工作台">
          <Tooltip title="展开外观配置" placement="left">
            <Button type="text" icon={<LeftOutlined />} onClick={() => onCollapsedChange(false)} />
          </Tooltip>
          <Tooltip title={`保存方案${changedCount ? `（${changedCount} 项修改）` : ''}`} placement="left">
            <Button type="primary" icon={<SaveOutlined />} loading={saving} disabled={!dirty} onClick={save} />
          </Tooltip>
          <Tooltip title="放弃并退出" placement="left">
            <Button type="text" danger icon={<CloseOutlined />} onClick={requestClose} />
          </Tooltip>
        </aside>
      </ConfigProvider>
    );
  }

  return (
    <ConfigProvider theme={STABLE_WORKSPACE_THEME}>
      {contextHolder}
      <aside className="theme-workspace-panel" aria-label="外观配置工作台">
        <header className="theme-workspace-header">
          <div className="theme-workspace-header-copy">
            <Title level={4}>外观配置工作台</Title>
            <Text>{dirty ? `有 ${changedCount} 项未保存修改` : '当前草稿与已保存方案一致'}</Text>
          </div>
          <Space className="theme-workspace-header-actions" size={4}>
            <Tooltip title="收起配置栏">
              <Button type="text" icon={<RightOutlined />} onClick={() => onCollapsedChange(true)} />
            </Tooltip>
            <Tooltip title="退出工作台">
              <Button type="text" icon={<CloseOutlined />} onClick={requestClose} />
            </Tooltip>
          </Space>
        </header>

        <div className="theme-workspace-body">
          {saveError && (
            <Alert
              type="error"
              showIcon
              message="外观方案操作失败"
              description={saveError}
              style={{ marginBottom: 12 }}
            />
          )}
          {schemeControls}
          <Segmented
            className="theme-workspace-mode-switch"
            block
            value={mode}
            options={[{ value: 'light', label: '浅色皮肤' }, { value: 'dark', label: '深色皮肤' }]}
            onChange={value => switchMode(value as Mode)}
          />
          <Collapse
            defaultActiveKey={['base', 'decorations']}
            items={[
              { key: 'base', label: '基础与业务颜色', children: colorRows },
              {
                key: 'decorations',
                label: '渐变、流光与层次',
                children: (
                  <>
                    {renderColorArray('introGradientColors', '欢迎区渐变色')}
                    {renderColorArray('streamerColors', '卡片流光色')}
                    {renderColorArray('headerGlowColors', '导航搜索流光色')}
                    <Divider />
                    <Space direction="vertical" className="theme-workspace-number-list" size={12}>
                      {numericRow('cardRadius', '卡片圆角', (
                        <InputNumber min={4} max={24} value={palette.cardRadius} addonAfter="px"
                          onChange={value => updatePalette({ cardRadius: value ?? 12 })} />
                      ))}
                      {numericRow('controlRadius', '控件圆角', (
                        <InputNumber min={4} max={24} value={palette.controlRadius} addonAfter="px"
                          onChange={value => updatePalette({ controlRadius: value ?? 8 })} />
                      ))}
                      {numericRow('shadowStrength', '阴影强度', (
                        <InputNumber min={0} max={1} step={0.05} value={palette.shadowStrength}
                          onChange={value => updatePalette({ shadowStrength: value ?? 0 })} />
                      ))}
                      {numericRow('streamerSpeed', '流光速度', (
                        <InputNumber min={1} max={12} step={0.5} value={palette.streamerSpeed} addonAfter="秒"
                          onChange={value => updatePalette({ streamerSpeed: value ?? 4 })} />
                      ))}
                    </Space>
                  </>
                ),
              },
            ]}
          />
        </div>

        <footer className="theme-workspace-footer">
          <Space wrap>
            <Button icon={<ReloadOutlined />} onClick={loadDefaults}>载入系统默认值</Button>
          </Space>
          <Button type="primary" icon={<SaveOutlined />} loading={saving} disabled={!dirty} onClick={save}>
            {selectedIsActive ? '保存并应用' : '保存方案'}{changedCount ? `（${changedCount}）` : ''}
          </Button>
        </footer>
      </aside>
    </ConfigProvider>
  );
}
