import type { Fetcher, FeedHealthSummary } from '@/types/control';

const LABELS = {
  ok: '数据可用', degraded: '数据降级', unavailable: '数据不可用',
  stale: '数据陈旧', unknown: '数据健康未知',
} as const;

export function feedHealthLabel(fetcher: Pick<Fetcher, 'data_health' | 'monitoring_status'>): string {
  if (fetcher.monitoring_status === 'not_monitored') return '未纳入本轮数据监控';
  if (!fetcher.data_health) return '数据监控未提供';
  const status = fetcher.data_health.data_health;
  const label = status === 'unknown' && fetcher.data_health.reason_codes?.includes('news_content_delayed_2h_4h')
    ? '新闻延迟2–4小时（健康未知）' : LABELS[status] ?? LABELS.unknown;
  if (fetcher.data_health.previous_good_preserved === true && fetcher.data_health.availability === 'cached') {
    return `${label}（已确认保留旧良值）`;
  }
  return fetcher.data_health.availability === 'cached' ? `${label}（保留旧值）` : label;
}

export function feedHealthClass(fetcher: Pick<Fetcher, 'data_health'>): string {
  const status = fetcher.data_health?.data_health;
  if (status === 'ok') return 'text-emerald-300';
  if (status === 'unavailable' || status === 'stale') return 'text-red-300';
  if (status === 'degraded') return 'text-amber-200';
  return 'text-white/40';
}

export function sourceTimeLabel(fetcher: Pick<Fetcher, 'data_health'>): string {
  const health = fetcher.data_health;
  if (health?.provider_time_present === false || health?.source_as_of_kind === 'fallback_now') {
    return '上游时点未知（回退时间未作为源时点）';
  }
  if (health?.provider_time_present === true && health.source_as_of_kind === 'provider' && health.source_as_of) {
    return `上游时点：${health.source_as_of}`;
  }
  return '源时点未验证';
}

export function proxyHealthLabel(summary?: FeedHealthSummary | null): string {
  if (!summary || summary.status !== 'ok') return '代理与数据监控状态未知';
  if (summary.operator_hold) return '机场/代理：人工确认断流，未验证恢复';
  if (summary.proxy_state === 'UP') return '代理出口样本通过；不代表数据已补齐';
  return `代理出口：${summary.proxy_state}`;
}

export function degradationCount(summary?: FeedHealthSummary | null): string {
  const counts = summary?.counts;
  const values = [counts?.degraded, counts?.unavailable, counts?.stale];
  if (values.some((value) => typeof value !== 'number' || !Number.isFinite(value) || value < 0)) return '未知';
  return String(values.reduce<number>((sum, value) => sum + (value as number), 0));
}

export function unknownCount(summary?: FeedHealthSummary | null): string {
  const value = summary?.counts?.unknown;
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? String(value) : '未知';
}
