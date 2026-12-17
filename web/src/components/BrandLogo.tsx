import { useId } from "react";

export function BrandLogo({ className = "h-9 w-9" }: { className?: string }) {
  const uid = useId().replace(/:/g, "");
  const bg = `rp-bg-${uid}`;
  const gt = `rp-gt-${uid}`;
  const gb = `rp-gb-${uid}`;
  const rim = `rp-rim-${uid}`;
  const fwd = `rp-fwd-${uid}`;
  const ret = `rp-ret-${uid}`;
  const cs = `rp-cs-${uid}`;
  const cf = `rp-cf-${uid}`;

  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      viewBox="0 0 512 512"
      role="img"
      aria-label="relaypass"
      className={`shrink-0 ${className}`}
    >
      <defs>
        <linearGradient id={bg} x1="0%" y1="0%" x2="100%" y2="100%">
          <stop offset="0%" stopColor="#131C31" />
          <stop offset="55%" stopColor="#0B1120" />
          <stop offset="100%" stopColor="#060913" />
        </linearGradient>
        <radialGradient id={gt} cx="28%" cy="22%" r="54%">
          <stop offset="0%" stopColor="#22D3EE" stopOpacity="0.2" />
          <stop offset="100%" stopColor="#22D3EE" stopOpacity="0" />
        </radialGradient>
        <radialGradient id={gb} cx="76%" cy="78%" r="54%">
          <stop offset="0%" stopColor="#818CF8" stopOpacity="0.2" />
          <stop offset="100%" stopColor="#818CF8" stopOpacity="0" />
        </radialGradient>
        <linearGradient id={rim} x1="0%" y1="0%" x2="100%" y2="100%">
          <stop offset="0%" stopColor="#38BDF8" stopOpacity="0.55" />
          <stop offset="50%" stopColor="#334155" stopOpacity="0.55" />
          <stop offset="100%" stopColor="#818CF8" stopOpacity="0.55" />
        </linearGradient>
        <linearGradient id={fwd} x1="12%" y1="30%" x2="88%" y2="50%">
          <stop offset="0%" stopColor="#22D3EE" />
          <stop offset="100%" stopColor="#10B981" />
        </linearGradient>
        <linearGradient id={ret} x1="88%" y1="70%" x2="12%" y2="50%">
          <stop offset="0%" stopColor="#818CF8" />
          <stop offset="100%" stopColor="#38BDF8" />
        </linearGradient>
        <linearGradient id={cs} x1="0%" y1="0%" x2="100%" y2="100%">
          <stop offset="0%" stopColor="#38BDF8" />
          <stop offset="50%" stopColor="#34D399" />
          <stop offset="100%" stopColor="#818CF8" />
        </linearGradient>
        <linearGradient id={cf} x1="0%" y1="0%" x2="100%" y2="100%">
          <stop offset="0%" stopColor="#FFFFFF" />
          <stop offset="100%" stopColor="#BAE6FD" />
        </linearGradient>
      </defs>

      <rect x="10" y="10" width="492" height="492" rx="118" fill={`url(#${bg})`} />
      <rect x="10" y="10" width="492" height="492" rx="118" fill={`url(#${gt})`} />
      <rect x="10" y="10" width="492" height="492" rx="118" fill={`url(#${gb})`} />
      <rect x="12" y="12" width="488" height="488" rx="116" fill="none" stroke={`url(#${rim})`} strokeWidth="5" />

      <circle cx="256" cy="256" r="144" fill="none" stroke="#1E293B" strokeWidth="3" strokeDasharray="6 10" opacity="0.85" />

      <g>
        <path
          d="M 118 214 A 144 144 0 0 1 391 207"
          fill="none"
          stroke={`url(#${fwd})`}
          strokeWidth="36"
          strokeLinecap="round"
        />
        <path d="M 397 157 L 417 229 L 346 222 Z" fill="#10B981" stroke="#10B981" strokeWidth="11" strokeLinejoin="round" />

        <path
          d="M 394 298 A 144 144 0 0 1 121 305"
          fill="none"
          stroke={`url(#${ret})`}
          strokeWidth="36"
          strokeLinecap="round"
        />
        <path d="M 115 355 L 95 283 L 166 290 Z" fill="#38BDF8" stroke="#38BDF8" strokeWidth="11" strokeLinejoin="round" />

        <rect
          x="198"
          y="198"
          width="116"
          height="116"
          rx="25"
          transform="rotate(45 256 256)"
          fill="#0F172A"
          stroke={`url(#${cs})`}
          strokeWidth="10"
        />
        <rect
          x="222"
          y="222"
          width="68"
          height="68"
          rx="15"
          transform="rotate(45 256 256)"
          fill={`url(#${cf})`}
        />
        <path
          d="M 235 257 L 249 271 L 278 241"
          fill="none"
          stroke="#0B1120"
          strokeWidth="11"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </g>
    </svg>
  );
}
