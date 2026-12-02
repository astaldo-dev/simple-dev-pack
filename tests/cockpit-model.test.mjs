// The model of the agents graph (script#model of apps/cockpit/index.html): node --test tests/*.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import vm from 'node:vm'

const html = readFileSync(new URL('../apps/cockpit/index.html', import.meta.url), 'utf8')
const source = html.match(/<script id="model">([\s\S]*?)<\/script>/)[1]
const model = vm.createContext({})
vm.runInContext(`${source}\nthis.api = { sessionGraph, sessionLayout, formatTokens }`, model)
const { sessionGraph: graphOf, sessionLayout, formatTokens } = model.api
// Values of the vm context have its prototypes: through JSON they compare as plain values here.
const plain = (value) => JSON.parse(JSON.stringify(value))
const sessionGraph = (...args) => { const graph = graphOf(...args); return { ...graph, blocks: plain(graph.blocks) } }
const measure = (text) => text.length * 7

const session = (id, state, agents = [], more = {}) => ({ id, terminal: `t-${id}`, terminal_name: id, state, waiting: null, cwd: `/w/${id}`, tokens: 1000, agents, ...more })

test('a running session shows its running agents, the ended ones as +N finished', () => {
  const graph = sessionGraph([session('a', 'working', [
    { id: 's1', kind: 'subagent', label: 'find', parent: 'a', state: 'running', tokens: 10 },
    { id: 's2', kind: 'subagent', label: 'old', parent: 'a', state: 'ended', tokens: 5 },
    { id: 'c1', kind: 'subagent', label: 'child', parent: 's1', state: 'running', tokens: 1 },
    { id: 'run:r', kind: 'workflow', label: 'review', parent: 'a', state: 'running' },
    { id: 'w1', kind: 'subagent', label: 'reviewer', parent: 'run:r', state: 'ended', tokens: 2 },
    { id: 'run:o', kind: 'workflow', label: 'done', parent: 'a', state: 'done' },
  ])])
  const [block] = graph.blocks
  assert.equal(block.folded, false)
  assert.equal(block.running, 2)
  assert.equal(block.finished, 2)
  assert.deepEqual(block.nodes.map((n) => [n.kind, n.shape, n.label]), [
    ['session', 'session', 'a'], ['subagent', 'subagent', 'find'], ['subagent', 'detail', 'child'],
    ['workflow', 'workflow', 'review'], ['subagent', 'arc', 'reviewer'], ['group', 'group', '+2 finished'],
  ])
  assert.equal(graph.live, true)
  assert.equal(graph.totals.output, 1018)
})

test('an ended session is only its node', () => {
  const graph = sessionGraph([session('a', 'ended', [{ id: 's1', kind: 'subagent', label: 'x', parent: 'a', state: 'ended' }]), session('b', 'idle')])
  assert.deepEqual(graph.blocks.map((b) => [b.folded, b.nodes.map((n) => n.kind)]), [[true, ['session']], [false, ['session']]])
})

test('a session waiting for a permission says so with a flag', () => {
  const [block] = sessionGraph([session('a', 'waiting', [], { waiting: 'permission prompt' })]).blocks
  assert.equal(block.flag, true)
  assert.equal(block.nodes[0].stateLabel, '⚑ waiting: permission prompt')
})

test('the layout stacks the blocks and wraps the agents at the width', () => {
  const agents = Array.from({ length: 6 }, (_, i) => ({ id: `s${i}`, kind: 'subagent', label: `agent ${i}`, parent: 'a', state: 'running', tokens: 1 }))
  const graph = sessionGraph([session('a', 'working', agents), session('b', 'ended')])
  const wide = sessionLayout(graph, measure, 5000)
  const narrow = sessionLayout(graph, measure, 400)
  const rows = (layout) => new Set(agents.map((a) => layout.nodes.get(`a:a:${a.id}`).y)).size
  assert.equal(rows(wide), 1)
  assert.ok(rows(narrow) > 1)
  assert.ok(wide.nodes.get('s:b').y > wide.nodes.get('s:a').y, 'the second session is under the first')
  assert.ok(narrow.bounds.y1 > wide.bounds.y1)
})

test('tokens read short', () => {
  assert.equal(formatTokens(999), '999')
  assert.equal(formatTokens(12345), '12.3k')
  assert.equal(formatTokens(2500000), '2.5M')
})
