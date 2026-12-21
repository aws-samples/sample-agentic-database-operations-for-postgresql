// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// The golden fake's background transitions (tests/golden/fake_api.mjs, _later / tick) are
// gated on the page reading the in-progress state, and bounded. Driven here with the
// fake's own clock, through its HTTP surface, on a space deletion:
//   * the delay runs from the first GET whose successful answer shows the resource in its
//     in-progress state, served after the request that scheduled the transition: due
//     exactly `delay` ms after that read's time, not after any later request, and a read
//     served before the scheduling request arms nothing;
//   * the read is resource-aware: deleting space A and fetching space B arms nothing, a 404
//     or an unauthenticated GET on the same paths arms nothing, and the operator app's
//     `/api/my-spaces/<id>/databases` (which shows the same state) does arm a removal;
//   * a transition nobody reads runs at `delays.readCeiling` and is reported in `stuck`,
//     naming the transition and the read it waited for;
//   * a transition that fired is dropped: a later matching GET cannot run it again;
//   * the harness refuses an `eventually` whose timeout is shorter than the ceiling (plus
//     one poll) while a gated transition it concerns is pending, naming the transition and
//     the floor; `about` scopes the wait to one resource (by id or display name), so an
//     unrelated transition in flight cannot fail a short wait, and without it every
//     pending gated transition counts.
//
// Run:  node tests/test_golden_fake_timers.mjs
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
let passed = 0, failed = 0
const check = (cond, label) => { if (cond) { passed++; console.log(`  ok   ${label}`) } else { failed++; console.log(`  FAIL ${label}`) } }
const { FakeBackend } = await import(pathToFileURL(path.join(ROOT, 'tests/golden/fake_api.mjs')).href)
const { Harness, StepFailure, EVENTUALLY_POLL_MS } = await import(pathToFileURL(path.join(ROOT, 'tests/golden/lib/harness.mjs')).href)

const DELAY = 2500, CEILING = 7500
// A fake on a hand-driven clock, with one space admin and one space of theirs.
function world() {
  const clock = { t: 0 }
  const fake = new FakeBackend({ delays: { spaceTeardown: DELAY, readCeiling: CEILING }, clock: () => clock.t })
  fake.addUser('admin-a', { email: 'alice@example.com', name: 'Alice Admin', role: 'space-admins' })
  const headers = { authorization: `Bearer ${fake.tokenFor('admin-a')}` }
  const call = (method, p, body = {}) => fake.handle({ method, url: `http://localhost:8084${p}`, headers, body })
  const space = call('POST', '/api/spaces', { name: 'Payments', description: '' }).body
  const listed = () => call('GET', '/api/spaces').body.find(s => s.space_id === space.space_id)
  const deleting = () => fake.spaces.get(space.space_id)?.status === 'deleting'
  return { clock, fake, call, space, listed, deleting }
}

console.log('the delay runs from the first read of the in-progress state')
{
  const w = world()
  w.clock.t = 1000
  w.call('DELETE', `/api/spaces/${w.space.space_id}`)
  check(w.deleting() && w.fake.timers[0].at === null, 'the deletion is scheduled and not yet armed by its own request')
  w.clock.t = 1500
  const first = w.listed()
  check(first && first.status === 'deleting', 'the first GET after the deletion sees the space Deleting')
  check(w.fake.timers[0].at === 1500 + DELAY, `that GET arms the teardown for its own time plus the delay (${1500 + DELAY})`)
  w.clock.t = 2000
  w.listed()
  check(w.fake.timers[0].at === 1500 + DELAY, 'a later GET does not move the due time')
  w.clock.t = 1500 + DELAY - 1
  check(w.listed()?.status === 'deleting', 'one ms before the due time the space is still Deleting')
  w.clock.t = 1500 + DELAY
  check(w.listed() === undefined && !w.fake.spaces.has(w.space.space_id), 'at the due time the space is gone')
  check(w.fake.timers.length === 0 && w.fake.stuck.length === 0, 'the fired transition is dropped and nothing is reported stuck')
  w.clock.t = 1500 + DELAY + 100
  w.listed()
  check(w.fake.audit.filter(a => a.action === 'space_delete_teardown_complete').length === 1, 'a later GET cannot run the teardown again')
}

console.log('a read served before the scheduling request arms nothing')
{
  const w = world()
  w.clock.t = 0
  w.listed()
  w.clock.t = 1000
  w.call('DELETE', `/api/spaces/${w.space.space_id}`)
  w.clock.t = 1000 + DELAY + 1
  w.fake.tick()
  check(w.deleting() && w.fake.timers[0].at === null, 'the earlier GET does not count as a read of the in-progress state')
}

