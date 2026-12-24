import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import axios from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ManifestModal from './ManifestModal'

vi.mock('axios', async (importOriginal) => {
  const actual = await importOriginal<typeof import('axios')>()
  return { default: { ...actual.default, get: vi.fn(), post: vi.fn() } }
})

const mockedAxios = vi.mocked(axios, true)
const manifest = 'apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n  uid: original\n  resourceVersion: "42"\n'
const conflict = {
  response: {
    status: 409,
    data: { detail: 'Deployment/web: conflict with "gitops": .spec.replicas', can_force_conflicts: true },
  },
}

function renderModal() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <ManifestModal isOpen onClose={() => {}} kind="Deployment" name="web" namespace="shop" />
    </QueryClientProvider>,
  )
}

describe('ManifestModal', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    mockedAxios.get.mockResolvedValue({ data: { yaml: manifest } })
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('sends a dry-run for the edited manifest and shows the server result', async () => {
    mockedAxios.post.mockResolvedValue({ data: { message: 'Dry-run succeeded' } })
    const user = userEvent.setup()
    renderModal()

    await user.click(await screen.findByRole('button', { name: /edit yaml/i }))
    await user.click(screen.getByRole('button', { name: /dry-run/i }))

    expect(await screen.findByText('Dry-run succeeded')).toBeInTheDocument()
    expect(mockedAxios.post).toHaveBeenCalledWith('/api/actions/apply-yaml', {
      manifest,
      namespace: 'shop',
      dry_run: true,
    })
  })

  it('surfaces the API error detail when apply validation fails', async () => {
    mockedAxios.post.mockRejectedValue({ response: { data: { detail: 'Invalid YAML: mapping values' } } })
    const user = userEvent.setup()
    renderModal()

    await user.click(await screen.findByRole('button', { name: /edit yaml/i }))
    await user.click(screen.getByRole('button', { name: /dry-run/i }))

    expect(await screen.findByText('Invalid YAML: mapping values')).toBeInTheDocument()
  })

  it('requires a separate confirmation before taking ownership of conflicting fields', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(true).mockReturnValueOnce(false).mockReturnValueOnce(true)
    mockedAxios.post.mockRejectedValueOnce(conflict).mockResolvedValueOnce({ data: { message: 'Applied' } })
    const user = userEvent.setup()
    renderModal()
    await user.click(await screen.findByRole('button', { name: /edit yaml/i }))
    await user.click(screen.getByRole('button', { name: 'Apply' }))
    expect(await screen.findByText(conflict.response.data.detail)).toBeInTheDocument()
    const override = screen.getByRole('button', { name: 'Force Apply' })
    await user.click(override)
    expect(confirm).toHaveBeenLastCalledWith(expect.stringMatching(/take ownership/i))
    expect(mockedAxios.post).toHaveBeenCalledTimes(1)
    expect(mockedAxios.post.mock.calls[0][1]).not.toHaveProperty('force_conflicts', true)
    await user.click(override)
    expect(mockedAxios.post).toHaveBeenLastCalledWith('/api/actions/apply-yaml', {
      manifest, namespace: 'shop', dry_run: false, force_conflicts: true,
    })
    expect(await screen.findByText('Applied')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Force Apply' })).not.toBeInTheDocument()
  })

  it('clears a dry-run override on edit and never offers it for an ordinary 409', async () => {
    mockedAxios.post.mockRejectedValueOnce(conflict)
      .mockRejectedValueOnce({ response: { status: 409, data: { detail: 'Object modified' } } })
    const user = userEvent.setup()
    renderModal()
    await user.click(await screen.findByRole('button', { name: /edit yaml/i }))
    await user.click(screen.getByRole('button', { name: 'Dry-Run' }))
    expect(await screen.findByRole('button', { name: 'Force Apply' })).toBeInTheDocument()
    await user.type(screen.getByRole('textbox'), '# changed')
    expect(screen.queryByRole('button', { name: 'Force Apply' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Dry-Run' }))
    expect(await screen.findByText('Object modified')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Force Apply' })).not.toBeInTheDocument()
  })
})
