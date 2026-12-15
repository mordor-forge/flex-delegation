// Headless render smoke test for flex-delegation/desktop/plugin.js.
// Runs both renderToString AND a full jsdom client render + dialog open + tab switch + unmount
// while asserting zero React errors/warnings and validating real SDK prop contracts.
// Run: node tests/smoke_render.mjs
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const hermesRoot = process.env.HERMES_AGENT_SRC || `${process.env.HOME}/.hermes/hermes-agent`
const desktopPkg = path.join(hermesRoot, 'apps', 'desktop', 'package.json')
const require = createRequire(fs.existsSync(desktopPkg) ? desktopPkg : path.join(hermesRoot, 'package.json'))
const React = require('react')
const { renderToString } = require('react-dom/server')
const jsxRuntime = require('react/jsx-runtime')

const fixtureState = {
  backend: 'flex',
  default_target: 'profile:deepseek',
  persistent_default: 'profile:deepseek',
  session_default: '',
  allow_direct_catalog: true,
  session_override_count: 1,
  routes: {
    neon: {
      kind: 'model',
      provider: 'custom:litellm',
      model: 'gemini-4-neon',
      reasoning_effort: 'medium',
      cost_tier: 'paid',
      default_policy: 'read-only',
      description: 'Gemini 4 Neon read-only critique',
      scope: 'persistent'
    }
  },
  profiles: {
    deepseek: { description: 'DeepSeek investigator' },
    coder: { description: 'GLM coder' }
  },
  model_aliases: {
    glm: { model: 'glm-5-3', provider: 'custom:openrouter', cost_tier: 'free' }
  },
  providers: {
    litellm: {
      name: 'litellm',
      canonical_provider: 'custom:litellm',
      display_name: 'LiteLLM Gemini',
      models: ['gemini-4-neon', 'gemini-4-argon'],
      cost_tier: 'paid'
    }
  },
  policies: {
    full: { description: 'Inherit everything', mode: 'deny', builtin: true, scope: 'builtin' },
    'read-only': { description: 'Inspection only', mode: 'deny', builtin: true, scope: 'builtin' },
    'docs-only': { description: 'Docs only', mode: 'allow', builtin: false, scope: 'persistent' }
  },
  ledger: [
    {
      ts: '2026-12-03T13:00:00Z',
      event: 'stop',
      label: 'neon',
      target: 'neon',
      policy: 'read-only',
      cost_tier: 'paid',
      duration_ms: 9830,
      goal_preview: 'Review architecture spec'
    }
  ],
  waves: [
    {
      campaign_id: 'kernel-opt',
      repo_name: 'sample-proj',
      metric: 'throughput_rps',
      direction: 'higher_is_better',
      execution_backend: 'swarm',
      status: 'verified',
      current_wave: 2,
      true_evals_used: 8,
      max_true_evals: 30,
      baseline_median: 100.0,
      best_median: 220.0,
      best_speedup: 2.2,
      effective_sep: 0.015,
      slot_count: 2,
      active_slots: 1,
      yardsticks: [
        {
          name: 'ys-hotloop',
          kind: 'reduced_input',
          target: 'src/algo.py',
          status: 'validated',
          speedup_ratio_r: 32.5,
          tau: 0.87,
          p_pos: 0.012,
          resolved_states: 6
        }
      ]
    }
  ],
  swarms: [
    {
      swarm_id: 'sw1',
      name: 'API refactor',
      goal: 'Refactor the API layer',
      status: 'active',
      workspace_mode: 'worktree',
      repo_path: '/home/user/projects/api',
      created_at: '2026-12-07T12:00:00+00:00',
      updated_at: '2026-12-07T13:04:00+00:00',
      parent_session_id: 'sess-1',
      member_count: 4,
      post_count: 2
    },
    {
      swarm_id: 'sw0',
      name: 'Earlier API pass',
      goal: 'Historical swarm',
      status: 'done',
      workspace_mode: 'shared',
      repo_path: '/home/user/projects/api',
      created_at: '2026-12-06T09:00:00+00:00',
      updated_at: '2026-12-06T10:30:00+00:00',
      parent_session_id: 'sess-0',
      member_count: 3,
      post_count: 7
    }
  ]
}

const swarmMeta = {
  sw1: {
    swarm_id: 'sw1',
    name: 'API refactor',
    goal: 'Refactor the API layer without breaking consumers',
    status: 'active',
    workspace_mode: 'worktree',
    repo_path: '/home/user/projects/api',
    parent_session_id: 'sess-1',
    created_at: '2026-12-07T12:00:00+00:00',
    updated_at: '2026-12-07T13:04:00+00:00',
    config: { max_active_workers: 4, max_fix_rounds: 3 }
  },
  sw0: {
    swarm_id: 'sw0',
    name: 'Earlier API pass',
    goal: 'Historical swarm',
    status: 'done',
    workspace_mode: 'shared',
    repo_path: '/home/user/projects/api',
    parent_session_id: 'sess-0',
    created_at: '2026-12-06T09:00:00+00:00',
    updated_at: '2026-12-06T10:30:00+00:00',
    config: { max_active_workers: 4, max_fix_rounds: 3 }
  }
}