console.log('a transition nobody reads runs at the ceiling and fails the step by name')
{
  const w = world()
  w.clock.t = 1000
  w.call('DELETE', `/api/spaces/${w.space.space_id}`)
  w.clock.t = 1000 + CEILING - 1
  w.fake.tick()
  check(w.deleting() && w.fake.stuck.length === 0, 'just inside the ceiling the deletion still waits for a read')
  w.clock.t = 1000 + CEILING
  w.fake.tick()
  check(!w.fake.spaces.has(w.space.space_id), 'at the ceiling the teardown runs regardless')
  check(w.fake.stuck.length === 1 && /the teardown of space Payments/.test(w.fake.stuck[0])
    && new RegExp(`shows space ${w.space.space_id} as deleting`).test(w.fake.stuck[0]),
    `stuck names the transition and the read it waited for: ${w.fake.stuck[0] || '(nothing)'}`)
  check(w.fake.timers.length === 0, 'the transition that ran at the ceiling is dropped')
}

console.log('the read must show the resource itself, successfully')
{
  const w = world()
  const other = w.call('POST', '/api/spaces', { name: 'Reporting', description: '' }).body
  w.clock.t = 1000
  w.call('DELETE', `/api/spaces/${w.space.space_id}`)
  w.clock.t = 1500
  const b = w.call('GET', `/api/spaces/${other.space_id}`)
  check(b.status === 200 && b.body.status === 'active' && w.fake.timers[0].at === null,
    'deleting space A then fetching space B (200) arms nothing for A')
  const missing = w.call('GET', '/api/spaces/5ace0000-0000-4000-8000-999999999999')
  check(missing.status === 404 && w.fake.timers[0].at === null, 'a 404 on the space path arms nothing')
  const anon = w.fake.handle({ method: 'GET', url: `http://localhost:8084/api/spaces`, headers: {} })
  check(anon.status === 401 && w.fake.timers[0].at === null, 'an unauthenticated GET of the space list arms nothing')
  w.clock.t = 2000
  const a = w.call('GET', `/api/spaces/${w.space.space_id}`)
  check(a.status === 200 && a.body.status === 'deleting' && w.fake.timers[0].at === 2000 + DELAY,
    'fetching space A itself, shown Deleting, arms its teardown')
}

console.log('a database removal arms from the operator app\'s databases list too')
{
  const w = world()
  w.fake.addUser('op-1', { email: 'olga@example.com', name: 'Olga Operator', role: 'operators' })
  w.fake.spaces.get(w.space.space_id).operators.add(w.fake.userByKey('op-1').sub)
  w.fake.seedMember('orders-db', [w.space.space_id])
  const opHeaders = { authorization: `Bearer ${w.fake.tokenFor('op-1')}` }
  const asOp = (p) => w.fake.handle({ method: 'GET', url: `http://localhost:8084${p}`, headers: opHeaders })
  w.clock.t = 1000
  const del = w.call('DELETE', `/api/databases/db-orders-db?space_id=${w.space.space_id}`)
  check(del.status === 200 && del.body.status === 'deleting' && w.fake.timers.length === 1 && w.fake.timers[0].at === null,
    'the removal is scheduled, unarmed')
  w.clock.t = 1200
  const members = asOp('/api/database-members/db-orders-db')
  check(members.status === 200 && members.body.instance_id === 'db-orders-db' && w.fake.timers[0].at === 1200 + DELAY,
    'the members view, which names the database, arms the removal')
  w.fake.timers[0].at = null
  w.clock.t = 1500
  const list = asOp(`/api/my-spaces/${w.space.space_id}/databases`)
  check(list.status === 200 && list.body.some(d => d.instance_id === 'db-orders-db' && d.status === 'deleting')
    && w.fake.timers[0].at === 1500 + DELAY,
    "the operator app's databases list, showing the database Deleting, arms the removal")
  w.fake.timers[0].at = null
  w.clock.t = 1600
  const denied = w.fake.handle({ method: 'GET', url: `http://localhost:8084/api/my-spaces/${w.space.space_id}/databases`,
    headers: { authorization: `Bearer ${w.fake.tokenFor('admin-a')}` } })
  check(denied.status === 403 && w.fake.timers[0].at === null, 'a refused (403) read of the same list arms nothing')
  w.clock.t = 1700
  const console_ = w.call('GET', `/api/databases?space_id=${w.space.space_id}`)
  check(console_.status === 200 && w.fake.timers[0].at === 1700 + DELAY, "the console's databases list arms it as before")
}

