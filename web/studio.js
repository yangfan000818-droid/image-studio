import {
  MODE_LABELS, DEFAULT_STEPS, VERDICTS, STATE_LABELS, isTerminal, isActive, isJobId, isPiJob, studioClientId,
  renderMode, renderBlock, renderPreviewView, previewGenerating, generationPayload, showsHiddenHistory,
  historyGroups, filterHistoryRecords, historyActionsDisabled,
  outlineTarget, reversePayload, reverseAnswer, sampling, resultImageId, jobPhase, workflowNodes,
  stepZoom, fitBox, sharedJobSummary, formatScale,
  DEFAULT_MODEL, KREA_MODEL, recordModel, modelName, supportedModel, recordLoras
} from './workflow.mjs?v=16'
import { isValidSize, setupSizes } from './sizes.mjs'
import { openComparison } from './compare.mjs?v=3'
import { setupTemplates } from './templates.mjs?v=3'
import { estimatedSeconds, promptMeter, syncBatch, timingText } from './creation.mjs?v=3'

const el = selector => document.querySelector(selector)
const text = (node, value) => { if (node.textContent !== value) node.textContent = value }
const isMac = /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent)
const isWorkbench = () => matchMedia('(min-width: 1025px) and (min-height: 640px)').matches
const workspace = el('#workspace')
const controlsBody = el('#controls-body')
const form = el('#controls')
const fields = el('#draft-fields')
const modelField = el('#model')
const kreaOption = modelField.querySelector('option[value="krea-2"]')
const cannyMode = el('input[name="mode"][value="canny"]')
const promptField = el('#prompt')
const instructionField = el('#instruction')
const sourceField = el('#source-image')
const sourcePreview = el('#source-preview')
const sourceDropzone = el('#source-dropzone')
const uploadLabel = el('#upload-label')
const referencePanel = el('#reference-panel')
const resultPanel = el('#result-panel')
const sizeField = el('#size')
const stepsField = el('#steps')
const seedField = el('#seed')
const loraField = el('#lora')
const loraScale = el('#lora-scale')
const lora2Field = el('#lora2')
const lora2Scale = el('#lora2-scale')
const loraHint = el('#lora-hint')
const reviewField = el('#review')
const reviewPrompt = el('#review-prompt')
const batchField = el('#batch-field')
const batchValues = el('#batch-values')
const updateBudget = promptMeter(api, updateUI)
const groupField = el('#image-group')
const hideResultField = el('#hide-result')
const createButton = el('#create')
const createLabel = el('#create-label')
const reverseButton = el('#reverse')
const cancelButton = el('#cancel')
const useAsSourceButton = el('#use-as-source')
const toggleLibraryButton = el('#toggle-library')
const feedback = el('#feedback')
const progress = el('#progress')
const gallery = el('#gallery')
const libraryFilter = el('#library-filter')
const libraryFilterRow = el('#library-filter-row')
const showHidden = showsHiddenHistory(location.search)
const groupDialog = el('#assign-group')
const groupName = el('#group-name')
const clearDialog = el('#confirm-clear')
const lightbox = el('#lightbox')
const galleryModal = el('#gallery-modal')
const modalImage = el('#modal-image')
const modalStage = galleryModal.querySelector('.gallery-modal-stage')
const modalZoomOutButton = el('#modal-zoom-out')
const modalZoomResetButton = el('#modal-zoom-reset')
const modalZoomInButton = el('#modal-zoom-in')
const modalPrevButton = el('#modal-prev')
const modalNextButton = el('#modal-next')
const modalCloseButton = el('#modal-close')
const modalUseAsSourceButton = el('#modal-use-as-source')
const modalReuseButton = el('#modal-reuse')
const modalDownload = el('#modal-download')
const sharedJobView = el('#shared-job-view')
const sharedOrigin = el('#shared-origin')
const sharedAttempt = el('#shared-attempt')
const sharedCopyPromptButton = el('#shared-copy-prompt')
const sharedModes = el('#shared-modes')
const sharedModeItems = [...sharedModes.querySelectorAll('[data-shared-mode]')]
const sharedVisionBadge = el('#shared-vision-badge')
const sharedModeLabel = el('#shared-mode-label')
const sharedSourceThumbButton = el('#shared-source-thumb-btn')
const sharedSourceThumb = el('#shared-source-thumb')
const sharedSourceMeta = el('#shared-source-meta')
const sharedStrengthRow = el('#shared-strength-row')
const sharedStrengthLabel = el('#shared-strength-label')
const sharedStrengthValue = el('#shared-strength-value')
const sharedPromptTitle = el('#shared-prompt-title')
const sharedPrompt = el('#shared-prompt')
const sharedEffectiveBox = el('#shared-effective-box')
const sharedEffectivePrompt = el('#shared-effective-prompt')
const sharedRenderPanel = el('#shared-render-panel')
const sharedSize = el('#shared-size')
const sharedSteps = el('#shared-steps')
const sharedSeed = el('#shared-seed')
const sharedLora = el('#shared-lora')
const sharedGroupRow = el('#shared-group-row')
const sharedGroup = el('#shared-group')
const sharedHiddenRow = el('#shared-hidden-row')
const sharedReviewPanel = el('#shared-review-panel')
const sharedReviewState = el('#shared-review-state')
const sharedReviewDetail = el('#shared-review-detail')
const sharedFirstNote = el('#shared-first-note')
const canvas = el('#canvas')
const referenceFrame = el('#reference-frame')
const cropFrame = el('#crop-frame')
const edgeFrame = el('#edge-frame')
const viewButtons = [...el('#view-switch').querySelectorAll('[data-view]')]
const modes = [...form.querySelectorAll('[name=mode]')]
const nodes = [...document.querySelectorAll('[data-node]')].map((item, index) => ({
  key: item.dataset.node, item, link: item.querySelector('a'), icon: item.querySelector('.node-icon'),
  status: item.querySelector('.node-status'), title: item.querySelector('strong').textContent, number: '0' + (index + 1)
}))
const nodeIcons = { ready: '✓', done: '✓', skip: '–', error: '!', cancelled: '×', warning: '!' }
const loraGroups = [
  ['国风与动漫', ['xianxia', 'ink-style', 'anime', 'impasto', 'lyara']],
  ['人像与影视', ['aw-portrait', 'ob-portrait', 'cg-portrait', 'dark-gothic', 'gothic-lines']],
  ['插画与创作', ['pixel-art', 'detail', 'character']]
]
const ACCEPTED_SOURCE_TYPES = new Set(['image/png', 'image/jpeg', 'image/webp'])
const MAX_SOURCE_BYTES = 12 * 1024 * 1024
const DEFAULT_SOURCE_HINT = '拖入或粘贴图片 · ≤ 12 MiB'
const nodeTargets = {
  source: ['#reference-panel', '#source-image'],
  prompt: ['#prompt-panel', '#prompt'],
  render: ['#render-panel', '#size'],
  review: ['#review-panel', '#review']
}
const sharedNodeTargets = {
  source: '#shared-source-panel',
  prompt: '#shared-prompt-panel',
  render: '#shared-render-panel',
  review: '#shared-review-panel'
}

let mode = 'text'
let modeChosen = false
let model = DEFAULT_MODEL
let models = {}
let defaultsPending = true
let defaultLoras = []
const stepsByMode = { [DEFAULT_MODEL]: String(DEFAULT_STEPS.text), canny: String(DEFAULT_STEPS.canny) }
const stylesByModel = new Map()
let sourceData
let sourceLoading = false
let sourceRevision = 0
let view = 'result'
let outline
let outlineTimer
let outlineFlight
let reversed = false
let capabilities = {}
let online = false
let loras = []
let loraSignature = ''
let notice = ''
let run
let cancelling
let revision = 0
let observed = false
let seenJob
let pollTimer
let polling = false
let pollSoon = false

let clearing = false
let historyStatusTimer
let historyEpoch = 0
let historyLoaded = false
let historyRevision
let canvasResult
let sessionHiddenResult
let modalRecord
let modalOpener
let modalActionFocus = false
let modalZoom = 1
let modalZoomRecordId
let modalZoomPending = false
let modalZoomAnchor
let modalPan
let modalWheelDelta = 0
let modalWheelTimer
let sharedSourceUrl = ''
let sharedSourceFailed = ''
let sharedPromptCopy = ''
let sharedCopyTimer
let observingExternalJob = false
let marked
let wantedResult
let currentThumb
let libraryExpanded = false
let historyFilter = 'all'
let historyFilterChosen = false
let historyFilterSignature = ''
let historyPage = 0
let historyIndex = []
const pageSize = 48
let batchRecords = []
let targetTimer
let historyButtons = new Map()
let historyRecords = new Map()

function initShortcuts() {
  text(el('#create-shortcut'), isMac ? '⌘↵' : 'Ctrl+↵')
  createButton.setAttribute('aria-keyshortcuts', isMac ? 'Meta+Enter' : 'Control+Enter')
  const reverseKey = isMac ? '⌘↵' : 'Ctrl+↵'
  instructionField.placeholder = `想改哪些地方？（选填，${reverseKey} 反推）`
  reverseButton.setAttribute('aria-keyshortcuts', isMac ? 'Meta+Enter' : 'Control+Enter')
}

function setLibraryExpanded(next) {
  libraryExpanded = Boolean(next)
  workspace.classList.toggle('is-library-expanded', libraryExpanded)
  toggleLibraryButton.setAttribute('aria-pressed', String(libraryExpanded))
  text(toggleLibraryButton, libraryExpanded ? '收起' : '展开')
}

function focusSection(sectionSelector, controlSelector) {
  const section = el(sectionSelector)
  if (!section) return
  section.scrollIntoView({ block: 'nearest', behavior: 'auto' })
  for (const prev of document.querySelectorAll('.form-section.is-targeted')) prev.classList.remove('is-targeted')
  section.classList.add('is-targeted')
  clearTimeout(targetTimer)
  targetTimer = setTimeout(() => section.classList.remove('is-targeted'), 850)
  const control = controlSelector ? el(controlSelector) : undefined
  if (control && !control.disabled && !fields.disabled) control.focus({ preventScroll: true })
  else section.focus({ preventScroll: true })
}

