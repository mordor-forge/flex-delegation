// Flex Delegation — Hermes Desktop page, right-side panel, sidebar nav, titlebar tool, statusbar chip,
// and the above-composer Swarm Dock Bar.
// Talks to dashboard/plugin_api.py via ctx.rest('/...') and listens on ctx.socket('/events').
// Plain ESM: jsx()/jsxs() only (no JSX syntax), imports limited to @hermes/plugin-sdk and React.
// Colors come exclusively from theme CSS custom properties (see T below) — never literals.

import {
  Badge,
  Button,
  Codicon,
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  EmptyState,
  ErrorState,
  GlyphSpinner,
  Input,
  PALETTE_AREA,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  STATUSBAR_AREAS,
  SegmentedControl,
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
  Switch,
  Tip,
  atom,
  haptic,
  host,
  queryClient,
  useQuery,
  useValue
} from '@hermes/plugin-sdk'
// Optional/newer SDK surfaces (COMPOSER_AREAS, useComposerSession) are read off the namespace so an
// older host that lacks them still links this module instead of failing on a missing named export.
import * as HermesSDK from '@hermes/plugin-sdk'
import { useEffect, useMemo, useRef, useState } from 'react'
import { Fragment, jsx, jsxs } from 'react/jsx-runtime'

const ID = 'flex-delegation'
const ROUTE = '/flex-delegation'
const PANEL_ID = 'flex-delegation-panel'
const EFFORTS = ['', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']
const COST_TIERS = ['free', 'paid', 'unknown']
const COMPOSER_TOP_AREA = (HermesSDK.COMPOSER_AREAS && HermesSDK.COMPOSER_AREAS.top) || 'composer.top'

// Theme tokens: CSS custom properties only, each with a Hermes Desktop fallback chain.
const FG = 'var(--foreground, var(--ui-text-primary))'
const T = {
  fg: FG,
  text2: `color-mix(in srgb, ${FG} 80%, transparent)`,
  muted: 'var(--muted-foreground, var(--ui-text-tertiary))',
  faint: `color-mix(in srgb, ${FG} 52%, transparent)`,
  border: 'var(--border, var(--ui-stroke-secondary))',
  borderStrong: `color-mix(in srgb, ${FG} 24%, transparent)`,
  card: 'var(--card, var(--ui-bg-editor, var(--background)))',
  surface: `color-mix(in srgb, ${FG} 3%, transparent)`,
  accent: 'var(--primary, var(--dt-primary, var(--accent, var(--ui-accent))))',
  onAccent: 'var(--primary-foreground, var(--dt-primary-foreground, var(--background)))',
  info: 'var(--ui-cyan, var(--accent, var(--muted-foreground)))',
  success: 'var(--success, var(--ui-green, var(--ui-success)))',
  warning: 'var(--warning, var(--ui-orange, var(--ui-yellow)))',
  danger: 'var(--destructive, var(--ui-red))'
}
const MONO = 'var(--font-mono, ui-monospace, SFMono-Regular, Menlo, monospace)'

function mix(color, pct, base = 'transparent') {
  return `color-mix(in srgb, ${color} ${pct}%, ${base})`
}

let CTX = null
let DIALOG_OWNER = null
let PANEL_CLOSE = null
const $routeDialogOpen = atom(false)
const $policyDialogOpen = atom(false)
// Where the panel/page should land when opened from elsewhere (dock bar → Swarms tab on that swarm).
const $panelFocus = atom({ tab: '', swarmId: '', target: '', nonce: 0 })
// Dock bars the user dismissed (swarm ids), kept for the life of the renderer.
const $dockDismissed = atom({})

// ------------------------------------------------------------------ open surfaces

function navigateFullPage() {
  if (CTX && typeof CTX.navigate === 'function') {
    CTX.navigate(ROUTE)
    return
  }
  host.navigate(ROUTE)
}

/** Open Flex Delegation as a closeable right-side workspace panel beside the chat.
 *  `host.openWorkspace` owns its own pane closer, so closing the panel (× / ⌘W) never
 *  disables the plugin or hides its sidebar icon. Re-opening the same id fronts the
 *  existing panel. Falls back to the full page on hosts without openWorkspace. */
function setFocus(focus, target) {
  if (focus && (focus.tab || focus.swarmId)) {
    $panelFocus.set({ tab: focus.tab || '', swarmId: focus.swarmId || '', target, nonce: $panelFocus.get().nonce + 1 })
  }
}

function openSidePanel(focus) {
  setFocus(focus, 'panel')
  if (host && typeof host.openWorkspace === 'function') {
    try {
      PANEL_CLOSE = host.openWorkspace(PANEL_ID, {
        title: 'Flex Delegation',
        dock: { pane: 'workspace', pos: 'right' },
        minWidth: '26rem',
        render: () => jsx(FlexContent, { fullPage: false }),
        onClose: () => {
          PANEL_CLOSE = null
        }
      })
      return true
    } catch (_) {
      // Fall through to the full page.
    }
  }
  navigateFullPage()
  return false
}

function openFromEvent(event, focus) {
  if (typeof haptic === 'function') haptic('tap')
  if (event && event.shiftKey) {
    setFocus(focus, 'page')
    navigateFullPage()
    return
  }
  openSidePanel(focus)
}

// ------------------------------------------------------------------ shared layout bits

function listLayout(fullPage, min = 340) {
  return fullPage
    ? { display: 'grid', gridTemplateColumns: `repeat(auto-fill, minmax(${min}px, 1fr))`, gap: '12px', alignItems: 'stretch' }
    : { display: 'flex', flexDirection: 'column', gap: '8px' }
}

function sectionLabel(text) {
  return jsx('span', {
    style: { fontSize: '11px', fontWeight: 650, letterSpacing: '0.04em', textTransform: 'uppercase', color: T.muted },
    children: text
  })
}

function TabBar({ value, onChange, options, compact = false }) {
  return jsx('div', {
    role: 'tablist',
    'data-flex-tabs': compact ? 'sub' : 'main',
    style: {
      display: 'flex',
      gap: '2px',
      borderBottom: `1px solid ${T.border}`,
      overflowX: 'auto',
      flexShrink: 0
    },
    children: options.map(o => {
      const active = o.id === value
      return jsx(
        'button',
        {
          type: 'button',
          role: 'tab',
          'aria-selected': active ? 'true' : 'false',
          'data-tab-id': o.id,
          onClick: () => onChange(o.id),
          style: {
            appearance: 'none',
            border: 'none',
            cursor: 'pointer',
            whiteSpace: 'nowrap',
            padding: compact ? '5px 11px' : '8px 14px',
            fontSize: compact ? '11.5px' : '12.5px',
            fontWeight: active ? 650 : 500,
            color: active ? T.fg : T.muted,
            background: active ? mix(T.accent, 11) : 'transparent',
            borderRadius: '6px 6px 0 0',
            boxShadow: active ? `inset 0 -2px 0 ${T.accent}` : 'none'
          },
          children: o.label
        },
        o.id
      )
    })
  })
}

function SmallButton({ children, onClick, title, primary = false, disabled = false, ...rest }) {
  return jsx('button', {
    ...rest,
    type: 'button',
    title,
    'aria-label': title || undefined,
    disabled,
    onClick,
    style: {
      appearance: 'none',
      display: 'inline-flex',
      alignItems: 'center',
      gap: '4px',
      whiteSpace: 'nowrap',
      cursor: disabled ? 'default' : 'pointer',
      opacity: disabled ? 0.55 : 1,
      fontSize: '11px',
      fontWeight: primary ? 650 : 550,
      lineHeight: '16px',
      padding: '2px 9px',
      borderRadius: '6px',
      border: `1px solid ${primary ? T.accent : T.borderStrong}`,
      color: primary ? T.onAccent : T.text2,
      background: primary ? T.accent : 'transparent'
    },
    children
  })
}

function errText(e) {
  const raw = String((e && (e.detail || e.message)) || e || 'request failed')
  const m = raw.match(/"detail"\s*:\s*"([^"]+)"/)
  return m ? m[1] : raw.replace(/^Error:\s*/, '')
}

async function api(path, opts) {
  if (!CTX) throw new Error('flex-delegation plugin not registered')
  return CTX.rest(path, opts)
}

function invalidate() {
  queryClient.invalidateQueries({ queryKey: [ID] })
}

async function mutate(fn, okMsg) {
  try {
    const out = await fn()
    invalidate()
    if (okMsg) host.notify({ kind: 'success', message: okMsg })
    return out
  } catch (e) {
    host.notify({ kind: 'error', message: `Flex Delegation: ${errText(e)}` })
    return null
  }
}

function useFlexState() {
  const focusedSid = host.state && host.state.focusedSessionId ? useValue(host.state.focusedSessionId) : ''
  const sid = focusedSid || ''
  return useQuery({
    queryKey: [ID, 'state', sid],
    queryFn: () => api(`/state${sid ? `?session_id=${encodeURIComponent(sid)}` : ''}`),
    refetchInterval: 15000
  })
}

function costBadgeStyle(tier) {
  if (tier === 'free') return { color: T.success, borderColor: T.border }
  if (tier === 'paid') return { color: T.warning, borderColor: T.border }
  return { color: T.muted, borderColor: T.border }
}

// ------------------------------------------------------------------ dialogs

function AddRouteDialog({ state }) {
  const open = useValue($routeDialogOpen)
  const providers = (state && state.providers) || {}
  const providerNames = useMemo(() => Object.keys(providers).sort(), [providers])
  const profiles = useMemo(() => Object.keys((state && state.profiles) || {}).sort(), [state])
  const policyNames = useMemo(() => Object.keys((state && state.policies) || { full: {} }).sort(), [state])

  const [name, setName] = useState('')
  const [kind, setKind] = useState('model')
  const [provider, setProvider] = useState(providerNames[0] || '')
  const [model, setModel] = useState('')
  const [profile, setProfile] = useState(profiles[0] || '')
  const [effort, setEffort] = useState('')
  const [policy, setPolicy] = useState('full')
  const [costTier, setCostTier] = useState('free')
  const [description, setDescription] = useState('')
  const [persist, setPersist] = useState(false)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (!provider && providerNames.length) {
      setProvider(providerNames[0])
    }
  }, [provider, providerNames])

  useEffect(() => {
    if (!profile && profiles.length) {
      setProfile(profiles[0])
    }
  }, [profile, profiles])

  const modelsForProvider = (provider && providers[provider] && providers[provider].models) || []

  async function onSave() {
    if (!name.trim()) {
      host.notify({ kind: 'error', message: 'Flex Delegation: route name is required' })
      return
    }
    setBusy(true)
    const body =
      kind === 'profile'
        ? {
            kind: 'profile',
            profile: profile || name.trim(),
            default_policy: policy,
            description,
            scope: persist ? 'persistent' : 'session'
          }
        : {
            kind: 'model',
            provider,
            model: model.trim() || modelsForProvider[0] || '',
            reasoning_effort: effort,
            default_policy: policy,
            cost_tier: costTier,
            description,
            scope: persist ? 'persistent' : 'session'
          }
    const res = await mutate(
      () => api(`/routes/${encodeURIComponent(name.trim())}`, { method: 'PUT', body }),
      `Saved route ${name.trim()}`
    )
    setBusy(false)
    if (res) {
      setName('')
      setDescription('')
      $routeDialogOpen.set(false)
    }
  }

  return jsx(Dialog, {
    open,
    onOpenChange: v => $routeDialogOpen.set(Boolean(v)),
    children: jsxs(DialogContent, {
      style: { maxWidth: '460px' },
      children: [
        jsx(DialogHeader, {
          children: jsx(DialogTitle, { children: 'Add Flex Delegation Route' })
        }),
        jsxs('div', {
          style: { display: 'flex', flexDirection: 'column', gap: '10px', padding: '6px 0' },
          children: [
            jsxs('div', {
              style: { display: 'flex', gap: '8px', alignItems: 'center' },
              children: [
                jsx(Input, {
                  value: name,
                  onChange: e => setName(e.target.value),
                  placeholder: 'Route name (e.g. neon-research)',
                  style: { flex: 1 }
                }),
                jsx(SegmentedControl, {
                  value: kind,
                  onChange: setKind,
                  options: [
                    { id: 'model', label: 'Model' },
                    { id: 'profile', label: 'Profile' }
                  ]
                })
              ]
            }),
            kind === 'model'
              ? jsxs(Fragment, {
                  children: [
                    jsxs('div', {
                      style: { display: 'flex', gap: '8px' },
                      children: [
                        jsxs(Select, {
                          value: provider || undefined,
                          onValueChange: v => {
                            setProvider(v)
                            const ms = (providers[v] && providers[v].models) || []
                            setModel(ms[0] || '')
                            setCostTier((providers[v] && providers[v].cost_tier) || 'unknown')
                          },
                          children: [
                            jsx(SelectTrigger, {
                              style: { flex: 1 },
                              children: jsx(SelectValue, { placeholder: 'Provider' })
                            }),
                            jsx(SelectContent, {
                              children: providerNames.map(p => jsx(SelectItem, { value: p, children: p }, p))
                            })
                          ]
                        }),
                        jsx(Input, {
                          value: model,
                          onChange: e => setModel(e.target.value),
                          placeholder: modelsForProvider[0] || 'Model ID',
                          style: { flex: 1 }
                        })
                      ]
                    }),
                    modelsForProvider.length > 0
                      ? jsxs(Select, {
                          value: modelsForProvider.includes(model) ? model : undefined,
                          onValueChange: setModel,
                          children: [
                            jsx(SelectTrigger, {
                              children: jsx(SelectValue, { placeholder: 'Pick from configured models…' })
                            }),
                            jsx(SelectContent, {
                              children: modelsForProvider.map(m => jsx(SelectItem, { value: m, children: m }, m))
                            })
                          ]
                        })
                      : null,
                    jsxs('div', {
                      style: { display: 'flex', gap: '8px' },
                      children: [
                        jsxs(Select, {
                          value: effort || '__none__',
                          onValueChange: v => setEffort(v === '__none__' ? '' : v),
                          children: [
                            jsx(SelectTrigger, {
                              style: { flex: 1 },
                              children: jsx(SelectValue, { placeholder: 'Effort (default)' })
                            }),
                            jsx(SelectContent, {
                              children: EFFORTS.map(e =>
                                jsx(SelectItem, { value: e || '__none__', children: e ? `effort: ${e}` : 'effort: default' }, e || 'default')
                              )
                            })
                          ]
                        }),
                        jsxs(Select, {
                          value: costTier,
                          onValueChange: setCostTier,
                          children: [
                            jsx(SelectTrigger, {
                              style: { flex: 1 },
                              children: jsx(SelectValue, { placeholder: 'Cost tier' })
                            }),
                            jsx(SelectContent, {
                              children: COST_TIERS.map(c => jsx(SelectItem, { value: c, children: `cost: ${c}` }, c))
                            })
                          ]
                        })
                      ]
                    })
                  ]
                })
              : jsxs(Select, {
                  value: profile || undefined,
                  onValueChange: setProfile,
                  children: [
                    jsx(SelectTrigger, { children: jsx(SelectValue, { placeholder: 'Select Hermes profile' }) }),
                    jsx(SelectContent, {
                      children: profiles.map(p => jsx(SelectItem, { value: p, children: p }, p))
                    })
                  ]
                }),
            jsxs(Select, {
              value: policy,
              onValueChange: setPolicy,
              children: [
                jsx(SelectTrigger, { children: jsx(SelectValue, { placeholder: 'Default policy' }) }),
                jsx(SelectContent, {
                  children: policyNames.map(p => jsx(SelectItem, { value: p, children: `policy: ${p}` }, p))
                })
              ]
            }),
            jsx(Input, {
              value: description,
              onChange: e => setDescription(e.target.value),
              placeholder: 'Short description (optional)'
            }),
            jsxs('label', {
              style: { display: 'flex', alignItems: 'center', gap: '8px', fontSize: '12px', color: T.text2 },
              children: [
                jsx(Switch, { checked: persist, onCheckedChange: v => setPersist(Boolean(v)) }),
                'Save persistently to routes.json (off = current session only)'
              ]
            })
          ]
        }),
        jsxs(DialogFooter, {
          children: [
            jsx(Button, { variant: 'ghost', onClick: () => $routeDialogOpen.set(false), children: 'Cancel' }),
            jsx(Button, { disabled: busy, onClick: onSave, children: busy ? 'Saving…' : 'Save route' })
          ]
        })
      ]
    })
  })
}