const swarmDetails = {
  sw1: {
    swarm: swarmMeta.sw1,
    members: [
      {
        name: '@coordinator',
        role: 'coordinator',
        status: 'waiting',
        target: '',
        cost_tier: 'unknown',
        owns: [],
        worktree_path: '',
        branch: '',
        fix_rounds: 0,
        resolved_model: '',
        resolved_provider: '',
        model_label: 'parent'
      },
      {
        name: '@alice',
        role: 'worker',
        status: 'active',
        target: 'fast-worker',
        cost_tier: 'free',
        owns: ['src/api/**', 'src/models/**'],
        worktree_path: '/home/user/worktrees/api/sw1-alice',
        branch: 'swarm-member/sw1/alice',
        fix_rounds: 1,
        resolved_model: 'deepseek-chat',
        resolved_provider: 'custom:openrouter',
        model_label: 'fast-worker'
      },
      {
        name: '@verifier',
        role: 'verifier',
        status: 'interrupted',
        target: 'astra-reviewer',
        cost_tier: 'free',
        owns: [],
        worktree_path: '',
        branch: '',
        fix_rounds: 0,
        resolved_model: 'astra-1.0',
        resolved_provider: 'custom:openrouter',
        model_label: 'astra-reviewer'
      },
      {
        name: '@monitor',
        role: 'monitor',
        status: 'waiting',
        target: '',
        cost_tier: 'unknown',
        owns: [],
        worktree_path: '',
        branch: '',
        fix_rounds: 0,
        resolved_model: '',
        resolved_provider: '',
        model_label: 'parent'
      }
    ],
    posts: { count: 2, last_seq: 2, last_ts: '2026-12-07T13:04:00+00:00', by_kind: { brief: 1, diff_ready: 1 } },
    board_path: '/home/user/.hermes/plugin-data/flex-delegation/swarms/sw1/board.db',
    broker: { started: true, config: { max_active_workers: 4, max_fix_rounds: 3 }, pending_wakes: {}, active_workers: 1 },
    post_count: 2,
    graph: {
      nodes: [
        { id: '@alice', label: '@alice', posts: 1 },
        { id: '@coordinator', label: '@coordinator', posts: 1 },
        { id: '@monitor', label: '@monitor', posts: 0 },
        { id: '@verifier', label: '@verifier', posts: 0 },
        // Legacy board rows parsed '@verifier.' as its own handle; the UI must merge it.
        { id: '@verifier.', label: '@verifier.', posts: 1 }
      ],
      edges: [
        { source: '@alice', target: '@verifier', count: 1, kinds: ['diff_ready'] },
        { source: '@verifier.', target: '@alice', count: 1, kinds: ['verdict'] },
        { source: '@coordinator', target: '@alice', count: 2, kinds: ['brief', 'update'] },
        { source: '@monitor', target: '@coordinator', count: 1, kinds: ['stall'] }
      ]
    }
  },
  sw0: {
    swarm: swarmMeta.sw0,
    members: [],
    posts: { count: 0, last_seq: 0, last_ts: '', by_kind: {} },
    board_path: '/home/user/.hermes/plugin-data/flex-delegation/swarms/sw0/board.db',
    broker: { started: false, config: {}, pending_wakes: {}, active_workers: 0 },
    post_count: 0,
    graph: { nodes: [], edges: [] }
  }
}

const swarmBoards = {
  sw1: {
    posts: [
      {
        seq: 1,
        ts: '2026-12-07T12:01:00+00:00',
        sender: '@coordinator',
        to: ['@alice'],
        kind: 'brief',
        body: 'Welcome @alice — you own src/api/**.',
        refs: {}
      },
      {
        seq: 2,
        ts: '2026-12-07T13:04:00+00:00',
        sender: '@alice',
        to: ['@verifier'],
        kind: 'diff_ready',
        body: 'API refactor ready for review.',
        refs: { diff_stat: '1 file changed, 12 insertions(+)', files: ['src/api.py'] }
      }
    ],
    last_seq: 2
  },
  sw0: { posts: [], last_seq: 0 }
}

const atom = v => {
  let x = v
  const subs = new Set()
  return {
    get: () => x,
    set: n => {
      x = n
      subs.forEach(f => f(n))
    },
    subscribe: f => {
      subs.add(f)
      return () => {
        subs.delete(f)
      }
    }
  }
}

const dataProps = props =>
  Object.fromEntries(Object.entries(props || {}).filter(([k]) => k.startsWith('data-') || k.startsWith('aria-')))
const comp = name => props =>
  React.createElement('div', { 'data-mock': name, ...dataProps(props) }, props && props.children)
const names =
  'Badge Button Codicon Dialog DialogContent DialogFooter DialogHeader DialogTitle EmptyState ErrorState GlyphSpinner Input SegmentedControl Select SelectContent SelectItem SelectTrigger SelectValue Switch Tip'.split(
    ' '
  )
const sdk = Object.fromEntries(names.map(n => [n, comp(n)]))
sdk.Button = props => {
  const { children, variant, size, ...rest } = props
  return React.createElement('button', { ...rest, type: 'button' }, children)
}
// Match the REAL Input contract closely enough to type into it from jsdom.
sdk.Input = props => {
  const { children, ...rest } = props
  return React.createElement('input', { ...rest, value: props.value === undefined ? '' : props.value })
}
// Match REAL SegmentedControl contract ({ id, label } + onChange).
sdk.SegmentedControl = props => {
  if (typeof props.onChange !== 'function') throw new Error('SegmentedControl requires onChange prop')
  return React.createElement(
    'div',
    { 'data-mock': 'SegmentedControl' },
    (props.options || []).map(o => {
      if (!o.id) throw new Error('SegmentedControl option requires `id` field')
      return React.createElement('button', { key: o.id, type: 'button', onClick: () => props.onChange(o.id) }, o.label)
    })
  )
}
// Match REAL Tip contract (`label` prop, not `content`).
sdk.Tip = props => {
  if (!props.label) throw new Error('Tip requires `label` prop')
  return React.createElement('span', { 'data-tip': String(props.label) }, props.children)
}
sdk.Select = props => React.createElement('div', { 'data-mock': 'Select', 'data-select-value': String(props.value || '') }, props.children)
sdk.Dialog = props => (props.open ? React.createElement('div', { 'data-mock': 'Dialog' }, props.children) : null)

// Keyed query mock: the real SDK caches by queryKey; the swarm tab has three
// independent queries, so resolve each key against its own fixture.
const $queryVersion = atom(0)
const bumpQueries = () => $queryVersion.set($queryVersion.get() + 1)

function resolveQuery(opts) {
  const key = (opts && opts.queryKey) || []
  const kind = key[1]
  const arg = key[2]
  if (kind === 'swarm') return swarmDetails[arg] || null
  if (kind === 'swarm-board') return swarmBoards[arg] || { posts: [], last_seq: 0 }
  if (kind === 'swarms') return { swarms: fixtureState.swarms }
  return fixtureState
}

const notifications = []
const swarmCalls = []
const gcPreview = {
  ok: true,
  dry_run: true,
  worktrees_root: '/home/user/worktrees',
  candidates: [
    { path: '/home/user/worktrees/api/swarm-sw1-alice', name: 'swarm-sw1-alice', size_bytes: 3145728, kind: 'swarm' },
    { path: '/home/user/worktrees/api/swarm-old-bob', name: 'swarm-old-bob', size_bytes: 2097152, kind: 'swarm' }
  ],
  skipped: [{ path: '/home/user/worktrees/api/swarm-dirty', name: 'swarm-dirty', reason: 'dirty' }],
  reclaimable_bytes: 5242880,
  reclaimed_bytes: 0
}