function formatElapsed(seconds) {
  const total = Math.max(0, Math.floor(seconds))
  return total < 60 ? total + ' 秒' : Math.floor(total / 60) + ':' + String(total % 60).padStart(2, '0')
}
function historyRecord(record) {
  const fallback = renderMode(record) === 'canny' ? DEFAULT_STEPS.canny : models[recordModel(record)]?.steps ?? DEFAULT_STEPS.text
  return {
    ...record,
    steps: Number.isFinite(record.steps) && record.steps >= 1 ? record.steps : fallback,
    seconds: Number.isFinite(record.seconds) ? record.seconds : 0
  }
}
function syncRange(input) {
  const min = Number(input.min), max = Number(input.max), value = Number(input.value)
  const percent = max > min ? (value - min) / (max - min) * 100 : 0
  input.style.setProperty('--fill', Math.min(100, Math.max(0, percent)) + '%')
}
function rangeValue(id, valueId, value) {
  const input = el(id)
  if (value !== undefined) {
    input.step = Number(value.toFixed(2)) === value ? '0.01' : 'any'
    input.value = String(value)
  } else if (input.step === 'any') {
    input.step = '0.01'
    input.value = input.valueAsNumber.toFixed(2)
  }
  text(el(valueId), formatScale(input.value))
  syncRange(input)
}
function setLoraScale(input, scale) {
  // Pi can supply values between the slider's normal increments.
  input.min = String(Math.min(0.05, scale))
  input.step = Number.isInteger(scale * 20) ? '0.05' : 'any'
  input.value = String(scale)
  syncRange(input)
}
function loraDescription(record) {
  const styles = recordLoras(record).map(({ id, scale }) => {
    const item = loras.find(lora => lora.id === id)
    return (item?.name || id) + (Number.isFinite(scale) ? ' ' + formatScale(scale) : '') + (item?.available ? '' : '（权重缺失）')
  })
  return styles.length ? '风格 ' + styles.join(' + ') : ''
}
function currentLora(id = loraField.value) {
  return loras.find(item => item.model === model && item.id === id)
}
function selectedLoras() {
  return [
    { id: loraField.value, scale: loraScale.valueAsNumber },
    { id: lora2Field.value, scale: lora2Scale.valueAsNumber }
  ].filter(style => style.id)
}
function updateLoraUI() {
  const id = loraField.value
  const item = currentLora()
  const second = currentLora(lora2Field.value)
  el('#lora-options').hidden = mode === 'canny'
  el('#canny-lora-note').hidden = mode !== 'canny'
  el('#lora-strength').hidden = !id
  el('#lora2-options').hidden = !id || model !== KREA_MODEL
  el('#lora2-strength').hidden = !lora2Field.value
  text(el('#lora2-scale-value'), formatScale(lora2Scale.value))
  text(batchField.querySelector('[value="lora_scale"]'), lora2Field.value ? '第一项 LoRA 强度' : 'LoRA 强度')
  loraHint.hidden = !id
  text(el('#lora-scale-value'), formatScale(loraScale.value))
  let hint = ''
  if (id && !item?.available) hint = '「' + (item?.name || id) + '」权重缺失，请安装权重或改选其他风格。'
  else if (lora2Field.value && !second?.available) hint = '叠加风格权重缺失，请安装权重或取消叠加。'
  else if (id) hint = (item.hint || '已选择该画面风格。') + (item.trigger || second?.trigger ? ' 生成时自动补上触发词。' : '')
  text(loraHint, hint)
}
function syncLoras(value) {
  const items = Array.isArray(value) ? value.filter(item =>
    item && typeof item.id === 'string' && typeof item.name === 'string' &&
    Number.isFinite(item.scale) && typeof item.available === 'boolean'
  ).map(item => ({
    id: item.id, model: recordModel(item), name: item.name, scale: item.scale,
    trigger: typeof item.trigger === 'string' ? item.trigger : '',
    hint: typeof item.hint === 'string' ? item.hint : '', available: item.available
  })) : []
  const signature = JSON.stringify(items)
  if (signature === loraSignature) return
  loraSignature = signature
  loras = items
  showLoras(selectedLoras())
  if (canvasResult) showCanvasResult(canvasResult)
  if (galleryModal.open && modalRecord) renderGalleryModal(modalRecord)
}
function showLoras([first, second]) {
  const selectedLora = first?.id || ''
  const options = [new Option('原始模型（不使用 LoRA）', '')]
  const compatible = loras.filter(item => item.model === model)
  const remaining = new Map(compatible.map(item => [item.id, new Option(item.name + (item.available ? '' : '（权重缺失）'), item.id)]))
  for (const [label, ids] of loraGroups) {
    const group = document.createElement('optgroup')
    group.label = label
    for (const id of ids) {
      if (!remaining.has(id)) continue
      group.append(remaining.get(id))
      remaining.delete(id)
    }
    if (group.childElementCount) options.push(group)
  }
  options.push(...remaining.values())
  if (selectedLora && !compatible.some(item => item.id === selectedLora)) options.push(new Option(selectedLora + '（权重缺失）', selectedLora))
  loraField.replaceChildren(...options)
  loraField.value = selectedLora
  if (first) setLoraScale(loraScale, Number.isFinite(first.scale) ? first.scale : currentLora()?.scale ?? 1)
  const extra = [new Option('不叠加', '')]
  if (model === KREA_MODEL && first) {
    for (const item of compatible) {
      if (item.id !== first.id) extra.push(new Option(item.name + (item.available ? '' : '（权重缺失）'), item.id))
    }
    if (second && !currentLora(second.id)) extra.push(new Option(second.id + '（权重缺失）', second.id))
  }
  lora2Field.replaceChildren(...extra)
  lora2Field.value = second?.id || ''
  if (second) setLoraScale(lora2Scale, Number.isFinite(second.scale) ? second.scale : currentLora(second.id)?.scale ?? 1)
}
function setModel(next) {
  defaultsPending = false
  if (model === next) return
  if (mode === 'canny') {
    setMode('edit')
    view = sourceData ? 'original' : 'result'
  }
  stepsByMode[model] = stepsField.value
  stylesByModel.set(model, selectedLoras())
  model = modelField.value = next
  stepsField.value = stepsByMode[model] ?? models[model].steps
  showLoras(stylesByModel.get(model) ?? defaultLoras.filter(style => currentLora(style.id)?.available))
}
function setMode(next) {
  const bucket = value => value === 'canny' ? 'canny' : model
  if (mode !== next) {
    stepsByMode[bucket(mode)] = stepsField.value
    stepsField.value = stepsByMode[bucket(next)]
  }
  mode = next
  for (const input of modes) input.checked = input.value === mode
}
function setSourcePreview() {
  const has = Boolean(sourceData)
  sourcePreview.hidden = !has
  sourceDropzone.classList.toggle('has-source', has)
  text(uploadLabel, has ? '更换参考图' : '选择参考图')
  for (const image of [sourcePreview, referenceFrame]) {
    if (has) image.src = sourceData
    else image.removeAttribute('src')
  }
}
function clearSourceInput() {
  sourceRevision++
  sourceData = undefined
  sourceLoading = false
  reversed = false
  sourceField.value = ''
  setSourcePreview()
  text(el('#source-name'), DEFAULT_SOURCE_HINT)
}
function captureTemplate() {
  if (!promptField.value.trim()) throw new Error('请先填写画面描述。')
  if (!form.reportValidity()) throw new Error('请检查生成设置。')
  const [width, height] = sizeField.value.split('x').map(Number)
  const record = {
    model, prompt: promptField.value.trim(), width, height, steps: stepsField.valueAsNumber,
    mode: { text: 'text-to-image', edit: 'image-to-image', canny: 'controlnet' }[mode]
  }
  if (seedField.value !== '') record.seed = seedField.valueAsNumber
  if (reviewField.checked) record.review_prompt = reviewPrompt.value.trim() || record.prompt
  if (mode === 'edit') record.image_strength = el('#image-strength').valueAsNumber
  if (mode === 'canny') record.control_strength = el('#control-strength').valueAsNumber
  else if (loraField.value) {
    Object.assign(record, { lora: loraField.value, lora_scale: loraScale.valueAsNumber })
    if (lora2Field.value) Object.assign(record, { lora2: lora2Field.value, lora2_scale: lora2Scale.valueAsNumber })
  }
  return record
}
function restore(record) {
  if (fields.disabled || sourceLoading) return
  if (!supportedModel(record) || !isValidSize(record.width, record.height)) {
    notice = '当前模型或尺寸不支持复用。'
    updateUI()
    return
  }
  if (recordModel(record) === KREA_MODEL && (kreaOption.disabled || renderMode(record) === 'canny')) {
    editDraft('请检查 Krea 2 Turbo 权重和生成模式。')
    return
  }
  if (libraryExpanded) setLibraryExpanded(false)
  clearSourceInput()
  modeChosen = true
  const restoredMode = renderMode(record) || 'text'
  setModel(recordModel(record))
  setMode(restoredMode)
  promptField.value = record.prompt || ''
  instructionField.value = ''
  reviewField.checked = Boolean(record.review_prompt)
  reviewPrompt.value = record.review_prompt && record.review_prompt !== record.prompt ? record.review_prompt : ''
  batchField.value = ''
  setSize(record.width, record.height)
  stepsField.value = record.steps
  seedField.value = Number.isFinite(record.seed) ? record.seed : ''
  rangeValue('#image-strength', '#strength-value', Number.isFinite(record.image_strength) ? record.image_strength : 0.75)
  rangeValue('#control-strength', '#control-value', Number.isFinite(record.control_strength) ? record.control_strength : 0.85)
  const messages = []
  if (restoredMode !== 'text') messages.push('请重新选择参考图。')
  // A Canny record has no LoRA; keep the inactive ordinary-mode choice.
  if (restoredMode !== 'canny') {
    const styles = recordLoras(record)
    const known = styles.filter(style => currentLora(style.id))
    if (known.length < styles.length) messages.push(known.length ? '部分风格已移除，已恢复剩余风格。' : '原风格已移除，已改用原始模型。')
    showLoras(known)
  }
  editDraft(messages.join(' ') || '已复用生成参数。')
  if (restoredMode !== 'text') focusSection('#reference-panel', '#source-image')
  else focusSection('#prompt-panel', '#prompt')
}

function formatRecordMeta(record) {
  const renderKind = renderMode(record)
  const strength = renderKind === 'canny' ? '轮廓 ' + (record.control_strength ?? 0.85) :
    renderKind === 'edit' ? '保留度 ' + (record.image_strength ?? 0.75) : ''
  return [renderKind && MODE_LABELS[renderKind], strength, record.steps + ' 步',
    '种子 ' + (Number.isFinite(record.seed) ? record.seed : '—'), record.seconds.toFixed(1) + ' 秒',
    loraDescription(record), record.group && `分组：${record.group}`, record.hidden === true && '已隐藏',
    isPiJob(record) ? 'Pi 调用' : '', record.batch_index && '批次第 ' + record.batch_index + ' 张',
    timingText(record)].filter(Boolean).join(' · ')
}

function updateVisionReport(report, vision, open) {
  report.hidden = !vision
  report.open = Boolean(vision && open)
  if (!vision) return
  report.dataset.verdict = vision.verdict || ''
  text(report.querySelector('summary'), '视觉复核 · ' + (VERDICTS[vision.verdict] || '待确认'))
  text(report.querySelector('div'), [vision.evidence, vision.fix && '修正建议：' + vision.fix].filter(Boolean).join('\n'))
}

function clearBatch() {
  el('#batch-pair').hidden = true
  batchRecords = []
}
function showCanvasResult(record, openReport = false) {
  if (batchRecords.length && record?.batch_id !== batchRecords[0].batch_id) clearBatch()
  const same = canvasResult?.id === record?.id
  canvasResult = record
  const report = el('#vision-report')
  const vision = record?.vision
  const hero = el('#hero')
  const download = el('#download')
  if (!same || !vision || openReport) updateVisionReport(report, vision, Boolean(vision && openReport))
  else updateVisionReport(report, vision, report.open)
  if (!record) {
    lightbox.close()
    lightbox.querySelector('img').removeAttribute('src')
    hero.removeAttribute('src')
    hero.classList.remove('reveal')
    download.removeAttribute('href')
  } else {
    const src = '/images/' + record.id + '/image.png'
    if (hero.getAttribute('src') !== src) {
      hero.classList.remove('reveal')
      hero.src = src
      if (lightbox.open) lightbox.querySelector('img').src = src
    }
    hero.alt = modelName(record) + ' 生成的图片'
    el('#reuse').hidden = !supportedModel(record)
    download.href = src
    download.download = recordModel(record) + '-' + record.id + '.png'
    text(el('#caption'), modelName(record) + ' · ' + record.width + ' × ' + record.height)
    text(el('#info'), formatRecordMeta(record))
  }
  const nextThumb = historyButtons.get(record?.id)
  if (nextThumb !== currentThumb) {
    currentThumb?.removeAttribute('aria-current')
    nextThumb?.setAttribute('aria-current', 'true')
    currentThumb = nextThumb
  }
  if (openReport) view = 'result'
  paintPreview()
  updateControls()
}