function AddPolicyDialog() {
  const open = useValue($policyDialogOpen)
  const [name, setName] = useState('')
  const [mode, setMode] = useState('deny')
  const [toolsText, setToolsText] = useState('')
  const [prefixesText, setPrefixesText] = useState('')
  const [description, setDescription] = useState('')
  const [busy, setBusy] = useState(false)

  function splitCsv(s) {
    return s
      .split(/[\s,]+/)
      .map(x => x.trim())
      .filter(Boolean)
  }

  async function onSave() {
    if (!name.trim()) {
      host.notify({ kind: 'error', message: 'Flex Delegation: policy name is required' })
      return
    }
    setBusy(true)
    const body = {
      mode,
      description,
      scope: 'persistent',
      allow_tools: mode === 'allow' ? splitCsv(toolsText) : [],
      allow_prefixes: mode === 'allow' ? splitCsv(prefixesText) : [],
      deny_tools: mode === 'deny' ? splitCsv(toolsText) : [],
      deny_prefixes: mode === 'deny' ? splitCsv(prefixesText) : []
    }
    const res = await mutate(
      () => api(`/policies/${encodeURIComponent(name.trim())}`, { method: 'PUT', body }),
      `Saved policy ${name.trim()}`
    )
    setBusy(false)
    if (res) {
      setName('')
      setToolsText('')
      setPrefixesText('')
      setDescription('')
      $policyDialogOpen.set(false)
    }
  }

  return jsx(Dialog, {
    open,
    onOpenChange: v => $policyDialogOpen.set(Boolean(v)),
    children: jsxs(DialogContent, {
      style: { maxWidth: '440px' },
      children: [
        jsx(DialogHeader, { children: jsx(DialogTitle, { children: 'Add Tool Policy' }) }),
        jsxs('div', {
          style: { display: 'flex', flexDirection: 'column', gap: '10px', padding: '6px 0' },
          children: [
            jsxs('div', {
              style: { display: 'flex', gap: '8px', alignItems: 'center' },
              children: [
                jsx(Input, {
                  value: name,
                  onChange: e => setName(e.target.value),
                  placeholder: 'Policy name (e.g. docs-only)',
                  style: { flex: 1 }
                }),
                jsx(SegmentedControl, {
                  value: mode,
                  onChange: setMode,
                  options: [
                    { id: 'deny', label: 'Deny list' },
                    { id: 'allow', label: 'Allow list' }
                  ]
                })
              ]
            }),
            jsx(Input, {
              value: toolsText,
              onChange: e => setToolsText(e.target.value),
              placeholder: mode === 'deny' ? 'Deny tools (comma-separated)' : 'Allow tools (comma-separated)'
            }),
            jsx(Input, {
              value: prefixesText,
              onChange: e => setPrefixesText(e.target.value),
              placeholder: mode === 'deny' ? 'Deny prefixes (e.g. mcp__github__create_)' : 'Allow prefixes (e.g. mcp__docs__)'
            }),
            jsx(Input, {
              value: description,
              onChange: e => setDescription(e.target.value),
              placeholder: 'Short description'
            })
          ]
        }),
        jsxs(DialogFooter, {
          children: [
            jsx(Button, { variant: 'ghost', onClick: () => $policyDialogOpen.set(false), children: 'Cancel' }),
            jsx(Button, { disabled: busy, onClick: onSave, children: busy ? 'Saving…' : 'Save policy' })
          ]
        })
      ]
    })
  })
}

function DialogHost() {
  const [owner, setOwner] = useState(false)
  const { data } = useFlexState()
  useEffect(() => {
    const token = {}
    if (!DIALOG_OWNER) {
      DIALOG_OWNER = token
      setOwner(true)
    }
    return () => {
      if (DIALOG_OWNER === token) DIALOG_OWNER = null
    }
  }, [])
  if (!owner) return null
  return jsxs(Fragment, {
    children: [jsx(AddRouteDialog, { state: data }), jsx(AddPolicyDialog, {})]
  })
}

// ------------------------------------------------------------------ tabs

function RoutesTab({ data, fullPage = false }) {
  const routes = Object.entries(data.routes || {}).sort(([a], [b]) => a.localeCompare(b))
  const profiles = Object.entries(data.profiles || {}).sort(([a], [b]) => a.localeCompare(b))
  const aliases = Object.entries(data.model_aliases || {}).sort(([a], [b]) => a.localeCompare(b))

  const defaultOptions = [
    { value: '__parent__', label: 'Inherit parent model' },
    ...routes.map(([n]) => ({ value: `route:${n}`, label: `route:${n}` })),
    ...profiles.map(([p]) => ({ value: `profile:${p}`, label: `profile:${p}` })),
    ...aliases.map(([a]) => ({ value: `alias:${a}`, label: `alias:${a}` }))
  ]

  const rawDefault = (data.default_target || '').trim()
  let currentDefault = '__parent__'
  if (rawDefault) {
    if (defaultOptions.some(o => o.value === rawDefault)) {
      currentDefault = rawDefault
    } else if (Object.prototype.hasOwnProperty.call(data.routes || {}, rawDefault)) {
      currentDefault = `route:${rawDefault}`
    } else if (Object.prototype.hasOwnProperty.call(data.profiles || {}, rawDefault)) {
      currentDefault = `profile:${rawDefault}`
    } else if (Object.prototype.hasOwnProperty.call(data.model_aliases || {}, rawDefault)) {
      currentDefault = `alias:${rawDefault}`
    } else {
      defaultOptions.push({ value: rawDefault, label: rawDefault })
      currentDefault = rawDefault
    }
  }

  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '12px' },
    children: [
      jsxs('div', {
        style: {
          display: 'flex',
          flexDirection: 'column',
          gap: '8px',
          padding: '10px',
          borderRadius: '8px',
          border: `1px solid ${T.border}`
        },
        children: [
          jsxs('div', {
            style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: '12px' },
            children: [
              jsx('span', { style: { color: T.text2, fontWeight: 500 }, children: 'Default target' }),
              jsx(Badge, {
                style: { color: data.backend === 'flex' ? T.success : T.warning },
                children: `backend: ${data.backend}`
              })
            ]
          }),
          jsxs(Select, {
            value: defaultOptions.some(o => o.value === currentDefault) ? currentDefault : '__parent__',
            onValueChange: v =>
              mutate(
                () => api('/default', { method: 'PUT', body: { target: v === '__parent__' ? '' : v, scope: 'persistent' } }),
                `Default target set to ${v === '__parent__' ? 'parent' : v}`
              ),
            children: [
              jsx(SelectTrigger, { children: jsx(SelectValue, { placeholder: 'Default target' }) }),
              jsx(SelectContent, {
                children: defaultOptions.map(o => jsx(SelectItem, { value: o.value, children: o.label }, o.value))
              })
            ]
          }),
          jsxs('label', {
            style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', fontSize: '12px', color: T.text2 },
            children: [
              jsx('span', { children: 'Allow direct <provider>/<model> from config.yaml' }),
              jsx(Switch, {
                checked: Boolean(data.allow_direct_catalog),
                onCheckedChange: v =>
                  mutate(() => api('/settings', { method: 'PUT', body: { allow_direct_catalog: Boolean(v) } }), 'Updated direct catalog setting')
              })
            ]
          })
        ]
      }),
      jsxs('div', {
        style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center' },
        children: [
          jsx('span', { style: { fontSize: '12px', fontWeight: 600, color: T.text2 }, children: `Named routes (${routes.length})` }),
          jsxs('div', {
            style: { display: 'flex', gap: '6px' },
            children: [
              jsx(Button, {
                size: 'sm',
                variant: 'ghost',
                onClick: () => mutate(() => api('/seed-presets', { method: 'POST', body: { overwrite: false } }), 'Seeded role presets'),
                children: 'Presets'
              }),
              jsx(Button, {
                size: 'sm',
                variant: 'ghost',
                onClick: () => mutate(() => api('/import-advanced', { method: 'POST' }), 'Imported advanced-delegation config'),
                children: 'Import'
              }),
              jsx(Button, {
                size: 'sm',
                onClick: () => $routeDialogOpen.set(true),
                children: '+ Route'
              })
            ]
          })
        ]
      }),
      routes.length === 0
        ? jsx(EmptyState, {
            title: 'No custom routes yet',
            description: 'Add a route or use any profile, model alias, or <provider>/<model> directly.'
          })
        : jsxs('div', {
            'data-flex-grid': fullPage ? 'routes' : undefined,
            style: listLayout(fullPage),
            children: routes.map(([name, r]) =>
              jsxs(
                'div',
                {
                  style: {
                    padding: '10px 12px',
                    borderRadius: '8px',
                    border: `1px solid ${T.border}`,
                    background: T.surface,
                    display: 'flex',
                    flexDirection: 'column',
                    gap: '5px',
                    minWidth: 0
                  },
                  children: [
                    jsxs('div', {
                      style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '6px' },
                      children: [
                        jsxs('div', {
                          style: { display: 'flex', alignItems: 'center', gap: '6px', minWidth: 0 },
                          children: [
                            jsx('strong', { style: { fontSize: '12px' }, children: name }),
                            jsx(Badge, { style: costBadgeStyle(r.cost_tier), children: r.cost_tier || 'unknown' }),
                            r.default_policy && r.default_policy !== 'full'
                              ? jsx(Badge, { children: r.default_policy })
                              : null
                          ]
                        }),
                        jsx(Button, {
                          size: 'sm',
                          variant: 'ghost',
                          onClick: () => mutate(() => api(`/routes/${encodeURIComponent(name)}`, { method: 'DELETE' }), `Deleted route ${name}`),
                          children: jsx(Codicon, { name: 'trash' })
                        })
                      ]
                    }),
                    jsx('div', {
                      style: { fontSize: '11px', color: T.muted },
                      children:
                        r.kind === 'profile'
                          ? `profile:${r.profile}`
                          : `${r.provider || ''}/${r.model || ''}${r.reasoning_effort ? ` · effort=${r.reasoning_effort}` : ''}`
                    }),
                    r.description
                      ? jsx('div', { style: { fontSize: '11px', color: T.text2 }, children: r.description })
                      : null
                  ]
                },
                name
              )
            )
          }),
      profiles.length > 0
        ? jsxs('div', {
            style: { display: 'flex', flexDirection: 'column', gap: '4px' },
            children: [
              jsx('span', { style: { fontSize: '12px', fontWeight: 600, color: T.text2 }, children: `Hermes profiles (${profiles.length})` }),
              jsxs('div', {
                style: { display: 'flex', flexWrap: 'wrap', gap: '4px' },
                children: profiles.map(([p]) => jsx(Badge, { children: `profile:${p}` }, p))
              })
            ]
          })
        : null,
      aliases.length > 0
        ? jsxs('div', {
            style: { display: 'flex', flexDirection: 'column', gap: '4px' },
            children: [
              jsx('span', { style: { fontSize: '12px', fontWeight: 600, color: T.text2 }, children: `Model aliases (${aliases.length})` }),
              jsxs('div', {
                style: { display: 'flex', flexWrap: 'wrap', gap: '4px' },
                children: aliases.map(([a, info]) =>
                  jsx(Tip, { label: `${info.provider || ''}/${info.model}`, children: jsx('span', { children: jsx(Badge, { children: a }) }) }, a)
                )
              })
            ]
          })
        : null
    ]
  })
}

function PoliciesTab({ data, fullPage = false }) {
  const policies = Object.entries(data.policies || {}).sort(([a], [b]) => a.localeCompare(b))
  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '10px' },
    children: [
      jsxs('div', {
        style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center' },
        children: [
          jsx('span', { style: { fontSize: '12px', fontWeight: 600, color: T.text2 }, children: `Tool policies (${policies.length})` }),
          jsx(Button, { size: 'sm', onClick: () => $policyDialogOpen.set(true), children: '+ Policy' })
        ]
      }),
      jsxs('div', {
        'data-flex-grid': fullPage ? 'policies' : undefined,
        style: listLayout(fullPage),
        children: policies.map(([name, p]) =>
          jsxs(
            'div',
            {
              style: {
                padding: '10px 12px',
                borderRadius: '8px',
                border: `1px solid ${T.border}`,
                background: T.surface,
                display: 'flex',
                flexDirection: 'column',
                gap: '5px',
                minWidth: 0
              },
              children: [
                jsxs('div', {
                  style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center' },
                  children: [
                    jsxs('div', {
                      style: { display: 'flex', alignItems: 'center', gap: '6px' },
                      children: [
                        jsx('strong', { style: { fontSize: '12px' }, children: name }),
                        jsx(Badge, { children: p.mode }),
                        jsx(Badge, { children: p.scope || 'builtin' }),
                        p.allow_nesting ? jsx(Badge, { style: { color: T.success }, children: 'free-nesting' }) : null
                      ]
                    }),
                    !p.builtin
                      ? jsx(Button, {
                          size: 'sm',
                          variant: 'ghost',
                          onClick: () => mutate(() => api(`/policies/${encodeURIComponent(name)}`, { method: 'DELETE' }), `Deleted policy ${name}`),
                          children: jsx(Codicon, { name: 'trash' })
                        })
                      : null
                  ]
                }),
                p.description
                  ? jsx('div', { style: { fontSize: '11px', color: T.text2 }, children: p.description })
                  : null
              ]
            },
            name
          )
        )
      })
    ]
  })
}

function fidelityBadgeStyle(status) {
  if (status === 'validated' || status === 'verified') {
    return { color: T.success, borderColor: T.border }
  }
  if (status === 'invalidated' || status === 'rejected' || status === 'baseline_failed') {
    return { color: T.danger, borderColor: T.border }
  }
  if (status === 'running') {
    return { color: T.warning, borderColor: T.border }
  }
  return { color: T.muted, borderColor: T.border }
}

function WavesTab({ data }) {
  const waves = (data && data.waves) || []
  const [busyId, setBusyId] = useState('')

  if (!waves.length) {
    return jsx(EmptyState, {
      title: 'No DuoDiscover Wave campaigns yet',
      description: 'Load flex-delegation:wave in chat to run a clean-room optimization campaign and export a regression gate.'
    })
  }

  async function onVerifyLedger(cid) {
    setBusyId(`verify:${cid}`)
    const res = await mutate(() => api(`/waves/${encodeURIComponent(cid)}/verify-ledger`, { method: 'POST' }))
    setBusyId('')
    if (res && res.ledger_integrity) {
      const li = res.ledger_integrity
      host.notify({
        kind: li.valid ? 'success' : 'error',
        message: li.valid
          ? `Wave ${cid}: ledger valid (${li.entries} entries)`
          : `Wave ${cid}: ledger INVALID (${(li.errors || []).join('; ')})`
      })
    }
  }

  async function onVerifyVictory(cid) {
    setBusyId(`victory:${cid}`)
    const res = await mutate(() => api(`/waves/${encodeURIComponent(cid)}/verify`, { method: 'POST', body: { repeats: 3 } }))
    setBusyId('')
    if (res && res.audit) {
      const a = res.audit
      host.notify({
        kind: a.verdict === 'confirmed' ? 'success' : 'error',
        message:
          a.verdict === 'confirmed'
            ? `Wave ${cid}: Victory confirmed (${typeof a.speedup === 'number' ? a.speedup.toFixed(2) : '?'}×)`
            : `Wave ${cid}: Victory rejected (${a.reason || 'failed'})`
      })
    }
  }

  async function onExportGate(cid, includeUnverified) {
    setBusyId(`export:${cid}`)
    await mutate(
      () =>
        api(`/waves/${encodeURIComponent(cid)}/export-gate`, {
          method: 'POST',
          body: { include_unverified: Boolean(includeUnverified) }
        }),
      `Exported .wave-gate/ for ${cid}`
    )
    setBusyId('')
  }

  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '10px' },
    children: waves.map(c => {
      const speedup = typeof c.best_speedup === 'number' ? `${c.best_speedup.toFixed(2)}×` : '—'
      const noisePct = typeof c.effective_sep === 'number' ? `±${(c.effective_sep * 100).toFixed(2)}%` : '—'
      const yardsticks = c.yardsticks || []
      const executionBackend = c.execution_backend === 'swarm' ? 'swarm' : 'subagents'
      return jsxs(
        'div',
        {
          style: {
            padding: '10px 12px',
            borderRadius: '8px',
            border: `1px solid ${T.border}`,
            display: 'flex',
            flexDirection: 'column',
            gap: '8px'
          },
          children: [
            jsxs('div', {
              style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '8px', flexWrap: 'wrap' },
              children: [
                jsxs('div', {
                  style: { display: 'flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap' },
                  children: [
                    jsx('strong', { style: { fontSize: '13px' }, children: c.campaign_id }),
                    jsx(Badge, { style: fidelityBadgeStyle(c.status), children: c.status }),
                    jsx(Badge, {
                      'data-execution-backend': executionBackend,
                      children: `backend: ${executionBackend}`
                    }),
                    jsx(Badge, { children: `wave ${c.current_wave}` }),
                    jsx(Badge, { children: `evals ${c.true_evals_used}/${c.max_true_evals}` })
                  ]
                }),
                jsxs('div', {
                  style: { display: 'flex', gap: '6px' },
                  children: [
                    jsx(Button, {
                      size: 'sm',
                      variant: 'ghost',
                      disabled: busyId === `verify:${c.campaign_id}`,
                      onClick: () => onVerifyLedger(c.campaign_id),
                      children: 'Verify ledger'
                    }),
                    c.best_median != null && c.status !== 'verified'
                      ? jsx(Button, {
                          size: 'sm',
                          variant: 'ghost',
                          disabled: busyId === `victory:${c.campaign_id}`,
                          onClick: () => onVerifyVictory(c.campaign_id),
                          children: 'Verify victory'
                        })
                      : null,
                    jsx(Button, {
                      size: 'sm',
                      variant: 'ghost',
                      disabled: busyId === `export:${c.campaign_id}`,
                      onClick: () => onExportGate(c.campaign_id, c.status !== 'verified'),
                      children: c.status === 'verified' ? 'Export gate' : 'Export baseline gate'
                    })
                  ]
                })
              ]
            }),
            jsxs('div', {
              style: { fontSize: '11px', color: T.text2, display: 'flex', gap: '12px', flexWrap: 'wrap' },
              children: [
                jsx('span', { children: `repo: ${c.repo_name || '—'}` }),
                jsx('span', { children: `metric: ${c.metric}` }),
                jsx('span', { children: `baseline: ${c.baseline_median ?? '—'}` }),
                jsx('span', { children: `best: ${c.best_median ?? '—'} (${speedup})` }),
                jsx('span', { children: `noise: ${noisePct}` }),
                jsx('span', { children: `slots: ${c.active_slots || 0}/${c.slot_count || 0}` })
              ]
            }),
            yardsticks.length
              ? jsxs('div', {
                  style: { display: 'flex', flexDirection: 'column', gap: '4px', paddingTop: '2px' },
                  children: yardsticks.map(y =>
                    jsxs(
                      'div',
                      {
                        style: {
                          display: 'flex',
                          justifyContent: 'space-between',
                          alignItems: 'center',
                          gap: '8px',
                          fontSize: '11px',
                          padding: '4px 8px',
                          borderRadius: '5px',
                          border: `1px solid ${T.border}`
                        },
                        children: [
                          jsxs('div', {
                            style: { display: 'flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap' },
                            children: [
                              jsx('strong', { children: y.name }),
                              jsx(Badge, { style: fidelityBadgeStyle(y.status), children: y.status }),
                              jsx('span', { style: { color: T.muted }, children: y.kind })
                            ]
                          }),
                          jsx('span', {
                            style: { color: T.text2 },
                            children: `r=${y.speedup_ratio_r ?? '—'}× · τ=${y.tau ?? '—'} · p=${y.p_pos ?? '—'} (m=${y.resolved_states || 0})`
                          })
                        ]
                      },
                      `${c.campaign_id}:${y.name}`
                    )
                  )
                })
              : null
          ]
        },
        c.campaign_id
      )
    })
  })
}

