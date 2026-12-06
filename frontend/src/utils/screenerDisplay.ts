/**
 * Pure display formatters for Swing Screener cards (veto badges & Advisory Panel).
 */

export interface AdvisoryPanelLike {
  consensus?: string;
  ca_forensic?: { verdict?: string; grade?: string; score?: number; status?: string };
  cfa_valuation?: { verdict?: string; style_tag?: string; score?: number; status?: string };
  risk_analyst?: {
    risk_tier?: string;
    var_95_daily_pct?: number;
    risk_grade?: string;
    var_95_pct?: number;
  };
  security_analyst?: { verdict?: string; score?: number; status?: string };
}

/**
 * Return the first natural sentence of an advice string without splitting on
 * decimal points inside percentages or INR prices (e.g. `-3.9%` or `₹2317.00`).
 */
export function extractConciseVetoAdvice(advice?: string | null): string {
  if (!advice) return '';
  const cleaned = String(advice).trim();
  if (!cleaned) return '';
  const match = cleaned.split(/\.(?:\s|$)/);
  return (match[0] || cleaned).trim();
}

export interface FormattedAdvisoryLabels {
  ca: string;
  cfa: string;
  risk: string;
  security: string;
}

/**
 * Format CA / CFA / Risk / Security labels cleanly from backend AdvisoryPanel payloads
 * while remaining backwards-compatible with legacy `.status` / `.risk_grade` cached shapes.
 */
export function formatAdvisoryLabels(adv?: AdvisoryPanelLike | null): FormattedAdvisoryLabels {
  if (!adv) {
    return { ca: '—', cfa: '—', risk: '—', security: '—' };
  }
  const caVerdict = adv.ca_forensic?.verdict || adv.ca_forensic?.status || '';
  const caGrade = adv.ca_forensic?.grade;
  const ca = caGrade ? `${caVerdict ? `${caVerdict} ` : ''}(${caGrade})`.trim() : caVerdict || '—';

  const cfa = adv.cfa_valuation?.verdict || adv.cfa_valuation?.status || '—';

  const riskTier = adv.risk_analyst?.risk_tier || adv.risk_analyst?.risk_grade || '—';
  const varVal = adv.risk_analyst?.var_95_daily_pct ?? adv.risk_analyst?.var_95_pct;
  const risk = `${riskTier} (VaR ${varVal !== undefined && varVal !== null ? varVal : '—'}%)`;

  const security = adv.security_analyst?.verdict || adv.security_analyst?.status || '—';

  return { ca, cfa, risk, security };
}
