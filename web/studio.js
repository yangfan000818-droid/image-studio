const el = selector => document.querySelector(selector)
const form = el('#controls')
const promptField = el('#prompt')
const ratios = [...document.querySelectorAll('[data-ratio]')]
const sizeLabels = { fast: '快速', standard: '标准', high: '高清', '1k': '1K', '2k': '2K' }
const sizes = {
  '3:4': [['fast', 576, 768], ['standard', 768, 1024], ['high', 960, 1280], ['2k', 1536, 2048]],
  '1:1': [['fast', 512, 512], ['standard', 768, 768], ['high', 1024, 1024], ['2k', 2048, 2048]],
  '4:3': [['fast', 768, 576], ['standard', 1024, 768], ['high', 1280, 960], ['2k', 2048, 1536]],
  '2:3': [['fast', 512, 768], ['1k', 768, 1152], ['2k', 1344, 2016]],
  '3:2': [['fast', 768, 512], ['1k', 1152, 768], ['2k', 2016, 1344]],
  '16:9': [['1k', 1024, 576], ['2k', 2048, 1152]],
  '9:16': [['1k', 576, 1024], ['2k', 1152, 2048]]
}
const sizeField = el('#size')
const feedback = el('#feedback')
const progress = el('#progress')
const gallery = el('#gallery')
const clearDialog = el('#confirm-clear')
const loraField = el('#lora')
const loraScale = el('#lora-scale')
const loraHint = el('#lora-hint')
const loraGroups = [
  ['国风与动漫', ['xianxia', 'ink-style', 'anime', 'impasto', 'lyara']],
  ['人像与影视', ['aw-portrait', 'ob-portrait', 'cg-portrait', 'dark-gothic', 'gothic-lines']],
  ['插画与创作', ['pixel-art', 'detail', 'character']]
]
const canvas = el('#canvas')
const canvasOverlay = el('#canvas-overlay')
const canvasDial = el('#canvas-dial')
const canvasProgress = el('#canvas-progress')
const overlayPi = el('#overlay-pi')
const overlayState = el('#overlay-state')
const overlayStep = el('#overlay-step')
const overlaySub = el('#overlay-sub')
const overlayPrompt = el('#overlay-prompt')
const piChip = el('#pi-chip')
let clearing = false
let historyRevision
let knownHistory = new Set()
let historyReady = false
let selected
let marked
let seenJob
let jobRevision = 0
let submitting = false
let busy = false
let loaded = false
let sourceData
let sourceLoading = false
let sourceRevision = 0
let serviceCapabilities
let loras = []
let loraSignature = ''
const terminalStates = new Set(['done','error','cancelled'])

