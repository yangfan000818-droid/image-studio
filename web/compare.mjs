import { MODE_LABELS, MODAL_ZOOM_STEPS, VERDICTS, renderMode, stepZoom, formatScale, modelName, supportedModel } from './workflow.mjs?v=15'

const MAX_ZOOM = MODAL_ZOOM_STEPS.at(-1)
const MAX_LCS_CELLS = 1_000_000
const TOKEN_PATTERN = /[\r\n]+|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]|[A-Za-z0-9]+(?:[._'-][A-Za-z0-9]+)*|[\s\S]/gu

function asNumber(value) {
  if (typeof value === 'number') return Number.isFinite(value) ? value : undefined
  if (typeof value === 'string' && value.trim() !== '') {
    const number = Number(value)
    return Number.isFinite(number) ? number : undefined
  }
  return undefined
}

function textValue(value) {
  return typeof value === 'string' ? value.trim() : ''
}

function formatFixed(value) {
  const number = asNumber(value)
  return number === undefined ? '—' : formatScale(number)
}

function loraSummary(record) {
  if (renderMode(record) === 'canny') return '不使用（Canny）'
  const id = textValue(record?.lora)
  if (!id) return '原始模型'
  const scale = asNumber(record?.lora_scale)
  return id + (scale === undefined ? '' : ' · ' + formatFixed(scale))
}

function visionSummary(record) {
  const vision = record?.vision && typeof record.vision === 'object' ? record.vision : undefined
  if (!vision) return record?.review_prompt ? '已开启，未记录结论' : '未复核'
  const verdict = typeof vision.verdict === 'string' ? vision.verdict.trim().toLowerCase() : ''
  const label = VERDICTS[verdict] || verdict || '未记录结论'
  const evidence = textValue(vision.evidence)
  return label + (evidence ? ' · ' + evidence : '')
}

export function comparisonFields(a, b) {
  const modeA = renderMode(a)
  const modeB = renderMode(b)
  const strength = record => {
    const mode = renderMode(record)
    if (mode === 'canny') return '轮廓强度 ' + formatFixed(record.control_strength ?? 0.85)
    if (mode === 'edit') return '原图保留度 ' + formatFixed(record.image_strength ?? 0.75)
    return '—'
  }
  const size = record => {
    const width = asNumber(record?.width), height = asNumber(record?.height)
    return width > 0 && height > 0 ? `${width} × ${height}` : '—'
  }
  const seed = record => asNumber(record?.seed) === undefined ? '随机' : String(asNumber(record.seed))
  const steps = record => asNumber(record?.steps) === undefined ? '—' : `${asNumber(record.steps)} 步`
  const rows = [
    ['model', '底模', modelName(a), modelName(b)],
    ['size', '尺寸', size(a), size(b)],
    ['seed', '种子', seed(a), seed(b)],
    ['lora', 'LoRA 强度', loraSummary(a), loraSummary(b)],
    ['mode', '模式', MODE_LABELS[modeA || 'text'], MODE_LABELS[modeB || 'text']],
    ['strength', '模式强度', strength(a), strength(b)],
    ['steps', '步数', steps(a), steps(b)],
    ['review', '复核要求', textValue(a.review_prompt) || '—', textValue(b.review_prompt) || '—'],
    ['vision', '视觉复核', visionSummary(a), visionSummary(b)]
  ]
  return rows.map(([key, label, left, right]) => ({ key, label, left, right, same: left === right }))
}

function tokenizePrompt(text) {
  return textValue(text).replace(/\r\n?/g, '\n').match(TOKEN_PATTERN) || []
}

function lcsTable(a, b) {
  const cells = (a.length + 1) * (b.length + 1)
  if (cells > MAX_LCS_CELLS) return undefined
  const width = b.length + 1
  const table = new Uint16Array(cells)
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      table[i * width + j] = a[i] === b[j]
        ? table[(i + 1) * width + j + 1] + 1
        : Math.max(table[(i + 1) * width + j], table[i * width + j + 1])
    }
  }
  return table
}

function appendRun(runs, type, text) {
  if (!text) return
  const last = runs[runs.length - 1]
  if (last && last.type === type) last.text += text
  else runs.push({ type, text })
}