function resetCanvasResult() {
  wantedResult = undefined
  if (canvasResult) showCanvasResult(undefined)
}

function observingExternal() {
  return Boolean(isActive(run?.job) && !run.local)
}

function resetSharedCopyLabel() {
  clearTimeout(sharedCopyTimer)
  sharedCopyTimer = undefined
  text(sharedCopyPromptButton, '复制提示词')
}

function updateSharedSourceThumb(summary) {
  const url = summary.sourceUrl
  if (!url) {
    if (sharedSourceUrl) {
      sharedSourceUrl = ''
      sharedSourceThumb.removeAttribute('src')
    }
    sharedSourceFailed = ''
    sharedSourceThumbButton.hidden = true
    return
  }
  if (url !== sharedSourceUrl) {
    sharedSourceUrl = url
    sharedSourceFailed = ''
    sharedSourceThumb.src = url
  }
  sharedSourceThumbButton.hidden = sharedSourceFailed === url
}

function updateSharedJob() {
  const observing = observingExternal()
  if (sharedJobView.hidden === observing) sharedJobView.hidden = !observing
  if (form.hidden !== observing) form.hidden = observing
  if (!observing) {
    if (observingExternalJob) controlsBody.scrollTop = 0
    observingExternalJob = false
    if (sharedSourceUrl) {
      sharedSourceUrl = ''
      sharedSourceThumb.removeAttribute('src')
    }
    sharedSourceFailed = ''
    sharedSourceThumbButton.hidden = true
    sharedPromptCopy = ''
    if (sharedCopyTimer) resetSharedCopyLabel()
    sharedEffectiveBox.open = false
    return
  }
  if (!observingExternalJob) controlsBody.scrollTop = 0
  observingExternalJob = true
  const summary = sharedJobSummary(run.job, loras)
  sharedPromptCopy = summary.prompt
  text(sharedOrigin, summary.origin)
  sharedOrigin.classList.toggle('pi', summary.isPi)
  sharedAttempt.hidden = summary.attempt !== 2
  sharedCopyPromptButton.hidden = !summary.prompt
  if (!sharedCopyTimer) text(sharedCopyPromptButton, '复制提示词')
  sharedModes.hidden = summary.isVision
  sharedVisionBadge.hidden = !summary.isVision
  if (summary.isVision) text(sharedModeLabel, summary.modeLabel)
  for (const item of sharedModeItems) {
    const current = !summary.isVision && item.dataset.sharedMode === summary.modeKey
    item.classList.toggle('is-current', current)
    if (current) item.setAttribute('aria-current', 'true')
    else item.removeAttribute('aria-current')
  }
  updateSharedSourceThumb(summary)
  text(sharedSourceMeta, summary.sourceMeta)
  const hasStrength = summary.strengthLabel !== null
  sharedStrengthRow.hidden = !hasStrength
  if (hasStrength) {
    text(sharedStrengthLabel, summary.strengthLabel)
    text(sharedStrengthValue, summary.strengthValue)
  }
  text(sharedPromptTitle, summary.promptTitle)
  text(sharedPrompt, summary.prompt)
  sharedEffectiveBox.hidden = !summary.effectivePrompt
  if (summary.effectivePrompt) text(sharedEffectivePrompt, summary.effectivePrompt)
  else {
    text(sharedEffectivePrompt, '')
    sharedEffectiveBox.open = false
  }
  sharedRenderPanel.hidden = summary.isVision
  if (!summary.isVision) {
    text(sharedSize, summary.sizeText || '—')
    text(sharedSteps, summary.stepsText || '—')
    text(sharedSeed, summary.seedText)
    text(sharedLora, modelName(run.job) + ' · ' + summary.loraText)
    sharedGroupRow.hidden = !summary.group
    text(sharedGroup, summary.group)
    sharedHiddenRow.hidden = !summary.hidden
  }
  sharedReviewPanel.hidden = summary.isVision
  if (!summary.isVision) {
    text(sharedReviewState, summary.reviewEnabled ? '已开启' : '未开启')
    sharedReviewState.classList.toggle('is-on', summary.reviewEnabled)
    text(sharedReviewDetail, summary.reviewDetail)
    sharedFirstNote.hidden = !summary.firstSummary
    text(sharedFirstNote, summary.firstSummary)
  }
}

const MODAL_MAX_ZOOM = 4
function clampModalZoom(value) {
  return Math.min(MODAL_MAX_ZOOM, Math.max(1, Number.isFinite(value) ? value : 1))
}
function syncModalZoomControls(zoom = modalZoom) {
  modalZoomOutButton.disabled = zoom <= 1
  modalZoomResetButton.disabled = zoom <= 1
  modalZoomInButton.disabled = zoom >= MODAL_MAX_ZOOM
  text(modalZoomResetButton, Math.round(zoom * 100) + '%')
}
function modalStageInnerSize() {
  const rect = modalStage.getBoundingClientRect()
  const style = getComputedStyle(modalStage)
  const px = value => parseFloat(value) || 0
  return {
    width: Math.max(0, rect.width - px(style.paddingLeft) - px(style.paddingRight) - px(style.borderLeftWidth) - px(style.borderRightWidth)),
    height: Math.max(0, rect.height - px(style.paddingTop) - px(style.paddingBottom) - px(style.borderTopWidth) - px(style.borderBottomWidth))
  }
}
function resetModalPan() {
  const pan = modalPan
  modalPan = undefined
  if (pan && modalStage.hasPointerCapture?.(pan.pointerId)) {
    try { modalStage.releasePointerCapture(pan.pointerId) } catch { /* already released */ }
  }
  modalStage.classList.remove('is-panning')
}
function resetModalWheel() {
  modalWheelDelta = 0
  clearTimeout(modalWheelTimer)
  modalWheelTimer = undefined
}
function applyModalZoom(nextZoom, { anchorX, anchorY } = {}) {
  const zoom = clampModalZoom(nextZoom)
  modalZoom = zoom
  syncModalZoomControls(zoom)
  resetModalPan()
  if (zoom === 1) {
    modalZoomPending = false
    modalZoomAnchor = undefined
    resetModalWheel()
    modalStage.classList.remove('is-zoomed', 'is-panning')
    modalImage.style.removeProperty('width')
    modalImage.style.removeProperty('height')
    modalStage.scrollLeft = 0
    modalStage.scrollTop = 0
    return
  }
  const naturalWidth = modalImage.naturalWidth
  const naturalHeight = modalImage.naturalHeight
  const inner = modalStageInnerSize()
  const base = naturalWidth && naturalHeight && modalImage.complete ?
    fitBox(naturalWidth, naturalHeight, inner.width, inner.height) : undefined
  if (!base) {
    modalZoomPending = true
    modalZoomAnchor = { anchorX, anchorY }
    return
  }
  modalZoomPending = false
  modalZoomAnchor = undefined
  const stageRect = modalStage.getBoundingClientRect()
  const pointX = Number.isFinite(anchorX) ? anchorX : stageRect.left + modalStage.clientLeft + modalStage.clientWidth / 2
  const pointY = Number.isFinite(anchorY) ? anchorY : stageRect.top + modalStage.clientTop + modalStage.clientHeight / 2
  const before = modalImage.getBoundingClientRect()
  const ratioX = before.width > 0 ? Math.min(1, Math.max(0, (pointX - before.left) / before.width)) : 0.5
  const ratioY = before.height > 0 ? Math.min(1, Math.max(0, (pointY - before.top) / before.height)) : 0.5
  modalStage.classList.add('is-zoomed')
  modalImage.style.width = (base.width * zoom) + 'px'
  modalImage.style.height = (base.height * zoom) + 'px'
  const after = modalImage.getBoundingClientRect()
  if (after.width > 0) {
    modalStage.scrollLeft += after.left + ratioX * after.width - pointX
    modalStage.scrollTop += after.top + ratioY * after.height - pointY
  }
}
function resetModalZoom() {
  modalZoomPending = false
  modalZoomAnchor = undefined
  applyModalZoom(1)
}

function renderGalleryModal(record) {
  modalRecord = record
  if (modalZoomRecordId !== record.id) {
    modalZoomRecordId = record.id
    resetModalZoom()
  }
  const ids = visibleHistoryRecords().map(record => record.id)
  const index = ids.indexOf(record.id)
  const src = '/images/' + record.id + '/image.png'
  if (modalImage.getAttribute('src') !== src) modalImage.src = src
  modalImage.alt = modelName(record) + ' 历史图片'
  text(el('#modal-caption'), modelName(record) + ' · ' + record.width + ' × ' + record.height)
  text(el('#modal-index'), index >= 0 ? `${index + 1} / ${ids.length}` : '')
  text(el('#modal-info'), formatRecordMeta(record))
  const promptEl = el('#modal-prompt')
  const promptText = typeof record.prompt === 'string' ? record.prompt.trim() : ''
  promptEl.hidden = !promptText
  text(promptEl, promptText)
  modalReuseButton.hidden = !supportedModel(record)
  modalDownload.href = src
  modalDownload.download = recordModel(record) + '-' + record.id + '.png'
  updateVisionReport(el('#modal-vision-report'), record.vision, false)
  modalPrevButton.disabled = index <= 0
  modalNextButton.disabled = index < 0 || index >= ids.length - 1
  updateControls()
}

function openGalleryModal(record) {
  if (!record) return
  if (!galleryModal.open) modalOpener = document.activeElement
  modalActionFocus = false
  renderGalleryModal(record)
  if (!galleryModal.open) galleryModal.showModal()
}

function closeGalleryModal({ preserveFocus = false } = {}) {
  modalActionFocus = preserveFocus
  if (galleryModal.open) galleryModal.close()
  else cleanupGalleryModal()
}

function cleanupGalleryModal() {
  modalRecord = undefined
  modalZoomRecordId = undefined
  resetModalZoom()
  modalImage.removeAttribute('src')
  modalDownload.removeAttribute('href')
  const shouldRestore = !modalActionFocus && modalOpener?.isConnected
  const opener = modalOpener
  modalOpener = undefined
  modalActionFocus = false
  updateControls()
  if (shouldRestore) opener.focus({ preventScroll: true })
  requestPoll()
}

function stepGalleryModal(delta) {
  if (!galleryModal.open || !modalRecord) return
  const records = visibleHistoryRecords()
  const index = records.findIndex(record => record.id === modalRecord.id)
  const next = index < 0 ? undefined : records[index + delta]
  if (!next) return
  renderGalleryModal(next)
  historyButtons.get(next.id)?.scrollIntoView({ block: 'nearest', inline: 'nearest' })
}

