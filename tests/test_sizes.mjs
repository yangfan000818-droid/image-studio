import test from 'node:test'
import assert from 'node:assert/strict'
import { isValidSize, pickPreset, resizeSide } from '../web/sizes.mjs'

test('presets retain matching tiers, including the new portrait and landscape sizes', () => {
  assert.deepEqual(pickPreset('16:9'), ['1k', 1024, 576])
  assert.deepEqual(pickPreset('9:16', '16:9', '720p'), ['720p', 720, 1280])
  assert.deepEqual(pickPreset('16:9', '9:16', '2k'), ['2k', 2048, 1152])
  assert.deepEqual(pickPreset('3:4', '16:9', '2k'), ['standard', 768, 1024])
  assert.deepEqual(pickPreset('4:5'), ['1k', 1024, 1280])
  assert.deepEqual(pickPreset('5:4', '4:5', 'fast'), ['fast', 800, 640])
  assert.deepEqual(pickPreset('4:5', '4:5', '2k'), ['2k', 1536, 1920])
})

test('custom dimensions align only the edited side and recover blank input', () => {
  assert.deepEqual(resizeSide(1001, 768, 1024, false), [1008, 1024])
  assert.deepEqual(resizeSide(0, 768, 1024, false), [512, 1024])
  assert.deepEqual(resizeSide(NaN, 768, 1024, false), [768, 1024])
  for (const side of [false, 496, 513, 2064, '1024']) assert.equal(isValidSize(side, 1024), false)
})

test('locked edits and swapped axes keep the exact ratio within both side limits', () => {
  assert.deepEqual(resizeSide(1280, 1024, 1280, true), [1280, 1600])
  assert.deepEqual(resizeSide(2048, 1024, 576, true), [2048, 1152])
  for (let width = 512; width <= 2048; width += 16) {
    for (let height = 512; height <= 2048; height += 16) {
      for (const value of [1, 945, 3000]) {
        const [w, h] = resizeSide(value, width, height, true)
        assert.ok(isValidSize(w, h))
        assert.equal(w * height, h * width)
      }
    }
  }
})
