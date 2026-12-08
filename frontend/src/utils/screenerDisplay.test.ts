import { describe, expect, it } from 'vitest';
import { extractConciseVetoAdvice, formatAdvisoryLabels, selectDefaultScreenerTab } from './screenerDisplay';

describe('screenerDisplay utilities', () => {
  it('preserves decimal percentages and INR amounts when extracting concise veto advice', () => {
    const raw =
      'Precision Veto -> HOLD: Steep intraday selloff filter (-3.9% today); await stabilization. Support ₹2317.00, Resistance ₹2640.50.';
    expect(extractConciseVetoAdvice(raw)).toBe(
      'Precision Veto -> HOLD: Steep intraday selloff filter (-3.9% today); await stabilization',
    );
  });

  it('extracts expectancy gate advice without cutting decimals', () => {
    const raw = 'Expectancy Gate -> HOLD: Net Expected Value EV +0.82% < +1.5% floor. Support ₹1302.66, Target ₹1397.39.';
    expect(extractConciseVetoAdvice(raw)).toBe(
      'Expectancy Gate -> HOLD: Net Expected Value EV +0.82% < +1.5% floor',
    );
  });

  it('formats live AdvisoryPanel verdicts, grades, and VaR cleanly', () => {
    const formatted = formatAdvisoryLabels({
      ca_forensic: { verdict: 'PASS', grade: 'A+' },
      cfa_valuation: { verdict: 'BUY' },
      risk_analyst: { risk_tier: 'LOW', var_95_daily_pct: -1.42 },
      security_analyst: { verdict: 'CLEAR' },
    });
    expect(formatted).toEqual({
      ca: 'PASS (A+)',
      cfa: 'BUY',
      risk: 'LOW (VaR -1.42%)',
      security: 'CLEAR',
    });
  });

  it('falls back gracefully for empty or legacy cached advisory payloads', () => {
    expect(formatAdvisoryLabels(undefined)).toEqual({ ca: '—', cfa: '—', risk: '—', security: '—' });
    expect(
      formatAdvisoryLabels({
        ca_forensic: { status: 'PASS' },
        cfa_valuation: { status: 'HOLD' },
        risk_analyst: { risk_grade: 'MODERATE', var_95_pct: -2.5 },
        security_analyst: { status: 'CLEAR' },
      }),
    ).toEqual({
      ca: 'PASS',
      cfa: 'HOLD',
      risk: 'MODERATE (VaR -2.5%)',
      security: 'CLEAR',
    });
  });

  it('prioritizes BUY > SELL > HOLD > ALL without trapping users in HOLD when SELL setups exist', () => {
    expect(selectDefaultScreenerTab({ buy_stocks: [{}], sell_stocks: [{}], hold_stocks: [{}] })).toBe('BUY');
    expect(selectDefaultScreenerTab({ buy_stocks: [], sell_stocks: [{}], hold_stocks: [{}, {}] })).toBe('SELL');
    expect(selectDefaultScreenerTab({ buy_stocks: [], sell_stocks: [], hold_stocks: [{}] })).toBe('HOLD');
    expect(selectDefaultScreenerTab({ buy_stocks: [], sell_stocks: [], hold_stocks: [] })).toBe('ALL');
  });
});