function LedgerTab({ data }) {
  const entries = (data && data.ledger) || []
  if (!entries.length) {
    return jsx(EmptyState, {
      title: 'No routed subagents yet',
      description: 'Subagent starts and completions routed through flex-delegation appear here.'
    })
  }
  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '6px' },
    children: entries.map((e, i) =>
      jsxs(
        'div',
        {
          style: {
            padding: '8px 10px',
            borderRadius: '6px',
            border: `1px solid ${T.border}`,
            display: 'flex',
            flexDirection: 'column',
            gap: '3px'
          },
          children: [
            jsxs('div', {
              style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '6px' },
              children: [
                jsxs('div', {
                  style: { display: 'flex', alignItems: 'center', gap: '6px' },
                  children: [
                    jsx('strong', { style: { fontSize: '12px' }, children: e.label || e.target || 'subagent' }),
                    e.policy && e.policy !== 'full' ? jsx(Badge, { children: e.policy }) : null,
                    e.cost_tier ? jsx(Badge, { style: costBadgeStyle(e.cost_tier), children: e.cost_tier }) : null
                  ]
                }),
                jsx('span', {
                  style: { fontSize: '11px', color: T.faint },
                  children: e.duration_ms ? `${e.event || 'stop'} · ${(e.duration_ms / 1000).toFixed(1)}s` : e.event || ''
                })
              ]
            }),
            e.goal_preview
              ? jsx('div', { style: { fontSize: '11px', color: T.text2 }, children: e.goal_preview })
              : null
          ]
        },
        `${e.ts || i}-${i}`
      )
    )
  })
}

// ------------------------------------------------------------------ swarms

function formatBytes(value) {
  const bytes = Number(value) || 0
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`
}

function formatPostTime(ts) {
  const raw = String(ts || '')
  const match = raw.match(/T(\d{2}:\d{2}:\d{2})/)
  return match ? match[1] : raw.slice(0, 19)
}

function swarmBadgeStyle(status) {
  if (status === 'active') return { color: T.success, borderColor: T.border }
  if (status === 'paused' || status === 'verifying') {
    return { color: T.warning, borderColor: T.border }
  }
  if (status === 'stopped') return { color: T.danger, borderColor: T.border }
  return { color: T.muted, borderColor: T.border }
}

function memberStatusColor(status) {
  if (status === 'active') return T.success
  if (status === 'waiting') return T.warning
  if (status === 'interrupted') return T.danger
  return T.faint
}

function postKindStyle(kind) {
  if (kind === 'verdict') return { color: T.success, borderColor: T.border }
  if (kind === 'diff_ready') return { color: T.warning, borderColor: T.border }
  if (kind === 'stall') return { color: T.danger, borderColor: T.border }
  if (kind === 'brief' || kind === 'done') {
    return { color: T.text2, borderColor: T.border }
  }
  return { color: T.muted, borderColor: T.border }
}

function mergeSwarmPosts(existing, incoming) {
  const bySeq = new Map()
  ;(existing || []).forEach(p => {
    if (p && p.seq != null) bySeq.set(Number(p.seq), p)
  })
  ;(incoming || []).forEach(p => {
    if (p && p.seq != null) bySeq.set(Number(p.seq), p)
  })
  return [...bySeq.values()].sort((a, b) => Number(a.seq) - Number(b.seq))
}

function maxPostSeq(posts, floor = 0) {
  return (posts || []).reduce((acc, p) => Math.max(acc, Number(p.seq) || 0), Number(floor) || 0)
}

function useSwarmFeed(swarmId) {
  const boardQuery = useQuery({
    queryKey: [ID, 'swarm-board', swarmId],
    queryFn: () => api(`/swarms/${encodeURIComponent(swarmId)}/board?limit=200`),
    enabled: Boolean(swarmId),
    refetchInterval: 5000
  })
  const [feeds, setFeeds] = useState({})

  useEffect(() => {
    if (!swarmId || !boardQuery || !boardQuery.data) return
    const incoming = Array.isArray(boardQuery.data.posts) ? boardQuery.data.posts : []
    setFeeds(prev => {
      const current = prev[swarmId] || { posts: [], seen: null }
      const posts = mergeSwarmPosts(current.posts, incoming)
      const latest = maxPostSeq(posts)
      // First view of a swarm adopts its backlog as already seen (no divider);
      // later arrivals stay newer than ``seen`` until marked read.
      const seen = current.seen == null ? latest : current.seen
      if (posts.length === current.posts.length && seen === current.seen) return prev
      return { ...prev, [swarmId]: { posts, seen } }
    })
  }, [swarmId, boardQuery && boardQuery.data])

  const feed = feeds[swarmId] || { posts: [], seen: null }

  function markSeen() {
    setFeeds(prev => {
      const current = prev[swarmId] || { posts: [], seen: null }
      return { ...prev, [swarmId]: { ...current, seen: maxPostSeq(current.posts, current.seen || 0) } }
    })
  }

  return { posts: feed.posts, seen: feed.seen, markSeen }
}

function SwarmBoardView({ swarmId, members, posts, seen, markSeen, memberFilter, onMemberFilter }) {
  const [localMember, setLocalMember] = useState('')
  const controlled = typeof onMemberFilter === 'function'
  const filterMember = controlled ? memberFilter || '' : localMember
  const setFilterMember = controlled ? onMemberFilter : setLocalMember
  const [filterKind, setFilterKind] = useState('')
  const [composeTo, setComposeTo] = useState('')
  const [composeBody, setComposeBody] = useState('')
  const [sending, setSending] = useState(false)
  const [sortNewestFirst, setSortNewestFirst] = useState(true)

  const kinds = ['brief', 'update', 'question', 'diff_ready', 'verdict', 'stall', 'done']
  const visible = posts.filter(p => {
    if (filterKind && p.kind !== filterKind) return false
    if (filterMember) {
      const targets = Array.isArray(p.to) ? p.to.map(normalizeHandle) : []
      if (normalizeHandle(p.sender) !== filterMember && !targets.includes(filterMember)) return false
    }
    return true
  })
  // Newest-first keeps fresh traffic at the top of the stack, right under the composer; the
  // chronological view stays one click away. The "New" divider always splits unread posts
  // (seq > seen) from already-seen ones, positioned for whichever order is on screen.
  const ordered = sortNewestFirst
    ? [...visible].sort((a, b) => (Number(b.seq) || 0) - (Number(a.seq) || 0))
    : visible
  let dividerAt = -1
  if (seen != null) {
    if (sortNewestFirst) {
      const firstSeen = ordered.findIndex(p => Number(p.seq) <= Number(seen))
      const unreadCount = ordered.filter(p => Number(p.seq) > Number(seen)).length
      if (unreadCount > 0) dividerAt = firstSeen === -1 ? ordered.length : firstSeen
    } else {
      dividerAt = ordered.findIndex(p => Number(p.seq) > Number(seen))
    }
  }
  const memberNames = (members || []).map(m => m.name)
  if (filterMember && !memberNames.includes(filterMember)) memberNames.push(filterMember)

  async function onSend() {
    const body = composeBody.trim()
    if (!body) {
      host.notify({ kind: 'error', message: 'Flex Delegation: write a message first' })
      return
    }
    const to = composeTo
      .split(/[\s,]+/)
      .map(part => part.trim())
      .filter(Boolean)
    setSending(true)
    const res = await mutate(
      () =>
        api(`/swarms/${encodeURIComponent(swarmId)}/post`, {
          method: 'POST',
          body: { body, to, kind: 'update', sender: '@user' }
        }),
      'Posted to the swarm board'
    )
    setSending(false)
    if (res) setComposeBody('')
  }

  const dividerRow = () =>
    jsxs(
      'div',
      {
        'data-swarm-divider': 'new',
        style: { display: 'flex', alignItems: 'center', gap: '8px', padding: '2px 0' },
        children: [
          jsx('span', { style: { flex: 1, height: '1px', background: T.border } }),
          jsx('span', {
            style: { fontSize: '10px', letterSpacing: '0.08em', color: T.success },
            children: 'New'
          }),
          jsx('span', { style: { flex: 1, height: '1px', background: T.border } }),
          jsx(Button, { size: 'sm', variant: 'ghost', onClick: markSeen, children: 'Mark read' })
        ]
      },
      'swarm-new-divider'
    )

  const rows = []
  ordered.forEach((p, index) => {
    if (index === dividerAt) {
      rows.push(dividerRow())
    }
    const targets = Array.isArray(p.to) ? p.to : []
    const refs = p.refs && typeof p.refs === 'object' ? p.refs : {}
    const files = Array.isArray(refs.files) ? refs.files : []
    const hasRefs = Boolean(refs.diff_stat || files.length || refs.test_cmd)
    rows.push(
      jsxs(
        'div',
        {
          style: {
            padding: '8px 10px',
            borderRadius: '6px',
            border: `1px solid ${T.border}`,
            display: 'flex',
            flexDirection: 'column',
            gap: '4px'
          },
          children: [
            jsxs('div', {
              style: { display: 'flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap', fontSize: '11px' },
              children: [
                jsx('span', { style: { color: T.faint }, children: `#${p.seq}` }),
                jsx('strong', { children: p.sender }),
                ...targets.map(t =>
                  jsx(Badge, { style: { borderColor: T.border }, children: t }, `${p.seq}:to:${t}`)
                ),
                jsx(Badge, { style: postKindStyle(p.kind), children: p.kind }),
                jsx('span', {
                  style: { marginLeft: 'auto', color: T.faint },
                  children: formatPostTime(p.ts)
                })
              ]
            }),
            jsx('div', {
              style: { fontSize: '12px', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' },
              children: p.body
            }),
            hasRefs
              ? jsxs('div', {
                  style: { display: 'flex', flexDirection: 'column', gap: '3px', fontSize: '10px' },
                  children: [
                    refs.diff_stat
                      ? jsx('pre', {
                          style: {
                            margin: 0,
                            padding: '4px 6px',
                            borderRadius: '4px',
                            background: 'transparent',
                            border: `1px solid ${T.border}`,
                            color: T.text2,
                            fontFamily: 'inherit',
                            whiteSpace: 'pre-wrap'
                          },
                          children: refs.diff_stat
                        })
                      : null,
                    files.length
                      ? jsx('span', {
                          style: { color: T.muted },
                          children: `files: ${files.join(', ')}`
                        })
                      : null,
                    refs.test_cmd
                      ? jsx('span', {
                          style: { color: T.muted },
                          children: `test: ${refs.test_cmd}`
                        })
                      : null
                  ]
                })
              : null
          ]
        },
        `swarm-post-${p.seq}`
      )
    )
  })
  if (dividerAt === ordered.length) rows.push(dividerRow())

  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '8px' },
    children: [
      jsxs('div', {
        style: { display: 'flex', gap: '6px', alignItems: 'center', flexWrap: 'wrap' },
        children: [
          jsx('span', { style: { fontSize: '11px', color: T.text2 }, children: 'Filter' }),
          jsxs('select', {
            'data-swarm-filter-member': 'true',
            value: filterMember,
            onChange: e => setFilterMember(e.target.value),
            style: {
              background: 'transparent',
              color: T.text2,
              border: `1px solid ${T.border}`,
              borderRadius: '6px',
              padding: '3px 6px',
              fontSize: '11px'
            },
            children: [
              jsx('option', { value: '', children: 'All members' }, 'all-members'),
              ...memberNames.map(name => jsx('option', { value: name, children: name }, `member-${name}`))
            ]
          }),
          jsxs('select', {
            'data-swarm-filter-kind': 'true',
            value: filterKind,
            onChange: e => setFilterKind(e.target.value),
            style: {
              background: 'transparent',
              color: T.text2,
              border: `1px solid ${T.border}`,
              borderRadius: '6px',
              padding: '3px 6px',
              fontSize: '11px'
            },
            children: [
              jsx('option', { value: '', children: 'All kinds' }, 'all-kinds'),
              ...kinds.map(kind => jsx('option', { value: kind, children: kind }, `kind-${kind}`))
            ]
          }),
          jsx('button', {
            type: 'button',
            'data-board-sort-toggle': 'true',
            'data-board-sort': sortNewestFirst ? 'newest' : 'oldest',
            title: 'Toggle message order',
            'aria-label': 'Toggle message order',
            onClick: () => setSortNewestFirst(v => !v),
            style: {
              appearance: 'none',
              cursor: 'pointer',
              background: 'transparent',
              color: T.text2,
              border: `1px solid ${T.border}`,
              borderRadius: '6px',
              padding: '3px 6px',
              fontSize: '11px',
              lineHeight: '16px',
              whiteSpace: 'nowrap'
            },
            children: sortNewestFirst ? 'Newest ↓' : 'Oldest ↑'
          }),
          jsx('span', {
            style: { marginLeft: 'auto', fontSize: '10px', color: T.faint },
            children: `${visible.length}/${posts.length} posts`
          })
        ]
      }),
      jsxs('div', {
        style: {
          padding: '8px 10px',
          borderRadius: '6px',
          border: `1px solid ${T.border}`,
          display: 'flex',
          flexDirection: 'column',
          gap: '6px'
        },
        children: [
          jsx('span', {
            style: { fontSize: '11px', fontWeight: 600, color: T.text2 },
            children: 'Public post as @user'
          }),
          jsxs('div', {
            style: { display: 'flex', gap: '6px' },
            children: [
              jsx(Input, {
                'data-swarm-compose-to': 'true',
                value: composeTo,
                onChange: e => setComposeTo(e.target.value),
                placeholder: '@mentions, e.g. @alice @verifier',
                style: { flex: 1, minWidth: 0 }
              }),
              jsx(Button, {
                size: 'sm',
                disabled: sending,
                onClick: onSend,
                children: sending ? 'Sending…' : 'Send'
              })
            ]
          }),
          jsx('textarea', {
            'data-swarm-compose-body': 'true',
            value: composeBody,
            onChange: e => setComposeBody(e.target.value),
            placeholder: 'Message the swarm (mentions wake members)…',
            rows: 2,
            style: {
              width: '100%',
              resize: 'vertical',
              background: 'transparent',
              color: T.text2,
              border: `1px solid ${T.border}`,
              borderRadius: '6px',
              padding: '6px 8px',
              fontFamily: 'inherit',
              fontSize: '12px'
            }
          })
        ]
      }),
      rows.length
        ? jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: '6px' }, children: rows })
        : jsx(EmptyState, {
            title: filterKind || filterMember ? 'No posts match this filter' : 'No board posts yet',
            description: 'Workers and the coordinator post briefs, diffs, verdicts and updates here.'
          })
    ]
  })
}

const ROLE_ORDER = { coordinator: 0, worker: 1, verifier: 2, monitor: 3, external: 4 }
const ROLE_LABELS = { coordinator: 'Coordinator', worker: 'Worker', verifier: 'Verifier', monitor: 'Monitor', external: 'User' }

function roleColor(role) {
  if (role === 'coordinator') return T.accent
  if (role === 'verifier') return T.success
  if (role === 'monitor') return T.warning
  if (role === 'external') return T.muted
  return T.info
}

/** Canonical member handle: '@' + body, legacy trailing punctuation ('@verifier.', '@alice,') dropped. */
function normalizeHandle(raw) {
  let val = String(raw == null ? '' : raw).trim()
  if (!val) return ''
  val = val.replace(/[.,;:!?)\]}>'"`]+$/, '').replace(/^[(<[{'"`]+/, '')
  if (!val) return ''
  if (!val.startsWith('@')) val = `@${val}`
  return val.length > 1 ? val : ''
}

function inferRole(handle) {
  const body = handle.replace(/^@/, '').toLowerCase()
  if (body === 'coordinator') return 'coordinator'
  if (body === 'verifier') return 'verifier'
  if (body === 'monitor') return 'monitor'
  if (body === 'user' || body === 'human' || body === 'all' || body === 'everyone') return 'external'
  return 'worker'
}

function postLabel(n) {
  const count = Number(n) || 0
  return count === 1 ? '1 post' : `${count} posts`
}

