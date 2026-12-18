import { describe, expect, it } from 'vitest'
import { type IncidentItem, matchesIncidentSearch } from './incidents'

const incident = (overrides: Partial<IncidentItem> = {}): IncidentItem => ({
  id: 1,
  title: 'CrashLoopBackOff detected',
  namespace: 'payments',
  severity: 'critical',
  source: 'monitor',
  details: { pod_name: 'api-7d9f', reason: 'OOMKilled' },
  status: 'open',
  created_at: null,
  ...overrides,
})

describe('matchesIncidentSearch', () => {
  it('matches everything for an empty or blank query', () => {
    expect(matchesIncidentSearch(incident(), '')).toBe(true)
    expect(matchesIncidentSearch(incident(), '   ')).toBe(true)
  })

  it('matches title, namespace and detail fields case-insensitively', () => {
    expect(matchesIncidentSearch(incident(), 'crashloop')).toBe(true)
    expect(matchesIncidentSearch(incident(), 'PAYMENTS')).toBe(true)
    expect(matchesIncidentSearch(incident(), 'api-7d')).toBe(true)
    expect(matchesIncidentSearch(incident(), 'oomkilled')).toBe(true)
  })

  it('does not match unrelated text and tolerates missing details', () => {
    expect(matchesIncidentSearch(incident(), 'ingress')).toBe(false)
    expect(matchesIncidentSearch(incident({ details: null }), 'oomkilled')).toBe(false)
  })
})