function recordModel(record) {
  return record.model || 'z-image-turbo'
}
function historyRecord(record) {
  return {
    ...record,
    steps: Number.isFinite(record.steps) && record.steps >= 1 ? record.steps : 9,
    seed: Number.isFinite(record.seed) ? record.seed : '—',
    seconds: Number.isFinite(record.seconds) ? record.seconds : 0
  }
}
function modelName(record) {
  return recordModel(record) === 'z-image-turbo' ? 'Z-Image-Turbo' : 'Anima Turbo'
}
function formatScale(value) {
  const number = Number(value)
  return Number(number.toFixed(2)) === number ? number.toFixed(2) : String(number)
}
function setLoraScale(scale) {
  // Pi can supply values between the slider's normal increments.
  loraScale.min = String(Math.min(0.05, scale))
  loraScale.step = Number.isInteger(scale * 20) ? '0.05' : 'any'
  loraScale.value = String(scale)
  syncRange(loraScale)
}
function syncRange(input) {
  const min = Number(input.min), max = Number(input.max), value = Number(input.value)
  const percent = max > min ? (value - min) / (max - min) * 100 : 0
  input.style.setProperty('--fill', Math.min(100, Math.max(0, percent)) + '%')
}
function jobOrigin(job) {
  return job?.client_id ? 'pi' : 'studio'
}
function formatElapsed(seconds) {
  const total = Math.max(0, Math.floor(seconds))
  return total < 60 ? total + ' 秒' : Math.floor(total / 60) + ':' + String(total % 60).padStart(2, '0')
}
const stateLabels = {
  queued: '排队中', unloading_model: '卸载已加载模型', waiting: '等待模型内存', waiting_model: '等待模型内存',
  preparing: '准备参考图', loading: '加载模型', generating: '生成中', saving: '保存图片',
  reviewing: '视觉分析中', stopping: '正在取消'
}
function updateCanvasJob(job, active, origin) {
  const state = job?.state
  const pi = origin === 'pi'
  canvas.classList.toggle('is-generating', active)
  canvas.classList.toggle('is-pi', active && pi)
  canvasOverlay.hidden = canvasProgress.hidden = !active
  piChip.hidden = !(active && pi)
  if (!active) return
  const step = job.progress_step ?? job.step
  const steps = job.progress_steps ?? job.steps
  const usable = state === 'generating' && Number.isFinite(step) && Number.isFinite(steps) && steps > 0
  const ratio = usable ? Math.min(1, Math.max(0, step / steps)) : 0
  overlayPi.hidden = !pi
  overlayState.textContent = stateLabels[state] || '准备中'
  overlayStep.hidden = !usable
  overlayStep.textContent = usable ? step + ' / ' + steps : ''
  canvasDial.classList.toggle('is-indeterminate', !usable)
  if (usable) canvasDial.style.setProperty('--p', String(ratio * 100))
  else canvasDial.style.removeProperty('--p')
  canvasProgress.classList.toggle('is-indeterminate', !usable)
  if (usable) canvasProgress.style.setProperty('--p', String(ratio))
  else canvasProgress.style.removeProperty('--p')
  const meta = []
  if (job.attempt === 2) meta.push('补画 1/1')
  if (job.mode === 'vision') meta.push('独立看图')
  if (job.mode === 'image-to-image') meta.push('图生图')
  if (job.lora) {
    const item = loras.find(lora => lora.id === job.lora)
    meta.push('风格 ' + (item ? item.name : job.lora))
  }
  const elapsed = Number.isFinite(job.created) ? Date.now() / 1000 - job.created : 0
  meta.push('已用 ' + formatElapsed(elapsed))
  overlaySub.textContent = meta.join(' · ')
  overlayPrompt.hidden = !pi || !job.prompt
  overlayPrompt.textContent = pi && job.prompt ? '“' + job.prompt + '”' : ''
}
function loraDescription(record) {
  if (!record.lora) return ''
  const item = loras.find(lora => lora.id === record.lora)
  const name = item ? item.name : record.lora
  const scale = Number.isFinite(record.lora_scale) ? ' ' + formatScale(record.lora_scale) : ''
  return '风格 ' + name + scale + (item && item.available ? '' : '（权重缺失）')
}
function currentLora() {
  return loras.find(item => item.id === loraField.value)
}
function loraBlocked() {
  return Boolean(loraField.value) && !currentLora()?.available
}
function updateLoraUI() {
  const id = loraField.value
  const item = currentLora()
  el('.lora-strength').hidden = !id
  el('#lora-scale-value').textContent = formatScale(loraScale.value)
  loraHint.hidden = !id
  if (!id) loraHint.textContent = ''
  else if (!item?.available) loraHint.textContent = '「' + (item?.name || id) + '」权重缺失，请安装权重或改选其他风格。'
  else {
    const hint = item.hint || '已选择该画面风格。'
    loraHint.textContent = item.trigger ? hint + ' 生成时会自动补上触发词。' : hint
  }
  updateControls()
}
function syncLoras(value) {
  const items = Array.isArray(value) ? value.filter(item =>
    item && typeof item.id === 'string' && typeof item.name === 'string' &&
    Number.isFinite(item.scale) && typeof item.available === 'boolean'
  ).map(item => ({
    id: item.id, name: item.name, scale: item.scale,
    trigger: typeof item.trigger === 'string' ? item.trigger : '',
    hint: typeof item.hint === 'string' ? item.hint : '',
    available: item.available
  })) : []
  const signature = JSON.stringify(items)
  if (signature === loraSignature) return
  const selectedLora = loraField.value
  loraSignature = signature
  loras = items
  const options = [new Option('原始模型（不使用 LoRA）', '')]
  const remaining = new Map()
  for (const item of items) {
    const label = item.name + (item.available ? '' : '（权重缺失）')
    remaining.set(item.id, new Option(label, item.id))
  }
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
  // Keep newly installed styles selectable before they have a display group.
  options.push(...remaining.values())
  if (selectedLora && !items.some(item => item.id === selectedLora)) {
    options.push(new Option(selectedLora + '（权重缺失）', selectedLora))
  }
  loraField.replaceChildren(...options)
  loraField.value = [...loraField.options].some(option => option.value === selectedLora) ? selectedLora : ''
  updateLoraUI()
  if (selected) show(selected)
}
function chooseRatio(ratio, value) {
  const presets = sizes[ratio]
  const previous = ratios.find(button => button.getAttribute('aria-pressed') === 'true')?.dataset.ratio
  const tier = sizeField.selectedOptions[0]?.dataset.tier
  const sameWideTiers = presets[0][0] === '1k' && sizes[previous]?.[0][0] === '1k'
  const keepTier = tier !== '2k' || previous === ratio || sameWideTiers
  const options = presets.map(([key, w, h]) => {
    const label = sizeLabels[Math.max(w, h) === 1024 ? '1k' : key]
    const option = new Option(label + '　' + w + ' × ' + h, w + 'x' + h)
    option.dataset.tier = key
    return option
  })
  const selectedOption = options.find(option => option.value === value)
    ?? (keepTier ? options.find(option => option.dataset.tier === tier) : undefined)
    ?? options.find(option => option.dataset.tier === 'standard')
    ?? options.find(option => option.dataset.tier === '1k')
    ?? options[0]
  for (const button of ratios) button.setAttribute('aria-pressed', String(button.dataset.ratio === ratio))
  sizeField.replaceChildren(...options)
  sizeField.value = selectedOption.value
  updateSize()
}
function updateSize() {
  el('#pixels').textContent = sizeField.value.replace('x', ' × ')
}
function clearSourceInput() {
  sourceRevision++
  sourceData = undefined
  sourceLoading = false
  el('#source-image').value = ''
  el('#source-name').textContent = ''
  updateSourceControls()
}
function updateSourceControls() {
  el('#clear-source').hidden = el('.strength').hidden = el('#image-strength').hidden = !sourceData
}
function restore(record) {
  clearSourceInput()
  promptField.value = record.prompt
  const value = record.width + 'x' + record.height
  const ratio = Object.keys(sizes).find(key => sizes[key].some(([, w, h]) => w === record.width && h === record.height))
  if (ratio) {
    chooseRatio(ratio, value)
  } else {
    chooseRatio('3:4', '768x1024')
    sizeField.add(new Option('自定义　' + value, value, true, true))
    ratios.forEach(button => button.setAttribute('aria-pressed', 'false'))
    updateSize()
  }
  el('#steps').value = record.steps
  el('#seed').value = Number.isFinite(record.seed) ? record.seed : ''
  const strength = Number.isFinite(record.image_strength) ? record.image_strength : 0.75
  el('#image-strength').value = String(strength)
  el('#strength-value').textContent = String(strength)
  syncRange(el('#image-strength'))
  const messages = []
  if (record.mode === 'image-to-image') messages.push('历史源图已清理，请重新选择参考图。')
  const item = loras.find(lora => lora.id === record.lora)
  if (item) {
    loraField.value = item.id
    setLoraScale(Number.isFinite(record.lora_scale) ? record.lora_scale : item.scale)
  } else {
    loraField.value = ''
    if (record.lora) messages.push('原风格已移除，已改用原始模型。')
  }
  feedback.textContent = messages.join(' ')
  updateLoraUI()
}
function show(record) {
  selected = record
  const report = el('#vision-report')
  const vision = record?.vision
  const labels = {pass:'符合', fail:'不符合', uncertain:'无法确定', unavailable:'未完成'}
  report.hidden = !vision
  report.open = false
  if (vision) {
    report.dataset.verdict = vision.verdict
    report.querySelector('summary').textContent = '视觉复核 · ' + (labels[vision.verdict] || '待确认')
    report.querySelector('div').textContent = [vision.evidence, vision.fix && '修正建议：' + vision.fix].filter(Boolean).join('\n')
  }
  if (!record) {
    el('#lightbox').close()
    el('#lightbox img').removeAttribute('src')
    el('#hero').removeAttribute('src')
    el('#hero').classList.remove('reveal')
    el('#hero').alt = '生成图片预览'
    el('#download').removeAttribute('href')
    el('#caption').textContent = el('#info').textContent = ''
    el('#empty').hidden = false
    el('.picture').hidden = el('.tools').hidden = el('#reuse').hidden = true
    return
  }
  const src = '/images/' + record.id + '/image.png'
  const hero = el('#hero')
  const changed = hero.getAttribute('src') !== src
  hero.src = src
  hero.alt = modelName(record) + ' 生成的图片'
  el('#empty').hidden = true
  el('.picture').hidden = el('.tools').hidden = false
  el('#reuse').hidden = recordModel(record) !== 'z-image-turbo'
  el('#download').href = src
  el('#download').download = recordModel(record) + '-' + record.id + '.png'
  el('#caption').textContent = modelName(record) + ' · ' + record.width + ' × ' + record.height
  el('#info').textContent = [record.steps + ' 步', '种子 ' + record.seed, record.seconds.toFixed(1) + ' 秒', loraDescription(record), record.client_id ? 'Pi 调用' : ''].filter(Boolean).join(' · ')
  if (changed) {
    hero.classList.remove('reveal')
    void hero.offsetWidth
    hero.classList.add('reveal')
  }
  for (const button of gallery.children) button.setAttribute('aria-current', String(button.dataset.id === record.id))
}
async function api(path, body) {
  const options = body ? {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)} : {}
  options.redirect = 'error'
  const response = await fetch('/api/' + path, options)
  const result = await response.json()
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '请检查提示词和参数。')
  return result
}
async function refreshHistory(newest, revision = jobRevision) {
  const records = await api('history')
  if (revision !== jobRevision) return
  if (marked) {
    const remaining = records.filter(record => marked.has(record.id))
    if (remaining.length !== marked.size) clearDialog.close()
    marked = records.length ? new Set(remaining.map(record => record.id)) : undefined
  }
  gallery.replaceChildren()
  for (const record of records) {
    Object.assign(record, historyRecord(record))
    const fresh = historyReady && !knownHistory.has(record.id)
    knownHistory.add(record.id)
    const button = document.createElement('button')
    button.type = 'button'
    button.dataset.id = record.id
    if (fresh) button.classList.add('is-new')
    const created = new Date(record.created * 1000)
    button.title = modelName(record) + ' · ' + created.toLocaleString()
    if (recordModel(record) === 'z-image-turbo') button.title += ' · ' + record.prompt
    const lora = loraDescription(record)
    if (lora) button.title += ' · ' + lora
    if (record.client_id) button.title += ' · Pi 调用'
    const image = new Image()
    image.alt = ''
    image.loading = 'lazy'
    image.src = '/images/' + record.id + '/thumb.jpg'
    button.append(image, created.toLocaleTimeString('zh-CN', {hour:'2-digit', minute:'2-digit'}))
    if (record.client_id) {
      const tag = document.createElement('span')
      tag.className = 'pi-tag'
      tag.textContent = 'Pi'
      button.append(tag)
    }
    button.setAttribute('aria-label', modelName(record) + ' · ' + created.toLocaleString())
    button.onclick = () => {
      show(record)
      if (!marked) return
      if (marked.has(record.id)) marked.delete(record.id)
      else marked.add(record.id)
      updateSelection()
    }
    gallery.append(button)
  }
  const record = records.find(item => item.id === newest) || records.find(item => !item.realism) || records[0]
  show(record)
  loaded = true
  historyReady = true
  updateControls()
}
function updateControls() {
  const blocked = busy || submitting || clearing || sourceLoading
  el('#create').disabled = blocked || loraBlocked()
  el('#reuse').disabled = blocked
  promptField.readOnly = el('#clear').disabled = busy
  updateSelection()
}
function updateSelection() {
  const count = marked?.size || 0
  document.body.classList.toggle('selecting', Boolean(marked))
  el('#select-history').disabled = clearing || !gallery.childElementCount
  el('#select-history').textContent = marked ? '取消' : '选择'
  el('#history-actions').hidden = !marked
  el('#select-all').disabled = clearing
  el('#select-all').textContent = count === gallery.childElementCount ? '取消全选' : '全选'
  el('#clear-history').disabled = busy || submitting || clearing || !count
  el('#clear-history').textContent = '删除 (' + count + ')'
  for (const button of gallery.children) {
    button.disabled = clearing
    if (marked) button.setAttribute('aria-pressed', String(marked.has(button.dataset.id)))
    else button.removeAttribute('aria-pressed')
  }
}
function displayJob(job) {
  const state = job?.state
  const origin = jobOrigin(job)
  busy = Boolean(job) && !terminalStates.has(state)
  updateControls()
  el('#create').hidden = busy
  el('#cancel').hidden = !busy
  el('#cancel').disabled = state === 'stopping'
  el('#cancel').textContent = job?.mode === 'vision' ? '取消看图' : '取消生成'
  progress.hidden = !busy
  updateCanvasJob(job, busy, origin)
  if (!job) return
  const step = job.progress_step ?? job.step
  const steps = job.progress_steps ?? job.steps
  progress.max = steps || 1
  if (state === 'generating' && Number.isFinite(step)) progress.value = step
  else progress.removeAttribute('value')
  const message = {
    queued:job.mode === 'vision' ? '准备看图…' : '准备生成…', unloading_model:'正在卸载已加载模型…', waiting:'等待模型释放内存…', waiting_model:'等待 oMLX 释放模型内存…',
    preparing:'正在准备参考图…', loading:'正在加载本地模型…', generating:'生成中 · ' + step + ' / ' + steps + ' 步',
    reviewing:'正在用 Qwen3-VL 看图…', saving:'正在保存图片…', stopping:'正在取消…', cancelled: origin === 'pi' ? 'Pi 任务已取消。' : '已取消任务', error:job.message
  }[state] || ''
  feedback.textContent = origin === 'pi' && state !== 'cancelled' && message ? 'Pi 调用 · ' + message : message
  if (state === 'done') feedback.textContent = origin === 'pi' ? 'Pi 调用完成。' : job.mode === 'image-to-image' ? '图生图已完成。' : '图片已生成。'
  if (state === 'done' && job.mode === 'vision') feedback.textContent = '视觉分析完成。'
}
async function poll() {
  const revision = jobRevision
  try {
    if (submitting) return
    const status = await api('status')
    if (revision !== jobRevision) return
    const job = status.job
    serviceCapabilities = status.capabilities || {}
    el('.vision-option').hidden = !serviceCapabilities.vision
    syncLoras(status.loras)
    el('.system').classList.add('online')
    el('#connection').textContent = '本机已连接'
    el('.chip').textContent = 'MLX · ' + status.precision
    const changed = job?.id !== seenJob
    const generated = job?.state === 'done' && job.mode !== 'vision' && (busy || changed)
    if (!loaded || historyRevision !== status.history_revision || generated) {
      await refreshHistory(generated ? job.result_id || job.id : selected?.id, revision)
      if (revision !== jobRevision) return
      historyRevision = status.history_revision
    }
    if (busy || changed || (job && !terminalStates.has(job.state))) displayJob(job)
    seenJob = job?.id
  } catch {
    if (revision !== jobRevision) return
    el('.system').classList.remove('online')
    el('#connection').textContent = '重新连接中…'
  } finally {
    setTimeout(poll, busy ? 950 : 3500)
  }
}
function hasPrompt() {
  if (promptField.value.trim()) return true
  feedback.textContent = '请先输入画面描述。'
  promptField.focus()
  return false
}
form.onsubmit = async event => {
  event.preventDefault()
  if (busy || submitting || clearing || sourceLoading || !hasPrompt()) return
  const loraId = loraField.value
  let loraPayload
  if (loraId) {
    const item = currentLora()
    if (!item || !item.available) {
      feedback.textContent = '所选风格权重缺失，请安装权重或改选其他风格。'
      return
    }
    const scale = Number(loraScale.value)
    if (!Number.isFinite(scale) || scale <= 0 || scale > 1.5) {
      feedback.textContent = '画面风格强度需大于 0 且不超过 1.5。'
      return
    }
    loraPayload = {lora: loraId, lora_scale: scale}
  }
  const [width,height] = sizeField.value.split('x').map(Number)
  submitting = true
  jobRevision++
  updateControls()
  try {
    if (sourceData && !serviceCapabilities) {
      const status = await api('status')
      serviceCapabilities = status.capabilities || {}
    }
    if (sourceData && serviceCapabilities.image_to_image !== true) {
      throw new Error('当前 7860 服务不支持图生图，请重启服务后重试。')
    }
    const payload = {
      prompt:promptField.value.trim(), width, height, steps:el('#steps').valueAsNumber,
      seed:el('#seed').value === '' ? null : el('#seed').valueAsNumber
    }
    /** @type {Record<string, unknown>} */
    const requestBody = payload
    if (serviceCapabilities?.vision && el('#review').checked) requestBody.review_prompt = payload.prompt
    if (loraPayload) Object.assign(requestBody, loraPayload)
    if (sourceData) {
      requestBody.image_data = sourceData
      requestBody.image_strength = Number(el('#image-strength').value)
    }
    const job = await api('generate', requestBody)
    seenJob = job.id
    displayJob(job)
  } catch (err) {
    feedback.textContent = err.message
  } finally {
    submitting = false
    updateControls()
  }
}
el('#source-image').onchange = async event => {
  const revision = ++sourceRevision
  const file = event.target.files?.[0]
  sourceData = undefined
  sourceLoading = false
  el('#source-name').textContent = ''
  updateSourceControls()
  if (!file) {
    updateControls()
    return
  }
  if (!['image/png','image/jpeg','image/webp'].includes(file.type) || !file.size || file.size > 12 * 1024 * 1024) {
    event.target.value = ''
    el('#source-name').textContent = '仅支持 12 MiB 以内 PNG、JPEG 或 WebP'
    updateControls()
    return
  }
  sourceLoading = true
  updateControls()
  let data
  try {
    data = await new Promise((resolve, reject) => {
      const reader = new FileReader()
      reader.onload = () => resolve(reader.result)
      reader.onerror = () => reject(new Error('无法读取源图'))
      reader.readAsDataURL(file)
    })
  } catch (error) {
    if (revision !== sourceRevision) return
    event.target.value = ''
    sourceLoading = false
    feedback.textContent = error.message
    updateControls()
    return
  }
  if (revision !== sourceRevision) return
  sourceData = data
  sourceLoading = false
  el('#source-name').textContent = sourceData ? file.name : ''
  if (!busy) feedback.textContent = ''
  updateSourceControls()
  updateControls()
}
el('#clear-source').onclick = () => {
  clearSourceInput()
  updateControls()
}
el('#image-strength').oninput = event => { el('#strength-value').textContent = event.target.value; syncRange(event.target) }
loraField.onchange = () => {
  const item = currentLora()
  if (item) setLoraScale(item.scale)
  if (!busy && !submitting) feedback.textContent = ''
  updateLoraUI()
}
loraScale.oninput = () => {
  if (loraScale.step === 'any') setLoraScale(Math.max(0.05, Math.round(loraScale.valueAsNumber * 20) / 20))
  el('#lora-scale-value').textContent = formatScale(loraScale.value)
  syncRange(loraScale)
}
el('#cancel').onclick = async () => {
  const id = seenJob
  jobRevision++
  el('#cancel').disabled = true
  try {
    const job = await api('cancel/' + id, {})
    if (seenJob === id && job.id === id) {
      jobRevision++
      displayJob(job)
    }
  } catch (err) {
    if (seenJob === id && busy) feedback.textContent = err.message
  }
}
el('#select-history').onclick = () => {
  marked = marked ? undefined : new Set()
  updateSelection()
}
el('#select-all').onclick = () => {
  if (marked.size === gallery.childElementCount) marked.clear()
  else marked = new Set(Array.from(gallery.children, button => button.dataset.id))
  updateSelection()
}
el('#clear-history').onclick = () => {
  const ids = [...marked]
  el('#history-count').textContent = ids.length
  el('#trash-history').onclick = () => clearHistory(ids)
  clearDialog.showModal()
}
el('#keep-history').onclick = () => clearDialog.close()
async function clearHistory(ids) {
  clearDialog.close()
  clearing = true
  updateControls()
  feedback.textContent = '正在删除选中的图片…'
  try {
    const result = await api('history/clear', {ids})
    marked = undefined
    feedback.textContent = '已将 ' + result.cleared + ' 张图片移到废纸篓。'
  } catch (err) {
    feedback.textContent = err.message
  } finally {
    try { await refreshHistory(selected?.id) }
    catch { loaded = false }
    clearing = false
    updateControls()
  }
}
el('#clear').onclick = () => { promptField.value = ''; feedback.textContent = ''; promptField.focus() }
el('#random').onclick = () => { el('#seed').value = crypto.getRandomValues(new Uint32Array(1))[0] }
el('#reuse').onclick = () => { restore(selected); promptField.focus() }
for (const button of ratios) button.onclick = () => chooseRatio(button.dataset.ratio)
sizeField.onchange = updateSize
el('#zoom').onclick = el('.picture').onclick = () => {
  el('#lightbox img').src = el('#hero').src
  el('#lightbox').showModal()
}
el('#lightbox').onclick = () => el('#lightbox').close()
chooseRatio('16:9')
syncRange(el('#image-strength'))
syncRange(loraScale)
poll()