export function promptDiff(leftText, rightText) {
  const a = tokenizePrompt(leftText)
  const b = tokenizePrompt(rightText)
  const runs = []
  // Trim shared ends first. Limit the quadratic table for long imported records.
  let start = 0
  while (start < a.length && a[start] === b[start]) start++
  let endA = a.length, endB = b.length
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
    endA--
    endB--
  }
  appendRun(runs, 'same', a.slice(0, start).join(''))
  const left = a.slice(start, endA)
  const right = b.slice(start, endB)
  const table = lcsTable(left, right)
  let i = 0, j = 0
  const width = right.length + 1
  while (table && i < left.length && j < right.length) {
    if (left[i] === right[j]) {
      appendRun(runs, 'same', left[i])
      i++
      j++
    } else if (table[(i + 1) * width + j] >= table[i * width + j + 1]) {
      appendRun(runs, 'del', left[i++])
    } else {
      appendRun(runs, 'add', right[j++])
    }
  }
  appendRun(runs, 'del', left.slice(i).join(''))
  appendRun(runs, 'add', right.slice(j).join(''))
  appendRun(runs, 'same', a.slice(endA).join(''))
  return runs
}

export function clampedPan(pan, zoom, width, height) {
  if (![width, height, zoom].every(value => Number.isFinite(value) && value > 0) || zoom <= 1) return { x: 0, y: 0 }
  const limitX = Math.max(0, width * (zoom - 1) / 2)
  const limitY = Math.max(0, height * (zoom - 1) / 2)
  return {
    x: Math.min(limitX, Math.max(-limitX, Number.isFinite(pan?.x) ? pan.x : 0)),
    y: Math.min(limitY, Math.max(-limitY, Number.isFinite(pan?.y) ? pan.y : 0))
  }
}

export function splitPercent(value) {
  const number = asNumber(value)
  return number === undefined ? 50 : Math.min(100, Math.max(0, number))
}

function renderDetails(dialog, records, onReuse) {
  const runs = promptDiff(records[0].prompt, records[1].prompt)
  const panes = dialog.querySelectorAll('.cmp-pane')
  const prompts = dialog.querySelectorAll('.cmp-prompt-text')
  const buttons = dialog.querySelectorAll('.cmp-reuse button')
  records.forEach((record, index) => {
    const image = panes[index].querySelector('img')
    image.onerror = () => { image.alt = image.alt + ' 无法载入' }
    image.src = '/images/' + encodeURIComponent(record.id) + '/image.png'
    const text = prompts[index]
    for (const { type, text: part } of runs) {
      if (type === 'same') text.append(part)
      else if (type === (index ? 'add' : 'del')) {
        const mark = document.createElement(index ? 'mark' : 'del')
        mark.className = 'cmp-' + type
        mark.textContent = part
        text.append(mark)
      }
    }
    if (!text.textContent) text.textContent = '无提示词'
    const button = buttons[index]
    button.disabled = !onReuse || !supportedModel(record)
    button.onclick = () => {
      dialog.close()
      onReuse(record)
    }
  })
  const tbody = dialog.querySelector('tbody')
  for (const { label, left, right, same } of comparisonFields(...records)) {
    const row = tbody.insertRow()
    row.className = same ? 'cmp-same' : 'cmp-different'
    const name = document.createElement('th')
    name.scope = 'row'
    name.textContent = label
    row.append(name)
    for (const value of [left, right]) row.insertCell().textContent = value
  }
}