async function mockRest(p, opts = {}) {
  const method = String(opts.method || 'GET').toUpperCase()
  const body = opts.body || {}
  swarmCalls.push({ path: p, method, body })

  const boardMatch = p.match(/^\/swarms\/([^/]+)\/board(?:\?|$)/)
  if (method === 'GET' && boardMatch) return swarmBoards[boardMatch[1]] || { posts: [], last_seq: 0 }

  if (method === 'GET' && p === '/swarms') return { swarms: fixtureState.swarms }

  const detailMatch = p.match(/^\/swarms\/([^/?]+)$/)
  if (method === 'GET' && detailMatch) return swarmDetails[detailMatch[1]] || null

  const postMatch = p.match(/^\/swarms\/([^/]+)\/post$/)
  if (method === 'POST' && postMatch) {
    const swarmId = postMatch[1]
    const board = swarmBoards[swarmId] || { posts: [], last_seq: 0 }
    const seq = Number(board.last_seq || 0) + 1
    const post = {
      seq,
      ts: '2026-12-07T13:05:00+00:00',
      sender: '@user',
      to: body.to || [],
      kind: body.kind || 'update',
      body: body.body || '',
      refs: {}
    }
    swarmBoards[swarmId] = { posts: [...board.posts, post], last_seq: seq }
    const detail = swarmDetails[swarmId]
    if (detail) {
      detail.post_count = Number(detail.post_count || 0) + 1
      detail.posts = { ...(detail.posts || {}), count: detail.post_count, last_seq: seq }
    }
    return { ok: true, post }
  }

  const steerMatch = p.match(/^\/swarms\/([^/]+)\/members\/([^/]+)\/steer$/)
  if (method === 'POST' && steerMatch) {
    return { ok: true, delivered: true, mode: 'steer' }
  }

  const lifecycleMatch = p.match(/^\/swarms\/([^/]+)\/(pause|resume|stop)$/)
  if (method === 'POST' && lifecycleMatch) {
    const swarmId = lifecycleMatch[1]
    const action = lifecycleMatch[2]
    const meta = swarmMeta[swarmId]
    if (meta) meta.status = action === 'pause' ? 'paused' : action === 'stop' ? 'stopped' : 'active'
    if (action === 'resume') {
      for (const member of (swarmDetails[swarmId] || {}).members || []) {
        if (member.status === 'interrupted') member.status = 'active'
      }
      return { ok: true, status: 'active', resumed: [], skipped: [] }
    }
    return { ok: true, swarm: meta }
  }

  if (method === 'POST' && p === '/swarms/gc') {
    if (!body.apply) return gcPreview
    return {
      ok: true,
      dry_run: false,
      worktrees_root: gcPreview.worktrees_root,
      removed: gcPreview.candidates,
      skipped: [],
      reclaimable_bytes: gcPreview.reclaimable_bytes,
      reclaimed_bytes: gcPreview.reclaimable_bytes
    }
  }

  if (method === 'GET' && p.startsWith('/state')) return fixtureState
  return fixtureState
}

let navigatedTo = null
const workspaceCalls = []
// Real SDK: useComposerSession() reads the composer.top slot's provider for ITS composer.
const ComposerSessionContext = React.createContext({ sessionId: null, storedSessionId: null })
Object.assign(sdk, {
  COMPOSER_AREAS: { top: 'composer.top', bottom: 'composer.bottom' },
  useComposerSession: () => React.useContext(ComposerSessionContext),
  PALETTE_AREA: 'palette',
  ROUTES_AREA: 'routes',
  SIDEBAR_NAV_AREA: 'sidebar.nav',
  STATUSBAR_AREAS: { right: 'statusBar.right', left: 'statusBar.left' },
  atom,
  haptic: () => {},
  queryClient: { invalidateQueries: bumpQueries },
  useQuery: opts => {
    React.useSyncExternalStore($queryVersion.subscribe, $queryVersion.get, $queryVersion.get)
    const data = resolveQuery(opts)
    return {
      data,
      isLoading: false,
      error: null,
      refetch: async () => {
        bumpQueries()
        return { data: resolveQuery(opts) }
      }
    }
  },
  useValue: a => React.useSyncExternalStore(a.subscribe, a.get, a.get),
  host: {
    navigate: p => {
      navigatedTo = p
    },
    notify: n => notifications.push(n),
    openWorkspace: (id, options) => {
      if (!id || typeof (options || {}).render !== 'function') throw new Error('openWorkspace: id + render required')
      workspaceCalls.push({ id, options })
      return () => {
        if (options.onClose) options.onClose()
      }
    },
    state: { focusedSessionId: atom('sess-1') }
  }
})

globalThis.__SDK__ = sdk
globalThis.__REACT__ = React
globalThis.__JSX__ = jsxRuntime

const warnings = []
console.error = (...a) => warnings.push(a.map(String).join(' '))

let src = fs.readFileSync(path.join(here, '..', 'desktop', 'plugin.js'), 'utf8')
src = src
  .replace(/import \{([\s\S]*?)\} from '@hermes\/plugin-sdk'/, 'const {$1} = globalThis.__SDK__')
  .replace(/import \* as (\w+) from '@hermes\/plugin-sdk'/, 'const $1 = globalThis.__SDK__')
  .replace(/import \{([\s\S]*?)\} from 'react'\n/, 'const {$1} = globalThis.__REACT__\n')
  .replace(/import \{([\s\S]*?)\} from 'react\/jsx-runtime'/, 'const {$1} = globalThis.__JSX__')
const tmp = path.join(here, '.smoke_plugin.mjs')
fs.writeFileSync(tmp, src)
const plugin = (await import(tmp + `?t=${Date.now()}`)).default
fs.unlinkSync(tmp)

const contributions = []
let disposed = false
const ctx = {
  register: c => (contributions.push(c), () => {}),
  socket: () => () => {
    disposed = true
  },
  onDispose: fn => {
    ctx._dispose = fn
  },
  rest: mockRest
}
plugin.register(ctx)

