import { theme as antdTheme } from 'antd';
import type { ThemeConfig } from 'antd';
import type {
  ThemeAsset, ThemeAssetPositionX, ThemeAssetPositionY, ThemeAssetSlot,
  ThemeAssets, ThemePalette, ThemeSettings,
} from './types';
import { normalizeThemeColor, themeColorToRgba } from './utils/color';

const THEME_ASSET_SLOTS: ThemeAssetSlot[] = ['logo', 'navAtmosphere', 'uploadCardAtmosphere'];
// navAtmosphere 与 uploadCardAtmosphere 都支持横纵九宫格定位与展示比例缩放；
// logo 固定等比缩放到导航高度，不支持定位/缩放。
const POSITIONED_THEME_ASSET_SLOTS = new Set<ThemeAssetSlot>(['navAtmosphere', 'uploadCardAtmosphere']);
const VERTICAL_POSITIONED_THEME_ASSET_SLOTS = new Set<ThemeAssetSlot>(['navAtmosphere', 'uploadCardAtmosphere']);
const POSITION_X_VALUES: ThemeAssetPositionX[] = ['left', 'center', 'right'];
const POSITION_Y_VALUES: ThemeAssetPositionY[] = ['top', 'center', 'bottom'];
export const THEME_ASSET_SCALE_MIN = 0;
export const THEME_ASSET_SCALE_MAX = 200;
export const THEME_ASSET_DEFAULT_SCALE = 100;

/**
 * 「刚好完整显示」的等比缩放百分比：让图片在不裁切、不拉伸的前提下，
 * 尽量占满展示区域（取宽高两个方向缩放比的较小值），并夹在合法区间内。
 * 用于新上传图片时的初始 scale，而不是不分图片尺寸统一给 100%——
 * 100% 只是「原始像素」，对一张远大于展示区域的图片来说初始效果是被
 * 严重裁切，对用户并不直观。
 */
export function computeThemeAssetFitScale(
  naturalWidth: number, naturalHeight: number, boxWidth: number, boxHeight: number,
): number {
  if (naturalWidth <= 0 || naturalHeight <= 0 || boxWidth <= 0 || boxHeight <= 0) {
    return THEME_ASSET_DEFAULT_SCALE;
  }
  const fit = Math.min(boxWidth / naturalWidth, boxHeight / naturalHeight) * 100;
  return Math.max(THEME_ASSET_SCALE_MIN, Math.min(THEME_ASSET_SCALE_MAX, Math.round(fit)));
}

export const EMPTY_THEME_ASSETS: ThemeAssets = {
  logo: null,
  navAtmosphere: null,
  uploadCardAtmosphere: null,
};

export const DEFAULT_THEME_SETTINGS: ThemeSettings = {
  schemaVersion: 4,
  revision: 0,
  light: {
    primary: '#1677ff', pageBg: '#f4f6fb', headerBg: '#ffffff', siderBg: '#ffffff',
    cardBg: '#ffffff', elevatedBg: '#ffffff', inputBg: '#f4f6fb',
    textPrimary: '#141414', textSecondary: '#595959', textTertiary: '#808080',
    border: '#d9d9d9', split: '#f0f0f0', accentSoft: '#e6f4ff',
    accentStrong: '#4096ff', urlText: '#33333380', urlBg: '#f3f8ff',
    cardTitle: '#333333', cardMeta: '#595959', versionChipBg: '#f4f6fb',
    versionChipText: '#595959', textOnBrand: '#ffffff', headerTitleColor: '#141414',
    introGradientColors: ['#6366f1', '#ec4899', '#8b5cf6', '#312e81'],
    streamerColors: ['#03a9f4', '#f441a5', '#ffeb3b', '#09a8f4'],
    headerGlowColors: ['#0958d9', '#4096ff'],
    cardRadius: 12, controlRadius: 8, shadowStrength: 0.14, streamerSpeed: 4,
  },
  dark: {
    primary: '#4f7cff', pageBg: '#060d1d', headerBg: '#0f1835', siderBg: '#0f1835',
    cardBg: '#142141', elevatedBg: '#192442', inputBg: '#192442',
    textPrimary: '#f5f7ff', textSecondary: '#aab3c2', textTertiary: '#7f8da8',
    border: '#303e63', split: '#243255', accentSoft: '#203056',
    accentStrong: '#4f7cff', urlText: '#c7d2e580', urlBg: '#213057',
    cardTitle: '#f5f7ff', cardMeta: '#7f8da8', versionChipBg: '#203056',
    versionChipText: '#aab3c2', textOnBrand: '#ffffff', headerTitleColor: '#f5f7ff',
    introGradientColors: ['#4f7cff', '#2dd4ff', '#273c6e', '#0f1b3a'],
    streamerColors: ['#03a9f4', '#f441a5', '#ffeb3b', '#09a8f4'],
    headerGlowColors: ['#4f7cff', '#2dd4ff'],
    cardRadius: 12, controlRadius: 8, shadowStrength: 0.5, streamerSpeed: 4,
  },
};

