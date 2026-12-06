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
        rx="11.5"
        ry="27.5"
        stroke="#0DA4AA"
        strokeWidth="2.3"
      />
      <ellipse
        cx="32"
        cy="32"
        rx="11.5"
        ry="27.5"
        transform="rotate(60 32 32)"
        stroke="#0DA4AA"
        strokeWidth="2.3"
      />
      <ellipse
        cx="32"
        cy="32"
        rx="11.5"
        ry="27.5"
        transform="rotate(-60 32 32)"
        stroke="#0DA4AA"
        strokeWidth="2.3"
      />

      {/* Inner stacked database cylinder */}
      <ellipse
        cx="32"
        cy="24.5"
        rx="6.2"
        ry="2.4"
        stroke="#0DA4AA"
        strokeWidth="1.9"
      />
      <path
        d="M25.8 24.5V39.5C25.8 40.8255 28.5758 41.9 32 41.9C35.4242 41.9 38.2 40.8255 38.2 39.5V24.5"
        stroke="#0DA4AA"
        strokeWidth="1.9"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <path
        d="M25.8 29.5C25.8 30.8255 28.5758 31.9 32 31.9C35.4242 31.9 38.2 30.8255 38.2 29.5"
        stroke="#0DA4AA"
        strokeWidth="1.9"
        strokeLinecap="round"
      />
      <path
        d="M25.8 34.5C25.8 35.8255 28.5758 36.9 32 36.9C35.4242 36.9 38.2 35.8255 38.2 34.5"
        stroke="#0DA4AA"
        strokeWidth="1.9"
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