const byId = Object.fromEntries(contributions.map(c => [c.id, c]))
const expectedIds = [
  'page',
  'nav',
  'title-tool',
  'swarm-dock',
  'chip',
  'cmd-open',
  'cmd-open-panel',
  'cmd-open-swarms',
  'cmd-add-route',
  'cmd-add-policy',
  'cmd-import-advanced'
]
const missing = expectedIds.filter(id => !byId[id])
if (missing.length) throw new Error(`missing contributions: ${missing}`)
const hasPanesContribution = contributions.some(c => c.area === 'panes' || c.area === 'workspace')
const dockContribution = byId['swarm-dock']
const pluginSource = fs.readFileSync(path.join(here, '..', 'desktop', 'plugin.js'), 'utf8')
const importSpecs = [...pluginSource.matchAll(/^\s*import\s[^'"]*?from\s*'([^']+)'/gm)].map(m => m[1])
const colorLiterals = pluginSource.match(/#[0-9a-fA-F]{3,8}\b|\b(?:rgb|rgba|hsl|hsla)\(/g) || []

const ssrPage = renderToString(byId.page.render())
const ssrChip = renderToString(byId.chip.render())
// Regression: bare route name default_target ('neon') must match option 'route:neon', not '__parent__'
fixtureState.default_target = 'neon'
const ssrBareDefault = renderToString(byId.page.render())
fixtureState.default_target = 'profile:deepseek'
byId['title-tool'].data.onSelect({ shiftKey: false })
const titleToolPanelCall = workspaceCalls[workspaceCalls.length - 1]
const navigatedBeforeShift = navigatedTo
byId['title-tool'].data.onSelect({ shiftKey: true })

const { JSDOM } = require('jsdom')
const dom = new JSDOM('<!doctype html><div id="r"></div>', { url: 'https://flex-delegation.test/' })
globalThis.window = dom.window
globalThis.document = dom.window.document
// The graph Controls persist through localStorage; jsdom only exposes it for http(s) origins.
globalThis.localStorage = dom.window.localStorage
dom.window.localStorage.clear()
globalThis.IS_REACT_ACT_ENVIRONMENT = true
const { createRoot } = require('react-dom/client')
const { act } = React
const root = createRoot(document.getElementById('r'))

// ------------------------------------------------------------------ Swarm Dock Bar (composer.top)

const renderDock = async session => {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const dockRoot = createRoot(host)
  await act(async () =>
    dockRoot.render(
      React.createElement(ComposerSessionContext.Provider, { value: session }, dockContribution.render())
    )
  )
  return { host, dockRoot }
}
const dockMatch = await renderDock({ sessionId: 'sess-1', storedSessionId: null })
const dockEl = dockMatch.host.querySelector('[data-swarm-dock]')
const dockHtml = dockMatch.host.innerHTML
const dockMemberPills = [...dockMatch.host.querySelectorAll('[data-dock-member]')].map(el => el.getAttribute('data-dock-member'))
const dockStatusAttr = dockEl ? dockEl.getAttribute('data-swarm-dock-status') : null
const dockQuickResume = dockMatch.host.querySelector('button[data-dock-action="resume"]')
const workspaceCallsBeforeDock = workspaceCalls.length
await act(async () => dockMatch.host.querySelector('button[data-dock-action="open"]').click())
const dockOpenCall = workspaceCalls.length > workspaceCallsBeforeDock ? workspaceCalls[workspaceCalls.length - 1] : null
const dockStored = await renderDock({ sessionId: 'runtime-7', storedSessionId: 'sess-1' })
const dockStoredMatches = Boolean(dockStored.host.querySelector('[data-swarm-dock="sw1"]'))
const dockOther = await renderDock({ sessionId: 'sess-unrelated', storedSessionId: 'sess-unrelated' })
const dockOtherHtml = dockOther.host.innerHTML
const dockNone = await renderDock({ sessionId: null, storedSessionId: null })
const dockNoneHtml = dockNone.host.innerHTML

// The panel the dock opened renders the Swarms tab focused on that chat's swarm, single-column.
const panelHost = document.createElement('div')
document.body.appendChild(panelHost)
const panelRoot = createRoot(panelHost)
await act(async () => panelRoot.render(dockOpenCall.options.render()))
const panelLayout = panelHost.querySelector('[data-flex-layout]')
const panelSelector = panelHost.querySelector('select[data-swarm-selector]')
const panelSwarmFocused = Boolean(panelSelector) && panelSelector.value === 'sw1'
const panelActiveTab = (panelHost.querySelector('[data-flex-tabs="main"] [aria-selected="true"]') || {}).textContent
const panelMembersBtn = [...panelHost.querySelectorAll('button')].find(el => el.textContent === 'Members')
await act(async () => panelMembersBtn.click())
const panelMembersGrid = panelHost.querySelector('[data-swarm-members-grid]')
const panelMembersMode = panelMembersGrid ? panelMembersGrid.getAttribute('data-swarm-members-grid') : null
const panelHasFullPageBtn = Boolean(panelHost.querySelector('button[data-flex-action="full-page"]'))
await act(async () => panelRoot.unmount())
for (const d of [dockMatch, dockStored, dockOther, dockNone]) await act(async () => d.dockRoot.unmount())

await act(async () => root.render(React.createElement('div', null, byId.page.render(), byId.chip.render())))
const fullLayout = document.querySelector('[data-flex-layout="full"]')
const fullLayoutStyle = fullLayout ? fullLayout.getAttribute('style') || '' : ''
const routesGrid = document.querySelector('[data-flex-grid="routes"]')
const routesGridStyle = routesGrid ? routesGrid.getAttribute('style') || '' : ''
const headerActions = document.querySelector('[data-flex-header-actions]')
const headerActionsStyle = headerActions ? headerActions.getAttribute('style') || '' : ''
const workspaceCallsBeforeSide = workspaceCalls.length
await act(async () => document.querySelector('button[data-flex-action="side-panel"]').click())
const sidePanelCall = workspaceCalls.length > workspaceCallsBeforeSide ? workspaceCalls[workspaceCalls.length - 1] : null
await act(async () => byId['cmd-add-route'].data.run())
const withDialog = document.getElementById('r').innerHTML
const routeDialogCount = (withDialog.match(/Add Flex Delegation Route/g) || []).length

const policiesBtn = [...document.querySelectorAll('button')].find(el => el.textContent === 'Policies')
await act(async () => policiesBtn.click())
const policiesHtml = document.getElementById('r').innerHTML
const policiesGrid = document.querySelector('[data-flex-grid="policies"]')
const policiesGridStyle = policiesGrid ? policiesGrid.getAttribute('style') || '' : ''

const wavesBtn = [...document.querySelectorAll('button')].find(el => el.textContent === 'Waves')
await act(async () => wavesBtn.click())
const wavesHtml = document.getElementById('r').innerHTML

const runsBtn = [...document.querySelectorAll('button')].find(el => el.textContent === 'Runs')
await act(async () => runsBtn.click())
const runsHtml = document.getElementById('r').innerHTML

// ------------------------------------------------------------------ Swarms tab

const setNativeValue = (el, value) => {
  const proto =
    el.tagName === 'TEXTAREA' ? dom.window.HTMLTextAreaElement.prototype : dom.window.HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value)
  el.dispatchEvent(new dom.window.Event('input', { bubbles: true }))
}
const setSelectValue = (el, value) => {
  el.value = value
  el.dispatchEvent(new dom.window.Event('change', { bubbles: true }))
}
const buttonByText = text => [...document.querySelectorAll('button')].find(el => el.textContent === text)
const clickAndSettle = async el => {
  await act(async () => {
    el.click()
    await new Promise(resolve => setTimeout(resolve, 10))
  })
}

const swarmsBtn = buttonByText('Swarms')
if (!swarmsBtn) throw new Error('Swarms tab button missing')
await clickAndSettle(swarmsBtn)

const swarmSelector = document.querySelector('select[data-swarm-selector]')
const swarmSelectorOptions = swarmSelector ? [...swarmSelector.querySelectorAll('option')].map(o => o.value) : []
const swarmBoardHtml = document.getElementById('r').innerHTML
const initialDivider = document.querySelector('[data-swarm-divider]')
const boardSeq2Index = swarmBoardHtml.indexOf('#2')
const boardSeq1Index = swarmBoardHtml.indexOf('#1')
const sortToggle = document.querySelector('button[data-board-sort-toggle]')
const initialSortLabel = sortToggle ? sortToggle.textContent : ''
const initialSortAttr = sortToggle ? sortToggle.getAttribute('data-board-sort') : ''
const resumeButton = document.querySelector('button[data-swarm-action="resume"]')
const resumeHighlightInitial = resumeButton ? resumeButton.getAttribute('data-swarm-highlight') : null

const memberFilter = document.querySelector('select[data-swarm-filter-member]')
await act(async () => setSelectValue(memberFilter, '@verifier'))
const memberFilteredHtml = document.getElementById('r').innerHTML
await act(async () => setSelectValue(memberFilter, ''))

const kindFilter = document.querySelector('select[data-swarm-filter-kind]')
await act(async () => setSelectValue(kindFilter, 'diff_ready'))
const kindFilteredHtml = document.getElementById('r').innerHTML
await act(async () => setSelectValue(kindFilter, ''))

const composeTo = document.querySelector('input[data-swarm-compose-to]')
const composeBody = document.querySelector('textarea[data-swarm-compose-body]')
await act(async () => {
  setNativeValue(composeTo, '@alice')
  setNativeValue(composeBody, 'Desktop says hi @alice')
})
const sendButton = buttonByText('Send')
if (!sendButton) throw new Error('Swarm composer Send button missing')
await clickAndSettle(sendButton)
const afterPostHtml = document.getElementById('r').innerHTML
const newDivider = document.querySelector('[data-swarm-divider]')
const dividerIndex = afterPostHtml.indexOf('data-swarm-divider')
const newPostIndex = afterPostHtml.indexOf('#3')
const postCall = swarmCalls.find(c => c.method === 'POST' && c.path.endsWith('/swarms/sw1/post'))

// Flip sort toggle to Oldest ↑ and verify chronological order + New divider before #3, then flip back.
await clickAndSettle(document.querySelector('button[data-board-sort-toggle]'))
const oldestSortBtn = document.querySelector('button[data-board-sort-toggle]')
const oldestSortLabel = oldestSortBtn ? oldestSortBtn.textContent : ''
const oldestHtml = document.getElementById('r').innerHTML
const oldestSeq1Index = oldestHtml.indexOf('#1')
const oldestSeq2Index = oldestHtml.indexOf('#2')
const oldestDividerIndex = oldestHtml.indexOf('data-swarm-divider')
const oldestNewPostIndex = oldestHtml.indexOf('#3')
await clickAndSettle(oldestSortBtn)

const membersButton = buttonByText('Members')
await clickAndSettle(membersButton)
const membersHtml = document.getElementById('r').innerHTML
const fullMembersGrid = document.querySelector('[data-swarm-members-grid]')
const fullMembersGridStyle = fullMembersGrid ? fullMembersGrid.getAttribute('style') || '' : ''
const steerInput = document.querySelector('input[data-swarm-steer-input="@alice"]')
const aliceCard = steerInput ? steerInput.closest('[data-swarm-member]') : null
const steerButton = aliceCard ? [...aliceCard.querySelectorAll('button')].find(b => b.textContent === 'Steer') : null
if (!steerInput || !steerButton) throw new Error('private steer input/button missing')
const privateHint = 'private hint: prefer the v2 endpoint'
await act(async () => setNativeValue(steerInput, privateHint))
const boardSizeBeforeSteer = swarmBoards.sw1.posts.length
await clickAndSettle(steerButton)
const afterSteerHtml = document.getElementById('r').innerHTML
const steerCall = swarmCalls.find(
  c => c.method === 'POST' && decodeURIComponent(c.path).endsWith('/members/@alice/steer')
)

const graphButton = buttonByText('Graph')
await clickAndSettle(graphButton)
const graphHtml = document.getElementById('r').innerHTML
const graphSvg = document.querySelector('svg[data-swarm-graph]')
const graphNodeIds = [...document.querySelectorAll('[data-graph-node]')].map(el => el.getAttribute('data-graph-node'))
const nodeWidth = id => {
  const g = document.querySelector(`[data-graph-node="${id}"]`)
  const r = g ? g.querySelector('rect[data-node-width]') : null
  return r ? Number(r.getAttribute('data-node-width')) : 0
}
const nodeSub = id => ((document.querySelector(`[data-graph-node-sub="${id}"]`) || {}).textContent || '')
const graphSubs = Object.fromEntries(graphNodeIds.map(id => [id, nodeSub(id)]))
const graphWidths = { coordinator: nodeWidth('@coordinator'), alice: nodeWidth('@alice'), verifier: nodeWidth('@verifier') }
const graphLegend = [...document.querySelectorAll('[data-graph-legend]')].map(el => el.textContent)
const graphActions = [...document.querySelectorAll('button[data-graph-action]')].map(el => el.getAttribute('data-graph-action'))
const graphEdgeLabelsHoverDefault = document.querySelectorAll('[data-graph-edge-label] rect').length
const graphAliceModelInitial = (document.querySelector('[data-graph-node-model="@alice"]') || {}).textContent || ''
const graphVerifierModelInitial = (document.querySelector('[data-graph-node-model="@verifier"]') || {}).textContent || ''
const graphMonitorModelInitial = document.querySelector('[data-graph-node-model="@monitor"]')

// Open Controls popover and exercise edge-label modes, display toggles, and force sliders.
const controlsToggleBtn = document.querySelector('button[data-graph-controls-toggle]')
if (!controlsToggleBtn) throw new Error('Graph controls toggle button missing')
await clickAndSettle(controlsToggleBtn)
const controlsPanelOpen = Boolean(document.querySelector('[data-graph-controls-panel]'))

await clickAndSettle(document.querySelector('button[data-graph-edge-mode="compact"]'))
const compactLabels = [...document.querySelectorAll('[data-graph-edge-label]')].map(el => el.textContent)
await clickAndSettle(document.querySelector('button[data-graph-edge-mode="all"]'))
const graphEdgeLabelsAll = document.querySelectorAll('[data-graph-edge-label] rect').length
const graphHtmlAllLabels = document.getElementById('r').innerHTML
await clickAndSettle(document.querySelector('button[data-graph-edge-mode="off"]'))
const graphEdgeLabelsOff = document.querySelectorAll('[data-graph-edge-label] rect').length
await clickAndSettle(document.querySelector('button[data-graph-edge-mode="hover"]'))

// Toggle showModel off -> model label disappears; back on -> reappears.
const showModelCheckbox = document.querySelector('input[data-graph-toggle="showModel"]')
await clickAndSettle(showModelCheckbox)
const graphAliceModelWhenHidden = document.querySelector('[data-graph-node-model="@alice"]')
await clickAndSettle(document.querySelector('input[data-graph-toggle="showModel"]'))
const graphAliceModelRestored = Boolean(document.querySelector('[data-graph-node-model="@alice"]'))

// Toggle showMonitor off -> @monitor node hidden; back on -> restored.
await clickAndSettle(document.querySelector('input[data-graph-toggle="showMonitor"]'))
const monitorHiddenOk = !document.querySelector('[data-graph-node="@monitor"]')
await clickAndSettle(document.querySelector('input[data-graph-toggle="showMonitor"]'))
const monitorRestoredOk = Boolean(document.querySelector('[data-graph-node="@monitor"]'))

// Adjust repel force slider, then reset forces.
const repelSlider = document.querySelector('input[data-graph-force="repel"]')
await act(async () => setNativeValue(repelSlider, '1.6'))
const repelValueChanged = (document.querySelector('[data-graph-force-value="repel"]') || {}).textContent || ''
await clickAndSettle(document.querySelector('button[data-graph-force-reset]'))
const repelValueReset = (document.querySelector('[data-graph-force-value="repel"]') || {}).textContent || ''

// Close Controls popover.
await clickAndSettle(document.querySelector('button[data-graph-controls-close]'))
const controlsPanelClosed = !document.querySelector('[data-graph-controls-panel]')

const graphEdges = document.querySelectorAll('[data-graph-edge] path').length
for (const action of ['zoom-in', 'zoom-out', 'fit', 'relayout']) {
  await clickAndSettle(document.querySelector(`button[data-graph-action="${action}"]`))
}
const graphViewport = (document.querySelector('[data-graph-viewport]') || { getAttribute: () => '' }).getAttribute('transform')
const graphHtmlAfterControls = document.getElementById('r').innerHTML
const PointerEvt = dom.window.PointerEvent || dom.window.MouseEvent
// Geometry: settled pill cards never overlap (rect-vs-rect with their dynamic widths).
const nodeBoxes = () =>
  [...document.querySelectorAll('[data-graph-node]')].map(g => {
    const m = /translate\(([-\d.]+) ([-\d.]+)\)/.exec(g.getAttribute('transform') || '') || [0, 0, 0]
    const r = g.querySelector('rect[data-node-width]')
    return { id: g.getAttribute('data-graph-node'), x: Number(m[1]), y: Number(m[2]), w: Number(r.getAttribute('width')), h: Number(r.getAttribute('height')) }
  })
const overlaps = boxes => {
  let n = 0
  for (let i = 0; i < boxes.length; i++)
    for (let j = i + 1; j < boxes.length; j++) {
      const a = boxes[i]
      const b = boxes[j]
      if (Math.abs(a.x - b.x) < (a.w + b.w) / 2 && Math.abs(a.y - b.y) < (a.h + b.h) / 2) n++
    }
  return n
}
const settledOverlaps = overlaps(nodeBoxes())
// Animated path: install a manual requestAnimationFrame, drag @monitor onto @alice, flush frames.
const rafQueue = []
globalThis.requestAnimationFrame = fn => (rafQueue.push(fn), rafQueue.length)
globalThis.cancelAnimationFrame = () => {}
const flushFrames = async max => {
  let frames = 0
  await act(async () => {
    while (rafQueue.length && frames < max) {
      rafQueue.shift()(0)
      frames++
    }
  })
  return frames
}
const monitorNode = document.querySelector('[data-graph-node="@monitor"]')
const aliceBox = nodeBoxes().find(b => b.id === '@alice')
await act(async () => {
  monitorNode.dispatchEvent(new PointerEvt('pointerdown', { bubbles: true, clientX: 0, clientY: 0, button: 0 }))
  monitorNode.dispatchEvent(new PointerEvt('pointermove', { bubbles: true, clientX: 40, clientY: 30, button: 0 }))
})
await flushFrames(5)
const svgEl = document.querySelector('svg[data-swarm-graph]')
await act(async () => {
  svgEl.dispatchEvent(new PointerEvt('pointermove', { bubbles: true, clientX: 80, clientY: 60, button: 0 }))
  svgEl.dispatchEvent(new PointerEvt('pointerup', { bubbles: true, clientX: 80, clientY: 60, button: 0 }))
})
const animFrames = await flushFrames(2000)
const animSettled = rafQueue.length === 0
const animOverlaps = overlaps(nodeBoxes())
const draggedMoved = Boolean(aliceBox) && nodeBoxes().some(b => b.id === '@monitor')
delete globalThis.requestAnimationFrame
delete globalThis.cancelAnimationFrame
// Check animated active-agent indicators BEFORE clicking @alice jumps back to Board.
const activeNodeEl = document.querySelector('[data-graph-node="@alice"]')
const waitingNodeEl = document.querySelector('[data-graph-node="@verifier"]')
const graphStyleText = (document.querySelector('svg[data-swarm-graph] style') || {}).textContent || ''
const activeRimOk =
  Boolean(activeNodeEl) &&
  activeNodeEl.getAttribute('data-graph-active') === 'true' &&
  Boolean(document.querySelector('[data-graph-active-rim="@alice"]')) &&
  Boolean(document.querySelector('[data-graph-active-pulse="@alice"]'))
const waitingCleanOk =
  Boolean(waitingNodeEl) &&
  waitingNodeEl.getAttribute('data-graph-active') === 'false' &&
  !document.querySelector('[data-graph-active-rim="@verifier"]') &&
  !document.querySelector('[data-graph-active-pulse="@verifier"]')
const graphAnimCssOk =
  /flex-swarm-rim-flow/.test(graphStyleText) &&
  /flex-swarm-beacon-pulse/.test(graphStyleText) &&
  /prefers-reduced-motion:\s*reduce/.test(graphStyleText)

// Clicking (pointerdown + pointerup without moving) a node jumps to the Board filtered by that member.
const aliceNode = document.querySelector('[data-graph-node="@alice"]')
await act(async () => {
  aliceNode.dispatchEvent(new PointerEvt('pointerdown', { bubbles: true, clientX: 10, clientY: 10, button: 0 }))
  aliceNode.dispatchEvent(new PointerEvt('pointerup', { bubbles: true, clientX: 10, clientY: 10, button: 0 }))
  await new Promise(resolve => setTimeout(resolve, 10))
})
const boardFilterAfterNodeClick = (document.querySelector('select[data-swarm-filter-member]') || {}).value
const boardAfterNodeClickHtml = document.getElementById('r').innerHTML

const pauseButton = document.querySelector('button[data-swarm-action="pause"]')
await clickAndSettle(pauseButton)
const pausedStatusText = (document.querySelector('[data-swarm-status]') || {}).textContent
await clickAndSettle(document.querySelector('button[data-swarm-action="resume"]'))
const resumedStatusText = (document.querySelector('[data-swarm-status]') || {}).textContent
const resumeHighlightAfterResume = document.querySelector('button[data-swarm-action="resume"]').getAttribute('data-swarm-highlight')
await clickAndSettle(document.querySelector('button[data-swarm-action="stop"]'))
const stoppedStatusText = (document.querySelector('[data-swarm-status]') || {}).textContent

const gcButton = document.querySelector('button[data-swarm-action="gc"]')
await clickAndSettle(gcButton)
const gcPreviewHtml = document.getElementById('r').innerHTML
const applyGcButton = document.querySelector('button[data-swarm-action="apply-gc"]')
if (!applyGcButton) throw new Error('Apply prune button missing')
await clickAndSettle(applyGcButton)
const gcApplyCall = swarmCalls.filter(c => c.method === 'POST' && c.path === '/swarms/gc').pop()
const reclaimedNotice = notifications.find(n => /5\.0 MB/.test(String(n.message || '')))

// After Stop the swarm is terminal: the dock bar offers a dismiss (×) and hides when dismissed.
const dockDone = await renderDock({ sessionId: 'sess-1', storedSessionId: null })
const dockDoneStatus = (dockDone.host.querySelector('[data-swarm-dock]') || { getAttribute: () => '' }).getAttribute(
  'data-swarm-dock-status'
)
const dismissBtn = dockDone.host.querySelector('button[data-dock-action="dismiss"]')
if (dismissBtn) await act(async () => dismissBtn.click())
const dockAfterDismissHtml = dockDone.host.innerHTML
await act(async () => dockDone.dockRoot.unmount())

await act(async () => root.unmount())
if (ctx._dispose) ctx._dispose()

const checks = [
  ['SSR page renders heading and route', /Flex Delegation/.test(ssrPage) && /gemini-4-neon/.test(ssrPage)],
  ['Bare route default_target normalizes to route:<name>', /data-select-value="route:neon"/.test(ssrBareDefault)],
  ['SSR page renders profiles & aliases', /profile:deepseek/.test(ssrPage) && /glm/.test(ssrPage)],
  ['No static panes contribution (closing the panel never disables the plugin)', !hasPanesContribution],
  [
    'Source: SDK/React-only imports and zero hex/rgb/hsl color literals',
    importSpecs.length > 0 &&
      importSpecs.every(spec => ['@hermes/plugin-sdk', 'react', 'react/jsx-runtime'].includes(spec)) &&
      colorLiterals.length === 0
  ],
  [
    'Titlebar click opens right-side panel via host.openWorkspace; Shift+click opens full page',
    Boolean(titleToolPanelCall) &&
      titleToolPanelCall.id === 'flex-delegation-panel' &&
      titleToolPanelCall.options.dock.pos === 'right' &&
      titleToolPanelCall.options.dock.pane === 'workspace' &&
      titleToolPanelCall.options.minWidth === '26rem' &&
      typeof titleToolPanelCall.options.onClose === 'function' &&
      navigatedBeforeShift === null &&
      navigatedTo === '/flex-delegation'
  ],
  [
    'Swarm Dock Bar registers on composer.top and renders for the matching parent_session_id',
    dockContribution.area === 'composer.top' &&
      Boolean(dockEl) &&
      dockEl.getAttribute('data-swarm-dock') === 'sw1' &&
      /API refactor/.test(dockHtml) &&
      /Open Swarm/.test(dockHtml) &&
      ['@coordinator', '@alice', '@verifier', '@monitor'].every(h => dockMemberPills.includes(h)) &&
      dockStatusAttr === 'interrupted' &&
      Boolean(dockQuickResume) &&
      dockStoredMatches
  ],
  ['Swarm Dock Bar stays empty for unrelated / fresh sessions', dockOtherHtml === '' && dockNoneHtml === ''],
  [
    'Dock "Open Swarm" opens the right panel focused on that swarm (Swarms tab, single column)',
    Boolean(dockOpenCall) &&
      dockOpenCall.id === 'flex-delegation-panel' &&
      dockOpenCall.options.dock.pos === 'right' &&
      Boolean(panelLayout) &&
      panelLayout.getAttribute('data-flex-layout') === 'panel' &&
      panelActiveTab === 'Swarms' &&
      panelSwarmFocused &&
      panelMembersMode === 'stack' &&
      panelHasFullPageBtn
  ],
  [
    'Full page uses wide responsive layout + auto-fill grids, header actions right-aligned',
    /max-width: 1480px/.test(fullLayoutStyle) &&
      /width: 100%/.test(fullLayoutStyle) &&
      !/max-width: (760|860)px/.test(fullLayoutStyle) &&
      /display: grid/.test(routesGridStyle) &&
      /repeat\(auto-fill, minmax\(340px, 1fr\)\)/.test(routesGridStyle) &&
      /repeat\(auto-fill, minmax\(340px, 1fr\)\)/.test(policiesGridStyle) &&
      /repeat\(auto-fill, minmax\(340px, 1fr\)\)/.test(fullMembersGridStyle) &&
      /margin-left: auto/.test(headerActionsStyle)
  ],
  [
    'Full-page "Side panel" button opens host.openWorkspace on the right',
    Boolean(sidePanelCall) && sidePanelCall.options.dock.pos === 'right' && sidePanelCall.id === 'flex-delegation-panel'
  ],
  ['SSR chip shows default & override count', /flex · profile:deepseek \(\+1\)/.test(ssrChip)],
  ['Sidebar nav targets /flex-delegation', byId.nav.data.path === '/flex-delegation'],
  ['Add route dialog renders once (single owner)', routeDialogCount === 1],
  ['Policies tab switches via real onChange/id contract', /read-only/.test(policiesHtml) && /docs-only/.test(policiesHtml)],
  ['Waves tab renders campaign, execution backend badge, speedup, and validated yardstick', /kernel-opt/.test(wavesHtml) && /backend: swarm/.test(wavesHtml) && /2\.20×/.test(wavesHtml) && /ys-hotloop/.test(wavesHtml) && /validated/.test(wavesHtml)],
  ['Runs tab shows stop duration', /9\.8s/.test(runsHtml) && /Review architecture spec/.test(runsHtml)],
  [
    'Swarms tab selector lists active + historical swarms',
    swarmSelectorOptions.join(',') === 'sw1,sw0' &&
      /API refactor/.test(swarmBoardHtml) &&
      /Earlier API pass/.test(swarmBoardHtml) &&
      Boolean(resumeButton) &&
      resumeHighlightInitial === 'true'
  ],
  [
    'Swarms Board renders posts, mentions, refs and no divider on first view',
    /#1/.test(swarmBoardHtml) &&
      /#2/.test(swarmBoardHtml) &&
      /@verifier/.test(swarmBoardHtml) &&
      /diff_ready/.test(swarmBoardHtml) &&
      /1 file changed, 12 insertions/.test(swarmBoardHtml) &&
      initialDivider === null
  ],
  [
    'Swarm board filters by member and kind',
    !/Welcome @alice/.test(memberFilteredHtml) &&
      /API refactor ready/.test(memberFilteredHtml) &&
      !/Welcome @alice/.test(kindFilteredHtml) &&
      /API refactor ready/.test(kindFilteredHtml)
  ],
  [
    'Swarm composer posts as @user newest-first with New divider below unread posts, and sort toggle flips cleanly',
    Boolean(postCall) &&
      String((postCall.body || {}).body || '').includes('Desktop says hi') &&
      ((postCall.body || {}).to || []).includes('@alice') &&
      boardSeq2Index >= 0 &&
      boardSeq1Index > boardSeq2Index &&
      /Newest/.test(initialSortLabel) &&
      initialSortAttr === 'newest' &&
      Boolean(newDivider) &&
      newPostIndex >= 0 &&
      dividerIndex > newPostIndex &&
      /@user/.test(afterPostHtml) &&
      /Oldest/.test(oldestSortLabel) &&
      oldestSeq1Index >= 0 &&
      oldestSeq2Index > oldestSeq1Index &&
      oldestDividerIndex >= 0 &&
      oldestNewPostIndex > oldestDividerIndex
  ],
  [
    'Members cards show ownership, worktree, target/cost and private steer',
    /src\/api\/\*\*/.test(membersHtml) &&
      /swarm-member\/sw1\/alice/.test(membersHtml) &&
      /fast-worker/.test(membersHtml) &&
      /free/.test(membersHtml) &&
      /fix rounds: 1/.test(membersHtml) &&
      /Private steer/.test(membersHtml)
  ],
  [
    'Private steer is off-board and delivers the message',
    Boolean(steerCall) &&
      (steerCall.body || {}).message === privateHint &&
      swarmBoards.sw1.posts.length === boardSizeBeforeSteer &&
      !afterSteerHtml.includes(privateHint)
  ],
  [
    'Graph renders mention nodes and edge kinds',
    Boolean(graphSvg) &&
      /@coordinator/.test(graphHtml) &&
      /@alice/.test(graphHtml) &&
      /@verifier/.test(graphHtml) &&
      /@monitor/.test(graphHtml) &&
      /diff_ready/.test(graphHtml)
  ],
  [
    'Graph: pill nodes with dynamic widths, merged @verifier. handle, singular/plural post grammar',
    graphNodeIds.includes('@verifier') &&
      !graphNodeIds.includes('@verifier.') &&
      graphNodeIds.filter(id => id === '@verifier').length === 1 &&
      graphWidths.coordinator > graphWidths.alice &&
      graphWidths.alice >= 104 &&
      graphWidths.coordinator >= '@coordinator'.length * 7.5 &&
      graphSubs['@alice'] === 'Worker · 1 post' &&
      graphSubs['@verifier'] === 'Verifier · 1 post' &&
      graphSubs['@monitor'] === 'Monitor · 0 posts' &&
      graphSubs['@coordinator'] === 'Coordinator · 1 post' &&
      !/1 posts/.test(graphHtml)
  ],
  [
    'Graph: legend, zoom/fit/re-layout/controls toolbar, curved edges, edge-label modes, and node click filters Board',
    ['Coordinator', 'Worker', 'Verifier', 'Monitor'].every(l => graphLegend.includes(l)) &&
      ['zoom-in', 'zoom-out', 'fit', 'relayout', 'controls'].every(a => graphActions.includes(a)) &&
      graphEdges >= 6 &&
      graphEdgeLabelsHoverDefault === 0 &&
      compactLabels.length === 4 &&
      compactLabels.every(t => /^\d+×$/.test(t.trim())) &&
      graphEdgeLabelsAll === 4 &&
      graphEdgeLabelsOff === 0 &&
      / Q/.test(graphHtml) &&
      /1× verdict/.test(graphHtmlAllLabels) &&
      /scale\(/.test(String(graphViewport)) &&
      /data-swarm-graph/.test(graphHtmlAfterControls) &&
      boardFilterAfterNodeClick === '@alice' &&
      /API refactor ready/.test(boardAfterNodeClickHtml)
  ],
  [
    'Graph Controls popover: model alias on member cards, @monitor toggle, and live force sliders + reset',
    controlsPanelOpen &&
      controlsPanelClosed &&
      Boolean(graphAliceModelInitial) &&
      Boolean(graphVerifierModelInitial) &&
      graphMonitorModelInitial === null &&
      graphAliceModelWhenHidden === null &&
      graphAliceModelRestored &&
      monitorHiddenOk &&
      monitorRestoredOk &&
      Number(repelValueChanged) === 1.6 &&
      Number(repelValueReset) === 1
  ],
  [
    'Graph physics: cards never overlap (settled + after animated drag), rAF loop auto-stops',
    settledOverlaps === 0 && animOverlaps === 0 && animFrames > 5 && animSettled && draggedMoved
  ],
  [
    'Graph active indicator: animated flowing rim + pulsing beacon on active nodes only, with reduced-motion fallback',
    activeRimOk && waitingCleanOk && graphAnimCssOk
  ],
  [
    'Dock Bar shows dismiss (×) once the swarm is terminal and hides after dismiss',
    dockDoneStatus === 'stopped' && Boolean(dismissBtn) && dockAfterDismissHtml === ''
  ],
  [
    'Pause, Resume and Stop update the swarm status',
    pausedStatusText === 'paused' &&
      resumedStatusText === 'active' &&
      stoppedStatusText === 'stopped' &&
      resumeHighlightAfterResume === 'false'
  ],
  [
    'Prune previews candidates then applies',
    /2 candidate worktrees/.test(gcPreviewHtml) &&
      /5\.0 MB/.test(gcPreviewHtml) &&
      /1 skipped/.test(gcPreviewHtml) &&
      Boolean(gcApplyCall) &&
      (gcApplyCall.body || {}).apply === true &&
      Boolean(reclaimedNotice)
  ],
  ['onDispose cleans up socket', disposed === true]
]

let failed = 0
for (const [name, ok] of checks) {
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${name}`)
  if (!ok) failed++
}
console.log(`${checks.length - failed}/${checks.length} smoke checks passed; ${contributions.length} contributions`)
if (warnings.length) {
  console.log('React warnings:', warnings.length)
  warnings.slice(0, 5).forEach(w => console.log('  ', w.split('\n')[0]))
}
process.exit(failed || warnings.length ? 1 : 0)