function isPositionX(value: unknown): value is ThemeAssetPositionX {
  return typeof value === 'string' && POSITION_X_VALUES.includes(value as ThemeAssetPositionX);
}

function isPositionY(value: unknown): value is ThemeAssetPositionY {
  return typeof value === 'string' && POSITION_Y_VALUES.includes(value as ThemeAssetPositionY);
}

function isDimension(value: unknown): value is number {
  return Number.isInteger(value) && (value as number) >= 1 && (value as number) <= 4096;
}

function isScale(value: unknown): value is number {
  return Number.isInteger(value)
    && (value as number) >= THEME_ASSET_SCALE_MIN
    && (value as number) <= THEME_ASSET_SCALE_MAX;
}

function normalizeThemeAsset(slot: ThemeAssetSlot, raw: unknown): ThemeAsset | null {
  if (!raw || typeof raw !== 'object') return null;
  const source = raw as Partial<ThemeAsset>;
  if (typeof source.id !== 'string' || !/^[0-9a-f]{32}$/.test(source.id)
      || typeof source.url !== 'string' || !source.url.startsWith('/api/theme-assets/')
      || !isDimension(source.width) || !isDimension(source.height)) {
    return null;
  }
  const asset: ThemeAsset = {
    id: source.id,
    url: source.url,
    width: source.width,
    height: source.height,
  };
  if (POSITIONED_THEME_ASSET_SLOTS.has(slot)) {
    asset.positionX = isPositionX(source.positionX) ? source.positionX : 'center';
    asset.scale = isScale(source.scale) ? source.scale : THEME_ASSET_DEFAULT_SCALE;
  }
  if (VERTICAL_POSITIONED_THEME_ASSET_SLOTS.has(slot)) {
    asset.positionY = isPositionY(source.positionY) ? source.positionY : 'center';
  }
  return asset;
}

/** 不采信松散响应形状；无效资源一律回退为空槽，不让任意 URL 进入 img src。 */
export function normalizeThemeAssets(raw: unknown): ThemeAssets {
  const source = raw && typeof raw === 'object'
    ? raw as Partial<Record<ThemeAssetSlot, unknown>>
    : {};
  return THEME_ASSET_SLOTS.reduce((assets, slot) => {
    assets[slot] = normalizeThemeAsset(slot, source[slot]);
    return assets;
  }, { ...EMPTY_THEME_ASSETS });
}

export function normalizeThemeSettings(raw?: Partial<ThemeSettings> | null): ThemeSettings {
  const sourceSchema = Number.isInteger(raw?.schemaVersion) ? raw!.schemaVersion! : 2;
  const normalizePalette = (source: Partial<ThemePalette> | undefined, fallback: ThemePalette): ThemePalette => {
    const next = { ...fallback, ...(source || {}) } as ThemePalette;
    (Object.keys(fallback) as (keyof ThemePalette)[]).forEach((key) => {
      const fallbackValue = fallback[key];
      const value = next[key];
      if (typeof fallbackValue === 'string') {
        (next as unknown as Record<string, unknown>)[key] = normalizeThemeColor(value) || fallbackValue;
      }
      if (Array.isArray(fallbackValue)) {
        const expected = fallbackValue.length;
        const normalized = Array.isArray(value) ? value.map(normalizeThemeColor) : [];
        if (normalized.length !== expected || normalized.some(color => !color)) {
          (next as unknown as Record<string, unknown>)[key] = [...fallbackValue];
        } else {
          (next as unknown as Record<string, unknown>)[key] = normalized as string[];
        }
      }
    });
    next.cardRadius = Number.isInteger(next.cardRadius) && next.cardRadius >= 4 && next.cardRadius <= 24
      ? next.cardRadius : fallback.cardRadius;
    const rawControlRadius = source?.controlRadius;
    const controlFallback = sourceSchema < 3 && rawControlRadius === undefined
      && Number.isInteger(source?.cardRadius)
      ? next.cardRadius : fallback.controlRadius;
    next.controlRadius = Number.isInteger(rawControlRadius)
      && rawControlRadius! >= 4 && rawControlRadius! <= 24
      ? rawControlRadius! : controlFallback;
    next.shadowStrength = Number.isFinite(next.shadowStrength) && next.shadowStrength >= 0 && next.shadowStrength <= 1
      ? next.shadowStrength : fallback.shadowStrength;
    next.streamerSpeed = Number.isFinite(next.streamerSpeed) && next.streamerSpeed >= 1 && next.streamerSpeed <= 12
      ? next.streamerSpeed : fallback.streamerSpeed;
    return next;
  };
  return {
    schemaVersion: 4,
    revision: Number.isInteger(raw?.revision) && (raw?.revision || 0) >= 0 ? raw!.revision! : 0,
    light: normalizePalette(raw?.light, DEFAULT_THEME_SETTINGS.light),
    dark: normalizePalette(raw?.dark, DEFAULT_THEME_SETTINGS.dark),
    updatedAt: typeof raw?.updatedAt === 'string' ? raw.updatedAt : '',
    updatedBy: typeof raw?.updatedBy === 'string' ? raw.updatedBy : '',
  };
}

