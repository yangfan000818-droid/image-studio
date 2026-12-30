import test from 'node:test'
import assert from 'node:assert/strict'
import { promptDiff, comparisonFields, clampedPan, splitPercent } from '../web/compare.mjs'

test('prompt comparison highlights Chinese characters and English words without losing text', () => {
  const runs = promptDiff('红色 sailboat 🚤', '蓝色 ship 🚤')
  assert.deepEqual(runs.filter(run => run.type === 'del').map(run => run.text), ['红', 'sailboat'])
  assert.deepEqual(runs.filter(run => run.type === 'add').map(run => run.text), ['蓝', 'ship'])
  for (const [a, b] of [['', '帆'], ['船', '船'], ['蓝'.repeat(2100), '红'.repeat(2200)],
    ['帆'.repeat(2900) + '一', '帆'.repeat(2900) + '二']]) {
    const result = promptDiff(a, b)
    assert.equal(result.filter(run => run.type !== 'add').map(run => run.text).join(''), a)
    assert.equal(result.filter(run => run.type !== 'del').map(run => run.text).join(''), b)
  }
})

test('comparison keeps a zero seed and reports review, LoRA and strength differences', () => {
  const left = { seed: 0, mode: 'image-to-image', image_strength: 0, lora: 'ink-style', lora_scale: 0.5 }
  const right = { seed: 0, control: 'canny', control_strength: 0, review_prompt: '颜色', vision: { verdict: 'fail' } }
  const fields = Object.fromEntries(comparisonFields(left, right).map(row => [row.key, row]))
  assert.equal(fields.seed.left, '0')
  assert.equal(fields.seed.same, true)
  assert.match(fields.strength.left, /0\.00/)
  assert.match(fields.strength.right, /0\.00/)
  assert.match(fields.lora.left, /ink-style/)
  const pair = { lora: 'lumia-2-5d', lora_scale: 1, lora2: 'auroral-nostalgia', lora2_scale: 0.45 }
  const styles = comparisonFields(pair, { ...pair, lora2_scale: 0.5 }).find(row => row.key === 'lora')
  assert.match(styles.left, /auroral-nostalgia · 0.45/)
  assert.equal(styles.same, false)
  const precise = comparisonFields({ ...right, control_strength: 0.501 }, { ...right, control_strength: 0.504 })
  assert.equal(precise.find(row => row.key === 'strength').same, false)
  for (const key of ['mode', 'strength', 'lora', 'vision', 'review']) assert.equal(fields[key].same, false)
})

test('linked drag is bounded and moving back to the initial zoom recenters both views', () => {
  assert.deepEqual(clampedPan({ x: 1000, y: -1000 }, 2, 600, 500), { x: 300, y: -250 })
  assert.deepEqual(clampedPan({ x: 20, y: -15 }, 1, 600, 500), { x: 0, y: 0 })
  assert.equal(splitPercent(-100), 0)
  assert.equal(splitPercent(110), 100)
})
