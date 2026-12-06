import React from "react";

interface PromptSQLSymbolProps {
  size?: number;
  className?: string;
}

export const PromptSQLSymbol: React.FC<PromptSQLSymbolProps> = ({
  size = 36,
  className = "",
}) => {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 64 64"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      className={`shrink-0 ${className}`}
      aria-hidden="true"
    >
      {/* Three intersecting orbital rings */}
      <ellipse
        cx="32"
        cy="32"
        rx="13"
        ry="27.5"
        stroke="#0DA4AA"
        strokeWidth="2"
      />
      <ellipse
        cx="32"
        cy="32"
        rx="13"
        ry="27.5"
        transform="rotate(60 32 32)"
        stroke="#0DA4AA"
        strokeWidth="2"
      />
      <ellipse
        cx="32"
        cy="32"
        rx="13"
        ry="27.5"
        transform="rotate(-60 32 32)"
        stroke="#0DA4AA"
        strokeWidth="2"
      />

      {/* Inner stacked database cylinder (centered with clear padding) */}
      <ellipse
        cx="32"
        cy="27.2"
        rx="4.6"
        ry="1.7"
        stroke="#0DA4AA"
        strokeWidth="1.6"
      />
      <path
        d="M27.4 27.2V36.8A4.6 1.7 0 0 0 36.6 36.8V27.2"
        stroke="#0DA4AA"
        strokeWidth="1.6"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <path
        d="M27.4 30.4A4.6 1.7 0 0 0 36.6 30.4"
        stroke="#0DA4AA"
        strokeWidth="1.6"
        strokeLinecap="round"
      />
      <path
        d="M27.4 33.6A4.6 1.7 0 0 0 36.6 33.6"
        stroke="#0DA4AA"
        strokeWidth="1.6"
        strokeLinecap="round"
      />
    </svg>
  );
};

interface PromptSQLLogoProps {
  showWordmark?: boolean;
  theme?: "light" | "dark";
  symbolSize?: number;
  wordmarkClassName?: string;
  className?: string;
}

export const PromptSQLLogo: React.FC<PromptSQLLogoProps> = ({
  showWordmark = true,
  theme = "light",
  symbolSize = 36,
  wordmarkClassName = "text-xl sm:text-2xl",
  className = "",
}) => {
  return (
    <span className={`inline-flex items-center gap-1.5 select-none ${className}`}>
      <PromptSQLSymbol size={symbolSize} />
      {showWordmark && (
        <span
          className={`font-serif font-normal tracking-normal leading-none ${wordmarkClassName}`}
          style={{ fontFamily: 'Georgia, Cambria, "Times New Roman", Times, serif' }}
        >
          <span className={theme === "dark" ? "text-[#FFFDFC]" : "text-[#0F172A]"}>
            Prompt
          </span>
          <span className="text-[#0DA4AA]">SQL</span>
        </span>
      )}
    </span>
  );
};
