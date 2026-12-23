const el = selector => document.querySelector(selector)
const form = el('#controls')
const promptField = el('#prompt')
const ratios = [...document.querySelectorAll('[data-ratio]')]
const sizes = {
  '3:4': [[576, 768], [768, 1024], [960, 1280]],
  '1:1': [[512, 512], [768, 768], [1024, 1024]],
  '4:3': [[768, 576], [1024, 768], [1280, 960]],
  '2:3': [[512, 768], [768, 1152], [1024, 1536]],
  '3:2': [[768, 512], [1152, 768], [1536, 1024]]
}
const sizeField = el('#size')
const feedback = el('#feedback')
const progress = el('#progress')
const gallery = el('#gallery')
const clearDialog = el('#confirm-clear')
let clearing = false
let historyRevision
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
function chooseRatio(ratio, index = 1) {
  for (const button of ratios) button.setAttribute('aria-pressed', String(button.dataset.ratio === ratio))
  const names = ['快速', '标准', '高清']
  sizeField.replaceChildren(...sizes[ratio].map(([w, h], i) => new Option(names[i] + '　' + w + ' × ' + h, w + 'x' + h)))
  sizeField.selectedIndex = index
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
  const ratio = Object.keys(sizes).find(key => sizes[key].some(pair => pair.join('x') === value))
  if (ratio) {
    chooseRatio(ratio, sizes[ratio].findIndex(pair => pair.join('x') === value))
  } else {
    chooseRatio('3:4')
    sizeField.add(new Option('自定义　' + value, value, true, true))
    ratios.forEach(button => button.setAttribute('aria-pressed', 'false'))
    updateSize()
  }
  el('#steps').value = record.steps
  el('#seed').value = Number.isFinite(record.seed) ? record.seed : ''
  const strength = Number.isFinite(record.image_strength) ? record.image_strength : 0.75
  el('#image-strength').value = String(strength)
  el('#strength-value').textContent = String(strength)
  feedback.textContent = record.mode === 'image-to-image' ? '历史源图已清理，请重新选择参考图。' : ''
}
function show(record) {
  selected = record
  if (!record) {
    el('#lightbox').close()
    el('#lightbox img').removeAttribute('src')
    el('#hero').removeAttribute('src')
    el('#hero').alt = '生成图片预览'
    el('#download').removeAttribute('href')
    el('#caption').textContent = el('#info').textContent = ''
    el('#empty').hidden = false
    el('.picture').hidden = el('.tools').hidden = el('#reuse').hidden = true
    return
  }
  const src = '/images/' + record.id + '/image.png'
  el('#hero').src = src
  el('#hero').alt = modelName(record) + ' 生成的图片'
  el('#empty').hidden = true
  el('.picture').hidden = el('.tools').hidden = false
  el('#reuse').hidden = recordModel(record) !== 'z-image-turbo'
  el('#download').href = src
  el('#download').download = recordModel(record) + '-' + record.id + '.png'
  el('#caption').textContent = modelName(record) + ' · ' + record.width + ' × ' + record.height
  el('#info').textContent = [record.steps + ' 步', '种子 ' + record.seed, record.seconds.toFixed(1) + ' 秒'].join(' · ')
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
    const button = document.createElement('button')
    button.type = 'button'
    button.dataset.id = record.id
    const created = new Date(record.created * 1000)
    button.title = modelName(record) + ' · ' + created.toLocaleString()
    if (recordModel(record) === 'z-image-turbo') button.title += ' · ' + record.prompt
    const image = new Image()
    image.alt = ''
    image.loading = 'lazy'
    image.src = '/images/' + record.id + '/thumb.jpg'
    button.append(image, created.toLocaleTimeString('zh-CN', {hour:'2-digit', minute:'2-digit'}))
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
  updateControls()
}
function updateControls() {
  const blocked = busy || submitting || clearing || sourceLoading
  el('#create').disabled = blocked
  el('#reuse').disabled = blocked
  promptField.readOnly = el('#clear').disabled = busy
  updateSelection()
}
function updateSelection() {
  const count = marked?.size || 0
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
  busy = Boolean(job) && !terminalStates.has(state)
  updateControls()
  el('#create').hidden = busy
  el('#cancel').hidden = !busy
  el('#cancel').disabled = state === 'stopping'
  progress.hidden = !busy
  if (!job) return
  const step = job.progress_step ?? job.step
  const steps = job.progress_steps ?? job.steps
  progress.max = steps
  if (step !== undefined && step !== null) progress.value = step
  else progress.removeAttribute('value')
  feedback.textContent = {
    queued:'准备生成…', unloading_model:'正在卸载已加载模型…', waiting:'等待模型释放内存…', waiting_model:'等待 oMLX 释放模型内存…',
    preparing:'正在准备参考图…', loading:'正在加载本地模型…', generating:'生成中 · ' + step + ' / ' + steps + ' 步',
    saving:'正在保存图片…', stopping:'正在取消…', cancelled:'已取消生成', error:job.message
  }[state] || ''
  if (state === 'done') feedback.textContent = job.mode === 'image-to-image' ? '图生图已完成。' : '图片已生成。'
}
async function poll() {
  const revision = jobRevision
  try {
    if (submitting) return
    const status = await api('status')
    if (revision !== jobRevision) return
    const job = status.job
    serviceCapabilities = status.capabilities || {}
    el('.system').classList.add('online')
    el('#connection').textContent = '本机已连接'
    el('.chip').textContent = 'MLX · ' + status.precision
    const changed = job?.id !== seenJob
    const generated = job?.state === 'done' && (busy || changed)
    if (!loaded || historyRevision !== status.history_revision || generated) {
      await refreshHistory(generated ? job.id : selected?.id, revision)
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
el('#image-strength').oninput = event => { el('#strength-value').textContent = event.target.value }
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
for (const button of ratios) button.onclick = () => chooseRatio(button.dataset.ratio, Math.min(sizeField.selectedIndex, 2))
sizeField.onchange = updateSize
el('#zoom').onclick = el('.picture').onclick = () => {
  el('#lightbox img').src = el('#hero').src
  el('#lightbox').showModal()
}
el('#lightbox').onclick = () => el('#lightbox').close()
chooseRatio('3:4')
poll()