export function buildAntdTheme(palette: ThemePalette, dark: boolean): ThemeConfig {
  return {
    algorithm: dark ? antdTheme.darkAlgorithm : antdTheme.defaultAlgorithm,
    token: {
      colorPrimary: palette.primary,
      colorInfo: palette.primary,
      colorBgBase: palette.pageBg,
      colorBgLayout: palette.pageBg,
      colorBgContainer: palette.cardBg,
      colorBgElevated: palette.elevatedBg,
      colorBorder: palette.border,
      colorBorderSecondary: palette.split,
      colorText: palette.textPrimary,
      colorTextSecondary: palette.textSecondary,
      colorTextTertiary: palette.textTertiary,
      colorTextPlaceholder: palette.textTertiary,
      colorSplit: palette.split,
      borderRadius: palette.controlRadius,
      controlItemBgActive: palette.accentSoft,
    },
  };
}

export function introGradient(palette: ThemePalette, dark: boolean): string {
  const colors = palette.introGradientColors;
  return dark
    ? `radial-gradient(at 12% 15%, ${themeColorToRgba(colors[0], 0.48)} 0, transparent 56%), radial-gradient(at 86% 12%, ${themeColorToRgba(colors[1], 0.18)} 0, transparent 52%), linear-gradient(115deg, ${colors[2]} 0%, ${colors[3]} 100%)`
    : `radial-gradient(at 10% 10%, ${colors[0]} 0, transparent 55%), radial-gradient(at 90% 10%, ${colors[1]} 0, transparent 55%), radial-gradient(at 50% 90%, ${colors[2]} 0, transparent 55%), ${colors[3]}`;
}

export function applyThemeCssVariables(palette: ThemePalette, dark: boolean): void {
  const root = document.documentElement;
  const strength = Math.max(0, Math.min(1, palette.shadowStrength));
  const alpha = (factor: number) => Math.min(1, strength * factor).toFixed(3);
  const cardShadow = dark
    ? `0 1px 2px rgba(2, 7, 18, ${alpha(1.44)}), 0 5px 14px rgba(2, 8, 24, ${alpha(1)})`
    : `0 1px 2px rgba(20, 32, 61, ${alpha(1)}), 0 3px 8px rgba(20, 32, 61, ${alpha(0.71)})`;
  const projectShadow = dark
    ? `0 1px 3px rgba(79, 124, 255, ${alpha(0.44)}), 0 6px 18px rgba(13, 35, 88, ${alpha(1.24)})`
    : cardShadow;
  const hoverShadow = dark
    ? `0 2px 5px rgba(2, 7, 18, ${alpha(1.56)}), 0 10px 24px rgba(3, 12, 34, ${alpha(1.24)})`
    : `0 2px 4px rgba(20, 32, 61, ${alpha(1.29)}), 0 8px 20px rgba(20, 32, 61, ${alpha(1.14)})`;
  const variables: Record<string, string> = {
    '--wl-primary': palette.primary,
    '--wl-page-bg': palette.pageBg,
    '--wl-header-bg': palette.headerBg,
    '--wl-sider-bg': palette.siderBg,
    '--wl-card-bg': palette.cardBg,
    '--wl-elevated-bg': palette.elevatedBg,
    '--wl-input-bg': palette.inputBg,
    '--wl-text-primary': palette.textPrimary,
    '--wl-text-secondary': palette.textSecondary,
    '--wl-text-tertiary': palette.textTertiary,
    '--wl-border': palette.border,
    '--wl-split': palette.split,
    '--wl-accent-soft': palette.accentSoft,
    '--wl-accent-strong': palette.accentStrong,
    '--wl-card-radius': `${palette.cardRadius}px`,
    '--wl-control-radius': `${palette.controlRadius}px`,
    '--wl-shadow-strength': String(palette.shadowStrength),
    '--wl-card-shadow': cardShadow,
    '--wl-project-card-shadow': projectShadow,
    '--wl-card-hover-shadow': hoverShadow,
    '--wl-streamer-speed': `${palette.streamerSpeed}s`,
    '--wl-streamer-gradient': `linear-gradient(90deg, ${palette.streamerColors.join(', ')})`,
    '--wl-header-streamer': `linear-gradient(90deg, transparent 0%, ${palette.headerGlowColors[0]} 35%, ${palette.headerGlowColors[1]} 50%, ${palette.headerGlowColors[0]} 65%, transparent 100%)`,
    '--wl-intro-gradient': introGradient(palette, dark),
  };
  Object.entries(variables).forEach(([key, value]) => {
    if (root.style.getPropertyValue(key) !== value) root.style.setProperty(key, value);
  });
}