function sortMembers(members) {
  return [...(members || [])].sort((a, b) => {
    const ra = ROLE_ORDER[a.role] ?? 9
    const rb = ROLE_ORDER[b.role] ?? 9
    return ra - rb || String(a.name).localeCompare(String(b.name))
  })
}

function SwarmMembersView({ swarmId, members, fullPage = false }) {
  const [steers, setSteers] = useState({})
  const [busyName, setBusyName] = useState('')

  async function onSteer(member) {
    const message = String(steers[member.name] || '').trim()
    if (!message) {
      host.notify({ kind: 'error', message: `Flex Delegation: write a private steer for ${member.name} first` })
      return
    }
    setBusyName(member.name)
    const res = await mutate(() =>
      api(`/swarms/${encodeURIComponent(swarmId)}/members/${encodeURIComponent(member.name)}/steer`, {
        method: 'POST',
        body: { message }
      })
    )
    setBusyName('')
    if (res) {
      setSteers(prev => ({ ...prev, [member.name]: '' }))
      host.notify({
        kind: res.delivered ? 'success' : 'error',
        message: res.delivered
          ? `Private steer delivered to ${member.name} (off-board)`
          : `Private steer not delivered to ${member.name} (${res.mode || 'unavailable'})`
      })
    }
  }

  if (!members.length) {
    return jsx(EmptyState, {
      title: 'No members yet',
      description: 'Add workers, a @verifier, or a monitor to this swarm.'
    })
  }

  return jsx('div', {
    'data-swarm-members-grid': fullPage ? 'grid' : 'stack',
    style: listLayout(fullPage),
    children: sortMembers(members).map(member =>
      jsxs(
        'div',
        {
          'data-swarm-member': member.name,
          style: {
            padding: '10px 12px',
            borderRadius: '8px',
            border: `1px solid ${T.border}`,
            borderLeft: `3px solid ${roleColor(member.role)}`,
            background: T.surface,
            display: 'flex',
            flexDirection: 'column',
            gap: '7px',
            minWidth: 0
          },
          children: [
            jsxs('div', {
              style: { display: 'flex', alignItems: 'center', gap: '6px', flexWrap: 'wrap' },
              children: [
                jsx('span', {
                  style: {
                    width: '8px',
                    height: '8px',
                    borderRadius: '50%',
                    flexShrink: 0,
                    background: memberStatusColor(member.status)
                  }
                }),
                jsx('strong', { style: { fontSize: '12.5px', fontFamily: MONO, color: T.fg }, children: member.name }),
                jsx(Badge, { style: { color: roleColor(member.role) }, children: member.role }),
                jsx(Badge, {
                  style: { color: memberStatusColor(member.status), borderColor: T.border },
                  children: member.status
                }),
                member.cost_tier
                  ? jsx(Badge, { style: costBadgeStyle(member.cost_tier), children: `cost: ${member.cost_tier}` })
                  : null,
                member.worktree_path
                  ? jsx(Badge, { style: { color: T.warning }, children: 'worktree' })
                  : jsx(Badge, { children: 'shared' }),
                Number(member.fix_rounds) > 0 ? jsx(Badge, { children: `fix rounds: ${member.fix_rounds}` }) : null
              ]
            }),
            jsxs('div', {
              style: { fontSize: '11px', color: T.text2, display: 'flex', flexDirection: 'column', gap: '2px', minWidth: 0 },
              children: [
                jsx('span', { children: `route: ${member.target || 'parent'}` }),
                jsx('span', {
                  style: { overflowWrap: 'anywhere' },
                  children: `owns: ${(member.owns || []).join(', ') || 'none (read-only)'}`
                }),
                member.branch ? jsx('span', { style: { overflowWrap: 'anywhere' }, children: `branch: ${member.branch}` }) : null,
                member.worktree_path
                  ? jsx('span', {
                      style: { color: T.muted, fontFamily: MONO, fontSize: '10.5px', overflowWrap: 'anywhere' },
                      children: member.worktree_path
                    })
                  : null
              ]
            }),
            jsxs('div', {
              style: { display: 'flex', gap: '6px', alignItems: 'center', marginTop: 'auto' },
              children: [
                jsx(Input, {
                  'data-swarm-steer-input': member.name,
                  value: steers[member.name] || '',
                  onChange: e => setSteers(prev => ({ ...prev, [member.name]: e.target.value })),
                  placeholder: `Private steer (off-board) to ${member.name}…`,
                  style: { flex: 1, minWidth: 0 }
                }),
                jsx(Button, {
                  size: 'sm',
                  variant: 'ghost',
                  disabled: busyName === member.name || member.status === 'retired',
                  onClick: () => onSteer(member),
                  children: busyName === member.name ? 'Sending…' : 'Steer'
                })
              ]
            })
          ]
        },
        member.name
      )
    )
  })
}

// ------------------------------------------------------------------ swarm graph (force-directed)

const NODE_GAP = 18
const ALPHA_MIN = 0.004
const GRAPH_PHYS = { repulsion: 14000, spring: 0.045, gravity: 0.014, damping: 0.62, decay: 0.968, maxSpeed: 26 }
const GRAPH_PREFS_KEY = 'flex-delegation.graph-prefs.v1'
const GRAPH_EDGE_LABEL_MODES = ['hover', 'compact', 'all', 'off']
const GRAPH_EDGE_LABEL_LABELS = { hover: 'Hover', compact: 'Compact', all: 'All', off: 'Off' }
const GRAPH_TOGGLE_ROWS = [
  ['showModel', 'Model alias'],
  ['showSubtitle', 'Subtitles'],
  ['showMonitor', '@monitor'],
  ['showIdle', 'Idle members'],
  ['showStatusDot', 'Status dots'],
  ['showActivePulse', 'Active pulse'],
  ['showArrows', 'Arrows']
]
const GRAPH_FORCE_ROWS = [
  ['center', 'Gravity', 0.2, 2.5, 0.05],
  ['repel', 'Repulsion', 0.2, 2.5, 0.05],
  ['linkForce', 'Link force', 0.2, 2.5, 0.05],
  ['linkDistance', 'Link distance', 60, 260, 5]
]

function defaultGraphPrefs() {
  return {
    forces: { center: 1, repel: 1, linkForce: 1, linkDistance: 120 },
    edgeLabels: 'hover',
    toggles: {
      showModel: true,
      showSubtitle: true,
      showMonitor: true,
      showIdle: true,
      showStatusDot: true,
      showActivePulse: true,
      showArrows: true
    }
  }
}

function clampGraphNumber(value, fallback, min, max) {
  const n = Number(value)
  if (!Number.isFinite(n)) return fallback
  return Math.min(max, Math.max(min, n))
}

/** Merge stored/user prefs over the defaults, clamping forces and validating the edge mode. */
function normalizeGraphPrefs(raw) {
  const def = defaultGraphPrefs()
  if (!raw || typeof raw !== 'object') return def
  const forces = raw.forces && typeof raw.forces === 'object' ? raw.forces : {}
  const toggles = raw.toggles && typeof raw.toggles === 'object' ? raw.toggles : {}
  return {
    forces: {
      center: clampGraphNumber(forces.center, def.forces.center, 0.2, 2.5),
      repel: clampGraphNumber(forces.repel, def.forces.repel, 0.2, 2.5),
      linkForce: clampGraphNumber(forces.linkForce, def.forces.linkForce, 0.2, 2.5),
      linkDistance: clampGraphNumber(forces.linkDistance, def.forces.linkDistance, 60, 260)
    },
    edgeLabels: GRAPH_EDGE_LABEL_MODES.includes(raw.edgeLabels) ? raw.edgeLabels : def.edgeLabels,
    toggles: Object.fromEntries(
      Object.keys(def.toggles).map(key => [key, typeof toggles[key] === 'boolean' ? toggles[key] : def.toggles[key]])
    )
  }
}

/** Read graph preferences; localStorage is absent during SSR and may throw in private mode. */
function readGraphPrefs() {
  try {
    if (typeof localStorage === 'undefined' || !localStorage) return defaultGraphPrefs()
    const raw = localStorage.getItem(GRAPH_PREFS_KEY)
    return raw ? normalizeGraphPrefs(JSON.parse(raw)) : defaultGraphPrefs()
  } catch (_) {
    return defaultGraphPrefs()
  }
}

function saveGraphPrefs(prefs) {
  try {
    if (typeof localStorage === 'undefined' || !localStorage) return
    localStorage.setItem(GRAPH_PREFS_KEY, JSON.stringify(prefs))
  } catch (_) {
    // Persistence is advisory: a locked-down renderer still gets live controls.
  }
}

// Short, recognizable model names for the graph cards. The plugin's own presets and the
// catalog models that show up most often get hand-tuned labels; anything else falls back
// to a cleaned-up model id (role suffixes and provider prefixes stripped).
const MODEL_LABEL_MAX = 18
const MODEL_WORD_LABELS = {
  deepseek: 'DeepSeek',
  glm: 'GLM',
  gpt: 'GPT',
  gemini: 'Gemini',
  claude: 'Claude',
  opus: 'Opus',
  sonnet: 'Sonnet',
  haiku: 'Haiku',
  inkling: 'Inkling',
  muse: 'Muse',
  nemotron: 'Nemotron',
  llama: 'Llama',
  qwen: 'Qwen',
  mistral: 'Mistral',
  kimi: 'Kimi',
  grok: 'Grok',
  granite: 'Granite',
  gemma: 'Gemma',
  phi: 'Phi'
}
const MODEL_NOISE_WORDS = new Set([
  'worker',
  'reviewer',
  'coder',
  'agent',
  'flash',
  'chat',
  'latest',
  'preview',
  'model',
  'models',
  'custom',
  'custom',
  'ai',
  'provider',
  'default',
  'thinkingmachines',
  'thinking',
  'machines',
  'meta',
  'zai',
  'org',
  'small',
  'tiny',
  'mini'
])
const KNOWN_MODEL_LABELS = {
  'gemini-4-neon': 'Neon',
  'gemini-4-argon': 'Argon',
  'deepseek-v4.1-flash': 'DeepSeek V4.1',
  'deepseek-flash': 'DeepSeek Flash',
  'deepseek-v4.1-flash': 'DeepSeek V4.1',
  'glm-5-3': 'GLM-5.3',
  'glm-5.3': 'GLM-5.3',
  'inkling-2-small': 'Inkling-2',
  'inkling-2': 'Inkling-2',
  'muse-spark-open-816b-a42b-nvfp4': 'Muse Spark',
  'granite-guardian-4-1-8b': 'Granite 8B',
  'claude-opus-5-5': 'Opus 5.5',
  'claude-sonnet-5-5': 'Sonnet 5.5',
  'gpt-6.2-sol': 'GPT-6.2 Sol',
  'gpt-6-2-sol': 'GPT-6.2 Sol'
}
const KNOWN_TARGET_LABELS = {
  'deepseek-v4.1-flash-worker': 'DeepSeek V4.1',
  'deepseek-v4.1-flash': 'DeepSeek V4.1',
  'glm-5.3-worker': 'GLM-5.3',
  'inkling-2-small-worker': 'Inkling-2',
  'muse-mcp-worker': 'Muse Spark',
  'free-coder': 'GLM-5.3',
  'free-reviewer': 'Inkling-2',
  'free-orchestrator': 'DeepSeek V4.1',
  'neon-deep': 'Neon',
  'sol-reviewer': 'GPT-6.2 Sol',
  'nemotron-worker': 'Nemotron 120B',
  'guardian-check': 'Granite 8B'
}

/** "DeepSeek-Flash" → "DeepSeek Flash", "glm-5-3" → "GLM 5.3"-ish family label. */
function prettyModelLabel(raw) {
  const base = String(raw || '').split('/').filter(Boolean).pop() || ''
  const tokens = base.replace(/[_.]/g, '-').split('-').filter(Boolean)
  const words = []
  tokens.forEach(tok => {
    const low = tok.toLowerCase()
    if (MODEL_NOISE_WORDS.has(low)) return
    if (MODEL_WORD_LABELS[low]) {
      words.push(MODEL_WORD_LABELS[low])
      return
    }
    if (/^v\d/i.test(tok)) {
      words.push(tok.toUpperCase())
      return
    }
    if (/^\d+(?:\.\d+)?[a-z]?$/i.test(tok)) {
      words.push(tok.toUpperCase())
      return
    }
    words.push(tok.charAt(0).toUpperCase() + tok.slice(1).toLowerCase())
  })
  if (!words.length) return ''
  let out = words[0]
  let i = 1
  if (i < words.length && /^V\d/i.test(words[i])) {
    out += ` ${words[i]}`
    i++
  } else if (i < words.length && /^\d/.test(words[i])) {
    let version = words[i]
    i++
    while (i < words.length && /^\d+$/.test(words[i])) {
      version += `.${words[i]}`
      i++
    }
    out += `-${version}`
  }
  for (; i < words.length; i++) out += ` ${words[i]}`
  return out
}

function trimModelLabel(value) {
  const s = String(value || '').trim()
  if (s.length <= MODEL_LABEL_MAX) return s
  const cut = s.slice(0, MODEL_LABEL_MAX)
  const space = cut.lastIndexOf(' ')
  return (space >= 10 ? cut.slice(0, space) : cut).trim()
}

function modelLabelFor(raw) {
  const value = String(raw || '').trim()
  if (!value) return ''
  const base = (value.includes('/') ? value.split('/').filter(Boolean).pop() : value).trim()
  if (!base) return ''
  const key = base.toLowerCase().replace(/[_.]/g, '-')
  if (KNOWN_MODEL_LABELS[key]) return KNOWN_MODEL_LABELS[key]
  return prettyModelLabel(base)
}

/** Resolve a member's model into a crisp graph-card alias (<=18 chars, '' for parent-run roles). */
function resolveMemberModelLabel(member, state) {
  const m = member || {}
  const role = String(m.role || '').trim().toLowerCase()
  const target = String(m.target || '').trim()
  const prefixMatch = /^(route|alias|profile):/i.exec(target)
  const targetName = prefixMatch ? target.slice(prefixMatch[0].length).trim() : target
  const explicitTarget = Boolean(targetName) && targetName.toLowerCase() !== 'parent'
  const serverLabel = String(m.model_label || '').trim()
  const meaningfulServerLabel = Boolean(serverLabel) && !(serverLabel.toLowerCase() === 'parent' && !explicitTarget)
  // Parent-run coordinator/monitor cards stay clean unless someone targeted them explicitly.
  if (!explicitTarget && (role === 'monitor' || role === 'coordinator')) return ''
  const source = explicitTarget
    ? targetName
    : meaningfulServerLabel
      ? serverLabel.replace(/^(route|alias|profile):/i, '').trim()
      : ''
  if (!source) return ''
  const routes = (state && state.routes) || {}
  const aliases = (state && state.model_aliases) || {}
  const profiles = (state && state.profiles) || {}
  const hasOwn = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key)
  const prefix = prefixMatch ? prefixMatch[1].toLowerCase() : ''
  // Bare-name resolution mirrors the broker: route -> profile -> model alias -> direct model.
  const routeEntry = prefix && prefix !== 'route' ? null : hasOwn(routes, source) ? routes[source] : null
  if (routeEntry) {
    if (String(routeEntry.kind || '') === 'profile') {
      const profileName = String(routeEntry.profile || source).trim()
      return trimModelLabel(prettyModelLabel(profileName) || profileName)
    }
    return trimModelLabel(modelLabelFor(routeEntry.model) || prettyModelLabel(source) || source)
  }
  const profileEntry = prefix && prefix !== 'profile' ? null : hasOwn(profiles, source) ? profiles[source] : null
  if (profileEntry) return trimModelLabel(prettyModelLabel(source) || source)
  const aliasEntry = prefix && prefix !== 'alias' ? null : hasOwn(aliases, source) ? aliases[source] : null
  if (aliasEntry) return trimModelLabel(modelLabelFor(aliasEntry.model) || prettyModelLabel(source) || source)
  if (source.includes('/')) return trimModelLabel(modelLabelFor(source) || source)
  const resolved = modelLabelFor(m.resolved_model)
  if (resolved) return trimModelLabel(resolved)
  const known = KNOWN_TARGET_LABELS[source.toLowerCase()]
  if (known) return known
  return trimModelLabel(prettyModelLabel(source) || source)
}

function nodeWidthFor(handle, subtitle = '', modelLabel = '') {
  const handleW = handle.length * 7.5
  const subW = subtitle.length * 6.0
  const modelW = modelLabel ? modelLabel.length * 6.2 + 16 : 0
  return Math.max(104, Math.ceil(12 + Math.max(handleW, subW, modelW) + 22))
}

function hashUnit(str) {
  let h = 2166136261
  const s = String(str)
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  return ((h >>> 0) % 10000) / 10000
}

