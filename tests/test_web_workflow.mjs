import assert from 'node:assert/strict'
import test from 'node:test'
import { estimatedSeconds, parseBatch, timingText } from '../web/creation.mjs'
import {
  MODAL_ZOOM_STEPS, stepZoom, fitBox, sharedJobSummary,
  DEFAULT_STEPS, generationPayload, historyGroups, filterHistoryRecords, showsHiddenHistory, historyActionsDisabled, isPiJob, jobPhase, outlineTarget, previewGenerating, renderMode, renderPreviewView, resultImageId, reverseAnswer,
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

test('Krea 2 keeps its model and style together and estimates duration from the same model', () => {
  const model = 'krea-2'
  const style = { model, id: 'auroral-nostalgia', available: true }
  const input = { ...settings, model, lora: style, loraScale: 1 }
  const payload = generationPayload(input)
  assert.equal(payload.model, model)
  assert.equal(payload.lora, style.id)
  assert.equal(generationPayload({ ...input, mode: 'edit' }).image_data, source)
  assert.throws(() => generationPayload({ ...input, mode: 'canny' }), /Canny/)
  assert.throws(() => generationPayload({ ...input, lora }), /LoRA/)
  assert.throws(() => generationPayload({ ...settings, lora: style }), /LoRA/)
  assert.equal(estimatedSeconds(payload, [{ ...payload, seconds: 45 }, { ...payload, model: undefined, seconds: 10 }]), 45)
})

test('Krea pairs preserve both strengths in generation, edits and shared jobs', () => {
  const model = 'krea-2'
  const primary = { model, id: 'lumia-2-5d', available: true, name: '光影柔梦' }
  const second = { model, id: 'auroral-nostalgia', available: true, name: '极光旧梦' }
  const input = { ...settings, model, lora: primary, loraScale: 1, lora2: second, lora2Scale: 0.45 }
  for (const mode of ['text', 'edit']) {
    const payload = generationPayload({ ...input, mode })
    assert.deepEqual([payload.lora, payload.lora_scale, payload.lora2, payload.lora2_scale], [primary.id, 1, second.id, 0.45])
    assert.equal(sharedJobSummary(payload, [primary, second]).loraText, '光影柔梦 · 1.00 + 极光旧梦 · 0.45')
  }
  assert.throws(() => generationPayload({ ...input, lora2: primary }), /LoRA/)
  assert.throws(() => generationPayload({ ...input, lora2: lora }), /LoRA/)
  assert.throws(() => generationPayload({ ...input, lora2Scale: 0 }), /强度/)
  assert.throws(() => generationPayload({ ...input, lora2: { ...second, available: false } }), /权重缺失/)
})

test('custom review criteria survive edits and an empty criterion follows the new prompt', () => {
  assert.equal(generationPayload({ ...settings, reviewPrompt: '  只有一条船  ' }).review_prompt, '只有一条船')
  assert.equal(generationPayload({ ...settings, reviewPrompt: ' ' }).review_prompt, settings.prompt.trim())
  assert.equal(generationPayload({ ...settings, review: false, reviewPrompt: '检查' }).review_prompt, undefined)
})

test('batch accepts zero seeds, decimal strengths and Chinese separators and guards duplicate values', () => {
  assert.deepEqual(parseBatch('seed', '0， 4294967295').values, [0, 4294967295])
  assert.deepEqual(parseBatch('lora_scale', '0.55, 1.5').values, [0.55, 1.5])
  for (const raw of ['1', '1,1', '1,', '0,1', '1.5,2', '1,21', '1,2,3,4,5,6,7,8,9']) {
    assert.throws(() => parseBatch('steps', raw))
  }
  assert.throws(() => parseBatch('lora_scale', '0,1'))
  assert.throws(() => parseBatch('image_strength', '0.5,0.55', 9), /重绘起点/)
  assert.deepEqual(parseBatch('image_strength', '0.5,0.55', 20).values, [0.5, 0.55])
  assert.equal(resultImageId({ state: 'cancelled', batch_ids: [first, second] }), second)
  assert.equal(resultImageId({ state: 'error', batch_ids: [] }), undefined)
})

test('time estimates use comparable local samples while older records retain their render time', () => {
  const sample = { mode: 'text-to-image', width: 512, height: 512, steps: 9, seconds: 30 }
  assert.equal(estimatedSeconds(sample, [{ ...sample, steps: 10 }]), undefined)
  assert.equal(estimatedSeconds(sample, [sample, { ...sample, timings: { total: 42 } }]), 36)
  assert.equal(timingText(sample), '')
  assert.match(timingText({ timings: { wait: 1, sample: 4.15, total: 5.15 } }), /等待内存.*采样.*合计/)
})

test('group and hidden are optional generation settings', () => {
  const baseline = generationPayload(settings)
  assert.deepEqual(generationPayload({ ...settings, group: '  海报候选  ', hidden: true }), {
    ...baseline, group: '海报候选', hidden: true
  })
  assert.deepEqual(generationPayload({ ...settings, group: ' ', hidden: false }), baseline)
  assert.throws(() => generationPayload({ ...settings, group: '图'.repeat(65) }), /分组名称/)
})

test('history only opts into hidden records with the explicit query', () => {
  assert.equal(showsHiddenHistory('?show=1'), true)
  for (const search of ['', '?show', '?show=0', '?show=true']) {
    assert.equal(showsHiddenHistory(search), false)
  }
})

test('history filters separate default images from groups and list only groups with visible records', () => {
  const recent = { id: 1, group: '海报' }
  const ungrouped = { id: 2 }
  const hiddenOnly = { id: 3, group: '模版', hidden: true }
  const other = { id: 4, group: '海报 B' }
  const visible = [recent, ungrouped, other]
  assert.deepEqual(historyGroups(visible), [{ group: '海报', count: 1 }, { group: '海报 B', count: 1 }])
  assert.deepEqual(historyGroups([recent, ungrouped, hiddenOnly, other, { id: 5, group: '海报' }]), [
    { group: '海报', count: 2 }, { group: '模版', count: 1 }, { group: '海报 B', count: 1 }
  ])
  assert.deepEqual(filterHistoryRecords(visible, 'all'), visible)
  assert.deepEqual(filterHistoryRecords(visible, 'default'), [ungrouped])
  assert.deepEqual(filterHistoryRecords(visible, 'group:海报'), [recent])
  assert.deepEqual(filterHistoryRecords(visible, 'group:模版'), [])
  assert.deepEqual(filterHistoryRecords(visible, 'group:'), [])
  assert.deepEqual(filterHistoryRecords(visible, 'bogus'), [])
})

test('history actions depend on connection, clearing and selection, not on an active job', () => {
  assert.equal(historyActionsDisabled({ online: true, busy: false, count: 1 }), false)
  assert.equal(historyActionsDisabled({ online: true, busy: false, count: 12 }), false)
  assert.equal(historyActionsDisabled({ online: false, busy: false, count: 1 }), true)
  assert.equal(historyActionsDisabled({ online: true, busy: true, count: 1 }), true)
  for (const count of [0, -1, 2.5, NaN, undefined, null, '1']) {
    assert.equal(historyActionsDisabled({ online: true, busy: false, count }), true)
  }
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

test('a new render hides the previous canvas result until its own image arrives', () => {
  const previous = { id: first }
  const active = { kind: 'render', job: { id: second, state: 'generating' } }
  const submitted = { kind: 'render', job: { state: 'submitting' } }
  assert.equal(previewGenerating(active, previous, undefined), true)
  assert.equal(previewGenerating(active, undefined, undefined), true)
  assert.equal(previewGenerating(submitted, previous, undefined), true)
  // The job may finish before the new history entry is rendered.
  assert.equal(previewGenerating({ kind: 'render', job: { id: second, state: 'done' } }, previous, second), true)
  assert.equal(previewGenerating({ kind: 'render', job: { id: second, state: 'done' } }, { id: second }, second), false)
  assert.equal(previewGenerating({ kind: 'render', job: { id: second, state: 'done' } }, previous, undefined), false)
  assert.equal(previewGenerating(undefined, previous, undefined), false)
  assert.equal(previewGenerating({ kind: 'reverse', job: { state: 'generating' } }, previous, undefined), false)
  assert.equal(previewGenerating({ kind: 'vision', job: { state: 'reviewing' } }, previous, undefined), false)
})

test('modal zoom steps clamp between fit and 4x and snap from off-step values', () => {
  assert.deepEqual(MODAL_ZOOM_STEPS, [1, 1.25, 1.5, 2, 3, 4])
  assert.equal(stepZoom(1, 1), 1.25)
  assert.equal(stepZoom(1.25, 1), 1.5)
  assert.equal(stepZoom(1.5, 1), 2)
  assert.equal(stepZoom(2, 1), 3)
  assert.equal(stepZoom(3, 1), 4)
  assert.equal(stepZoom(4, 1), 4)
  assert.equal(stepZoom(4, -1), 3)
  assert.equal(stepZoom(2, -1), 1.5)
  assert.equal(stepZoom(1.25, -1), 1)
  assert.equal(stepZoom(1, -1), 1)
  assert.equal(stepZoom(1.6, 1), 2)
  assert.equal(stepZoom(1.6, -1), 1.5)
  assert.equal(stepZoom(2.5, 1), 3)
  assert.equal(stepZoom(2.5, -1), 2)
})

test('fitBox matches the modal CSS contain fit and rejects invalid dimensions', () => {
  assert.deepEqual(fitBox(1024, 1024, 800, 600), { width: 600, height: 600 })
  assert.deepEqual(fitBox(400, 200, 800, 600), { width: 400, height: 200 })
  assert.deepEqual(fitBox(1000, 500, 800, 800), { width: 800, height: 400 })
  assert.deepEqual(fitBox(500, 1000, 800, 600), { width: 300, height: 600 })
  assert.deepEqual(fitBox(768, 1024, 768, 1024), { width: 768, height: 1024 })
  for (const args of [[0, 10, 10, 10], [10, -1, 10, 10], [10, 10, 0, 10], [10, 10, 10, NaN],
    [Infinity, 10, 10, 10], [undefined, 10, 10, 10]]) {
    assert.equal(fitBox(...args), undefined)
  }
})

test('shared job summary exposes Pi Canny parameters as read-only safe data', () => {
  const job = {
    id: first, client_id: 'ab30deab-a69a-442c-a103-56b10d30455a', mode: 'controlnet', control: 'canny',
    state: 'generating', has_source: true, source_width: 768, source_height: 1024,
    control_strength: 0.8, prompt: '  线稿帆船  ', width: 512, height: 768, steps: 20, seed: 0,
    lora: 'detail', lora_scale: 0.6, group: '  海报  ', hidden: true, review_prompt: '线稿帆船'
  }
  const summary = sharedJobSummary(job, [{ id: 'detail', name: '细节强化' }])
  assert.equal(summary.origin, 'Pi 调用')
  assert.equal(summary.isPi, true)
  assert.equal(summary.isVision, false)
  assert.equal(summary.modeKey, 'canny')
  assert.equal(summary.modeLabel, 'Canny 控轮廓')
  assert.equal(summary.attempt, 1)
  assert.equal(summary.firstSummary, '')
  assert.equal(summary.hasSource, true)
  assert.equal(summary.sourceUrl, '/api/jobs/' + first + '/source.png')
  assert.equal(summary.sourceMeta, '768 × 1024')
  assert.equal(summary.strengthLabel, '轮廓强度')
  assert.equal(summary.strengthValue, '0.80')
  assert.equal(summary.promptTitle, '提示词')
  assert.equal(summary.prompt, '线稿帆船')
  assert.equal(summary.effectivePrompt, '')
  assert.equal(summary.sizeText, '512 × 768')
  assert.equal(summary.stepsText, '20 步')
  assert.equal(summary.seedText, '0')
  assert.equal(summary.loraText, 'Canny 不使用 LoRA')
  assert.equal(summary.group, '海报')
  assert.equal(summary.hidden, true)
  assert.equal(summary.reviewEnabled, true)
  assert.equal(summary.reviewDetail, '按画面描述复核')
  assert.equal(sharedJobSummary({ ...job, control_strength: undefined }).strengthValue, '0.85')
  assert.equal(sharedJobSummary({ ...job, prompt: '<img src=x onerror=1>' }).prompt, '<img src=x onerror=1>')
})

test('shared job summary renders edit LoRA, effective prompts and custom review requirements', () => {
  const job = {
    id: second, client_id: 'ab30deab-a69a-442c-a103-56b10d30455a', mode: 'image-to-image',
    has_source: true, source_image_id: '20261224-010000-00000000', image_strength: 0.6,
    prompt: '  一只猫  ', effective_prompt: '  风格触发词，一只猫  ', width: 1024, height: 768, steps: 9, seed: 42,
    lora: 'detail', lora_scale: 0.6, review_prompt: '改成蓝色背景'
  }
  const loras = [{ id: 'detail', name: '细节强化' }]
  const summary = sharedJobSummary(job, loras)
  assert.equal(summary.origin, 'Pi 调用')
  assert.equal(summary.modeKey, 'edit')
  assert.equal(summary.modeLabel, '普通图生图')
  assert.equal(summary.sourceMeta, '来自历史图 20261224-010000-00000000')
  assert.equal(summary.strengthLabel, '原图保留度')
  assert.equal(summary.strengthValue, '0.60')
  assert.equal(summary.prompt, '一只猫')
  assert.equal(summary.effectivePrompt, '风格触发词，一只猫')
  assert.equal(summary.loraText, '细节强化 · 0.60')
  assert.equal(summary.reviewDetail, '改成蓝色背景')
  assert.equal(sharedJobSummary({ ...job, lora: 'unknown', lora_scale: undefined }, loras).loraText, 'unknown')
  assert.equal(sharedJobSummary({ ...job, lora_scale: undefined }, []).loraText, 'detail')
  assert.equal(sharedJobSummary({ ...job, image_strength: undefined }).strengthValue, '0.75')
  assert.equal(sharedJobSummary({ ...job, effective_prompt: ' 一只猫 ' }).effectivePrompt, '')
})

test('shared job summary handles retries, standalone vision and non-Pi external jobs', () => {
  const retry = {
    id: second, client_id: 'ab30deab-a69a-442c-a103-56b10d30455a', mode: 'text-to-image', attempt: 2,
    first: { id: first, vision: { verdict: 'fail' } }, prompt: '粉色帆船', width: 512, height: 512, steps: 9, seed: null,
    review_prompt: '粉色帆船', has_source: false
  }
  const retrySummary = sharedJobSummary(retry)
  assert.equal(retrySummary.attempt, 2)
  assert.equal(retrySummary.firstSummary, '首图 ' + first + ' · 不符合要求')
  assert.equal(retrySummary.seedText, '随机')
  assert.equal(retrySummary.sourceUrl, '')
  assert.equal(retrySummary.sourceMeta, '文生图，未使用参考图')
  assert.equal(retrySummary.loraText, '原始模型（不使用 LoRA）')
  assert.equal(retrySummary.reviewDetail, '按画面描述复核')
  assert.equal(sharedJobSummary({ ...retry, first: { id: first } }).firstSummary, '首图 ' + first + ' · 待确认')
  assert.equal(sharedJobSummary({ ...retry, attempt: 1 }).firstSummary, '')

  const vision = { id: first, client_id: 'ab30deab-a69a-442c-a103-56b10d30455a', mode: 'vision', question: ' 图里有什么？ ',
    has_source: true, source_width: 512, source_height: 512, review_prompt: '检查画面' }
  const look = sharedJobSummary(vision)
  assert.equal(look.isVision, true)
  assert.equal(look.modeKey, 'vision')
  assert.equal(look.modeLabel, '独立看图')
  assert.equal(look.promptTitle, '看图问题')
  assert.equal(look.prompt, '图里有什么？')
  assert.equal(look.sizeText, '')
  assert.equal(look.stepsText, '')
  assert.equal(look.seedText, '随机')
  assert.equal(look.reviewDetail, '检查画面')
  assert.equal(look.sourceMeta, '512 × 512')
  const review = sharedJobSummary({ ...vision, review: true })
  assert.equal(review.modeLabel, '视觉复核')
  assert.equal(review.promptTitle, '复核要求')

  const external = { id: second, mode: 'text-to-image', prompt: '你好', width: 512, height: 512, steps: 9, seed: 7 }
  const externalSummary = sharedJobSummary(external)
  assert.equal(externalSummary.origin, '外部任务')
  assert.equal(externalSummary.isPi, false)
  assert.equal(externalSummary.reviewEnabled, false)
  assert.equal(externalSummary.reviewDetail, '未开启')
  assert.equal(externalSummary.sourceMeta, '文生图，未使用参考图')
  assert.equal(sharedJobSummary({ ...external, has_source: true, id: 'bad' }).sourceUrl, '')
  assert.equal(sharedJobSummary({ ...external, has_source: true, mode: 'image-to-image' }).sourceMeta, '已提交参考图')
})

test('shared job summary safely falls back for malformed snapshot fields', () => {
  const malformed = {
    id: first, client_id: 'ab30deab-a69a-442c-a103-56b10d30455a', mode: 'controlnet', control: 'canny',
    width: '512', height: '768', steps: '9', seed: '7',
    control_strength: '0.8', source_width: '768', source_height: '1024', source_image_id: 123,
    has_source: true, prompt: '线稿', effective_prompt: 5, review_prompt: '   ',
    attempt: 2, first: 'not-an-object', group: 7, hidden: 'yes'
  }
  const summary = sharedJobSummary(malformed)
  assert.equal(summary.sizeText, '')
  assert.equal(summary.stepsText, '')
  assert.equal(summary.seedText, '随机')
  assert.equal(summary.strengthLabel, '轮廓强度')
  assert.equal(summary.strengthValue, '0.85')
  assert.equal(summary.sourceMeta, '已提交参考图')
  assert.equal(summary.sourceUrl, '/api/jobs/' + first + '/source.png')
  assert.equal(summary.effectivePrompt, '')
  assert.equal(summary.reviewEnabled, false)
  assert.equal(summary.reviewDetail, '未开启')
  assert.equal(summary.firstSummary, '')
  assert.equal(summary.group, '')
  assert.equal(summary.hidden, false)

  const edit = sharedJobSummary({ mode: 'image-to-image', width: 1024, height: 0,
    image_strength: NaN, source_width: 512, source_height: Infinity, source_image_id: 123,
    review_prompt: 7, attempt: 2, first: { id: 'bad-id', vision: { verdict: 'pass' } } })
  assert.equal(edit.sizeText, '')
  assert.equal(edit.strengthLabel, '原图保留度')
  assert.equal(edit.strengthValue, '0.75')
  assert.equal(edit.sourceMeta, '已提交参考图')
  assert.equal(edit.reviewEnabled, false)
  assert.equal(edit.reviewDetail, '未开启')
  assert.equal(edit.firstSummary, '')
  assert.equal(sharedJobSummary({ mode: 'controlnet', control_strength: Infinity }).strengthValue, '0.85')
  assert.equal(sharedJobSummary({ mode: 'image-to-image', image_strength: '0.6' }).strengthValue, '0.75')
  assert.equal(sharedJobSummary({ mode: 'text-to-image', source_image_id: '' }).sourceMeta, '文生图，未使用参考图')
  assert.equal(sharedJobSummary({ mode: 'controlnet', source_image_id: '20261224-010000-00000000' }).sourceMeta, '来自历史图 20261224-010000-00000000')
  assert.equal(sharedJobSummary({ mode: 'text-to-image', attempt: 2, first: null }).firstSummary, '')
})
