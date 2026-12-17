export interface RgbaColor {
  r: number;
  g: number;
  b: number;
  a: number;
}

const HEX_COLOR = /^#([0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})$/i;
const RGB_COLOR = /^(rgb|rgba)\((.*)\)$/i;
const INTEGER_CHANNEL = /^(0|[1-9]\d{0,2})$/;
const ALPHA_CHANNEL = /^(0(?:\.\d+)?|1(?:\.0+)?)$/;

const byteToHex = (value: number) => Math.round(value).toString(16).padStart(2, '0');

export function parseThemeColor(input: unknown): RgbaColor | null {
  if (typeof input !== 'string') return null;
  const value = input.trim();
  const hexMatch = value.match(HEX_COLOR);
  if (hexMatch) {
    let hex = hexMatch[1];
    if (hex.length === 3 || hex.length === 4) {
      hex = [...hex].map(channel => channel + channel).join('');
    }
    const hasAlpha = hex.length === 8;
    return {
      r: parseInt(hex.slice(0, 2), 16),
      g: parseInt(hex.slice(2, 4), 16),
      b: parseInt(hex.slice(4, 6), 16),
      a: hasAlpha ? parseInt(hex.slice(6, 8), 16) / 255 : 1,
    };
  }

  const rgbMatch = value.match(RGB_COLOR);
  if (!rgbMatch) return null;
  const channels = rgbMatch[2].split(',').map(channel => channel.trim());
  const expectsAlpha = rgbMatch[1].toLowerCase() === 'rgba';
  if (channels.length !== (expectsAlpha ? 4 : 3)) return null;
  if (!channels.slice(0, 3).every(channel => INTEGER_CHANNEL.test(channel))) return null;
  const rgb = channels.slice(0, 3).map(Number);
  if (rgb.some(channel => channel > 255)) return null;
  if (expectsAlpha && !ALPHA_CHANNEL.test(channels[3])) return null;
  return {
    r: rgb[0],
    g: rgb[1],
    b: rgb[2],
    a: expectsAlpha ? Number(channels[3]) : 1,
  };
}

export function serializeThemeColor(color: RgbaColor): string {
  const rgb = `#${byteToHex(color.r)}${byteToHex(color.g)}${byteToHex(color.b)}`;
  if (color.a >= 1) return rgb;
  return `${rgb}${byteToHex(Math.max(0, Math.min(1, color.a)) * 255)}`;
}

export function normalizeThemeColor(input: unknown): string | null {
  const color = parseThemeColor(input);
  return color ? serializeThemeColor(color) : null;
}

export function isThemeColor(input: unknown): input is string {
  return normalizeThemeColor(input) !== null;
}

export function themeColorToRgba(input: string, opacity = 1): string {
  const color = parseThemeColor(input);
  if (!color) return input;
  const alpha = Math.max(0, Math.min(1, color.a * opacity));
  return `rgba(${color.r}, ${color.g}, ${color.b}, ${Number(alpha.toFixed(4))})`;
}