/** Normalize backend graph + member registry into deduped, preference-filtered nodes/edges. */
function buildGraphModel(graph, members, options = {}) {
  const toggles = { ...defaultGraphPrefs().toggles, ...(options.toggles || {}) }
  const state = options.state || {}
  const memberByHandle = new Map()
  ;(members || []).forEach(m => {
    const h = normalizeHandle(m && m.name)
    if (h) memberByHandle.set(h, m)
  })
  const nodes = new Map()
  const ensure = handle => {
    if (!nodes.has(handle)) {
      const m = memberByHandle.get(handle)
      nodes.set(handle, {
        id: handle,
        posts: 0,
        role: (m && m.role) || inferRole(handle),
        status: (m && m.status) || ''
      })
    }
    return nodes.get(handle)
  }
  memberByHandle.forEach((_, h) => ensure(h))
  ;((graph && graph.nodes) || []).forEach(n => {
    const h = normalizeHandle(n && (n.id || n.label))
    if (!h) return
    ensure(h).posts += Number(n.posts) || 0
  })
  // Display filters: @monitor can be hidden with its edges; idle = waiting/no-status members
  // with zero posts. The coordinator and active members are never treated as idle.
  const hidden = id => {
    const node = nodes.get(id)
    if (!node) return false
    if (!toggles.showMonitor && (id === '@monitor' || node.role === 'monitor')) return true
    if (!toggles.showIdle && node.posts === 0 && node.role !== 'coordinator' && node.status !== 'active') return true
    return false
  }
  const edges = new Map()
  ;((graph && graph.edges) || []).forEach(e => {
    const s = normalizeHandle(e && e.source)
    const t = normalizeHandle(e && e.target)
    if (!s || !t || s === t) return
    ensure(s)
    ensure(t)
    if (hidden(s) || hidden(t)) return
    const key = `${s}->${t}`
    const cur = edges.get(key) || { id: key, source: s, target: t, count: 0, kinds: new Set() }
    cur.count += Number(e.count) || 0
    ;(e.kinds || []).forEach(k => cur.kinds.add(String(k)))
    edges.set(key, cur)
  })
  const nodeList = [...nodes.values()]
    .filter(n => !hidden(n.id))
    .sort((a, b) => (ROLE_ORDER[a.role] ?? 9) - (ROLE_ORDER[b.role] ?? 9) || a.id.localeCompare(b.id))
    .map(n => {
      const subtitle = `${ROLE_LABELS[n.role] || 'Member'} · ${postLabel(n.posts)}`
      const modelLabel = toggles.showModel ? resolveMemberModelLabel(memberByHandle.get(n.id), state) : ''
      const lines = 1 + (toggles.showSubtitle ? 1 : 0) + (modelLabel ? 1 : 0)
      const h = lines >= 3 ? 52 : lines === 2 ? 38 : 28
      return {
        ...n,
        subtitle,
        modelLabel,
        w: nodeWidthFor(n.id, toggles.showSubtitle ? subtitle : '', modelLabel),
        h
      }
    })
  const visible = new Set(nodeList.map(n => n.id))
  const edgeList = [...edges.values()]
    .filter(e => visible.has(e.source) && visible.has(e.target))
    .map(e => ({ ...e, kinds: [...e.kinds].sort() }))
    .sort((a, b) => a.id.localeCompare(b.id))
  return { nodes: nodeList, edges: edgeList }
}

function seedPosition(node, index, total) {
  const ring = Math.max(120, 46 * total)
  const angle = (2 * Math.PI * index) / Math.max(1, total) - Math.PI / 2 + hashUnit(node.id) * 0.4
  return { x: Math.cos(angle) * ring * 1.2, y: Math.sin(angle) * ring * 0.7 }
}

/** One physics tick: Coulomb repulsion, Hooke springs, gravity, damped velocity, then hard box separation.
 *  The Controls popover scales every force live through ``sim.forces`` (1.0 = stock physics). */
function physicsTick(sim, edges) {
  const list = [...sim.nodes.values()]
  const a = sim.alpha
  const P = GRAPH_PHYS
  const F = sim.forces || {}
  const repel = P.repulsion * (Number(F.repel) || 1)
  const spring = P.spring * (Number(F.linkForce) || 1)
  const gravity = P.gravity * (Number(F.center) || 1)
  const linkDistance = Number.isFinite(Number(F.linkDistance)) ? Number(F.linkDistance) : 120
  for (let i = 0; i < list.length; i++) {
    for (let j = i + 1; j < list.length; j++) {
      const n1 = list[i]
      const n2 = list[j]
      let dx = n2.x - n1.x
      let dy = n2.y - n1.y
      if (dx === 0 && dy === 0) {
        dx = (hashUnit(n1.id) - 0.5) * 2
        dy = (hashUnit(n2.id) - 0.5) * 2
      }
      const d2 = Math.max(dx * dx + dy * dy, 400)
      const d = Math.sqrt(d2)
      const f = (repel * a) / d2
      const fx = (dx / d) * f
      const fy = (dy / d) * f
      n1.vx -= fx
      n1.vy -= fy
      n2.vx += fx
      n2.vy += fy
    }
  }
  edges.forEach(e => {
    const s = sim.nodes.get(e.source)
    const t = sim.nodes.get(e.target)
    if (!s || !t) return
    const dx = t.x - s.x
    const dy = t.y - s.y
    const d = Math.max(1, Math.sqrt(dx * dx + dy * dy))
    const rest = (s.w + t.w) / 2 + linkDistance
    const f = spring * (d - rest) * a
    const fx = (dx / d) * f
    const fy = (dy / d) * f
    s.vx += fx
    s.vy += fy
    t.vx -= fx
    t.vy -= fy
  })
  list.forEach(n => {
    if (n.fixed) {
      n.vx = 0
      n.vy = 0
      return
    }
    n.vx = (n.vx - n.x * gravity * a) * P.damping
    n.vy = (n.vy - n.y * gravity * 1.6 * a) * P.damping
    const sp = Math.sqrt(n.vx * n.vx + n.vy * n.vy)
    if (sp > P.maxSpeed) {
      n.vx = (n.vx / sp) * P.maxSpeed
      n.vy = (n.vy / sp) * P.maxSpeed
    }
    n.x += n.vx
    n.y += n.vy
  })
  separateBoxes(list, 4)
  sim.alpha = Math.max(sim.dragging ? 0.08 : 0, a * P.decay)
}

/** Rectangular overlap resolution: push overlapping cards apart along the axis of least penetration. */
function separateBoxes(list, iterations) {
  for (let it = 0; it < iterations; it++) {
    let moved = false
    for (let i = 0; i < list.length; i++) {
      for (let j = i + 1; j < list.length; j++) {
        const n1 = list[i]
        const n2 = list[j]
        const dx = n2.x - n1.x
        const dy = n2.y - n1.y
        const ox = (n1.w + n2.w) / 2 + NODE_GAP - Math.abs(dx)
        const oy = (n1.h + n2.h) / 2 + NODE_GAP - Math.abs(dy)
        if (ox <= 0 || oy <= 0) continue
        moved = true
        const w1 = n1.fixed ? 0 : n2.fixed ? 1 : 0.5
        const w2 = n2.fixed ? 0 : n1.fixed ? 1 : 0.5
        if (ox < oy) {
          const sx = dx === 0 ? (n1.id < n2.id ? 1 : -1) : Math.sign(dx)
          n1.x -= sx * ox * w1
          n2.x += sx * ox * w2
        } else {
          const sy = dy === 0 ? (n1.id < n2.id ? 1 : -1) : Math.sign(dy)
          n1.y -= sy * oy * w1
          n2.y += sy * oy * w2
        }
      }
    }
    if (!moved) return
  }
}

function graphBounds(sim) {
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  sim.nodes.forEach(n => {
    minX = Math.min(minX, n.x - n.w / 2)
    maxX = Math.max(maxX, n.x + n.w / 2)
    minY = Math.min(minY, n.y - n.h / 2)
    maxY = Math.max(maxY, n.y + n.h / 2)
  })
  if (!Number.isFinite(minX)) return { minX: -100, minY: -60, maxX: 100, maxY: 60 }
  return { minX, minY, maxX, maxY }
}

function fitView(sim, size) {
  const b = graphBounds(sim)
  const pad = 56
  const bw = Math.max(1, b.maxX - b.minX + pad * 2)
  const bh = Math.max(1, b.maxY - b.minY + pad * 2)
  const k = Math.max(0.35, Math.min(1.4, size.w / bw, size.h / bh))
  const cx = (b.minX + b.maxX) / 2
  const cy = (b.minY + b.maxY) / 2
  return { k, tx: size.w / 2 - k * cx, ty: size.h / 2 - k * cy }
}

function qPoint(p0, p1, p2, t) {
  const u = 1 - t
  return { x: u * u * p0.x + 2 * u * t * p1.x + t * t * p2.x, y: u * u * p0.y + 2 * u * t * p1.y + t * t * p2.y }
}

function qTangent(p0, p1, p2, t) {
  const x = 2 * (1 - t) * (p1.x - p0.x) + 2 * t * (p2.x - p1.x)
  const y = 2 * (1 - t) * (p1.y - p0.y) + 2 * t * (p2.y - p1.y)
  const d = Math.sqrt(x * x + y * y) || 1
  return { x: x / d, y: y / d }
}

/** Blossom B(t0, t1): control point of the quadratic sub-curve between t0 and t1. */
function qSubControl(p0, p1, p2, t0, t1) {
  const a = (1 - t0) * (1 - t1)
  const b = (1 - t0) * t1 + t0 * (1 - t1)
  const c = t0 * t1
  return { x: a * p0.x + b * p1.x + c * p2.x, y: a * p0.y + b * p1.y + c * p2.y }
}

function insideBox(pt, n, pad) {
  return Math.abs(pt.x - n.x) <= n.w / 2 + pad && Math.abs(pt.y - n.y) <= n.h / 2 + pad
}

/** Parameter where the curve crosses a card boundary (binary search), from inside → outside. */
function boundaryT(p0, p1, p2, node, fromEnd) {
  let lo = fromEnd ? 0.5 : 0
  let hi = fromEnd ? 1 : 0.5
  for (let i = 0; i < 22; i++) {
    const mid = (lo + hi) / 2
    const inside = insideBox(qPoint(p0, p1, p2, mid), node, 3)
    if (fromEnd) {
      if (inside) hi = mid
      else lo = mid
    } else if (inside) lo = mid
    else hi = mid
  }
  return fromEnd ? lo : hi
}

function edgeLabelText(e) {
  return `${e.count}× ${e.kinds.join(', ')}`
}

/** Geometry for every edge: trimmed curve, arrowhead at the target card edge, and a pill label. */
function layoutEdges(sim, edges) {
  const pairs = new Set(edges.map(e => e.id))
  const out = []
  edges.forEach(e => {
    const s = sim.nodes.get(e.source)
    const t = sim.nodes.get(e.target)
    if (!s || !t) return
    const dx = t.x - s.x
    const dy = t.y - s.y
    const d = Math.max(1, Math.sqrt(dx * dx + dy * dy))
    const nx = -dy / d
    const ny = dx / d
    const bow = pairs.has(`${e.target}->${e.source}`) ? 34 : 16
    const p0 = { x: s.x, y: s.y }
    const p2 = { x: t.x, y: t.y }
    const p1 = { x: (s.x + t.x) / 2 + nx * bow * 2, y: (s.y + t.y) / 2 + ny * bow * 2 }
    const t0 = boundaryT(p0, p1, p2, s, false)
    const tTip = boundaryT(p0, p1, p2, t, true)
    const tip = qPoint(p0, p1, p2, tTip)
    const dir = qTangent(p0, p1, p2, tTip)
    const arrowLen = 9
    const approxLen = Math.max(1, d)
    const tBase = Math.max(t0 + 0.01, tTip - arrowLen / approxLen)
    const start = qPoint(p0, p1, p2, t0)
    const end = qPoint(p0, p1, p2, tBase)
    const ctrl = qSubControl(p0, p1, p2, t0, tBase)
    const base = { x: tip.x - dir.x * arrowLen, y: tip.y - dir.y * arrowLen }
    const arrow = `M${tip.x.toFixed(1)},${tip.y.toFixed(1)} L${(base.x + dir.y * 4.5).toFixed(1)},${(base.y - dir.x * 4.5).toFixed(1)} L${(
      base.x - dir.y * 4.5
    ).toFixed(1)},${(base.y + dir.x * 4.5).toFixed(1)} Z`
    const text = edgeLabelText(e)
    out.push({
      edge: e,
      d: `M${start.x.toFixed(1)},${start.y.toFixed(1)} Q${ctrl.x.toFixed(1)},${ctrl.y.toFixed(1)} ${end.x.toFixed(1)},${end.y.toFixed(1)}`,
      arrow,
      curve: { p0, p1, p2, t0, t1: tTip },
      label: { text, w: Math.ceil(text.length * 5.7 + 14), h: 17, x: 0, y: 0 }
    })
  })
  // Pill labels sit ON their own curve (the opaque pill hides the line behind it, so nothing strikes
  // through the text). Collisions with other pills or cards slide the pill ALONG its curve, never
  // off it, so every label stays unambiguously attached to its edge.
  const nodes = [...sim.nodes.values()]
  const placed = []
  const hits = (L, x, y) =>
    placed.some(o => Math.abs(o.x - x) < (o.w + L.w) / 2 + 4 && Math.abs(o.y - y) < (o.h + L.h) / 2 + 3) ||
    nodes.some(n => Math.abs(n.x - x) < (n.w + L.w) / 2 + 4 && Math.abs(n.y - y) < (n.h + L.h) / 2 + 4)
  const fracs = [0.5, 0.42, 0.58, 0.34, 0.66, 0.27, 0.73, 0.2, 0.8]
  out.forEach(g => {
    const { p0, p1, p2, t0, t1 } = g.curve
    const L = g.label
    let best = null
    for (const f of fracs) {
      const pt = qPoint(p0, p1, p2, t0 + (t1 - t0) * f)
      if (!best) best = pt
      if (!hits(L, pt.x, pt.y)) {
        best = pt
        break
      }
    }
    L.x = best.x
    L.y = best.y
    placed.push(L)
  })
  return out
}

function graphSignature(model) {
  return `${model.nodes.map(n => `${n.id}:${n.posts}:${n.status}:${n.w}:${n.h}:${n.modelLabel}`).join('|')}#${model.edges
    .map(e => `${e.id}:${e.count}`)
    .join('|')}`
}

function hasRaf() {
  return typeof requestAnimationFrame === 'function' && typeof cancelAnimationFrame === 'function'
}

