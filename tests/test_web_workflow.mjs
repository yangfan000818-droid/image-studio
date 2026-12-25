import assert from 'node:assert/strict'
import test from 'node:test'
import {
  DEFAULT_STEPS, generationPayload, groupHistory, showsHiddenHistory, isPiJob, jobPhase, outlineTarget, renderMode, renderPreviewView, resultImageId, reverseAnswer,
  reversePayload, sampling, studioClientId, workflowNodes
} from '../web/workflow.mjs'

const source = 'data:image/png;base64,fixture'
const capabilities = { image_to_image: true, controlnet_canny: true, vision: true }
const lora = { id: 'detail', available: true }
const first = '20261225-010000-00000001'
const second = '20261225-010001-00000002'
const draft = { mode: 'canny', hasSource: true, hasPrompt: true, review: true }
const settings = { mode: 'text', source, capabilities, prompt: '  粉色帆船  ', width: 512, height: 512,
  steps: 9, seed: 0, review: true, lora, loraScale: 0.425, imageStrength: 0.6, controlStrength: 0 }
const nodesAt = (job, opts = {}) => {
  const kind = opts.kind || 'render'
  return workflowNodes(opts.draft || draft, { job, kind, phase: jobPhase(job, kind, opts.previous), mode: opts.mode })
}

test('text, ordinary edit and Canny submit exclusive fields, preserve zero seed and strength', () => {
  const text = { prompt: '粉色帆船', width: 512, height: 512, steps: DEFAULT_STEPS.text, seed: 0,
    review_prompt: '粉色帆船', lora: 'detail', lora_scale: 0.425 }
  assert.deepEqual(generationPayload(settings), text)
  assert.deepEqual(generationPayload({ ...settings, mode: 'edit' }), { ...text, image_data: source, image_strength: 0.6 })
  assert.deepEqual(generationPayload({ ...settings, mode: 'canny', steps: DEFAULT_STEPS.canny }), {
    prompt: text.prompt, width: 512, height: 512, steps: 20, seed: 0, review_prompt: text.prompt,
    image_data: source, control: 'canny', control_strength: 0
  })
})

test('group and hidden are optional generation settings', () => {
  const baseline = generationPayload(settings)
  assert.deepEqual(generationPayload({ ...settings, group: '  海报候选  ', hidden: true }), {
    ...baseline, group: '海报候选', hidden: true
  })
  assert.deepEqual(generationPayload({ ...settings, group: ' ', hidden: false }), baseline)
  assert.throws(() => generationPayload({ ...settings, group: '图'.repeat(65) }), /分组名称/)
})

test('history only opts into hidden records with the explicit query and groups by exact name', () => {
  assert.equal(showsHiddenHistory('?show_hidden=1'), true)
  for (const search of ['', '?show_hidden', '?show_hidden=0', '?show_hidden=true']) {
    assert.equal(showsHiddenHistory(search), false)
  }
  const recent = { id: 1, group: '海报' }
  const ungrouped = { id: 2 }
  const older = { id: 3, group: '海报', hidden: true }
  const other = { id: 4, group: '海报 B' }
  assert.deepEqual(groupHistory([recent, ungrouped, older, other]), [
    { group: '海报', records: [recent, older] }, { records: [ungrouped] },
    { group: '海报 B', records: [other] }
  ])
})

test('a blocked mode, required review or missing LoRA does not silently fall back', () => {
  assert.throws(() => generationPayload({ ...settings, mode: 'canny', capabilities: { ...capabilities, controlnet_canny: false } }), /Canny 不可用/)
  assert.throws(() => generationPayload({ ...settings, mode: 'edit', source: undefined }), /选择参考图/)
  assert.throws(() => generationPayload({ ...settings, lora: { ...lora, available: false } }), /权重缺失/)
  assert.throws(() => generationPayload({ ...settings, capabilities: { ...capabilities, vision: false } }), /视觉模型不可用/)
  assert.throws(() => generationPayload({ ...settings, prompt: '  ' }), /请输入/)
})

test('outline follows source and target resolution, not control strength or Union weights', () => {
  const target = { mode: 'canny', source, sourceRevision: 1, size: '512x768',
    capabilities: { canny_preview: true, controlnet_canny: false }, controlStrength: 0 }
  const firstPreview = outlineTarget(target)
  assert.deepEqual(firstPreview.body, { image_data: source, width: 512, height: 768 })
  assert.deepEqual(outlineTarget({ ...target, controlStrength: 0.85 }), firstPreview)
  assert.notEqual(outlineTarget({ ...target, size: '768x1152' }).key, firstPreview.key)
  assert.notEqual(outlineTarget({ ...target, sourceRevision: 2 }).key, firstPreview.key)
  assert.equal(outlineTarget({ ...target, mode: 'edit' }), undefined)
  assert.equal(outlineTarget({ ...target, size: '' }), undefined)
  assert.equal(outlineTarget({ ...target, source: undefined }), undefined)
  assert.equal(outlineTarget({ ...target, capabilities: {} }), undefined)
})