export function openComparison(records, onReuse) {
  const dialog = document.querySelector('#comparison').content.firstElementChild.cloneNode(true)
  const find = selector => dialog.querySelector(selector)
  const stage = find('.cmp-stage')
  const divider = find('.cmp-divider')
  const zoomLabel = find('.cmp-zoom-value')
  const flip = find('[data-flip]')
  const layouts = dialog.querySelectorAll('[data-layout]')
  const views = dialog.querySelectorAll('[data-look]')
  const zoomButtons = dialog.querySelectorAll('[data-zoom]')
  renderDetails(dialog, records, onReuse)

  let layout = 'split'
  let swapped = false
  let split = 50
  let look = ''
  let zoom = 1
  let pan = { x: 0, y: 0 }
  let drag

  function paint() {
    const paired = layout === 'side' && !look
    const width = stage.clientWidth / (paired ? 2 : 1)
    pan = clampedPan(pan, zoom, width, stage.clientHeight)
    stage.style.setProperty('--cmp-zx', pan.x + 'px')
    stage.style.setProperty('--cmp-zy', pan.y + 'px')
    stage.style.setProperty('--cmp-zoom', zoom)
    stage.style.setProperty('--cmp-split', split + '%')
    stage.classList.toggle('cmp-zoomed', zoom > 1)
    stage.classList.toggle('cmp-panning', Boolean(drag && !drag.divider))
    stage.classList.toggle('cmp-paired', paired)
    stage.dataset.look = look
    const left = swapped ? 'b' : 'a'
    for (const pane of stage.querySelectorAll('.cmp-pane')) {
      pane.hidden = Boolean(look && pane.dataset.side !== look)
      pane.classList.toggle('cmp-left', pane.dataset.side === left)
    }
    divider.hidden = paired || Boolean(look)
    divider.setAttribute('aria-valuenow', String(Math.round(split)))
    divider.setAttribute('aria-valuetext', left.toUpperCase() + ' 占左侧 ' + Math.round(split) + '%')
    zoomLabel.textContent = Math.round(zoom * 100) + '%'
    zoomButtons[0].disabled = zoom <= 1
    zoomButtons[1].disabled = zoom >= MAX_ZOOM
    for (const button of layouts) button.setAttribute('aria-pressed', String(!look && layout === button.dataset.layout))
    for (const button of views) button.setAttribute('aria-pressed', String(look === button.dataset.look))
    flip.disabled = Boolean(look)
    flip.setAttribute('aria-pressed', String(swapped))
  }
  function zoomBy(direction) {
    if (!direction) {
      zoom = 1
      split = 50
      look = ''
      swapped = false
    } else {
      const next = stepZoom(zoom, direction)
      pan = { x: pan.x * next / zoom, y: pan.y * next / zoom }
      zoom = next
    }
    paint()
  }
  for (const button of layouts) button.onclick = () => {
    layout = button.dataset.layout
    look = ''
    paint()
  }
  for (const button of views) button.onclick = () => {
    look = look === button.dataset.look ? '' : button.dataset.look
    paint()
  }
  for (const button of zoomButtons) button.onclick = () => zoomBy(Number(button.dataset.zoom))
  flip.onclick = () => {
    swapped = !swapped
    paint()
  }
  stage.addEventListener('wheel', event => {
    event.preventDefault()
    if (!event.deltaY) return
    const next = Math.max(1, Math.min(MAX_ZOOM, zoom * (event.deltaY < 0 ? 1.25 : 0.8)))
    const rect = (event.target.closest('.cmp-pane') || stage).getBoundingClientRect()
    const x = event.clientX - rect.left - rect.width / 2
    const y = event.clientY - rect.top - rect.height / 2
    pan = { x: x - (x - pan.x) * next / zoom, y: y - (y - pan.y) * next / zoom }
    zoom = next
    paint()
  }, { passive: false })
  stage.ondblclick = event => {
    if (divider.contains(event.target)) return
    zoom = zoom > 1 ? 1 : 2
    paint()
  }
  stage.onpointerdown = event => {
    const movingDivider = divider.contains(event.target)
    if (event.button !== 0 || drag || (!movingDivider && zoom <= 1)) return
    event.preventDefault()
    drag = { id: event.pointerId, divider: movingDivider, x: event.clientX - pan.x, y: event.clientY - pan.y }
    stage.setPointerCapture(drag.id)
    paint()
  }
  stage.onpointermove = event => {
    if (event.pointerId !== drag?.id) return
    if (drag.divider) {
      const rect = stage.getBoundingClientRect()
      split = splitPercent((event.clientX - rect.left) / rect.width * 100)
    } else {
      pan = { x: event.clientX - drag.x, y: event.clientY - drag.y }
    }
    paint()
  }
  stage.onlostpointercapture = event => {
    if (drag?.id !== event.pointerId) return
    drag = undefined
    paint()
  }
  dialog.onkeydown = event => {
    if (event.metaKey || event.ctrlKey || event.altKey) return
    const key = event.key.toLowerCase()
    if (key === 'a' || key === 'b') find('[data-look="' + key + '"]').click()
    else if (key === 'x') flip.click()
    else if (key === '+' || key === '=') zoomBy(1)
    else if (key === '-') zoomBy(-1)
    else if (key === '0') zoomBy(0)
    else if (event.target === divider && ['arrowleft', 'arrowright', 'home', 'end'].includes(key)) {
      split = splitPercent({ arrowleft: split - 2, arrowright: split + 2, home: 0, end: 100 }[key])
      paint()
    } else return
    event.preventDefault()
  }
  const observer = new ResizeObserver(paint)
  dialog.onclose = () => {
    observer.disconnect()
    dialog.remove()
  }
  dialog.onclick = event => { if (event.target === dialog) dialog.close() }
  find('.cmp-close').onclick = () => dialog.close()
  document.body.append(dialog)
  dialog.showModal()
  paint()
  observer.observe(stage)
  divider.focus({ preventScroll: true })
}