function SwarmGraphView({ graph, members, fullPage = false, onSelectMember, pluginState }) {
  const [prefs, setPrefs] = useState(readGraphPrefs)
  const [controlsOpen, setControlsOpen] = useState(false)
  const [hoveredEdge, setHoveredEdge] = useState('')
  const model = useMemo(
    () => buildGraphModel(graph, members, { toggles: prefs.toggles, state: pluginState }),
    [graph, members, pluginState, prefs.toggles]
  )
  const sig = graphSignature(model)
  const hasNodes = model.nodes.length > 0
  const wrapRef = useRef(null)
  const svgRef = useRef(null)
  const simRef = useRef(null)
  const [, setFrame] = useState(0)
  const [hover, setHover] = useState('')
  const [size, setSize] = useState({ w: fullPage ? 960 : 520, h: fullPage ? 560 : 400 })
  if (!simRef.current) {
    simRef.current = {
      nodes: new Map(),
      alpha: 1,
      raf: 0,
      view: { k: 1, tx: size.w / 2, ty: size.h / 2 },
      userView: false,
      dragging: null,
      panning: null,
      sig: '',
      size,
      forces: prefs.forces
    }
  }
  const sim = simRef.current
  sim.size = size
  sim.edges = model.edges
  sim.forces = prefs.forces
  const redraw = () => setFrame(f => (f + 1) % 1000000)

  function updatePrefs(patch) {
    setPrefs(prev => {
      const merged = normalizeGraphPrefs({
        ...prev,
        ...patch,
        forces: { ...prev.forces, ...(patch.forces || {}) },
        toggles: { ...prev.toggles, ...(patch.toggles || {}) }
      })
      saveGraphPrefs(merged)
      return merged
    })
  }

  function setForce(key, value) {
    updatePrefs({ forces: { [key]: value } })
    kick(0.55)
  }

  function resetForces() {
    updatePrefs({ forces: defaultGraphPrefs().forces })
    kick(0.55)
  }

  function syncModel(reset) {
    const total = model.nodes.length
    const keep = new Set()
    model.nodes.forEach((n, i) => {
      keep.add(n.id)
      const cur = sim.nodes.get(n.id)
      if (cur && !reset) {
        cur.w = n.w
        cur.h = n.h
        return
      }
      // New node: spawn beside an already-placed neighbour so it glides in instead of jumping.
      const neighbour = model.edges
        .filter(e => e.source === n.id || e.target === n.id)
        .map(e => sim.nodes.get(e.source === n.id ? e.target : e.source))
        .find(Boolean)
      const seed =
        neighbour && !reset
          ? { x: neighbour.x + (hashUnit(n.id) - 0.5) * 120, y: neighbour.y + 60 + hashUnit(`${n.id}y`) * 40 }
          : seedPosition(n, i, total)
      sim.nodes.set(n.id, { id: n.id, x: seed.x, y: seed.y, vx: 0, vy: 0, w: n.w, h: n.h, fixed: false })
    })
    ;[...sim.nodes.keys()].forEach(id => {
      if (!keep.has(id)) sim.nodes.delete(id)
    })
  }

  function settleSync(ticks) {
    for (let i = 0; i < ticks && sim.alpha > ALPHA_MIN; i++) physicsTick(sim, sim.edges)
    separateBoxes([...sim.nodes.values()], 12)
    if (!sim.userView) sim.view = fitView(sim, sim.size)
  }

  function frame() {
    sim.raf = 0
    physicsTick(sim, sim.edges)
    physicsTick(sim, sim.edges)
    if (!sim.userView && !sim.dragging) {
      const target = fitView(sim, sim.size)
      const v = sim.view
      sim.view = { k: v.k + (target.k - v.k) * 0.12, tx: v.tx + (target.tx - v.tx) * 0.12, ty: v.ty + (target.ty - v.ty) * 0.12 }
    }
    redraw()
    // Auto-stop once settled: zero CPU until a drag, new posts, or re-layout re-heats it.
    if (sim.alpha > ALPHA_MIN || sim.dragging) sim.raf = requestAnimationFrame(frame)
    else separateBoxes([...sim.nodes.values()], 12)
  }

  function kick(alpha) {
    sim.alpha = Math.max(sim.alpha, alpha)
    if (hasRaf()) {
      if (!sim.raf) sim.raf = requestAnimationFrame(frame)
    } else {
      settleSync(400)
      redraw()
    }
  }

  // Model changes: first mount settles synchronously (no layout jank on open); later updates re-heat.
  if (sim.sig !== sig) {
    const first = sim.sig === ''
    sim.sig = sig
    syncModel(false)
    if (first) {
      sim.alpha = 1
      settleSync(420)
    }
  }
  const prevSig = useRef(sig)
  useEffect(() => {
    if (prevSig.current !== sig) {
      prevSig.current = sig
      kick(0.45)
    }
  }, [sig])

  useEffect(() => {
    const el = wrapRef.current
    if (!el || typeof ResizeObserver !== 'function') return undefined
    const ro = new ResizeObserver(entries => {
      const rect = entries[0] && entries[0].contentRect
      if (!rect || rect.width < 10) return
      const w = Math.max(320, Math.round(rect.width))
      setSize(prev => (Math.abs(prev.w - w) < 2 ? prev : { ...prev, w }))
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [hasNodes])

  useEffect(() => {
    if (!sim.userView) {
      sim.view = fitView(sim, size)
      redraw()
    }
  }, [size.w, size.h])

  useEffect(() => {
    const el = svgRef.current
    if (!el || typeof el.addEventListener !== 'function') return undefined
    const onWheel = ev => {
      ev.preventDefault()
      const pt = toSvg(ev.clientX, ev.clientY)
      zoomAt(Math.exp(-ev.deltaY * 0.0015), pt)
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [hasNodes])

  useEffect(
    () => () => {
      if (sim.raf && hasRaf()) cancelAnimationFrame(sim.raf)
      sim.raf = 0
    },
    []
  )

  function toSvg(clientX, clientY) {
    const el = svgRef.current
    const rect = el && typeof el.getBoundingClientRect === 'function' ? el.getBoundingClientRect() : null
    if (!rect || !rect.width) return { x: sim.size.w / 2, y: sim.size.h / 2 }
    return { x: ((clientX - rect.left) * sim.size.w) / rect.width, y: ((clientY - rect.top) * sim.size.h) / rect.height }
  }

  function toWorld(pt) {
    const v = sim.view
    return { x: (pt.x - v.tx) / v.k, y: (pt.y - v.ty) / v.k }
  }

  function zoomAt(factor, pt) {
    const v = sim.view
    const k = Math.max(0.25, Math.min(3, v.k * factor))
    const at = pt || { x: sim.size.w / 2, y: sim.size.h / 2 }
    const wx = (at.x - v.tx) / v.k
    const wy = (at.y - v.ty) / v.k
    sim.view = { k, tx: at.x - wx * k, ty: at.y - wy * k }
    sim.userView = true
    redraw()
  }

  function onFit() {
    sim.userView = false
    sim.view = fitView(sim, sim.size)
    redraw()
  }

  function onRelayout() {
    sim.userView = false
    syncModel(true)
    sim.alpha = 1
    kick(1)
  }

  function capture(e) {
    const el = svgRef.current
    if (el && typeof el.setPointerCapture === 'function' && e.pointerId != null) {
      try {
        el.setPointerCapture(e.pointerId)
      } catch (_) {}
    }
  }

  function onNodePointerDown(e, id) {
    if (e.button != null && e.button !== 0) return
    e.stopPropagation()
    const n = sim.nodes.get(id)
    if (!n) return
    const w = toWorld(toSvg(e.clientX, e.clientY))
    sim.dragging = { id, dx: n.x - w.x, dy: n.y - w.y, sx: e.clientX, sy: e.clientY, moved: false }
    n.fixed = true
    capture(e)
  }

  function onBgPointerDown(e) {
    if (e.button != null && e.button !== 0) return
    sim.panning = { sx: e.clientX, sy: e.clientY, tx: sim.view.tx, ty: sim.view.ty }
    capture(e)
  }

  function onPointerMove(e) {
    const drag = sim.dragging
    if (drag) {
      if (!drag.moved && Math.hypot(e.clientX - drag.sx, e.clientY - drag.sy) < 4) return
      drag.moved = true
      const n = sim.nodes.get(drag.id)
      if (!n) return
      const w = toWorld(toSvg(e.clientX, e.clientY))
      n.x = w.x + drag.dx
      n.y = w.y + drag.dy
      sim.userView = true
      kick(0.3)
      if (!hasRaf()) redraw()
      return
    }
    const pan = sim.panning
    if (pan) {
      const a = toSvg(pan.sx, pan.sy)
      const b = toSvg(e.clientX, e.clientY)
      sim.view = { ...sim.view, tx: pan.tx + (b.x - a.x), ty: pan.ty + (b.y - a.y) }
      sim.userView = true
      redraw()
    }
  }

  function onPointerUp() {
    const drag = sim.dragging
    sim.panning = null
    if (!drag) return
    sim.dragging = null
    const n = sim.nodes.get(drag.id)
    if (n) n.fixed = false
    if (drag.moved) kick(0.2)
    else if (typeof onSelectMember === 'function') onSelectMember(drag.id)
  }

  if (!model.nodes.length) {
    return jsx(EmptyState, {
      title: 'No mentions yet',
      description: 'Directed @mention edges appear here as members post.'
    })
  }

  const v = sim.view
  const edgeGeo = layoutEdges(sim, model.edges)
  const neighbours = new Set()
  if (hover) {
    neighbours.add(hover)
    model.edges.forEach(e => {
      if (e.source === hover) neighbours.add(e.target)
      if (e.target === hover) neighbours.add(e.source)
    })
  }
  const toolbarBtn = (label, title, action, onClick) =>
    jsx(
      'button',
      {
        type: 'button',
        title,
        'aria-label': title,
        'data-graph-action': action,
        'data-graph-controls-toggle': action === 'controls' ? 'true' : undefined,
        'aria-expanded': action === 'controls' ? (controlsOpen ? 'true' : 'false') : undefined,
        onClick,
        style: {
          appearance: 'none',
          minWidth: '26px',
          height: '24px',
          padding: '0 8px',
          borderRadius: '6px',
          border: `1px solid ${action === 'controls' && controlsOpen ? T.accent : T.border}`,
          background: T.card,
          color: T.text2,
          fontSize: '11.5px',
          fontWeight: 600,
          cursor: 'pointer'
        },
        children: label
      },
      action
    )

  const legend = ['coordinator', 'worker', 'verifier', 'monitor'].map(role =>
    jsxs(
      'span',
      {
        'data-graph-legend': role,
        style: { display: 'inline-flex', alignItems: 'center', gap: '5px', fontSize: '11px', color: T.text2 },
        children: [
          jsx('span', { style: { width: '10px', height: '10px', borderRadius: '3px', background: roleColor(role) } }),
          ROLE_LABELS[role]
        ]
      },
      role
    )
  )

  function renderControlsPanel() {
    if (!controlsOpen) return null
    const sectionTitle = text =>
      jsx('span', {
        style: { fontSize: '9.5px', fontWeight: 750, letterSpacing: '0.08em', textTransform: 'uppercase', color: T.muted },
        children: text
      })
    const modeLabel = mode => GRAPH_EDGE_LABEL_LABELS[mode] || mode
    return jsxs('div', {
      'data-graph-controls-panel': 'true',
      style: {
        position: 'absolute',
        top: '8px',
        right: '8px',
        zIndex: 4,
        width: '238px',
        maxHeight: 'calc(100% - 16px)',
        overflowY: 'auto',
        boxSizing: 'border-box',
        padding: '10px',
        borderRadius: '10px',
        border: `1px solid ${T.borderStrong}`,
        background: T.card,
        boxShadow: `0 10px 28px ${mix(T.fg, 16)}`,
        display: 'flex',
        flexDirection: 'column',
        gap: '8px'
      },
      children: [
        jsxs('div', {
          style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '6px' },
          children: [
            jsx('strong', { style: { fontSize: '11.5px', color: T.fg }, children: 'Graph controls' }),
            jsx('button', {
              type: 'button',
              'data-graph-controls-close': 'true',
              'aria-label': 'Close graph controls',
              onClick: () => setControlsOpen(false),
              style: {
                appearance: 'none',
                border: 'none',
                background: 'transparent',
                color: T.muted,
                cursor: 'pointer',
                fontSize: '13px',
                lineHeight: '16px',
                padding: '0 2px'
              },
              children: '×'
            })
          ]
        }),
        jsxs('div', {
          style: { display: 'flex', flexDirection: 'column', gap: '4px' },
          children: [
            sectionTitle('Edge labels'),
            jsx('div', {
              role: 'group',
              'aria-label': 'Edge label mode',
              'data-graph-edge-modes': 'true',
              style: {
                display: 'flex',
                gap: '2px',
                padding: '2px',
                borderRadius: '7px',
                border: `1px solid ${T.border}`,
                background: T.surface
              },
              children: GRAPH_EDGE_LABEL_MODES.map(mode => {
                const active = prefs.edgeLabels === mode
                return jsx(
                  'button',
                  {
                    type: 'button',
                    'data-graph-edge-mode': mode,
                    'aria-pressed': active ? 'true' : 'false',
                    onClick: () => updatePrefs({ edgeLabels: mode }),
                    style: {
                      appearance: 'none',
                      flex: 1,
                      border: 'none',
                      borderRadius: '5px',
                      padding: '2px 0',
                      cursor: 'pointer',
                      fontSize: '10.5px',
                      fontWeight: active ? 650 : 500,
                      color: active ? T.fg : T.muted,
                      background: active ? mix(T.accent, 16) : 'transparent'
                    },
                    children: modeLabel(mode)
                  },
                  mode
                )
              })
            })
          ]
        }),
        jsxs('div', {
          style: { display: 'flex', flexDirection: 'column', gap: '3px' },
          children: [sectionTitle('Display')].concat(
            GRAPH_TOGGLE_ROWS.map(([key, label]) =>
              jsxs(
                'label',
                {
                  'data-graph-toggle-row': key,
                  style: {
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: '8px',
                    cursor: 'pointer',
                    fontSize: '11px',
                    color: T.text2
                  },
                  children: [
                    jsx('span', { children: label }),
                    jsx('input', {
                      type: 'checkbox',
                      'data-graph-toggle': key,
                      checked: Boolean(prefs.toggles[key]),
                      onChange: e => updatePrefs({ toggles: { [key]: Boolean(e.target.checked) } }),
                      style: { accentColor: T.accent, margin: 0, cursor: 'pointer' }
                    })
                  ]
                },
                key
              )
            )
          )
        }),
        jsxs('div', {
          style: { display: 'flex', flexDirection: 'column', gap: '4px' },
          children: [sectionTitle('Forces')].concat(
            GRAPH_FORCE_ROWS.map(([key, label, min, max, step]) =>
              jsxs(
                'label',
                {
                  'data-graph-force-row': key,
                  style: { display: 'flex', flexDirection: 'column', gap: '1px', fontSize: '11px', color: T.text2 },
                  children: [
                    jsxs('span', {
                      style: { display: 'flex', justifyContent: 'space-between', gap: '6px' },
                      children: [
                        jsx('span', { children: label }),
                        jsx('span', {
                          'data-graph-force-value': key,
                          style: { color: T.muted, fontFamily: MONO, fontSize: '10px' },
                          children: String(prefs.forces[key])
                        })
                      ]
                    }),
                    jsx('input', {
                      type: 'range',
                      'data-graph-force': key,
                      min,
                      max,
                      step,
                      value: prefs.forces[key],
                      onChange: e => setForce(key, Number(e.target.value)),
                      style: { width: '100%', margin: 0, accentColor: T.accent, cursor: 'pointer' }
                    })
                  ]
                },
                key
              )
            ),
            jsx('button', {
              type: 'button',
              'data-graph-force-reset': 'true',
              onClick: resetForces,
              style: {
                appearance: 'none',
                marginTop: '2px',
                padding: '3px 8px',
                borderRadius: '6px',
                border: `1px solid ${T.borderStrong}`,
                background: 'transparent',
                color: T.text2,
                fontSize: '11px',
                fontWeight: 600,
                cursor: 'pointer'
              },
              children: 'Reset forces'
            })
          )
        })
      ]
    })
  }

  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '8px' },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: '10px', flexWrap: 'wrap' },
        children: [
          jsx('div', { style: { display: 'flex', gap: '12px', flexWrap: 'wrap', alignItems: 'center' }, children: legend }),
          jsxs('div', {
            'data-graph-toolbar': 'true',
            style: { marginLeft: 'auto', display: 'flex', gap: '4px' },
            children: [
              toolbarBtn('+', 'Zoom in', 'zoom-in', () => zoomAt(1.2)),
              toolbarBtn('−', 'Zoom out', 'zoom-out', () => zoomAt(1 / 1.2)),
              toolbarBtn('Fit', 'Fit graph to view', 'fit', onFit),
              toolbarBtn('Re-layout', 'Re-run the force layout', 'relayout', onRelayout),
              toolbarBtn('Controls', 'Graph display and force controls', 'controls', () => setControlsOpen(open => !open))
            ]
          })
        ]
      }),
      jsxs('div', {
        ref: wrapRef,
        style: {
          position: 'relative',
          width: '100%',
          height: `${size.h}px`,
          borderRadius: '10px',
          border: `1px solid ${T.border}`,
          background: `radial-gradient(circle at 1px 1px, ${mix(T.fg, 9)} 1px, transparent 0) 0 0 / 22px 22px, ${T.surface}`,
          overflow: 'hidden'
        },
        children: [
          jsx('svg', {
          ref: svgRef,
          'data-swarm-graph': 'true',
          viewBox: `0 0 ${size.w} ${size.h}`,
          width: '100%',
          height: '100%',
          role: 'img',
          'aria-label': 'Swarm mention graph',
          onPointerDown: onBgPointerDown,
          onPointerMove,
          onPointerUp,
          onPointerCancel: onPointerUp,
          style: { display: 'block', touchAction: 'none', cursor: sim.panning ? 'grabbing' : 'grab', userSelect: 'none' },
          children: jsxs('g', {
            children: [
              jsx('style', {
                children: `
                  @keyframes flex-swarm-rim-flow {
                    from { stroke-dashoffset: 100; }
                    to { stroke-dashoffset: 0; }
                  }
                  @keyframes flex-swarm-beacon-pulse {
                    0% { transform: scale(1); opacity: 0.78; }
                    100% { transform: scale(2.5); opacity: 0; }
                  }
                  .flex-swarm-active-rim {
                    animation: flex-swarm-rim-flow 2.4s linear infinite;
                    pointer-events: none;
                  }
                  .flex-swarm-active-pulse {
                    transform-box: fill-box;
                    transform-origin: center;
                    animation: flex-swarm-beacon-pulse 1.8s ease-out infinite;
                    pointer-events: none;
                  }
                  @media (prefers-reduced-motion: reduce) {
                    .flex-swarm-active-rim,
                    .flex-swarm-active-pulse {
                      animation: none;
                    }
                    .flex-swarm-active-pulse {
                      opacity: 0.4;
                      transform: scale(1.6);
                    }
                  }
                `
              }),
              jsxs('g', {
                'data-graph-viewport': 'true',
                transform: `translate(${v.tx.toFixed(2)} ${v.ty.toFixed(2)}) scale(${v.k.toFixed(4)})`,
                children: [
              jsx('g', {
                children: edgeGeo.map(g => {
                  const nodeLit = Boolean(hover) && (g.edge.source === hover || g.edge.target === hover)
                  const edgeHover = hoveredEdge === g.edge.id
                  const lit = nodeLit || edgeHover
                  const dim = Boolean(hover) && !nodeLit
                  const color = lit ? T.accent : mix(T.fg, 42)
                  return jsxs(
                    'g',
                    {
                      'data-graph-edge': g.edge.id,
                      style: { opacity: dim ? 0.18 : 1, transition: 'opacity 120ms' },
                      onPointerEnter: () => setHoveredEdge(g.edge.id),
                      onPointerLeave: () => setHoveredEdge(h => (h === g.edge.id ? '' : h)),
                      children: [
                        // Invisible fat stroke so edge pills can be revealed by pointing at the line.
                        jsx('path', {
                          d: g.d,
                          fill: 'none',
                          style: { stroke: 'transparent', strokeWidth: 14, pointerEvents: 'stroke' }
                        }),
                        jsx('path', {
                          d: g.d,
                          fill: 'none',
                          style: { stroke: color, strokeWidth: lit ? 2.2 : 1.5, strokeLinecap: 'round', pointerEvents: 'none' }
                        }),
                        prefs.toggles.showArrows
                          ? jsx('path', { d: g.arrow, style: { fill: color, stroke: 'none', pointerEvents: 'none' } })
                          : null,
                        jsx('title', {
                          children: `${g.edge.source} → ${g.edge.target} · ${g.edge.count} · ${g.edge.kinds.join(', ')}`
                        })
                      ]
                    },
                    g.edge.id
                  )
                })
              }),
              jsx('g', {
                children: edgeGeo.map(g => {
                  const mode = prefs.edgeLabels
                  if (mode === 'off') return null
                  const nodeHovered = Boolean(hover) && (g.edge.source === hover || g.edge.target === hover)
                  const edgeHovered = hoveredEdge === g.edge.id
                  const reveal = nodeHovered || edgeHovered
                  const full = edgeLabelText(g.edge)
                  let text = ''
                  if (mode === 'all') text = full
                  else if (mode === 'compact') text = reveal ? full : `${g.edge.count}×`
                  else if (reveal) text = full
                  if (!text) return null
                  const L = g.label
                  const w = Math.ceil(text.length * 5.7 + 14)
                  const dim = Boolean(hover) && !nodeHovered
                  return jsxs(
                    'g',
                    {
                      'data-graph-edge-label': g.edge.id,
                      'data-graph-edge-label-mode': mode,
                      transform: `translate(${L.x.toFixed(1)} ${L.y.toFixed(1)})`,
                      style: { opacity: dim ? 0.2 : 1, pointerEvents: 'none' },
                      children: [
                        jsx('rect', {
                          x: -w / 2,
                          y: -L.h / 2,
                          width: w,
                          height: L.h,
                          rx: L.h / 2,
                          style: { fill: T.card, stroke: reveal ? T.accent : T.border, strokeWidth: 1 }
                        }),
                        jsx('text', {
                          x: 0,
                          y: 3.5,
                          textAnchor: 'middle',
                          fontSize: '10',
                          style: { fill: reveal ? T.fg : T.text2, fontWeight: 550 },
                          children: text
                        })
                      ]
                    },
                    `label:${g.edge.id}`
                  )
                })
              }),
              jsx('g', {
                children: model.nodes.map((n, nodeIdx) => {
                  const p = sim.nodes.get(n.id)
                  if (!p) return null
                  const color = roleColor(n.role)
                  const dim = hover && !neighbours.has(n.id)
                  const isHover = hover === n.id
                  const isActive = n.status === 'active'
                  const x0 = -n.w / 2
                  const y0 = -n.h / 2
                  const threeLines = n.h >= 52
                  const twoLines = n.h >= 38
                  const handleY = threeLines ? -10 : twoLines ? -2.5 : 4
                  const subtitleY = threeLines ? 3 : 12
                  const modelY = threeLines ? 17 : 12
                  const delay = `-${((nodeIdx * 0.37) % 2.4).toFixed(2)}s`
                  return jsxs(
                    'g',
                    {
                      'data-graph-node': n.id,
                      'data-graph-role': n.role,
                      'data-graph-active': isActive ? 'true' : 'false',
                      transform: `translate(${p.x.toFixed(1)} ${p.y.toFixed(1)})`,
                      tabIndex: 0,
                      role: 'button',
                      'aria-label': `${n.id}, ${n.subtitle}${n.modelLabel ? `, ${n.modelLabel}` : ''}${
                        isActive ? ', running' : ''
                      }. Show on Board`,
                      onPointerDown: e => onNodePointerDown(e, n.id),
                      onPointerEnter: () => setHover(n.id),
                      onPointerLeave: () => setHover(h => (h === n.id ? '' : h)),
                      onKeyDown: e => {
                        if ((e.key === 'Enter' || e.key === ' ') && typeof onSelectMember === 'function') {
                          e.preventDefault()
                          onSelectMember(n.id)
                        }
                      },
                      style: { cursor: 'pointer', opacity: dim ? 0.35 : 1, transition: 'opacity 120ms' },
                      children: [
                        isActive
                          ? jsx('rect', {
                              x: x0 - 2,
                              y: y0 - 2,
                              width: n.w + 4,
                              height: n.h + 4,
                              rx: 11,
                              fill: 'none',
                              style: {
                                stroke: mix(color, 26),
                                strokeWidth: 3.5,
                                pointerEvents: 'none'
                              }
                            })
                          : null,
                        jsx('rect', {
                          x: x0,
                          y: y0,
                          width: n.w,
                          height: n.h,
                          rx: 9,
                          'data-node-width': String(n.w),
                          style: {
                            fill: isHover ? mix(color, 12, T.card) : T.card,
                            stroke: isHover ? color : mix(color, isActive ? 72 : 55, T.card),
                            strokeWidth: isHover ? 1.8 : 1.2
                          }
                        }),
                        isActive && prefs.toggles.showActivePulse
                          ? jsx('rect', {
                              className: 'flex-swarm-active-rim',
                              'data-graph-active-rim': n.id,
                              x: x0 - 1,
                              y: y0 - 1,
                              width: n.w + 2,
                              height: n.h + 2,
                              rx: 10,
                              fill: 'none',
                              pathLength: 100,
                              style: {
                                stroke: color,
                                strokeWidth: 2,
                                strokeDasharray: '28 72',
                                strokeLinecap: 'round',
                                animationDelay: delay
                              }
                            })
                          : null,
                        jsx('rect', { x: x0 + 3, y: y0 + 6, width: 3.5, height: n.h - 12, rx: 1.75, style: { fill: color } }),
                        jsx('text', {
                          x: x0 + 13,
                          y: handleY,
                          fontSize: '12',
                          style: { fill: T.fg, fontFamily: MONO, fontWeight: 650 },
                          children: n.id
                        }),
                        prefs.toggles.showSubtitle
                          ? jsx('text', {
                              x: x0 + 13,
                              y: subtitleY,
                              fontSize: '10',
                              'data-graph-node-sub': n.id,
                              style: { fill: T.muted },
                              children: n.subtitle
                            })
                          : null,
                        n.modelLabel
                          ? jsx('text', {
                              x: x0 + 13,
                              y: modelY,
                              fontSize: '9.5',
                              'data-graph-node-model': n.id,
                              style: { fill: T.info, fontWeight: 600, letterSpacing: '0.01em' },
                              children: n.modelLabel
                            })
                          : null,
                        isActive && prefs.toggles.showActivePulse
                          ? jsx('circle', {
                              className: 'flex-swarm-active-pulse',
                              'data-graph-active-pulse': n.id,
                              cx: n.w / 2 - 9,
                              cy: y0 + 9,
                              r: 3.5,
                              fill: 'none',
                              style: {
                                stroke: color,
                                strokeWidth: 1.8,
                                animationDelay: delay
                              }
                            })
                          : null,
                        prefs.toggles.showStatusDot && n.status
                          ? jsx('circle', {
                              cx: n.w / 2 - 9,
                              cy: y0 + 9,
                              r: 3.5,
                              style: { fill: memberStatusColor(n.status) }
                            })
                          : null,
                        jsx('title', {
                          children: `${n.id} · ${n.subtitle}${n.modelLabel ? ` · ${n.modelLabel}` : ''}${
                            n.status ? ` · ${n.status}` : ''
                          }`
                        })
                      ]
                    },
                    `node-${n.id}`
                  )
                })
              })
            ]
          })
            ]
          })
        }),
          renderControlsPanel()
        ]
      }),
      jsxs('div', {
        style: { display: 'flex', gap: '10px', flexWrap: 'wrap', fontSize: '11px', color: T.muted },
        children: [
          jsx('span', {
            children: `${model.nodes.length} members · ${model.edges.length} directed mention edge${model.edges.length === 1 ? '' : 's'}`
          }),
          jsx('span', {
            style: { marginLeft: 'auto' },
            children: 'Drag cards · drag background to pan · scroll to zoom · click a member to filter the Board'
          })
        ]
      })
    ]
  })
}

