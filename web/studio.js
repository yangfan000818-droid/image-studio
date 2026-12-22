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
let originalPrompt
let optimizedPrompt
let optimizing = false
let clearing = false
let historyRevision
let selected
let marked
let seenJob
let busy = false
let loaded = false

function recordModel(record) {
  return record.model || 'z-image-turbo'
}
function modelName(record) {
  return recordModel(record) === 'z-image-turbo' ? 'Z-Image-Turbo' : 'Anima Turbo'
}
function resetPrompt(text) {
  originalPrompt = undefined
  optimizedPrompt = undefined
  el('#undo').hidden = true
  promptField.value = text
  if (!busy) feedback.textContent = ''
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
function restore(record) {
  resetPrompt(record.prompt)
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
  el('#seed').value = record.seed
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
  const response = await fetch('/api/' + path, options)
  const result = await response.json()
  if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '请检查提示词和参数。')
  return result
}
async function refreshHistory(newest) {
  const records = await api('history')
  if (marked) {
    const remaining = records.filter(record => marked.has(record.id))
    if (remaining.length !== marked.size) clearDialog.close()
    marked = records.length ? new Set(remaining.map(record => record.id)) : undefined
  }
  gallery.replaceChildren()
  for (const record of records) {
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
  const blocked = busy || optimizing || clearing
  el('#create').disabled = el('#describe').disabled = blocked
  el('#reuse').disabled = blocked
  promptField.readOnly = el('#undo').disabled = el('#clear').disabled = optimizing
  updateSelection()
}
function updateSelection() {
  const count = marked?.size || 0
  el('#select-history').disabled = clearing || !gallery.childElementCount
  el('#select-history').textContent = marked ? '取消' : '选择'
  el('#history-actions').hidden = !marked
  el('#select-all').disabled = clearing
  el('#select-all').textContent = count === gallery.childElementCount ? '取消全选' : '全选'
  el('#clear-history').disabled = busy || optimizing || clearing || !count
  el('#clear-history').textContent = '删除 (' + count + ')'
  for (const button of gallery.children) {
    button.disabled = clearing
    if (marked) button.setAttribute('aria-pressed', String(marked.has(button.dataset.id)))
    else button.removeAttribute('aria-pressed')
  }
}
function displayJob(job) {
  const state = job?.state
  busy = Boolean(job) && !['done','error','cancelled'].includes(state)
  updateControls()
  el('#create').hidden = busy
  el('#cancel').hidden = !busy
  el('#cancel').disabled = state === 'stopping'
  progress.hidden = !busy
  if (!job) return
  progress.max = job.steps
  if (job.step) progress.value = job.step
  else progress.removeAttribute('value')
  feedback.textContent = {
    queued:'准备生成…', waiting:'等待 oMLX 释放内存，Qwen4 空闲 5 分钟后自动卸载。',
    loading:'正在加载本地模型…', generating:'生成中 · ' + job.step + ' / ' + job.steps + ' 步',
    saving:'正在保存图片…', stopping:'正在取消…', cancelled:'已取消生成', error:job.message
  }[state] || ''
}
async function poll() {
  try {
    const status = await api('status')
    const job = status.job
    el('.system').classList.add('online')
    el('#connection').textContent = '本机已连接'
    el('.chip').textContent = 'MLX · ' + status.precision
    const changed = job?.id !== seenJob
    const generated = job?.state === 'done' && (busy || changed)
    if (!loaded || historyRevision !== status.history_revision || generated) {
      await refreshHistory(generated ? job.id : selected?.id)
      historyRevision = status.history_revision
    }
    if (busy || changed) displayJob(job)
    seenJob = job?.id
  } catch {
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
async function optimize() {
  if (busy || optimizing || clearing || !hasPrompt()) return
  optimizing = true
  updateControls()
  feedback.textContent = 'Qwen4 正在扩写中文画面描述…'
  try {
    const prompt = promptField.value === optimizedPrompt ? originalPrompt : promptField.value
    const result = await api('optimize', {prompt})
    originalPrompt = prompt
    optimizedPrompt = result.prompt
    promptField.value = result.prompt
    promptField.scrollTop = 0
    el('#undo').hidden = false
    feedback.textContent = '提示词已更新，可编辑后生成。'
  } catch (err) {
    feedback.textContent = err.message
  } finally {
    optimizing = false
    updateControls()
  }
}
form.onsubmit = async event => {
  event.preventDefault()
  if (busy || optimizing || clearing || !hasPrompt()) return
  const [width,height] = sizeField.value.split('x').map(Number)
  el('#create').disabled = true
  try {
    const job = await api('generate', {
      prompt:promptField.value.trim(), width, height, steps:el('#steps').valueAsNumber,
      seed:el('#seed').value === '' ? null : el('#seed').valueAsNumber
    })
    seenJob = job.id
    displayJob(job)
  } catch (err) {
    feedback.textContent = err.message
  } finally {
    updateControls()
  }
}
el('#cancel').onclick = async () => {
  el('#cancel').disabled = true
  try { displayJob(await api('cancel/' + seenJob, {})) }
  catch (err) { feedback.textContent = err.message }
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
el('#describe').onclick = optimize
el('#undo').onclick = () => { resetPrompt(originalPrompt); promptField.focus() }
el('#clear').onclick = () => { resetPrompt(''); promptField.focus() }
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
