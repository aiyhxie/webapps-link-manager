/**
 * 「跟随系统」主题的图标。
 *
 * 图形由需求方直接给定（antd 文档站主题切换用的那枚 Theme icon，一支带星芒的
 * 魔法棒），path 原样照抄，未做任何改动 —— 之前我按「半明半暗圆形」的通行画法
 * 自己画过一版，那是在拿不到原图时的近似，现在有原图就不该再用近似。
 *
 * 三处细节保留 antd 图标的约定，这样它和旁边的 SunOutlined / MoonOutlined 并排
 * 时才是同一套视觉规格：
 *   - 外层套 `.anticon`：antd 靠这个类给图标做垂直对齐与字号继承
 *   - `fill="currentColor"`：颜色跟随文字，深浅色模式都不用单独处理
 *   - 尺寸默认 1em：跟随所在容器的 font-size，而不是写死像素
 */
interface Props {
  /** 跟随文字大小，默认 1em；调用方可传具体像素覆盖 */
  size?: number | string;
  className?: string;
  style?: React.CSSProperties;
}

export default function AutoThemeIcon({ size = '1em', className, style }: Props) {
  return (
    <span
      role="img"
      aria-label="跟随系统"
      className={`anticon ${className || ''}`}
      style={style}
    >
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="currentColor"
        aria-hidden="true"
        focusable="false"
      >
        <g fillRule="evenodd">
          <g fillRule="nonzero">
            <path d="M7.02 3.635l12.518 12.518a1.863 1.863 0 010 2.635l-1.317 1.318a1.863 1.863 0 01-2.635 0L3.068 7.588A2.795 2.795 0 117.02 3.635zm2.09 14.428a.932.932 0 110 1.864.932.932 0 010-1.864zm-.043-9.747L7.75 9.635l9.154 9.153 1.318-1.317-9.154-9.155zM3.52 12.473c.514 0 .931.417.931.931v.932h.932a.932.932 0 110 1.864h-.932v.931a.932.932 0 01-1.863 0l-.001-.931h-.93a.932.932 0 010-1.864h.93v-.932c0-.514.418-.931.933-.931zm15.374-3.727a1.398 1.398 0 110 2.795 1.398 1.398 0 010-2.795zM4.385 4.953a.932.932 0 000 1.317l2.046 2.047L7.75 7 5.703 4.953a.932.932 0 00-1.318 0zM14.701.36a.932.932 0 01.931.932v.931h.932a.932.932 0 010 1.864h-.933l.001.932a.932.932 0 11-1.863 0l-.001-.932h-.93a.932.932 0 110-1.864h.93v-.931a.932.932 0 01.933-.932z" />
          </g>
        </g>
      </svg>
    </span>
  );
}