function preferredSwarmId(swarms, sessionIds) {
  const ids = (sessionIds || []).filter(Boolean)
  const mine = ids.length ? swarms.filter(s => ids.includes(s.parent_session_id)) : []
  const live = mine.find(s => !TERMINAL_SWARM_STATUSES.includes(s.status))
  return (live || mine[mine.length - 1] || swarms[0] || {}).swarm_id || ''
}

function SwarmsTab({ data, fullPage = false }) {
  const swarms = (data && data.swarms) || []
  const focus = useValue($panelFocus)
  const focusedSid = host.state && host.state.focusedSessionId ? useValue(host.state.focusedSessionId) : ''
  const surface = fullPage ? 'page' : 'panel'
  const [selectedId, setSelectedId] = useState(() => (focus.target === surface && focus.swarmId) || '')
  const [subTab, setSubTab] = useState('board')
  const [boardMember, setBoardMember] = useState('')
  const [gcPreview, setGcPreview] = useState(null)
  const [gcBusy, setGcBusy] = useState(false)
  const [busyAction, setBusyAction] = useState('')

  useEffect(() => {
    if (focus.nonce && focus.swarmId && focus.target === surface) {
      setSelectedId(focus.swarmId)
      setSubTab('board')
      setBoardMember('')
    }
  }, [focus.nonce])

  const knownIds = swarms.map(s => s.swarm_id)
  const activeId = knownIds.includes(selectedId) ? selectedId : preferredSwarmId(swarms, [focusedSid])
  const summary = swarms.find(s => s.swarm_id === activeId) || null

  const detailQuery = useQuery({
    queryKey: [ID, 'swarm', activeId],
    queryFn: () => api(`/swarms/${encodeURIComponent(activeId)}`),
    enabled: Boolean(activeId),
    refetchInterval: 5000
  })
  const feed = useSwarmFeed(activeId)

  const detail = (detailQuery && detailQuery.data) || null
  const swarm = (detail && detail.swarm) || null
  const members = (detail && detail.members) || []
  const status = (swarm && swarm.status) || (summary && summary.status) || ''
  const workspaceMode = (swarm && swarm.workspace_mode) || (summary && summary.workspace_mode) || 'shared'
  const needsResume = status === 'paused' || members.some(m => m.status === 'interrupted')

  async function onLifecycle(action) {
    setBusyAction(action)
    const res = await mutate(
      () =>
        api(`/swarms/${encodeURIComponent(activeId)}/${action}`, {
          method: 'POST',
          body: action === 'stop' ? { reason: 'stopped from Desktop' } : {}
        }),
      action === 'integrate' ? null : `Swarm ${action} requested`
    )
    setBusyAction('')
    if (res && action === 'integrate') notifyIntegration(res)
    if (res) setGcPreview(null)
  }

  async function onGcPreview() {
    setGcBusy(true)
    const res = await mutate(() => api('/swarms/gc', { method: 'POST', body: { apply: false } }))
    setGcBusy(false)
    if (res) setGcPreview(res)
  }

  async function onGcApply() {
    setGcBusy(true)
    const res = await mutate(() => api('/swarms/gc', { method: 'POST', body: { apply: true, force: false } }))
    setGcBusy(false)
    if (res) {
      host.notify({
        kind: 'success',
        message: `Reclaimed ${formatBytes(res.reclaimed_bytes)} from ${(res.removed || []).length} stale worktrees`
      })
      setGcPreview(null)
    }
  }

  function onGraphSelect(handle) {
    setBoardMember(handle)
    setSubTab('board')
  }

  if (!swarms.length) {
    return jsx(EmptyState, {
      title: 'No swarms yet',
      description: 'Create a Flex Swarm in chat (/swarm) to see its board, members and mention graph here.'
    })
  }

  const actionBtn = (action, label, extra = {}) =>
    jsx(Button, {
      size: 'sm',
      variant: extra.highlight ? undefined : 'ghost',
      'data-swarm-action': action,
      ...(extra.attrs || {}),
      style: extra.highlight ? { color: T.success, borderColor: T.success } : undefined,
      disabled: extra.disabled != null ? extra.disabled : busyAction === action,
      onClick: extra.onClick || (() => onLifecycle(action)),
      children: label
    })

  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '12px' },
    children: [
      jsxs('div', {
        style: {
          display: 'flex',
          flexDirection: 'column',
          gap: '8px',
          padding: '10px 12px',
          borderRadius: '10px',
          border: `1px solid ${T.border}`,
          borderLeft: `3px solid ${T.accent}`,
          background: T.surface
        },
        children: [
          jsxs('div', {
            style: { display: 'flex', gap: '6px', alignItems: 'center', flexWrap: 'wrap' },
            children: [
              jsx(Codicon, { name: 'organization' }),
              jsx('select', {
                'data-swarm-selector': 'true',
                value: activeId,
                onChange: e => {
                  setSelectedId(e.target.value)
                  setBoardMember('')
                  setGcPreview(null)
                },
                style: {
                  flex: 1,
                  minWidth: '180px',
                  background: T.card,
                  color: T.fg,
                  border: `1px solid ${T.borderStrong}`,
                  borderRadius: '6px',
                  padding: '5px 8px',
                  fontSize: '12px',
                  fontWeight: 600
                },
                children: swarms.map(s =>
                  jsx(
                    'option',
                    {
                      value: s.swarm_id,
                      children: `${s.name || s.swarm_id} · ${s.status} · ${s.member_count || 0} members · ${postLabel(s.post_count)}`
                    },
                    s.swarm_id
                  )
                )
              }),
              jsx(Badge, {
                'data-swarm-status': status || 'unknown',
                style: swarmBadgeStyle(status),
                children: status || 'unknown'
              }),
              jsxs('div', {
                style: { display: 'flex', gap: '4px', flexWrap: 'wrap', marginLeft: fullPage ? 'auto' : undefined },
                children: [
                  actionBtn('pause', 'Pause'),
                  actionBtn('resume', 'Resume', {
                    highlight: needsResume,
                    attrs: { 'data-swarm-highlight': needsResume ? 'true' : 'false' }
                  }),
                  actionBtn('stop', 'Stop'),
                  workspaceMode === 'worktree' ? actionBtn('integrate', 'Integrate') : null,
                  actionBtn('gc', 'Prune stale worktrees', { disabled: gcBusy, onClick: onGcPreview })
                ]
              })
            ]
          }),
          swarm
            ? jsxs('div', {
                style: { display: 'flex', gap: '6px 14px', flexWrap: 'wrap', fontSize: '11.5px', color: T.text2 },
                children: [
                  jsx('span', { style: { color: T.fg, fontWeight: 550 }, children: swarm.goal || '(no goal)' }),
                  jsx('span', { children: `workspace: ${swarm.workspace_mode || 'shared'}` }),
                  jsx('span', { style: { overflowWrap: 'anywhere' }, children: `repo: ${swarm.repo_path || '—'}` }),
                  jsx('span', { children: `posts: ${(detail && detail.post_count) || 0}` })
                ]
              })
            : null
        ]
      }),
      gcPreview
        ? jsxs('div', {
            style: {
              padding: '8px 10px',
              borderRadius: '8px',
              border: `1px solid ${T.border}`,
              display: 'flex',
              flexDirection: 'column',
              gap: '5px'
            },
            children: [
              jsxs('div', {
                style: { display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' },
                children: [
                  jsx('span', {
                    style: { fontSize: '12px', fontWeight: 600, color: T.text2 },
                    children: `${(gcPreview.candidates || []).length} candidate worktrees`
                  }),
                  jsx('span', {
                    style: { fontSize: '11px', color: T.text2 },
                    children: `${formatBytes(gcPreview.reclaimable_bytes)} reclaimable`
                  }),
                  jsx('span', {
                    style: { fontSize: '11px', color: T.muted },
                    children: `${(gcPreview.skipped || []).length} skipped`
                  }),
                  jsxs('div', {
                    style: { marginLeft: 'auto', display: 'flex', gap: '6px' },
                    children: [
                      jsx(Button, { size: 'sm', variant: 'ghost', onClick: () => setGcPreview(null), children: 'Cancel' }),
                      jsx(Button, {
                        size: 'sm',
                        'data-swarm-action': 'apply-gc',
                        disabled: gcBusy,
                        onClick: onGcApply,
                        children: 'Apply prune'
                      })
                    ]
                  })
                ]
              }),
              jsx('div', {
                style: { fontSize: '10.5px', color: T.muted },
                children: 'Dry run only: active, dirty and unmerged worktrees are never removed.'
              })
            ]
          })
        : null,
      jsx(TabBar, {
        compact: true,
        value: subTab,
        onChange: setSubTab,
        options: [
          { id: 'board', label: 'Board' },
          { id: 'members', label: 'Members' },
          { id: 'graph', label: 'Graph' }
        ]
      }),
      !detail && detailQuery && detailQuery.isLoading ? jsx('div', { style: { padding: '12px' }, children: jsx(GlyphSpinner, {}) }) : null,
      detail && subTab === 'board'
        ? jsx(SwarmBoardView, {
            swarmId: activeId,
            members,
            posts: feed.posts,
            seen: feed.seen,
            markSeen: feed.markSeen,
            memberFilter: boardMember,
            onMemberFilter: setBoardMember
          })
        : null,
      detail && subTab === 'members' ? jsx(SwarmMembersView, { swarmId: activeId, members, fullPage }) : null,
      detail && subTab === 'graph'
        ? jsx(SwarmGraphView, {
            graph: detail.graph,
            members,
            fullPage,
            onSelectMember: onGraphSelect,
            pluginState: data
          })
        : null
    ]
  })
}

function notifyIntegration(res) {
  const merged = (res.merged || res.integrated || []).length
  host.notify({
    kind: res.ok === false ? 'error' : 'success',
    message:
      res.ok === false
        ? `Swarm integration stopped: ${res.error || res.reason || 'conflict'}`
        : `Swarm integrated${merged ? ` (${merged} member branch${merged === 1 ? '' : 'es'})` : ''}`
  })
}

// ------------------------------------------------------------------ swarm dock bar (composer.top)

const TERMINAL_SWARM_STATUSES = ['done', 'stopped']

const useDockSession =
  typeof HermesSDK.useComposerSession === 'function'
    ? () => HermesSDK.useComposerSession() || { sessionId: null, storedSessionId: null }
    : () => {
        const sid = host.state && host.state.focusedSessionId ? useValue(host.state.focusedSessionId) : ''
        return { sessionId: sid || null, storedSessionId: null }
      }

