// Web fonts and shared browser styling.
import { Platform } from 'react-native';
import { colors, font, radius, tint } from '../components/theme';

let done = false;

export function installWebStyles(): void {
  if (done || Platform.OS !== 'web' || typeof document === 'undefined') return;
  done = true;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = 'https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Manrope:wght@500;600;700;800&display=swap';
  document.head.appendChild(link);

  const style = document.createElement('style');
  style.setAttribute('data-scopeiq', 'global');
  style.textContent = `
    html, body { background: ${colors.bg}; color: ${colors.text}; }
    body { -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; text-rendering: optimizeLegibility; }
    [class^="css-text-"]:not([class*="r-fontFamily-"]),
    [class*=" css-text-"]:not([class*="r-fontFamily-"]),
    [class^="css-textinput-"]:not([class*="r-fontFamily-"]),
    [class*=" css-textinput-"]:not([class*="r-fontFamily-"]) {
      font-family: ${font.family};
      font-feature-settings: "cv11", "ss01";
    }
    :is(input, textarea, select, button, [role="button"], [role="link"], [role="tab"], [role="checkbox"], a):focus-visible {
      outline: 2px solid ${colors.accent}; outline-offset: 2px;
    }
    #scopeiq-sidebar, #scopeiq-top-brand, [data-scopeiq-page-heading] { user-select: none; caret-color: transparent; }
    ::selection { background: ${tint.info.line}; color: ${colors.text}; }
    ::-webkit-scrollbar { width: 10px; height: 10px; }
    ::-webkit-scrollbar-thumb { background: ${colors.borderStrong}; border-radius: ${radius.md}px; border: 2px solid transparent; background-clip: content-box; }
    ::-webkit-scrollbar-thumb:hover { background: ${colors.faint}; border: 2px solid transparent; background-clip: content-box; }
    ::-webkit-scrollbar-track { background: transparent; }
    @keyframes siq-pulse { 0%, 100% { opacity: 1; } 50% { opacity: .45; } }
    .siq-skeleton { animation: siq-pulse 1.4s ease-in-out infinite; }
  `;
  document.head.appendChild(style);
}