async function api(path, body, timeout = 7000) {
  const options = { redirect: 'error', signal: AbortSignal.timeout(timeout) }
  if (body !== undefined) Object.assign(options, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  const response = await fetch('/api/' + path, options)
  const result = await response.json().catch(() => undefined)
  if (!response.ok) {
    const error = new Error(typeof result?.detail === 'string' ? result.detail :
      response.status === 422 ? '参数未通过校验，请检查图片和生成设置。' : `Studio 请求失败（${response.status}）。`)
    error.status = response.status
    throw error
  }
  if (result === undefined) throw new Error('Studio 返回了无法读取的响应。')
  return result
}
function errorText(error) {
  return error?.name === 'TimeoutError' ? '本机服务响应超时，请稍后重试。' : error?.message || '本机服务暂不可用。'
}

function paintPreview() {
  const hasSource = Boolean(sourceData)
  const canny = hasSource && mode === 'canny'
  const supported = capabilities.canny_preview === true
  if (!hasSource) view = 'result'
  else if ((!canny || !supported) && (view === 'edges' || view === 'overlay')) view = 'original'
  const result = view === 'result'
  const frame = view === 'overlay' && !outline?.ready ? 'original' : view
  const pending = canny && online && outline && !outline.ready && !outline.error
  const rendering = previewGenerating(run, canvasResult, wantedResult)
  const showResult = result && Boolean(canvasResult) && !rendering
  const size = sizeField.value.replace('x', ' × ')
  el('#view-switch').hidden = !hasSource
  for (const button of viewButtons) {
    const name = button.dataset.view
    button.hidden = (!canny || !supported) && (name === 'edges' || name === 'overlay')
    const pressed = String(name === view)
    if (button.getAttribute('aria-pressed') !== pressed) button.setAttribute('aria-pressed', pressed)
  }
  el('#inspect-source').hidden = !hasSource
  text(el('#inspect-source'), canny && supported ? '查看轮廓预览' : '查看参考图')
  el('#inspect-size').hidden = !canny || !supported
  if (canvas.dataset.view !== frame) canvas.dataset.view = frame
  canvas.toggleAttribute('data-outline-ready', Boolean(outline?.ready))
  canvas.classList.toggle('is-scanning', Boolean(pending && view !== 'original' && !result))
  canvas.classList.toggle('is-rendering', rendering)
  el('#result-picture').hidden = el('#image-tools').hidden = el('#metadata').hidden = !showResult
  el('#empty').hidden = result ? showResult : frame !== 'edges' || Boolean(outline?.ready)
  text(el('#empty-title'), !result ? (pending ? '正在提取轮廓' : '暂无轮廓图') : rendering ? '正在生成成图' : '这里会显示本次成图')
  text(el('#empty-detail'), !result ? '也可以切回原图查看参考。' : rendering ? '可在左侧或顶部查看当前采样进度。' : '生成新图后会显示在这里；点击右侧图库可弹窗查看历史图片。')

  let note = '未裁切的原始参考图。'
  if (canny) {
    if (!supported) note = '本机服务暂不支持轮廓预览；可查看原图。'
    else if (outline?.error) note = outline.error
    else if (view === 'original') note = `未裁切的原始参考图。轮廓与叠加按 ${size} 居中裁切。`
    else if (outline?.ready) {
      const kind = view === 'edges' ? '实际用于 Canny 的边缘图' : '居中裁切的参考图与青色边缘线'
      const strength = el('#control-strength').valueAsNumber === 0 ? '强度为 0，生成时不施加轮廓控制。' : '控制强度不改变边缘图。'
      note = `${size} · ${kind}。${strength}`
    } else note = online ? `正在为 ${size} 提取轮廓…` : '等待本机服务重新连接。'
  }
  el('#preview-note').hidden = result
  text(el('#preview-status'), result ? '' : note)
  el('#retry-preview').hidden = !outline?.error || !online
}

function syncPreview() {
  const target = outlineTarget({ mode, source: sourceData, sourceRevision, size: sizeField.value, capabilities })
  if (target?.key !== outline?.key) {
    clearTimeout(outlineTimer)
    outlineTimer = undefined
    outline = target && { key: target.key }
    cropFrame.removeAttribute('src')
    edgeFrame.removeAttribute('src')
    canvas.style.removeProperty('--outline')
  }
  paintPreview()
  if (!outline || outline.ready || outline.error || !online || outlineFlight || outlineTimer !== undefined) return
  const current = outline
  outlineTimer = setTimeout(() => {
    outlineTimer = undefined
    if (outline === current && online) void loadOutline(current, target.body)
  }, 140)
}

async function loadOutline(current, body) {
  // Serialize requests: a browser abort does not necessarily stop work at the server.
  outlineFlight = current
  try {
    const { crop, edges } = await api('canny-preview', body, 15000)
    if (current !== outline) return
    if (!/^data:image\/(?:jpeg|png);base64,[A-Za-z0-9+/]+={0,2}$/.test(crop) ||
        !/^data:image\/png;base64,[A-Za-z0-9+/]+={0,2}$/.test(edges)) throw new Error('本机服务未返回可用的轮廓图。')
    cropFrame.src = crop
    edgeFrame.src = edges
    await Promise.all([cropFrame.decode(), edgeFrame.decode()])
    if (current !== outline) return
    if ([cropFrame, edgeFrame].some(img => img.naturalWidth !== body.width || img.naturalHeight !== body.height)) {
      throw new Error('轮廓预览尺寸不正确，请重试。')
    }
    canvas.style.setProperty('--outline', `url("${edges}")`)
    current.ready = true
  } catch (error) {
    if (current === outline) current.error = '无法预览轮廓：' + errorText(error)
  } finally {
    outlineFlight = undefined
    syncPreview()
  }
}

function updateSelection(updateTiles = false) {
  const count = marked?.size || 0
  const size = historyButtons.size
  const selection = el('#select-history')
  selection.disabled = clearing || !size
  selection.setAttribute('aria-pressed', String(Boolean(marked)))
  text(selection, marked ? '退出' : '选择')
  selection.setAttribute('aria-label', marked ? '退出选择图片' : '选择图片')
  el('#history-actions').hidden = !marked
  el('#compare').disabled = clearing || count !== 2
  el('#select-all').disabled = clearing
  const visibleIds = visibleGalleryIds()
  text(el('#select-all'), visibleIds.length && visibleIds.every(id => marked?.has(id)) ? '取消全选' : '本页全选')
  const disabled = historyActionsDisabled({ online, busy: clearing, count })
  const selected = marked ? [...marked].map(id => historyRecords.get(id)) : []
  el('#clear-history').disabled = el('#group-history').disabled = el('#hide-history').disabled = disabled
  text(el('#hide-history'), count && selected.every(record => record?.hidden === true) ? '取消隐藏' : '隐藏')
  text(el('#clear-history'), '删除 (' + count + ')')
  if (!updateTiles) return
  for (const [id, button] of historyButtons) {
    if (button.disabled !== clearing) button.disabled = clearing
    if (marked) {
      const pressed = String(marked.has(id))
      if (button.getAttribute('aria-pressed') !== pressed) button.setAttribute('aria-pressed', pressed)
    } else if (button.hasAttribute('aria-pressed')) button.removeAttribute('aria-pressed')
  }
}
function historyButton(record, fresh) {
  const button = document.createElement('button')
  button.type = 'button'
  button.dataset.id = record.id
  if (fresh) button.className = 'is-new'
  const image = new Image()
  image.alt = ''
  image.loading = 'lazy'
  image.decoding = 'async'
  image.src = '/images/' + record.id + '/thumb.jpg'
  const time = document.createElement('span')
  time.className = 'thumb-time'
  const created = new Date(record.created * 1000)
  time.textContent = created.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
  const fromPi = isPiJob(record)
  const modeName = MODE_LABELS[renderMode(record)]
  const label = [modelName(record), modeName, created.toLocaleString(), fromPi && 'Pi 调用',
    record.group, record.hidden === true && '已隐藏'].filter(Boolean).join(' · ')
  button.title = [label, supportedModel(record) && record.prompt, loraDescription(record)].filter(Boolean).join(' · ')
  button.setAttribute('aria-label', label)
  button.append(image, time)
  if (record.hidden === true || fromPi || renderMode(record) === 'canny') {
    const tag = document.createElement('span')
    tag.className = 'thumb-tag'
    tag.textContent = record.hidden === true ? '已隐藏' : fromPi ? 'Pi' : 'Canny'
    button.append(tag)
  }
  button.onclick = () => {
    if (marked) {
      if (marked.has(record.id)) marked.delete(record.id)
      else marked.add(record.id)
      updateSelection(true)
      return
    }
    openGalleryModal(historyRecords.get(record.id))
  }
  return button
}
function visibleGalleryIds() {
  return [...gallery.querySelectorAll('button[data-id]')].map(button => button.dataset.id)
}
function visibleHistoryRecords() {
  return [...historyRecords.values()]
}
function pageInfo(index) {
  const groups = historyGroups(index)
  const ungrouped = index.filter(record => !record.group).length
  const fallback = 'all'
  const groupExists = groups.some(({ group }) => 'group:' + group === historyFilter)
  const useDefault = !historyFilterChosen || (historyFilter.startsWith('group:') && !groupExists)
  const filter = useDefault ? fallback : historyFilter
  const visible = filterHistoryRecords(index, groups.length ? filter : 'all')
  const pages = Math.max(1, Math.ceil(visible.length / pageSize))
  const page = Math.min(historyPage, pages - 1)
  return { groups, ungrouped, useDefault, filter, pages, page, items: visible.slice(page * pageSize, (page + 1) * pageSize) }
}
function renderGallery(info) {
  const { groups, ungrouped, useDefault, filter, pages, page } = info
  historyFilter = filter
  if (useDefault) historyFilterChosen = false
  historyPage = page
  const total = historyIndex.length
  const signature = JSON.stringify([total, ungrouped, groups])
  if (signature !== historyFilterSignature) {
    historyFilterSignature = signature
    const options = [
      { value: 'all', label: '全部', count: total },
      { value: 'default', label: '默认', count: ungrouped },
      ...groups.map(({ group, count }) => ({ value: 'group:' + group, label: group, count }))
    ]
    libraryFilter.replaceChildren(...options.map(({ value, label, count }) => new Option(label + ' · ' + count + ' 张', value)))
    el('#history-groups').replaceChildren(...groups.map(({ group }) => new Option(group, group)))
  }
  libraryFilterRow.hidden = !groups.length
  libraryFilter.value = groups.length ? filter : 'all'
  el('#gallery-pages').hidden = pages <= 1
  text(el('#page-count'), `${page + 1} / ${pages}`)
  el('#page-back').disabled = page === 0
  el('#page-next').disabled = page === pages - 1
  gallery.replaceChildren(...historyButtons.values())
  const empty = el('#history-empty')
  empty.hidden = Boolean(historyRecords.size)
  text(empty, !total ? '还没有生成记录。' : '默认里还没有图片。')
  text(el('#history-size'), total + ' 张')
}

function compareRecords(records) {
  openComparison(records, restore)
  updateControls()
}
function compareBatch() {
  const left = batchRecords[el('#batch-a').selectedIndex]
  const right = batchRecords[el('#batch-b').selectedIndex]
  if (left && right && left !== right) compareRecords([left, right])
}
el('#compare-batch').onclick = compareBatch
el('#batch-a').onchange = el('#batch-b').onchange = () => {
  el('#compare-batch').disabled = el('#batch-a').value === el('#batch-b').value
}
async function showBatch(job) {
  const records = await api('history/page', { ids: job.batch_ids, show_hidden: showHidden || job.hidden === true })
  if (run?.job.id !== job.id || canvasResult?.id !== job.batch_ids.at(-1) || records.length < 2) return
  batchRecords = records.map(historyRecord)
  for (const select of [el('#batch-a'), el('#batch-b')]) {
    select.replaceChildren(...records.map(item => new Option(
      '#' + item.batch_index + ' · ' + item[item.batch.field], item.id)))
  }
  el('#batch-b').selectedIndex = records.length - 1
  el('#compare-batch').disabled = false
  el('#batch-pair').hidden = false
  if (job.state === 'done' && !document.querySelector('dialog[open]')) compareBatch()
}
async function loadResult(expected, epoch) {
  const id = wantedResult
  let record
  try { record = historyRecord(await api('history/' + id)) }
  catch (error) { if (error.status !== 404) throw error }
  if (expected !== revision || epoch !== historyEpoch || id !== wantedResult) return
  wantedResult = undefined
  if (record && (!record.hidden || showHidden || sessionHiddenResult === id)) {
    showCanvasResult(record, true)
    if (run?.local && run.job.batch_ids?.length > 1) {
      void showBatch(run.job).catch(() => { notice = '批量对照载入失败，可在图库选择两张图对比。' })
    }
  } else paintPreview()
}

async function refreshHistory(expected, expectedHistory, reuseIndex) {
  const current = () => expected === revision && !clearing && expectedHistory === historyEpoch
  const indexed = capabilities.gallery_index
  const path = indexed ? 'gallery' : 'history'
  const data = reuseIndex ? historyIndex : await api(path + (showHidden ? '?show=1' : ''))
  if (!current()) return false
  if (!Array.isArray(data)) throw new Error('Studio 未返回有效的图库。')
  const index = data.filter(item => isJobId(item?.id))
  const info = pageInfo(index)
  const missing = info.items.filter(item => !indexed || !historyRecords.has(item.id) || historyRecords.get(item.id).version !== item.version)
  const fresh = indexed && missing.length ?
    await api('history/page', { ids: missing.map(item => item.id), show_hidden: showHidden }) : missing
  if (!current()) return false
  let privateRecord
  if (sessionHiddenResult && canvasResult?.id === sessionHiddenResult && !index.some(item => item.id === sessionHiddenResult)) {
    try {
      privateRecord = historyRecord(await api('history/' + sessionHiddenResult))
    } catch (error) {
      if (error.status !== 404) throw error
    }
    if (!current()) return false
  }
  const updates = new Map(fresh.map(item => [item.id, historyRecord(item)]))
  const records = new Map()
  const buttons = new Map()
  for (const item of info.items) {
    const record = updates.get(item.id) || historyRecords.get(item.id)
    if (!record || (record.version !== item.version && !updates.has(item.id))) continue
    record.version = item.version
    records.set(item.id, record)
    const previous = historyButtons.get(item.id)
    buttons.set(item.id, previous && !updates.has(item.id) ? previous : historyButton(record, historyLoaded && !previous))
  }
  if (marked && [...marked].some(id => !records.has(id))) {
    clearDialog.close()
    groupDialog.close()
    marked = new Set([...marked].filter(id => records.has(id)))
  }
  if (!records.size) marked = undefined
  const focusedId = gallery.contains(document.activeElement) && document.activeElement.dataset.id
  if (batchRecords.some(record => !record.hidden && !index.some(item => item.id === record.id))) clearBatch()
  historyIndex = index
  historyRecords = records
  historyButtons = buttons
  renderGallery(info)
  if (canvasResult) {
    const summary = index.find(item => item.id === canvasResult.id)
    if (summary) showCanvasResult(records.get(summary.id) || { ...canvasResult, ...summary })
    else showCanvasResult(privateRecord)
  }
  if (galleryModal.open && modalRecord) {
    const updated = records.get(modalRecord.id) || (canvasResult?.id === modalRecord.id ? canvasResult : undefined)
    if (updated) renderGalleryModal(updated)
    else closeGalleryModal()
  }
  historyLoaded = true
  updateSelection(true)
  if (focusedId && document.activeElement === document.body) historyButtons.get(focusedId)?.focus({ preventScroll: true })
  return true
}

function changePage(page) {
  marked = undefined
  historyPage = page
  historyButtons.clear()
  historyRecords.clear()
  gallery.scrollTop = 0
  gallery.replaceChildren()
  historyEpoch++
  historyLoaded = false
  updateSelection(true)
  requestPoll()
}

function blockReason() {
  if (!online) return observed ? '等待本机服务重新连接。' : '正在连接本机服务。'
  if (isActive(run?.job)) return '当前任务结束后可继续编辑。'
  if (clearing) return '正在更新图库。'
  if (sourceLoading) return '正在读取参考图。'
  if (model === KREA_MODEL && kreaOption.disabled) return '请检查 Krea 2 Turbo Q4 权重和 mflux 命令。'
  if (promptField.validity.customError) return promptField.validationMessage
  const reason = renderBlock(mode, sourceData, capabilities)
  if (reason) return reason
  if (mode !== 'canny' && loraField.value && !currentLora()?.available) return '所选 LoRA 权重缺失。'
  if (mode !== 'canny' && lora2Field.value && !currentLora(lora2Field.value)?.available) return '叠加 LoRA 权重缺失。'
  if (reviewField.checked && !capabilities.vision) return '视觉模型不可用；请取消勾选复核或检查本地模型。'
  return ''
}
function updateControls() {
  cannyMode.disabled = model !== DEFAULT_MODEL
  cannyMode.parentElement.title = cannyMode.disabled ? 'Canny 控轮廓仅支持 Z-Image-Turbo' : ''
  const activeModel = isActive(run?.job) && run.kind === 'render' ? run.job.model ?? model : model
  const precision = models[activeModel]?.precision
  text(el('#precision'), precision ? 'MLX · ' + precision : 'MLX')
  updateLoraUI()
  updateBudget(capabilities.prompt_tokens ? promptField.value : '', mode, loraField.value, model, lora2Field.value)
  batchField.parentElement.hidden = !capabilities.batch
  if (!capabilities.batch) batchField.value = ''
  const batch = syncBatch(mode, Boolean(currentLora()))
  reviewPrompt.hidden = !reviewField.checked
  const active = isActive(run?.job)
  const blocked = active || clearing
  if (fields.disabled !== blocked) fields.disabled = blocked
  createButton.hidden = active
  createButton.disabled = Boolean(blockReason())
  el('#reuse').disabled = blocked || sourceLoading || !canvasResult
  useAsSourceButton.disabled = blocked || sourceLoading || !canvasResult
  const comparison = el('.cmp-dialog[open] .cmp-reuse')
  if (comparison) comparison.disabled = blocked || sourceLoading
  modalReuseButton.disabled = blocked || sourceLoading || !modalRecord
  modalUseAsSourceButton.disabled = blocked || sourceLoading || !modalRecord
  el('#clear-source').hidden = !sourceData && !sourceLoading
  el('#image-settings').hidden = mode !== 'edit'
  el('#canny-settings').hidden = mode !== 'canny'
  el('#reverse-box').hidden = !sourceData
  el('#reverse-badge').hidden = !sourceData
  reverseButton.disabled = !online || blocked || sourceLoading || !sourceData || !capabilities.vision
  text(el('#reverse-hint'), capabilities.vision ? '反推成功后替换下方草稿，可编辑；不会自动生图。' : '本地 Qwen3-VL 不可用，可直接手写提示词。')
  reviewField.disabled = !capabilities.vision && !reviewField.checked
  text(el('#review-hint'), capabilities.vision ? '可单独填写复核要求' : 'Qwen3-VL 不可用，可直接生图')
  const modeHelp = {
    text: sourceData ? '只使用提示词；参考图可用于反推，不会送去生图。' : '只使用提示词，不需要参考图。',
    edit: '以原图像素为起点，适合保留原貌或细节。',
    canny: '从参考图提取边缘，按目标画幅居中裁切；不锁定原色。'
  }
  text(el('#mode-hint'), (online && ((mode === 'canny' && !capabilities.controlnet_canny) ||
    (mode === 'edit' && !capabilities.image_to_image))) ? renderBlock(mode, sourceData, capabilities) : modeHelp[mode])
  const label = { text: '生成图片', edit: '生成改绘', canny: '用 Canny 生成' }
  text(createLabel, batch ? '顺序生成 ' + batch.values.length + ' 张' : label[mode])
  updateSelection()
}
function updateWorkflow() {
  const job = run?.job
  const active = isActive(job)
  const cells = workflowNodes({ mode, hasSource: Boolean(sourceData), sourceLoading, hasPrompt: Boolean(promptField.value.trim()),
    reversed, review: reviewField.checked }, run)
  let activeNode
  for (const { key, item, link, icon, status, title: label, number } of nodes) {
    const [state, title] = cells[key]
    if (item.dataset.state !== state) item.dataset.state = state
    text(status, title)
    text(icon, nodeIcons[state] || number)
    const tip = `${number} ${label}：${title}`
    if (link.title !== tip) link.title = tip
    if (state === 'running') {
      activeNode = number + ' / ' + label
      if (link.getAttribute('aria-current') !== 'step') link.setAttribute('aria-current', 'step')
    } else if (link.hasAttribute('aria-current')) link.removeAttribute('aria-current')
  }
  el('#run-node').hidden = !activeNode
  text(el('#run-node'), activeNode || '')
  const origin = run ? (isPiJob(job) ? 'Pi 调用' : run.local ? '本页任务' : 'Studio 任务') : '当前草稿'
  text(el('#workflow-origin'), origin)
  el('#workflow-origin').classList.toggle('pi', isPiJob(job))
  document.body.classList.toggle('has-active-run', active)
  cancelButton.hidden = !active || (!job.id && !(run.local && capabilities.client_cancellation))
  cancelButton.disabled = !online || cancelling === run || job?.state === 'stopping'
  text(cancelButton, run?.kind === 'reverse' ? '取消反推' : run?.kind === 'vision' ? '取消看图' : '取消生成')
  const step = sampling(job)
  progress.hidden = !step
  if (step) {
    if (progress.max !== step.total) progress.max = step.total
    if (progress.value !== step.step || !progress.hasAttribute('value')) progress.value = step.step
  } else if (progress.hasAttribute('value')) progress.removeAttribute('value')
  const meta = el('#run-meta')
  const details = []
  if (step) details.push(`${step.step} / ${step.total} 步`)
  if (job?.attempt === 2) details.push('补画 1 / 1')
  if (job?.batch) details.push(`第 ${job.batch_index} / ${job.batch.values.length} 张`)
  if (active && Number.isFinite(job.created)) {
    const elapsed = Date.now() / 1000 - job.created
    details.push('已用 ' + formatElapsed(elapsed))
    if (job.state === 'generating') {
      const eta = estimatedSeconds(job, historyRecords.values())
      const remaining = eta * (job.batch?.values.length || 1) - elapsed
      if (remaining > 0 && job.batch?.field !== 'steps') details.push('约余 ' + formatElapsed(remaining))
    }
  }
  if (!active && Number.isFinite(job?.elapsed_seconds)) details.push('共用 ' + formatElapsed(job.elapsed_seconds))
  meta.hidden = !details.length
  text(meta, details.join(' · '))
  let message = notice
  if (!message && isTerminal(job) && job?.batch_ids?.length) {
    const count = '已保存 ' + job.batch_ids.length + ' 张' + (job.hidden ? '（已隐藏）' : '')
    message = [job.state === 'cancelled' ? '已取消剩余任务' : job.message, count].filter(Boolean).join(' · ')
  }
  if (active && !message) message = run.cancelMessage || (cancelling === run ? '已请求取消，等待本机服务确认。' : STATE_LABELS[job.state] || '任务进行中')
  if (!message && job?.state === 'done') {
    message = run.kind === 'reverse' ? '反推完成。检查或修改提示词，再点击生成。' :
      run.kind === 'vision' ? '独立看图已完成，没有生成图片。' :
        job.hidden === true ? '成图已保存，默认图库不显示。' : '成图已保存，可在预览或图库查看。'
  }
  if (!message && job?.state === 'cancelled') {
    message = resultImageId(job) ? '已取消补画，首图已保存。' : job.message || '任务已取消。'
  }
  if (!message && job?.state === 'error') message = job.message || '任务未完成。'
  if (!message) message = blockReason() || '写提示词，或上传参考图开始。'
  text(feedback, message)
}
function updateUI() {
  updateControls()
  updateWorkflow()
  updateSharedJob()
  syncPreview()
}
function editDraft(message = '') {
  notice = message
  if (isTerminal(run?.job)) run = undefined
  updateUI()
}

function matches(target, snapshot) {
  return Boolean(snapshot && target && ((target.job.id && snapshot.id === target.job.id) ||
    (target.local && target.job.client_id && snapshot.client_id === target.job.client_id)))
}
function applyJob(target, job) {
  if (target.kind === 'reverse' && job.state === 'done') {
    const answer = reverseAnswer(job)
    if (!answer || target.sourceRevision !== sourceRevision) job = { ...job, state: 'error', message: '没有可用的反推稿，原提示词未修改。' }
    else {
      promptField.value = answer
      reversed = true
    }
  }
  const active = isActive(job)
  const fromCancel = document.activeElement === cancelButton
  const wasActive = isActive(target.job)
  target.phase = jobPhase(job, target.kind, target)
  target.job = { ...job, client_id: job.client_id ?? target.job.client_id }
  target.checking = false
  run = target
  if (active && target.kind === 'render') resetCanvasResult()
  if (target.local && target.kind === 'render' && !target.jobAccepted && isJobId(job.id)) {
    target.jobAccepted = true
    hideResultField.checked = false
  }
  if (!active) {
    if (cancelling === target) cancelling = undefined
    const imageId = resultImageId(job)
    if (isJobId(imageId)) {
      if (job.state === 'done' && job.id !== canvasResult?.batch_id) clearBatch()
      wantedResult = imageId
      sessionHiddenResult = target.local && job.hidden === true ? imageId : undefined
    }
  }
  updateUI()
  if (wasActive && !active && (fromCancel || (target.restoreFocus && document.activeElement === document.body))) {
    if (target.kind === 'reverse' && job.state === 'done') focusSection('#prompt-panel', '#prompt')
    else (target.kind === 'reverse' ? reverseButton : createButton).focus({ preventScroll: true })
  }
}
function followSharedJob(job) {
  if (!isJobId(job?.id)) return
  const target = { kind: job.mode === 'vision' ? 'vision' : 'render', job: {}, local: false }
  notice = ''
  applyJob(target, job)
}
async function reconcileJob(snapshot, expected) {
  const target = run
  const changed = observed && snapshot?.id !== seenJob
  const shouldFollow = isJobId(snapshot?.id) && (isActive(snapshot) || changed)
  observed = true
  if (target && isActive(target.job)) {
    const matched = matches(target, snapshot)
    if (!target.job.id && !matched) {
      if (target.checking && Date.now() >= (target.recoverAfter || 0) && !cancelling) void cancelJob(target, true)
      return
    }
    let job = snapshot
    if (!matched || (target.kind === 'reverse' && snapshot.state === 'done')) {
      const id = target.job.id || snapshot.id
      const kind = target.kind
      try { job = await api('jobs/' + id) }
      catch (error) {
        if (error.status !== 404) return
        job = { ...target.job, id, state: 'error', message: kind === 'reverse' && matched ? '无法读取反推结果，原提示词未修改。' : '服务找不到该任务，可能已重启。' }
      }
      if (expected !== revision || run !== target) return
    }
    if (!matched && !isActive(job) && shouldFollow) {
      // Retain the already published image but keep the workflow on the current server job.
      applyJob(target, job)
      followSharedJob(snapshot)
      seenJob = snapshot.id
    } else {
      applyJob(target, job)
      if (matched) seenJob = snapshot.id
    }
    return
  }
  if (matches(target, snapshot)) {
    // A POST with a lost response may finish just before cancellation reaches it.
    if (!target.job.id && (snapshot.state === 'done' || isActive(snapshot))) {
      if (target.kind === 'reverse' && snapshot.state === 'done') {
        try { snapshot = await api('jobs/' + snapshot.id) }
        catch { return }
        if (expected !== revision || run !== target) return
      }
      applyJob(target, snapshot)
    }
  } else if (shouldFollow) followSharedJob(snapshot)
  seenJob = snapshot?.id
}
function requestPoll() {
  if (polling) pollSoon = true
  else {
    clearTimeout(pollTimer)
    pollTimer = setTimeout(poll, 0)
  }
}
async function poll() {
  const expected = revision
  polling = true
  try {
    let status
    try { status = await api('status') }
    catch {
      if (expected === revision) {
        online = false
        el('#connection').classList.remove('online')
        text(el('#connection'), '重新连接中…')
        updateUI()
      }
      return
    }
    if (expected !== revision) return
    online = true
    capabilities = status.capabilities || {}
    el('#connection').classList.add('online')
    text(el('#connection'), '本机已连接')
    models = status.models || {}
    kreaOption.disabled = !models[KREA_MODEL]?.available
    text(kreaOption, 'Krea 2 Turbo · Q4' + (kreaOption.disabled ? '（未就绪）' : ''))
    syncLoras(status.loras)
    defaultLoras = status.default_loras ?? loras.filter(item => item.id === status.default_lora)
    if (defaultsPending && status.default_lora !== undefined && (status.default_model === DEFAULT_MODEL ||
        (status.default_model === KREA_MODEL && !kreaOption.disabled))) {
      setModel(status.default_model)
    }
    await reconcileJob(status.job, expected)
    if (expected !== revision) return
    updateUI()
    const expectedHistory = historyEpoch
    if (!clearing && wantedResult) {
      try { await loadResult(expected, expectedHistory) }
      catch { if (expected === revision) text(feedback, '成图已保存，正在重试载入预览。') }
    }
    // Keep the current page stable while selecting or viewing its last item.
    const browsing = marked?.size || galleryModal.open
    const changed = !capabilities.history_revision || historyRevision !== status.history_revision
    if (!clearing && (!historyLoaded || (!browsing && changed))) {
      try {
        const reuseIndex = capabilities.gallery_index && historyRevision !== undefined && historyRevision === status.history_revision
        if (await refreshHistory(expected, expectedHistory, reuseIndex)) historyRevision = status.history_revision
      } catch {
        if (expected === revision && expectedHistory === historyEpoch && !historyLoaded) text(el('#history-empty'), '未能载入图库，将自动重试。')
      }
    }
  } finally {
    polling = false
    const delay = pollSoon ? 0 : isActive(run?.job) ? 780 : 3200
    pollSoon = false
    pollTimer = setTimeout(poll, delay)
  }
}

async function submit(kind, payload, button) {
  const client = capabilities.client_cancellation ? studioClientId() : undefined
  const owner = {
    local: true, kind, mode, review: Boolean(payload.review_prompt), sourceRevision,
    restoreFocus: document.activeElement === button,
    job: { state: 'submitting', mode: kind === 'reverse' ? 'vision' : undefined, created: Date.now() / 1000, client_id: client }
  }
  owner.phase = jobPhase(owner.job, kind)
  run = owner
  if (kind === 'render') {
    if (galleryModal.open) closeGalleryModal({ preserveFocus: true })
    if (libraryExpanded) setLibraryExpanded(false)
    view = renderPreviewView(mode, Boolean(sourceData), capabilities)
  }
  notice = ''
  revision++
  updateUI()
  if (owner.restoreFocus && !cancelButton.hidden && !cancelButton.disabled) cancelButton.focus({ preventScroll: true })
  requestPoll()
  try {
    const job = await api(kind === 'reverse' ? 'vision' : 'generate', { ...payload, client_id: client }, 60000)
    if (!isJobId(job?.id)) throw new Error('服务没有返回可用的任务 ID。')
    if (run === owner && !owner.job.id && owner.job.state !== 'cancelled') {
      revision++
      applyJob(owner, job)
    }
  } catch (error) {
    if (run !== owner || owner.job.id || isTerminal(owner.job)) return
    revision++
    if ((!error.status || [500, 502, 504].includes(error.status)) && client) {
      owner.job.state = 'checking'
      owner.checking = true
      updateUI()
    } else applyJob(owner, { ...owner.job, state: 'error', message: errorText(error) })
  } finally {
    requestPoll()
  }
}
async function cancelJob(target, recovery = false) {
  if (cancelling || !target || !isActive(target.job) || !online || target.job.state === 'stopping') return
  const id = target.job.id
  const client = target.local && target.job.client_id
  if (!id && !client) return
  cancelling = target
  notice = ''
  target.cancelMessage = ''
  updateUI()
  try {
    const job = await api(id ? 'cancel/' + id : 'cancel-by-client/' + client, {}, 60000)
    if (run !== target || !isActive(target.job)) return
    revision++
    if (isJobId(job?.id)) applyJob(target, job)
    else if (!target.job.id && job?.state === 'cancelled') {
      applyJob(target, { ...target.job, state: 'cancelled', message: recovery ? '没有收到任务编号，已停止等待这次提交。' : undefined })
    }
  } catch (error) {
    if (run === target && isActive(target.job)) {
      target.cancelMessage = error.status === 409 ? '任务可能已结束，正在刷新状态。' : errorText(error)
      if (recovery) target.recoverAfter = Date.now() + 5000
    }
  } finally {
    if (cancelling === target) cancelling = undefined
    updateUI()
    requestPoll()
  }
}

async function loadSourceFile(file, displayName = file?.name || '参考图', { switchFromText = false, noticeText = '' } = {}) {
  const mine = ++sourceRevision
  reversed = false
  sourceData = undefined
  sourceLoading = false
  setSourcePreview()
  if (!file || !ACCEPTED_SOURCE_TYPES.has(file.type) || !file.size || file.size > MAX_SOURCE_BYTES) {
    sourceField.value = ''
    text(el('#source-name'), file ? '请选择 12 MiB 内的 PNG、JPEG 或 WebP。' : DEFAULT_SOURCE_HINT)
    if (!modeChosen) setMode('text')
    editDraft()
    return
  }
  sourceLoading = true
  text(el('#source-name'), '正在读取 ' + displayName)
  editDraft()
  try {
    const data = await new Promise((resolve, reject) => {
      const reader = new FileReader()
      reader.onload = () => resolve(reader.result)
      reader.onerror = reader.onabort = () => reject(new Error('无法读取参考图，请重新选择。'))
      reader.readAsDataURL(file)
    })
    if (mine !== sourceRevision) return
    sourceData = data
    setSourcePreview()
    text(el('#source-name'), displayName)
    if (!modeChosen || (switchFromText && mode === 'text')) {
      setMode(model === DEFAULT_MODEL && capabilities.controlnet_canny ? 'canny' : 'edit')
    }
    view = mode === 'canny' && capabilities.canny_preview ? 'overlay' : 'original'
    notice = noticeText
  } catch (error) {
    if (mine !== sourceRevision) return
    sourceField.value = ''
    text(el('#source-name'), errorText(error))
    if (!modeChosen) setMode('text')
  } finally {
    if (mine === sourceRevision) {
      sourceLoading = false
      updateUI()
    }
  }
}

async function useRecordAsSource(record) {
  if (!record || fields.disabled || sourceLoading) return
  const mine = ++sourceRevision
  sourceLoading = true
  notice = ''
  text(el('#source-name'), '正在载入成图 ' + record.id + '…')
  updateUI()
  try {
    const response = await fetch('/images/' + record.id + '/image.png', { redirect: 'error', signal: AbortSignal.timeout(15000) })
    if (!response.ok) throw new Error('未能读取当前成图。')
    const blob = await response.blob()
    if (mine !== sourceRevision) return
    if (!blob.size || blob.size > MAX_SOURCE_BYTES) throw new Error('当前成图超过 12 MiB，无法作为参考图。')
    const file = ACCEPTED_SOURCE_TYPES.has(blob.type) ? blob : new Blob([blob], { type: 'image/png' })
    await loadSourceFile(file, record.id + '.png', { switchFromText: true, noticeText: '已将所选图片设为参考图。' })
  } catch (error) {
    if (mine !== sourceRevision) return
    sourceLoading = false
    text(el('#source-name'), sourceData ? '参考图未变更' : DEFAULT_SOURCE_HINT)
    editDraft(errorText(error))
  }
}

form.onsubmit = event => {
  event.preventDefault()
  if (blockReason()) return
  if (!promptField.value.trim()) {
    const error = '请先输入画面描述，或从参考图反推。'
    editDraft(error)
    focusSection('#prompt-panel', '#prompt')
    return
  }
  const [width, height] = sizeField.value.split('x').map(Number)
  try {
    const payload = generationPayload({ model, mode, source: sourceData, capabilities, width, height,
      prompt: promptField.value, steps: stepsField.valueAsNumber, seed: seedField.value === '' ? null : seedField.valueAsNumber,
      imageStrength: el('#image-strength').valueAsNumber, controlStrength: el('#control-strength').valueAsNumber,
      review: reviewField.checked, reviewPrompt: reviewPrompt.value, lora: currentLora(), loraScale: loraScale.valueAsNumber,
      lora2: currentLora(lora2Field.value), lora2Scale: lora2Scale.valueAsNumber,
      group: groupField.value, hidden: hideResultField.checked })
    const batch = syncBatch(mode, Boolean(currentLora()))
    if (batchField.value && !batch) return batchValues.reportValidity()
    if (batch) payload.batch = batch
    void submit('render', payload, createButton)
  } catch (error) { editDraft(errorText(error)) }
}
reverseButton.onclick = () => {
  if (!reverseButton.disabled) void submit('reverse', reversePayload(sourceData, instructionField.value, model), reverseButton)
}
cancelButton.onclick = () => { void cancelJob(run) }
useAsSourceButton.onclick = () => { void useRecordAsSource(canvasResult) }
modalUseAsSourceButton.onclick = () => {
  const record = modalRecord
  if (!record || modalUseAsSourceButton.disabled) return
  closeGalleryModal({ preserveFocus: true })
  if (libraryExpanded) setLibraryExpanded(false)
  void useRecordAsSource(record)
}
modalReuseButton.onclick = () => {
  const record = modalRecord
  if (!record || modalReuseButton.disabled) return
  closeGalleryModal({ preserveFocus: true })
  if (libraryExpanded) setLibraryExpanded(false)
  restore(record)
}
modalPrevButton.onclick = () => stepGalleryModal(-1)
modalNextButton.onclick = () => stepGalleryModal(1)
modalCloseButton.onclick = () => closeGalleryModal()
modalZoomInButton.onclick = () => applyModalZoom(stepZoom(modalZoom, 1))
modalZoomOutButton.onclick = () => applyModalZoom(stepZoom(modalZoom, -1))
modalZoomResetButton.onclick = () => applyModalZoom(1)
// Listening on the stage keeps double-click working after pointer capture retargets clicks.
modalStage.addEventListener('dblclick', event => {
  if (!galleryModal.open) return
  event.preventDefault()
  applyModalZoom(modalZoom > 1 ? 1 : 2, { anchorX: event.clientX, anchorY: event.clientY })
})
modalImage.onload = () => {
  if (!modalZoomPending) return
  const anchor = modalZoomAnchor
  modalZoomPending = false
  modalZoomAnchor = undefined
  applyModalZoom(modalZoom, anchor)
}
modalImage.onerror = () => {
  modalZoomPending = false
  modalZoomAnchor = undefined
}
modalStage.addEventListener('pointerdown', event => {
  if (!galleryModal.open || modalZoom <= 1 || event.button !== 0) return
  if (event.target instanceof Element && event.target.closest('button, a, input, select, textarea, summary')) return
  modalPan = { pointerId: event.pointerId, x: event.clientX, y: event.clientY, left: modalStage.scrollLeft, top: modalStage.scrollTop }
  try { modalStage.setPointerCapture(event.pointerId) } catch { /* pointer capture unavailable */ }
  modalStage.classList.add('is-panning')
})
modalStage.addEventListener('pointermove', event => {
  if (!modalPan || event.pointerId !== modalPan.pointerId) return
  modalStage.scrollLeft = modalPan.left - (event.clientX - modalPan.x)
  modalStage.scrollTop = modalPan.top - (event.clientY - modalPan.y)
})
function endModalPan(event) {
  const pan = modalPan
  if (!pan || (event?.pointerId !== undefined && event.pointerId !== pan.pointerId)) return
  modalPan = undefined
  if (modalStage.hasPointerCapture?.(pan.pointerId)) {
    try { modalStage.releasePointerCapture(pan.pointerId) } catch { /* already released */ }
  }
  modalStage.classList.remove('is-panning')
}
modalStage.addEventListener('pointerup', endModalPan)
modalStage.addEventListener('pointercancel', endModalPan)
modalStage.addEventListener('lostpointercapture', endModalPan)
modalStage.addEventListener('wheel', event => {
  if (!galleryModal.open || !event.ctrlKey) return
  event.preventDefault()
  const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? 100 : 1
  const delta = event.deltaY * unit
  if (!delta) return
  if (Math.sign(delta) !== Math.sign(modalWheelDelta)) modalWheelDelta = 0
  modalWheelDelta += delta
  clearTimeout(modalWheelTimer)
  modalWheelTimer = setTimeout(() => { modalWheelDelta = 0; modalWheelTimer = undefined }, 240)
  if (Math.abs(modalWheelDelta) < 40) return
  const next = stepZoom(modalZoom, modalWheelDelta < 0 ? 1 : -1)
  modalWheelDelta = 0
  if (next !== modalZoom) applyModalZoom(next, { anchorX: event.clientX, anchorY: event.clientY })
}, { passive: false })
window.addEventListener('resize', () => {
  if (galleryModal.open && modalZoom > 1) applyModalZoom(modalZoom)
})
galleryModal.onclick = event => { if (event.target === galleryModal) closeGalleryModal() }
galleryModal.addEventListener('close', cleanupGalleryModal)

sharedCopyPromptButton.onclick = async () => {
  const value = sharedPromptCopy
  if (!value) return
  try {
    if (!navigator.clipboard?.writeText) throw new Error('Clipboard unavailable')
    await navigator.clipboard.writeText(value)
    text(sharedCopyPromptButton, '已复制')
  } catch {
    text(sharedCopyPromptButton, '复制失败')
  }
  clearTimeout(sharedCopyTimer)
  sharedCopyTimer = setTimeout(() => {
    sharedCopyTimer = undefined
    text(sharedCopyPromptButton, '复制提示词')
  }, 1400)
}
sharedSourceThumb.onerror = () => {
  if (!sharedSourceUrl || sharedSourceThumb.getAttribute('src') !== sharedSourceUrl) return
  sharedSourceFailed = sharedSourceUrl
  sharedSourceThumbButton.hidden = true
}
sharedSourceThumbButton.onclick = () => {
  if (!sharedSourceUrl) return
  const image = lightbox.querySelector('img')
  if (image.getAttribute('src') !== sharedSourceUrl) image.src = sharedSourceUrl
  if (!lightbox.open) lightbox.showModal()
}

sourceField.onchange = event => {
  const file = event.target.files?.[0]
  if (!file) {
    clearSourceInput()
    if (!modeChosen) setMode('text')
    editDraft()
    return
  }
  void loadSourceFile(file, file.name)
}
el('#clear-source').onclick = () => {
  clearSourceInput()
  if (!modeChosen) setMode('text')
  editDraft()
  sourceField.focus({ preventScroll: true })
}
function chooseMode(next) {
  if (next === 'canny') defaultsPending = false
  if (next !== mode && sourceData) view = next === 'text' ? 'result' : next === 'canny' && capabilities.canny_preview ? 'overlay' : 'original'
  modeChosen = true
  setMode(next)
  editDraft()
}
modelField.onchange = () => {
  const wasCanny = mode === 'canny'
  setModel(modelField.value)
  editDraft(wasCanny ? 'Krea 2 已切换到普通图生图。' : '')
}
for (const item of modes) {
  item.onclick = () => chooseMode(item.value)
  item.onchange = () => { if (item.checked && item.value !== mode) chooseMode(item.value) }
}
el('#image-strength').oninput = () => { rangeValue('#image-strength', '#strength-value'); editDraft() }
el('#control-strength').oninput = () => { rangeValue('#control-strength', '#control-value'); editDraft() }
loraField.onchange = () => {
  defaultsPending = false
  const item = currentLora()
  const primary = defaultLoras.find(style => style.id === item?.id)
  if (primary && defaultLoras.length === 2) {
    const secondary = defaultLoras.find(style => style.id !== primary.id)
    showLoras([primary, secondary])
  } else {
    showLoras(item ? [item] : [])
  }
  editDraft()
}
lora2Field.onchange = () => {
  const first = currentLora()
  const second = currentLora(lora2Field.value)
  const pairedScale = item => defaultLoras.find(style => style.id === item.id)?.scale ?? item.scale
  // Switch between solo and paired defaults only if the primary slider still has its previous default.
  if (first && loraScale.valueAsNumber === (second ? first.scale : pairedScale(first))) {
    setLoraScale(loraScale, second ? pairedScale(first) : first.scale)
  }
  if (second) setLoraScale(lora2Scale, pairedScale(second))
  editDraft()
}
for (const input of [loraScale, lora2Scale]) {
  input.oninput = () => {
    if (input.step === 'any') setLoraScale(input, Math.max(0.05, Math.round(input.valueAsNumber * 20) / 20))
    syncRange(input)
    editDraft()
  }
}
promptField.oninput = () => { reversed = false; editDraft() }
instructionField.oninput = () => editDraft()
instructionField.onkeydown = event => {
  if (event.key === 'Enter' && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault()
    if ((event.metaKey || event.ctrlKey) && !reverseButton.disabled) reverseButton.click()
  }
}
form.addEventListener('keydown', event => {
  if (event.key !== 'Enter' || !(event.metaKey || event.ctrlKey) || event.isComposing || event.keyCode === 229) return
  if (event.target === instructionField || document.querySelector('dialog[open]')) return
  event.preventDefault()
  if (!createButton.hidden && !createButton.disabled) form.requestSubmit()
})
reviewField.onchange = batchField.onchange = () => editDraft()
reviewPrompt.oninput = batchValues.oninput = () => editDraft()
stepsField.oninput = seedField.oninput = () => editDraft()
el('#clear').onclick = () => { promptField.value = ''; reversed = false; editDraft(); promptField.focus({ preventScroll: true }) }
el('#random').onclick = () => { seedField.value = crypto.getRandomValues(new Uint32Array(1))[0]; editDraft() }
el('#reuse').onclick = () => { if (canvasResult && !el('#reuse').disabled) restore(canvasResult) }

function revealPreview(event, next, { keepFocus = false } = {}) {
  event?.preventDefault()
  if (libraryExpanded) setLibraryExpanded(false)
  view = next
  paintPreview()
  const top = Math.max(0, el('.topbar')?.getBoundingClientRect().bottom || 0)
  const rect = resultPanel.getBoundingClientRect()
  const visible = rect.top >= top - 4 && rect.bottom <= innerHeight + 4
  if (!visible) resultPanel.scrollIntoView({ block: 'start' })
  if (!keepFocus || !visible) resultPanel.focus({ preventScroll: true })
}
for (const button of viewButtons) button.onclick = () => {
  view = button.dataset.view
  paintPreview()
}
el('#inspect-source').onclick = event => revealPreview(event, mode === 'canny' && capabilities.canny_preview ? 'overlay' : 'original')
el('#inspect-size').onclick = event => revealPreview(event, capabilities.canny_preview ? 'edges' : 'original')
el('[data-node="result"] a').onclick = event => revealPreview(event, 'result')
for (const [key, [sectionSelector, controlSelector]] of Object.entries(nodeTargets)) {
  const link = el(`[data-node="${key}"] a`)
  if (!link) continue
  link.onclick = event => {
    event.preventDefault()
    if (observingExternal()) focusSection(sharedNodeTargets[key])
    else focusSection(sectionSelector, controlSelector)
  }
}
el('.brand').onclick = event => {
  if (!isWorkbench()) return
  event.preventDefault()
  if (libraryExpanded) setLibraryExpanded(false)
  controlsBody.scrollTop = 0
}
toggleLibraryButton.onclick = () => setLibraryExpanded(!libraryExpanded)
el('#retry-preview').onclick = () => {
  if (!outline) return
  delete outline.error
  syncPreview()
  viewButtons.find(button => button.dataset.view === view)?.focus({ preventScroll: true })
}

// Drag-and-drop reference images onto the reference section or preview canvas
function hasFiles(dataTransfer) {
  return Boolean(dataTransfer && Array.from(dataTransfer.types || []).includes('Files'))
}
window.addEventListener('dragover', event => { if (hasFiles(event.dataTransfer)) event.preventDefault() })
window.addEventListener('drop', event => { if (hasFiles(event.dataTransfer)) event.preventDefault() })
for (const zone of [referencePanel, resultPanel]) {
  let depth = 0
  zone.addEventListener('dragenter', event => {
    if (!hasFiles(event.dataTransfer) || fields.disabled || sourceLoading) return
    event.preventDefault()
    depth++
    zone.classList.add('is-drop-target')
  })
  zone.addEventListener('dragover', event => {
    if (!hasFiles(event.dataTransfer) || fields.disabled || sourceLoading) return
    event.preventDefault()
    event.dataTransfer.dropEffect = 'copy'
  })
  zone.addEventListener('dragleave', () => {
    depth = Math.max(0, depth - 1)
    if (!depth) zone.classList.remove('is-drop-target')
  })
  zone.addEventListener('drop', event => {
    depth = 0
    zone.classList.remove('is-drop-target')
    if (!hasFiles(event.dataTransfer) || fields.disabled || sourceLoading) return
    event.preventDefault()
    const file = event.dataTransfer.files?.[0]
    if (file) void loadSourceFile(file, file.name)
  })
}

// Paste reference image via Cmd/Ctrl+V without hijacking text paste
document.addEventListener('paste', event => {
  if (fields.disabled || sourceLoading || document.querySelector('dialog[open]')) return
  const clipboard = event.clipboardData
  if (!clipboard) return
  const target = event.target
  const inText = target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement || target?.isContentEditable
  if (inText && clipboard.getData('text/plain').trim()) return
  const imageItem = Array.from(clipboard.items || []).find(item => item.kind === 'file' && ACCEPTED_SOURCE_TYPES.has(item.type))
  const imageFile = imageItem?.getAsFile() || Array.from(clipboard.files || []).find(file => ACCEPTED_SOURCE_TYPES.has(file.type))
  if (!imageFile) return
  event.preventDefault()
  const ext = imageFile.type === 'image/jpeg' ? 'jpg' : imageFile.type === 'image/webp' ? 'webp' : 'png'
  void loadSourceFile(imageFile, imageFile.name || `粘贴参考图.${ext}`)
})

// Global keyboard navigation: gallery modal navigation/zoom and Escape
function isTextField(target) {
  if (!(target instanceof Element)) return false
  if (target instanceof HTMLTextAreaElement || target instanceof HTMLSelectElement) return true
  if (target instanceof HTMLInputElement) {
    return !['checkbox', 'radio', 'range', 'button', 'submit', 'reset', 'file', 'color', 'hidden'].includes(target.type)
  }
  return target.isContentEditable
}
document.addEventListener('keydown', event => {
  if (document.querySelector('dialog[open]:not(#gallery-modal)')) return
  if (galleryModal.open) {
    if (event.metaKey || event.ctrlKey || event.altKey) return
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      if (event.shiftKey) return
      event.preventDefault()
      stepGalleryModal(event.key === 'ArrowRight' ? 1 : -1)
      return
    }
    if (event.key === '+' || event.key === '=' || event.key === '-' || event.key === '0') {
      if (isTextField(event.target)) return
      event.preventDefault()
      const next = event.key === '-' ? stepZoom(modalZoom, -1) :
        event.key === '0' ? 1 : stepZoom(modalZoom, 1)
      if (next !== modalZoom) applyModalZoom(next)
    }
    return
  }
  if (event.key === 'Escape' && !event.metaKey && !event.ctrlKey && !event.altKey) {
    if (marked) {
      marked = undefined
      updateSelection(true)
    } else if (libraryExpanded) {
      setLibraryExpanded(false)
    }
  }
})

