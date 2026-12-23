import type { Micros } from '../data/types';

export const usd = (m: Micros, digits = 2): string =>
  '$' + (m / 1_000_000).toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });

/** For single calls, which often cost less than a cent. */
export const usdFine = (m: Micros): string => usd(m, m > 0 && m < 10_000 ? 4 : 2);

/** 1,284 · 61.3 thousand · 1.07 billion — words read better than SI suffixes for counts of people-like things. */
export function count(n: number): string {
  const a = Math.abs(n);
  if (a >= 1e9) return trim(n / 1e9) + ' billion';
  if (a >= 1e6) return trim(n / 1e6) + ' million';
  if (a >= 1e4) return trim(n / 1e3) + ' thousand';
  return Math.round(n).toLocaleString('en-US');
}

/** Compact form for tight spaces: 1.07B, 61.3M, 12.4k. */
export function short(n: number): string {
  const a = Math.abs(n);
  if (a >= 1e9) return trim(n / 1e9) + 'B';
  if (a >= 1e6) return trim(n / 1e6) + 'M';
  if (a >= 1e3) return trim(n / 1e3) + 'k';
  return Math.round(n).toString();
}

function trim(v: number): string {
  return v >= 100 ? v.toFixed(0) : v >= 10 ? v.toFixed(1) : v.toFixed(2);
}

export const clock = (s: number): string =>
  String(Math.floor(s / 60)).padStart(2, '0') + ':' + String(Math.round(s % 60)).padStart(2, '0');

export const pct = (v: number): string => Math.round(v * 100) + '%';
