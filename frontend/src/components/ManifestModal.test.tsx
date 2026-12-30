import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import axios from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ClusterReadOnlyContext } from '../lib/clusterAccess'
import ManifestModal from './ManifestModal'

vi.mock('axios', async (importOriginal) => {
  const actual = await importOriginal<typeof import('axios')>()
  return { default: { ...actual.default, get: vi.fn(), post: vi.fn() } }
})

const mockedAxios = vi.mocked(axios, true)
const manifest = 'apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\n  uid: original\n  resourceVersion: "42"\n'
const preview = {
  resource: 'Deployment/web', namespace: 'shop', truncated: false,
  changes: [{ path: '/spec/replicas', before: '2', after: '4' }],
}
const conflict = {
  response: {
    status: 409,
    data: { detail: 'Deployment/web: conflict with "gitops": .spec.replicas', can_force_conflicts: true },
  },
}

function renderModal(readOnly = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const result = render(
    <QueryClientProvider client={client}>
      <ClusterReadOnlyContext.Provider value={readOnly}>
        <ManifestModal isOpen onClose={() => {}} kind="Deployment" name="web" namespace="shop" />
      </ClusterReadOnlyContext.Provider>
    </QueryClientProvider>,
  )
  return { ...result, client }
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
    mockedAxios.post.mockResolvedValue({ data: { message: 'Dry-run succeeded', preview } })
    const user = userEvent.setup()
    renderModal()

    await user.click(await screen.findByRole('button', { name: /edit yaml/i }))
    await user.click(screen.getByRole('button', { name: /dry-run/i }))

    expect(await screen.findByText('Dry-run succeeded')).toBeInTheDocument()
    expect(mockedAxios.post).toHaveBeenCalledWith('/api/actions/apply-yaml', {
      manifest,
      namespace: 'shop',
      dry_run: true,
      include_diff: true,
    })
    expect(screen.getByText('/spec/replicas')).toBeInTheDocument()
    expect(screen.getByRole('cell', { name: '2' })).toBeInTheDocument()
    expect(screen.getByRole('cell', { name: '4' })).toBeInTheDocument()
    await user.type(screen.getByRole('textbox'), '# edited')
    expect(screen.queryByText('/spec/replicas')).not.toBeInTheDocument()
  })

  it('previews an override without applying it and keeps the separate confirmation', async () => {
    mockedAxios.post.mockRejectedValueOnce(conflict)
      .mockResolvedValueOnce({ data: { message: 'Dry-run succeeded', preview } })
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const user = userEvent.setup()
    renderModal()
    await user.click(await screen.findByRole('button', { name: /edit yaml/i }))
    await user.click(screen.getByRole('button', { name: 'Dry-Run' }))
    await user.click(await screen.findByRole('button', { name: 'Preview override' }))
    expect(await screen.findByText('/spec/replicas')).toBeInTheDocument()
    expect(screen.getByText('Original conflict without override:')).toBeInTheDocument()
    expect(screen.getByText(conflict.response.data.detail)).toBeInTheDocument()
    expect(mockedAxios.post).toHaveBeenLastCalledWith('/api/actions/apply-yaml', {
      manifest, namespace: 'shop', dry_run: true, include_diff: true, force_conflicts: true,
    })
    expect(confirm).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Force Apply' }))
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('gitops'))
    expect(mockedAxios.post).toHaveBeenCalledTimes(2)
  })

  it('surfaces the API error detail when apply validation fails', async () => {
    mockedAxios.post.mockRejectedValue({ response: { data: { detail: 'Invalid YAML: mapping values' } } })
    const user = userEvent.setup()
    renderModal()

    await user.click(await screen.findByRole('button', { name: /edit yaml/i }))
    await user.click(screen.getByRole('button', { name: /dry-run/i }))

    expect(await screen.findByText('Invalid YAML: mapping values')).toBeInTheDocument()
  })

  it('allows override previews but disables both live apply paths in read-only mode', async () => {
    mockedAxios.post.mockRejectedValueOnce(conflict)
      .mockResolvedValueOnce({ data: { message: 'Dry-run succeeded', preview } })
    const user = userEvent.setup()
    renderModal(true)
    await user.click(await screen.findByRole('button', { name: 'Edit YAML' }))
    expect(screen.getByRole('button', { name: 'Apply' })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: 'Dry-Run' }))
    await user.click(await screen.findByRole('button', { name: 'Preview override' }))
    expect(await screen.findByText('/spec/replicas')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Force Apply' })).toBeDisabled()
    expect(mockedAxios.post).toHaveBeenCalledTimes(2)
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

  it('discards the draft and preview when the live manifest changes', async () => {
    mockedAxios.post.mockResolvedValue({ data: { message: 'Dry-run succeeded', preview } })
    const user = userEvent.setup()
    const { client } = renderModal()
    await user.click(await screen.findByRole('button', { name: 'Edit YAML' }))
    await user.type(screen.getByRole('textbox'), '# draft')
    await user.click(screen.getByRole('button', { name: 'Dry-Run' }))
    expect(await screen.findByText('/spec/replicas')).toBeVisible()

    const updated = manifest.replace('resourceVersion: "42"', 'resourceVersion: "43"')
    act(() => client.setQueryData(['manifest', 'Deployment', 'web', 'shop'], { yaml: updated }))
    expect(await screen.findByRole('textbox')).toHaveValue(updated)
    expect(screen.queryByText('/spec/replicas')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Dry-Run' }))
    expect(mockedAxios.post).toHaveBeenLastCalledWith('/api/actions/apply-yaml', {
      manifest: updated, namespace: 'shop', dry_run: true, include_diff: true,
    })
  })
})
