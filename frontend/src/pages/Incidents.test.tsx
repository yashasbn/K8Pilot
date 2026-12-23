import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import axios from 'axios'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { IncidentItem } from '../lib/incidents'
import Incidents from './Incidents'

vi.mock('axios', async (importOriginal) => {
  const actual = await importOriginal<typeof import('axios')>()
  return { default: { ...actual.default, get: vi.fn(), post: vi.fn() } }
})

const mockedAxios = vi.mocked(axios, true)

describe('incident remediation', () => {
  beforeEach(() => {
    vi.resetAllMocks()
  })

  function renderIncidents(rollout?: NonNullable<IncidentItem['details']>['remediation_rollout']) {
    mockedAxios.get.mockImplementation(async (url) => {
      if (String(url).startsWith('/api/incidents?')) {
        return { data: [{
          id: 17,
          title: 'CrashLoopBackOff: worker',
          namespace: 'shop',
          severity: 'critical',
          status: 'open',
          details: {
            remediation_requested_at: '2026-01-01T00:00:00Z',
            remediation_message: 'Triggered rolling restart',
            remediation_rollout: rollout,
          },
        }] }
      }
      return { data: {} }
    })
    mockedAxios.post.mockResolvedValue({ data: { message: 'Remediation requested' } })
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter><Incidents /></MemoryRouter>
      </QueryClientProvider>,
    )
  }

  it('identifies the rollout awaiting automatic verification without claiming recovery', async () => {
    renderIncidents({
      kind: 'Deployment', name: 'worker', uid: 'worker-uid', generation: 5, restarted_at: '2026-01-01T00:00:00Z',
    })
    expect(await screen.findByText(/after verifying generation 5 is healthy/i)).toBeInTheDocument()
    expect(screen.queryByText(/Resolution:/i)).not.toBeInTheDocument()
  })

  it('displays the unverified status and asks for confirmation before triggering remediation', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
    const user = userEvent.setup()
    renderIncidents()

    expect(await screen.findByText(/verify recovery before dismissing this incident/i)).toBeInTheDocument()
    const button = screen.getByRole('button', { name: 'Auto-Heal' })
    await user.click(button)
    expect(mockedAxios.post).not.toHaveBeenCalled()
    expect(confirm).toHaveBeenCalledWith(
      "Run remediation for incident #17 in namespace 'shop'? This may restart a workload or delete a pod.",
    )
    await user.click(button)
    await waitFor(() => expect(mockedAxios.post).toHaveBeenCalledWith('/api/incidents/17/heal', { initiated_by: 'user' }))
    confirm.mockRestore()
  })
})
