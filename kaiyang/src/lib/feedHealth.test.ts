import { describe, expect, it } from 'vitest';
import { feedHealthLabel, feedHealthClass, proxyHealthLabel, degradationCount, unknownCount, sourceTimeLabel } from './feedHealth';

describe('data health is separate from process success', () => {
  it('does not invent health for an old backend', () => {
    expect(feedHealthLabel({})).toBe('数据监控未提供');
  });
  it('keeps unmonitored jobs out of degradation', () => {
    expect(feedHealthLabel({ monitoring_status: 'not_monitored' })).toContain('未纳入');
  });
  it('labels preserved values explicitly', () => {
    expect(feedHealthLabel({ data_health: { data_health: 'degraded', fetch_status: 'failed', availability: 'cached', freshness: 'unknown' } })).toContain('保留旧值');
  });
  it('does not turn missing summary into recovery', () => {
    expect(proxyHealthLabel()).toContain('未知');
  });
  it('shows operator hold independently', () => {
    expect(proxyHealthLabel({ status: 'ok', covered_sources: 10, proxy_state: 'DOWN', operator_hold: true })).toContain('人工确认断流');
  });
  it('does not invent zero degradation', () => {
    expect(degradationCount()).toBe('未知');
  });
  it('counts only supplied valid fields', () => {
    expect(degradationCount({ covered_sources: 10, proxy_state: 'DOWN', counts: { degraded: 2, unavailable: 1, stale: 1 } })).toBe('4');
  });
  it('does not paint unknown data green', () => {
    expect(feedHealthClass({})).toBe('text-white/40');
  });
  it('shows unknown count separately from zero degradation', () => {
    expect(unknownCount({ covered_sources: 10, proxy_state: 'DOWN', counts: { degraded: 0, unknown: 10 } })).toBe('10');
    expect(unknownCount()).toBe('未知');
  });
  it('does not display fallback-now as an upstream timestamp', () => {
    expect(sourceTimeLabel({ data_health: { data_health: 'unknown', fetch_status: 'ok', availability: 'available', freshness: 'unknown', provider_time_present: false, source_as_of: '2026-12-29T03:00:00Z', source_as_of_kind: 'fallback_now' } })).toBe('上游时点未知（回退时间未作为源时点）');
    expect(sourceTimeLabel({})).toBe('源时点未验证');
  });
  it('displays only verified provider timestamps', () => {
    expect(sourceTimeLabel({ data_health: { data_health: 'unknown', fetch_status: 'ok', availability: 'available', freshness: 'unknown', provider_time_present: true, source_as_of: '2026-12-29T03:00:00Z', source_as_of_kind: 'provider' } })).toContain('上游时点：2026-12-29T03:00:00Z');
  });
  it('shows confirmed preserved values without implying current data', () => {
    const fetcher = { data_health: { data_health: 'degraded' as const, fetch_status: 'failed' as const,
      availability: 'cached' as const, freshness: 'unknown' as const, publish_status: 'preserved' as const,
      previous_good_preserved: true } };
    expect(feedHealthLabel(fetcher)).toBe('数据降级（已确认保留旧良值）');
    expect(feedHealthClass(fetcher)).toBe('text-amber-200');
  });
  it('explains news delay without making unknown healthy', () => {
    const fetcher = { data_health: { data_health: 'unknown' as const, fetch_status: 'ok' as const,
      availability: 'available' as const, freshness: 'unknown' as const, reason_codes: ['news_content_delayed_2h_4h'] } };
    expect(feedHealthLabel(fetcher)).toBe('新闻延迟2–4小时（健康未知）');
    expect(feedHealthClass(fetcher)).toBe('text-white/40');
  });
});