console.log('an ungated transition is due from its scheduling time')
{
  const w = world()
  w.clock.t = 3000
  let ran = 0
  w.fake._later('a test transition', 100, () => { ran++ })
  w.fake.tick(3099)
  check(ran === 0 && w.fake.timers.length === 1, 'not yet due one ms early')
  w.fake.tick(3100)
  check(ran === 1 && w.fake.timers.length === 0 && w.fake.stuck.length === 0, 'due at scheduling time plus the delay, run once, not stuck')
}

console.log('the harness refuses an end-state wait shorter than the ceiling while a transition is pending')
{
  const w = world()
  const eventually = (opts) => Harness.prototype.eventually.call({ fake: w.fake }, async () => true, opts)
  await eventually({ timeout: 2000, what: 'anything, with nothing pending' })
  check(true, 'with no gated transition pending a short timeout is allowed')
  w.call('DELETE', `/api/spaces/${w.space.space_id}`)
  let err = null
  try { await eventually({ timeout: CEILING, what: 'Payments gone' }) } catch (e) { err = e }
  check(err instanceof StepFailure && /the teardown of space Payments/.test(err.message)
    && new RegExp(`${CEILING + EVENTUALLY_POLL_MS} ms`).test(err.message) && /bare timeout/.test(err.message),
    `a timeout at the ceiling is refused, naming the pending transition and the floor: ${err ? err.message.slice(0, 120) : '(no error)'}`)
  err = null
  try { await eventually({ timeout: 5000, what: 'Payments gone' }) } catch (e) { err = e }
  check(err instanceof StepFailure, 'a 5 s timeout is refused the same way')
  await eventually({ timeout: CEILING + EVENTUALLY_POLL_MS, what: 'Payments gone' })
  check(true, 'a timeout at the floor is allowed')
  await eventually({ what: 'Payments gone' })
  check(true, "and so is eventually's default")
  check(/about: <id or name>/.test(err.message), 'the refusal says how to scope a wait that is about another resource')
}

console.log('the floor is scoped to the resource the wait is about')
{
  const w = world()
  const other = w.call('POST', '/api/spaces', { name: 'Reporting', description: '' }).body
  const eventually = (opts) => Harness.prototype.eventually.call({ fake: w.fake }, async () => true, opts)
  w.call('DELETE', `/api/spaces/${w.space.space_id}`)
  check(w.fake.timers.length === 1 && w.fake.timers[0].read.resource === w.space.space_id,
    'the pending teardown carries the id of the space it concerns')
  await eventually({ timeout: 2000, what: 'Reporting listed', about: other.space_id })
  check(true, 'a short wait about another space is allowed while Payments is being torn down')
  await eventually({ timeout: 2000, what: 'Reporting listed', about: 'Reporting' })
  check(true, 'and so is one that names the other space by its display name')
  let err = null
  try { await eventually({ timeout: 2000, what: 'Payments gone', about: w.space.space_id }) } catch (e) { err = e }
  check(err instanceof StepFailure && /the teardown of space Payments/.test(err.message)
    && new RegExp(`for "${w.space.space_id}"`).test(err.message) && !/about: <id or name>/.test(err.message),
    `a short wait about the space being torn down is refused, naming the transition and the resource: ${err ? err.message.slice(0, 140) : '(no error)'}`)
  err = null
  try { await eventually({ timeout: 2000, what: 'Payments gone', about: 'Payments' }) } catch (e) { err = e }
  check(err instanceof StepFailure, 'the same by the display name the transition carries')
  err = null
  try { await eventually({ timeout: 2000, what: 'anything' }) } catch (e) { err = e }
  check(err instanceof StepFailure, 'without `about`, every pending gated transition still counts')
  // A database removal in the same world: the wait about the space is not floored by it.
  w.fake.seedMember('orders-db', [other.space_id])
  w.call('DELETE', `/api/databases/db-orders-db?space_id=${other.space_id}`)
  check(w.fake.timers.some(x => x.read.resource === 'db-orders-db'), 'the pending removal carries the instance id')
  await eventually({ timeout: 2000, what: 'Reporting listed', about: other.space_id })
  check(true, 'a short wait about the space is not floored by its database\'s removal')
  err = null
  try { await eventually({ timeout: 2000, what: 'orders-db gone', about: 'db-orders-db' }) } catch (e) { err = e }
  check(err instanceof StepFailure && /the removal of orders-db/.test(err.message), 'a short wait about the database is')
  err = null
  try { await eventually({ timeout: 2000, what: 'orders-db gone', about: 'orders-db' }) } catch (e) { err = e }
  check(err instanceof StepFailure, 'by display name too')
}

console.log(`\npass=${passed} fail=${failed}`)
process.exit(failed ? 1 : 0)