test('reverse uses a free-form vision question and accepts only a valid prompt draft', () => {
  const payload = reversePayload(source, '  船帆改成粉色  ')
  assert.deepEqual(Object.keys(payload), ['image_data', 'question'])
  assert.equal(payload.image_data, source)
  assert.match(payload.question, /最终画面的要求：船帆改成粉色$/)
  assert.ok(reversePayload(source, '画'.repeat(1500)).question.length <= 3000)
  assert.equal(reverseAnswer({ vision: { answer: ' 一艘粉色帆船。 ' } }), '一艘粉色帆船。')
  assert.equal(reverseAnswer({ vision: { answer: '   ' } }), undefined)
  assert.equal(reverseAnswer({ vision: { answer: '画'.repeat(3001) } }), undefined)
})

test('a reverse prompt waits for a separate render; independent Pi vision marks unused work skipped', () => {
  const reverse = { id: first, mode: 'vision', state: 'reviewing' }
  assert.deepEqual(nodesAt(reverse, { kind: 'reverse' }).prompt, ['running', 'Qwen3-VL 分析中'])
  const done = nodesAt({ ...reverse, state: 'done' }, { kind: 'reverse' })
  assert.deepEqual(done.prompt, ['done', '反推稿待确认'])
  assert.equal(done.render[0], 'idle')
  assert.equal(done.result[0], 'idle')
  const standalone = nodesAt({ ...reverse, state: 'done' }, { kind: 'vision' })
  assert.equal(standalone.review[0], 'skip')
  assert.equal(standalone.result[0], 'skip')
  assert.equal(resultImageId({ ...reverse, state: 'done' }), undefined)
})

test('nodes derive progress and optional review from current job snapshots', () => {
  const base = { id: first, mode: 'image-to-image', review_prompt: '两张帆', steps: 9 }
  assert.deepEqual(nodesAt({ ...base, state: 'preparing' }).source, ['running', '准备参考图'])
  assert.deepEqual(nodesAt({ ...base, state: 'waiting_model' }).render, ['running', '等待 oMLX 释放内存'])
  const generating = { ...base, state: 'generating', progress_step: 0, progress_steps: 4 }
  assert.deepEqual(sampling(generating), { step: 0, total: 4 })
  assert.deepEqual(nodesAt(generating).render, ['running', '0 / 4 步'])
  assert.equal(sampling({ ...generating, progress_step: 8 }), undefined)
  assert.equal(sampling({ ...generating, state: 'saving' }), undefined)
  assert.deepEqual(nodesAt({ ...base, state: 'reviewing' }).render, ['done', '普通图生图'])
  const done = nodesAt({ ...base, state: 'done', vision: { verdict: 'unavailable' } })
  assert.deepEqual(done.review, ['warning', '未完成'])
  assert.deepEqual(done.result, ['done', '已保存到图库'])
  assert.equal(nodesAt({ id: first, state: 'done', mode: 'text-to-image' }).review[0], 'skip')
})

test('retry restarts render nodes, cancellation is attributed to the observed stage, and the first image survives', () => {
  const review = { id: first, state: 'reviewing', mode: 'controlnet', review_prompt: '粉色' }
  const previous = { job: review, phase: 'review' }
  const cancelled = { ...review, state: 'cancelled' }
  assert.equal(jobPhase({ state: 'cancelled' }, 'reverse'), 'prompt')
  const stoppedReview = nodesAt(cancelled, { previous })
  assert.equal(stoppedReview.render[0], 'done')
  assert.equal(stoppedReview.review[0], 'cancelled')
  const retry = { ...review, state: 'loading', attempt: 2, result_id: second, first: { id: first } }
  const continued = nodesAt(retry, { previous })
  assert.equal(continued.render[0], 'running')
  assert.equal(continued.review[0], 'idle')
  const failed = { ...retry, state: 'error' }
  assert.deepEqual(nodesAt(failed, { previous }).result, ['ready', '首图已保存'])
  assert.equal(resultImageId(failed), first)
  assert.equal(resultImageId({ ...retry, state: 'done' }), second)
})

test('the local client marker fits server validation and does not mislabel web history as Pi', () => {
  const id = studioClientId()
  assert.match(id, /^[0-9a-fA-F-]{16,64}$/)
  assert.notEqual(id, studioClientId())
  assert.equal(isPiJob({ client_id: id }), false)
  assert.equal(isPiJob({ client_id: 'ab30deab-a69a-442c-a103-56b10d30455a' }), true)
  assert.equal(isPiJob({ client_id: 1 }), false)
  assert.equal(renderMode({ control: 'canny' }), 'canny')
  assert.equal(renderMode({ state: 'queued' }), undefined)
})

test('renderPreviewView shows overlay for Canny, original for edit, and result for text or missing source', () => {
  assert.equal(renderPreviewView('canny', true, { canny_preview: true }), 'overlay')
  assert.equal(renderPreviewView('canny', true, { canny_preview: false }), 'original')
  assert.equal(renderPreviewView('edit', true, { canny_preview: true }), 'original')
  assert.equal(renderPreviewView('text', true, { canny_preview: true }), 'result')
  assert.equal(renderPreviewView('text', false, { canny_preview: true }), 'result')
  assert.equal(renderPreviewView('canny', false, { canny_preview: true }), 'result')
  assert.equal(renderPreviewView('edit', false, { canny_preview: false }), 'result')
})
