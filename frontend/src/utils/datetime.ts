/**
 * 时间的统一显示口径。
 *
 * 全站只有这一份实现。它原来是 App.tsx 里的局部函数 `formatUploadTime`，只给
 * 项目卡片用；各个抽屉则各写各的 `slice(0, 16).replace('T', ' ')`，于是同一条
 * 时间在卡片上是「今天 14:30」、在日志里是「2026-08-25 14:30」、在账号列表里
 * 又是另一种。抽出来之后加新界面不用再做一次选择。
 *
 * 显示规则按「越近越具体」分档，这是列表类界面里最省认知的排法 ——
 * 绝大多数时候用户关心的是「多久以前」，而不是那一刻的绝对时间：
 *
 *   10 分钟内   刚刚
 *   1 小时内    N分钟前
 *   今天        今天 HH:mm
 *   今年        M月D日 HH:mm
 *   跨年        YYYY年M月D日 HH:mm
 *
 * 需要精确到秒的场合（排查问题时对时间戳）由调用方把原值放进气泡里，
 * 见 `formatExact()`。
 */

/** 解析后端给的时间串；不合法返回 null，由调用方决定占位符。 */
function parse(raw: string | null | undefined): Date | null {
  if (!raw) return null;
  const d = new Date(raw);
  return Number.isNaN(d.getTime()) ? null : d;
}

const pad = (n: number) => String(n).padStart(2, '0');

/**
 * 相对时间。`suffix` 会拼在结果末尾（项目卡片用「上传」，日志类不带后缀）。
 *
 * 「刚刚」这一档不带 suffix 前的空格是刻意的：`刚刚上传` 读起来是一个词，
 * 而 `刚刚 上传` 会被读成两截。
 */
export function formatRelativeTime(
  raw: string | null | undefined,
  suffix = '',
): string {
  const d = parse(raw);
  if (!d) return '';
  const now = new Date();
  const diffMins = Math.floor((now.getTime() - d.getTime()) / 60000);

  // 时钟漂移或服务端时间略快时 diff 会是负数，按「刚刚」处理而不是显示
  // 「-3分钟前」这种明显是 bug 的文案
  if (diffMins < 10) return `刚刚${suffix}`;
  if (diffMins < 60) return `${diffMins}分钟前${suffix}`;

  const time = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const sameDay = d.getFullYear() === now.getFullYear()
    && d.getMonth() === now.getMonth()
    && d.getDate() === now.getDate();
  // 按「是否同一天」判断，而不是按 24 小时差：昨天 23:00 与今天 01:00 只差
  // 两小时，但说「今天」是错的。
  if (sameDay) return `今天 ${time}${suffix}`;

  const md = `${d.getMonth() + 1}月${d.getDate()}日`;
  if (d.getFullYear() === now.getFullYear()) return `${md} ${time}${suffix}`;
  return `${d.getFullYear()}年${md} ${time}${suffix}`;
}

/** 项目卡片用：相对时间 + 「上传」后缀。 */
export function formatUploadTime(raw: string | null | undefined): string {
  return formatRelativeTime(raw, '上传');
}

/** 精确时间，供气泡里显示原值：`2026-08-25 14:30:52`。 */
export function formatExact(raw: string | null | undefined): string {
  const d = parse(raw);
  if (!d) return '';
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} `
    + `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** 秒级时间戳（账号到期时间用的口径）转 `YYYY-MM-DD`，0 表示不限。 */
export function formatDay(ts: number): string {
  if (!ts) return '不限';
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}