el('#select-history').onclick = () => {
  marked = marked ? undefined : new Set()
  if (!marked) requestPoll()
  updateSelection(true)
}
libraryFilter.onchange = () => {
  historyFilter = libraryFilter.value
  historyFilterChosen = true
  changePage(0)
}
el('#page-back').onclick = () => changePage(Math.max(0, historyPage - 1))
el('#page-next').onclick = () => changePage(historyPage + 1)
el('#compare').onclick = () => {
  if (marked?.size === 2) compareRecords([...marked].map(id => historyRecords.get(id)))
}
el('#select-all').onclick = () => {
  if (!marked) return
  const visibleIds = visibleGalleryIds()
  if (visibleIds.length && visibleIds.every(id => marked.has(id))) {
    for (const id of visibleIds) marked.delete(id)
  } else {
    for (const id of visibleIds) marked.add(id)
  }
  updateSelection(true)
}
el('#group-history').onclick = () => {
  if (!marked?.size || el('#group-history').disabled) return
  const groups = new Set([...marked].map(id => historyRecords.get(id)?.group))
  groupName.value = groups.size === 1 ? [...groups][0] || '' : ''
  groupDialog.showModal()
}
el('#cancel-group').onclick = () => groupDialog.close()
el('#group-form').onsubmit = event => {
  event.preventDefault()
  groupDialog.close()
  if (marked?.size && !el('#group-history').disabled) {
    const group = groupName.value.trim() || null
    void changeHistory({ ids: [...marked], group }, group ? `已归入「${group}」` : '已取消归组')
  }
}
el('#hide-history').onclick = () => {
  if (!marked?.size || el('#hide-history').disabled) return
  const ids = [...marked]
  const hidden = !ids.every(id => historyRecords.get(id)?.hidden === true)
  void changeHistory({ ids, hidden }, hidden ? '已隐藏' : '已取消隐藏')
}
function setHistoryStatus(message, autoClear = false) {
  clearTimeout(historyStatusTimer)
  historyStatusTimer = undefined
  text(el('#history-status'), message)
  if (autoClear && message) {
    historyStatusTimer = setTimeout(() => {
      historyStatusTimer = undefined
      text(el('#history-status'), '')
    }, 3000)
  }
}
async function changeHistory(payload, label) {
  if (!online || clearing) return
  clearing = true
  historyEpoch++
  updateUI()
  updateSelection(true)
  setHistoryStatus('正在更新图库…')
  try {
    const result = await api('history/update', payload)
    marked = undefined
    if (payload.hidden === true && payload.ids.includes(sessionHiddenResult)) sessionHiddenResult = undefined
    if (payload.hidden && batchRecords.some(record => payload.ids.includes(record.id))) clearBatch()
    setHistoryStatus(`${label}（${result.updated} 张）。`, true)
  } catch (error) {
    setHistoryStatus(errorText(error), true)
  } finally {
    historyRevision = undefined
    clearing = false
    updateUI()
    updateSelection(true)
    requestPoll()
    if (!document.activeElement || document.activeElement === document.body || el('#library').contains(document.activeElement)) {
      el('#select-history').focus({ preventScroll: true })
    }
  }
}
el('#clear-history').onclick = () => {
  if (!marked?.size || el('#clear-history').disabled) return
  const ids = [...marked]
  text(el('#history-count'), String(ids.length))
  el('#trash-history').onclick = () => clearHistory(ids)
  clearDialog.showModal()
}
el('#keep-history').onclick = () => clearDialog.close()
async function clearHistory(ids) {
  clearDialog.close()
  if (!online || clearing) return
  clearing = true
  historyEpoch++
  updateUI()
  updateSelection(true)
  setHistoryStatus('正在将选中图片移到废纸篓…')
  try {
    const result = await api('history/clear', { ids }, 65000)
    marked = undefined
    if (ids.includes(wantedResult)) wantedResult = undefined
    if (ids.includes(sessionHiddenResult)) sessionHiddenResult = undefined
    if (batchRecords.some(record => ids.includes(record.id))) clearBatch()
    setHistoryStatus('已将 ' + result.cleared + ' 张图片移到废纸篓。', true)
  } catch (error) {
    setHistoryStatus(errorText(error), true)
  } finally {
    historyRevision = undefined
    clearing = false
    updateUI()
    updateSelection(true)
    requestPoll()
    if (!document.activeElement || document.activeElement === document.body || el('#library').contains(document.activeElement)) {
      el('#select-history').focus({ preventScroll: true })
    }
  }
}
el('#zoom').onclick = el('#result-picture').onclick = () => {
  if (!canvasResult || view !== 'result') return
  openGalleryModal(canvasResult)
}
el('#close').onclick = () => lightbox.close()
lightbox.onclick = event => { if (event.target === lightbox) lightbox.close() }
el('#hero').onload = event => event.target.classList.add('reveal')

initShortcuts()
const setSize = setupSizes(() => editDraft())
setupTemplates(api, captureTemplate, restore)
rangeValue('#image-strength', '#strength-value')
rangeValue('#control-strength', '#control-value')
syncRange(loraScale)
syncModalZoomControls(1)
updateUI()
requestPoll()