function dockStatus(swarm, detail, members) {
  const status = String((swarm && swarm.status) || '')
  if ((detail && detail.needs_input) || (swarm && swarm.needs_input) || status === 'needs_input') return 'needs_input'
  if ((status === 'active' || status === 'verifying') && members.some(m => m.status === 'interrupted')) return 'interrupted'
  return status || 'unknown'
}

function dockStatusColor(status) {
  if (status === 'active') return T.success
  if (status === 'verifying' || status === 'paused') return T.warning
  if (status === 'needs_input') return T.accent
  if (status === 'interrupted' || status === 'stopped') return T.danger
  return T.muted
}

const DOCK_STATUS_LABEL = {
  active: 'Active',
  verifying: 'Verifying',
  paused: 'Paused',
  done: 'Done',
  stopped: 'Stopped',
  interrupted: 'Interrupted',
  needs_input: 'Needs input'
}

function SwarmDockBar() {
  const { sessionId, storedSessionId } = useDockSession()
  const dismissed = useValue($dockDismissed)
  const [busy, setBusy] = useState('')
  const ids = [sessionId, storedSessionId].filter(Boolean)

  const listQuery = useQuery({
    queryKey: [ID, 'swarms'],
    queryFn: () => api('/swarms'),
    enabled: ids.length > 0,
    refetchInterval: 10000
  })
  const swarms = (listQuery && listQuery.data && listQuery.data.swarms) || []
  const mine = ids.length ? swarms.filter(s => s && s.parent_session_id && ids.includes(s.parent_session_id)) : []
  const pick =
    [...mine].reverse().find(s => !TERMINAL_SWARM_STATUSES.includes(s.status) && !dismissed[s.swarm_id]) ||
    [...mine].reverse().find(s => !dismissed[s.swarm_id]) ||
    null
  const swarmId = pick ? pick.swarm_id : ''

  const detailQuery = useQuery({
    queryKey: [ID, 'swarm', swarmId],
    queryFn: () => api(`/swarms/${encodeURIComponent(swarmId)}`),
    enabled: Boolean(swarmId),
    refetchInterval: 5000
  })

  if (!pick) return null

  const detail = (detailQuery && detailQuery.data) || null
  const swarm = { ...pick, ...((detail && detail.swarm) || {}) }
  if (dismissed[swarm.swarm_id]) return null
  const members = sortMembers((detail && detail.members) || [])
  const status = dockStatus(swarm, detail, members)
  const statusColor = dockStatusColor(status)
  const postsBy = {}
  ;(((detail && detail.graph) || {}).nodes || []).forEach(n => {
    const h = normalizeHandle(n && n.id)
    if (h) postsBy[h] = (postsBy[h] || 0) + (Number(n.posts) || 0)
  })
  const totalPosts = (detail && detail.post_count) || pick.post_count || 0
  const terminal = TERMINAL_SWARM_STATUSES.includes(status)

  async function lifecycle(action) {
    setBusy(action)
    const res = await mutate(
      () => api(`/swarms/${encodeURIComponent(swarm.swarm_id)}/${action}`, { method: 'POST', body: {} }),
      action === 'integrate' ? null : `Swarm ${action} requested`
    )
    setBusy('')
    if (res && action === 'integrate') notifyIntegration(res)
  }

  let quick = null
  if (status === 'paused' || status === 'interrupted') {
    quick = jsx(SmallButton, {
      'data-dock-action': 'resume',
      title: 'Resume the swarm',
      disabled: busy === 'resume',
      onClick: () => lifecycle('resume'),
      children: [jsx(Codicon, { name: 'debug-continue' }, 'i'), 'Resume']
    })
  } else if (status === 'active' || status === 'verifying' || status === 'needs_input') {
    quick = jsx(SmallButton, {
      'data-dock-action': 'pause',
      title: 'Pause the swarm',
      disabled: busy === 'pause',
      onClick: () => lifecycle('pause'),
      children: [jsx(Codicon, { name: 'debug-pause' }, 'i'), 'Pause']
    })
  } else if (status === 'done' && swarm.workspace_mode === 'worktree') {
    quick = jsx(SmallButton, {
      'data-dock-action': 'integrate',
      title: 'Merge member worktree branches',
      disabled: busy === 'integrate',
      onClick: () => lifecycle('integrate'),
      children: [jsx(Codicon, { name: 'git-merge' }, 'i'), 'Integrate']
    })
  }

  return jsxs('section', {
    'aria-label': `Flex Swarm ${swarm.name || swarm.swarm_id}`,
    'data-swarm-dock': swarm.swarm_id,
    'data-swarm-dock-status': status,
    style: {
      display: 'flex',
      alignItems: 'center',
      gap: '8px',
      minWidth: 0,
      margin: '0 0 6px',
      padding: '5px 6px 5px 10px',
      borderRadius: '10px',
      border: `1px solid ${mix(T.accent, 32, T.border)}`,
      borderLeft: `3px solid ${T.accent}`,
      background: `linear-gradient(90deg, ${mix(T.accent, 10)} 0%, ${mix(T.accent, 3)} 60%, transparent 100%), ${T.card}`,
      fontSize: '11.5px',
      color: T.fg
    },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: '6px', flexShrink: 0, minWidth: 0, maxWidth: '40%' },
        children: [
          jsx('span', {
            style: { display: 'inline-flex', color: T.accent },
            children: jsx(Codicon, { name: 'organization' })
          }),
          jsx('span', {
            style: { fontSize: '9.5px', fontWeight: 750, letterSpacing: '0.09em', color: T.accent },
            children: 'SWARM'
          }),
          jsx('strong', {
            title: swarm.goal || swarm.name || swarm.swarm_id,
            style: { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', fontWeight: 650 },
            children: swarm.name || swarm.swarm_id
          }),
          jsxs('span', {
            'data-dock-status': status,
            style: {
              display: 'inline-flex',
              alignItems: 'center',
              gap: '4px',
              flexShrink: 0,
              padding: '0 7px',
              lineHeight: '17px',
              borderRadius: '999px',
              fontSize: '10.5px',
              fontWeight: 650,
              color: statusColor,
              background: mix(statusColor, 13),
              border: `1px solid ${mix(statusColor, 35)}`
            },
            children: [
              jsx('span', { style: { width: '6px', height: '6px', borderRadius: '50%', background: statusColor } }),
              DOCK_STATUS_LABEL[status] || status
            ]
          })
        ]
      }),
      jsx('div', {
        'data-dock-members': 'true',
        style: { display: 'flex', gap: '4px', flex: 1, minWidth: 0, overflowX: 'auto', scrollbarWidth: 'none' },
        children: members.length
          ? members.map(m => {
              const h = normalizeHandle(m.name)
              const n = postsBy[h] || 0
              return jsxs(
                'span',
                {
                  'data-dock-member': h,
                  title: `${h} · ${m.role} · ${m.status} · ${postLabel(n)}`,
                  style: {
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: '4px',
                    flexShrink: 0,
                    padding: '0 6px',
                    lineHeight: '18px',
                    borderRadius: '6px',
                    border: `1px solid ${T.border}`,
                    background: T.surface,
                    color: T.text2,
                    fontFamily: MONO,
                    fontSize: '10.5px'
                  },
                  children: [
                    jsx('span', {
                      style: { width: '6px', height: '6px', borderRadius: '50%', background: memberStatusColor(m.status) }
                    }),
                    h,
                    n > 0 ? jsx('span', { style: { color: T.muted, fontFamily: 'inherit' }, children: String(n) }) : null
                  ]
                },
                h
              )
            })
          : jsx('span', { style: { color: T.muted }, children: `${pick.member_count || 0} members · ${postLabel(totalPosts)}` })
      }),
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: '4px', flexShrink: 0 },
        children: [
          quick,
          jsx(SmallButton, {
            primary: true,
            'data-dock-action': 'open',
            title: 'Open Swarm in the side panel (Shift: full page)',
            onClick: e => openFromEvent(e, { tab: 'swarms', swarmId: swarm.swarm_id }),
            children: [jsx(Codicon, { name: 'layout-sidebar-right' }, 'i'), 'Open Swarm']
          }),
          terminal
            ? jsx(SmallButton, {
                'data-dock-action': 'dismiss',
                title: 'Dismiss this swarm bar',
                onClick: () => $dockDismissed.set({ ...$dockDismissed.get(), [swarm.swarm_id]: true }),
                children: '×'
              })
            : null
        ]
      })
    ]
  })
}

function FlexContent({ fullPage = false }) {
  const surface = fullPage ? 'page' : 'panel'
  const focus = useValue($panelFocus)
  const [tab, setTab] = useState(() => (focus.target === surface && focus.tab) || 'routes')
  const { data, isLoading, error } = useFlexState()

  useEffect(() => {
    if (focus.nonce && focus.tab && focus.target === surface) setTab(focus.tab)
  }, [focus.nonce])

  const outer = {
    width: '100%',
    height: '100%',
    overflowY: 'auto',
    overflowX: 'hidden',
    boxSizing: 'border-box'
  }

  if (isLoading && !data) {
    return jsx('div', { style: { ...outer, padding: '16px' }, children: jsx(GlyphSpinner, {}) })
  }
  if (error || !data) {
    return jsx(ErrorState, { title: 'Flex Delegation backend unavailable', description: errText(error) })
  }

  const tabs = [
    { id: 'routes', label: 'Routes' },
    { id: 'policies', label: 'Policies' },
    { id: 'waves', label: 'Waves' },
    { id: 'swarms', label: 'Swarms' },
    { id: 'runs', label: 'Runs' }
  ]

  return jsx('div', {
    'data-flex-viewport': fullPage ? 'page' : 'panel',
    style: outer,
    children: jsxs('div', {
      'data-flex-layout': fullPage ? 'full' : 'panel',
      style: {
        display: 'flex',
        flexDirection: 'column',
        gap: fullPage ? '16px' : '12px',
        padding: fullPage ? '22px clamp(16px, 3vw, 40px) 40px' : '12px 14px 24px',
        width: '100%',
        maxWidth: fullPage ? '1480px' : undefined,
        margin: '0 auto',
        boxSizing: 'border-box',
        minWidth: 0
      },
      children: [
        jsx(DialogHost, {}),
        jsxs('div', {
          'data-flex-header': 'true',
          style: { display: 'flex', alignItems: 'center', gap: '12px', width: '100%', minWidth: 0 },
          children: [
            fullPage
              ? jsxs('div', {
                  style: { minWidth: 0 },
                  children: [
                    jsx('h1', { style: { fontSize: '20px', fontWeight: 650, margin: 0, color: T.fg }, children: 'Flex Delegation' }),
                    jsx('div', {
                      style: { fontSize: '12.5px', color: T.muted, marginTop: '2px' },
                      children: 'Hybrid profile + model-route delegation, tool policies, Waves and Flex Swarm teams'
                    })
                  ]
                })
              : jsxs('div', {
                  style: { display: 'flex', alignItems: 'center', gap: '6px', minWidth: 0, color: T.text2, fontSize: '12px' },
                  children: [
                    jsx(Codicon, { name: 'git-branch' }),
                    jsx('span', {
                      style: { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' },
                      children: `backend: ${data.backend} · default: ${data.default_target || 'parent'}`
                    })
                  ]
                }),
            jsxs('div', {
              'data-flex-header-actions': 'true',
              style: { marginLeft: 'auto', display: 'flex', gap: '6px', flexShrink: 0 },
              children: [
                jsx(SmallButton, {
                  'data-flex-action': 'refresh',
                  title: 'Refresh',
                  onClick: invalidate,
                  children: [jsx(Codicon, { name: 'refresh' }, 'i'), 'Refresh']
                }),
                fullPage
                  ? jsx(SmallButton, {
                      'data-flex-action': 'side-panel',
                      title: 'Open as a side panel beside the chat',
                      onClick: () => openSidePanel({ tab }),
                      children: [jsx(Codicon, { name: 'layout-sidebar-right' }, 'i'), 'Side panel']
                    })
                  : jsx(SmallButton, {
                      'data-flex-action': 'full-page',
                      title: 'Open the full page',
                      onClick: () => {
                        setFocus({ tab }, 'page')
                        navigateFullPage()
                      },
                      children: [jsx(Codicon, { name: 'screen-full' }, 'i'), 'Full page']
                    })
              ]
            })
          ]
        }),
        jsx(TabBar, { value: tab, onChange: setTab, options: tabs }),
        tab === 'routes' ? jsx(RoutesTab, { data, fullPage }) : null,
        tab === 'policies' ? jsx(PoliciesTab, { data, fullPage }) : null,
        tab === 'waves' ? jsx(WavesTab, { data }) : null,
        tab === 'swarms' ? jsx(SwarmsTab, { data, fullPage }) : null,
        tab === 'runs' ? jsx(LedgerTab, { data }) : null
      ]
    })
  })
}

function StatusChip() {
  const { data } = useFlexState()
  const label = (data && data.default_target) || 'parent'
  const overrides = (data && data.session_override_count) || 0
  return jsxs(Fragment, {
    children: [
      jsx(DialogHost, {}),
      jsx(Tip, {
        label: `Flex Delegation (${data ? data.backend : '…'}) · default: ${label} · Shift+click: full page`,
        children: jsxs('button', {
          type: 'button',
          onClick: event => openFromEvent(event),
          style: {
            display: 'inline-flex',
            alignItems: 'center',
            gap: '5px',
            background: 'transparent',
            border: 'none',
            color: T.text2,
            cursor: 'pointer',
            fontSize: '11px',
            padding: '2px 6px'
          },
          children: [
            jsx(Codicon, { name: 'git-branch' }),
            jsx('span', { children: overrides > 0 ? `flex · ${label} (+${overrides})` : `flex · ${label}` })
          ]
        })
      })
    ]
  })
}

export default {
  id: ID,
  name: 'Flex Delegation',
  register(ctx) {
    CTX = ctx
    DIALOG_OWNER = null
    PANEL_CLOSE = null
    const disposers = []
    if (typeof ctx.socket === 'function') {
      try {
        const stop = ctx.socket('/events', () => invalidate())
        if (typeof stop === 'function') disposers.push(stop)
      } catch (_) {
        // Polling fallback keeps data fresh when socket is unavailable (e.g. OAuth remote).
      }
    }

    ctx.register({
      id: 'page',
      area: ROUTES_AREA,
      data: { path: ROUTE },
      render: () => jsx(FlexContent, { fullPage: true })
    })

    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      order: 48,
      data: { path: ROUTE, label: 'Delegation', codicon: 'git-branch' }
    })

    // Titlebar: click opens the right-side panel beside the chat; Shift+click opens the full page.
    ctx.register({
      id: 'title-tool',
      area: 'titleBar.tools.right',
      order: 60,
      data: {
        id: `${ID}-open`,
        label: 'Flex Delegation (Shift+click: full page)',
        icon: jsx(Codicon, { name: 'git-branch' }),
        onSelect: event => openFromEvent(event)
      }
    })

    // Above-composer Swarm Dock Bar: renders only in chats that own a swarm (parent_session_id).
    ctx.register({
      id: 'swarm-dock',
      area: COMPOSER_TOP_AREA,
      order: 40,
      render: () => jsx(SwarmDockBar, {})
    })

    // Intentionally NO static `area: 'panes'` contribution: Hermes Desktop's pane-shell treats
    // closing a single static plugin pane as `setPluginEnabled(id, false)`, which would hide the
    // sidebar icon. The side panel goes through `host.openWorkspace`, whose own pane closer keeps
    // the plugin enabled when the panel is closed.

    ctx.register({
      id: 'chip',
      area: STATUSBAR_AREAS.right,
      order: 60,
      render: () => jsx(StatusChip, {})
    })

    ctx.register({
      id: 'cmd-open',
      area: PALETTE_AREA,
      data: {
        label: 'Flex Delegation: Open page',
        run: () => navigateFullPage()
      }
    })

    ctx.register({
      id: 'cmd-open-panel',
      area: PALETTE_AREA,
      data: {
        label: 'Flex Delegation: Open side panel',
        run: () => openSidePanel()
      }
    })

    ctx.register({
      id: 'cmd-open-swarms',
      area: PALETTE_AREA,
      data: {
        label: 'Flex Delegation: Open Swarms panel',
        run: () => openSidePanel({ tab: 'swarms' })
      }
    })

    ctx.register({
      id: 'cmd-add-route',
      area: PALETTE_AREA,
      data: {
        label: 'Flex Delegation: Add route…',
        run: () => $routeDialogOpen.set(true)
      }
    })

    ctx.register({
      id: 'cmd-add-policy',
      area: PALETTE_AREA,
      data: {
        label: 'Flex Delegation: Add tool policy…',
        run: () => $policyDialogOpen.set(true)
      }
    })

    ctx.register({
      id: 'cmd-import-advanced',
      area: PALETTE_AREA,
      data: {
        label: 'Flex Delegation: Import routes from advanced-delegation',
        run: () => mutate(() => api('/import-advanced', { method: 'POST' }), 'Imported advanced-delegation config')
      }
    })

    if (typeof ctx.onDispose === 'function') {
      ctx.onDispose(() => {
        if (typeof PANEL_CLOSE === 'function') {
          try {
            PANEL_CLOSE()
          } catch (_) {}
        }
        PANEL_CLOSE = null
        disposers.forEach(fn => {
          try {
            fn()
          } catch (_) {}
        })
      })
    }
  }
}
