const MIN_SIDE = 512
const MAX_SIDE = 2048
const STEP = 16
const CUSTOM_RATIO = 'custom'
const SIZE_LABELS = { fast: '快速', standard: '标准', high: '高清', '1k': '1K', '2k': '2K', '720p': '720P' }

const SIZES = {
  '16:9': [['1k', 1024, 576], ['720p', 1280, 720], ['2k', 2048, 1152]],
  '3:2': [['fast', 768, 512], ['1k', 1152, 768], ['2k', 2016, 1344]],
  '4:3': [['fast', 768, 576], ['standard', 1024, 768], ['high', 1280, 960], ['2k', 2048, 1536]],
  '1:1': [['fast', 512, 512], ['standard', 768, 768], ['high', 1024, 1024], ['2k', 2048, 2048]],
  '3:4': [['fast', 576, 768], ['standard', 768, 1024], ['high', 960, 1280], ['2k', 1536, 2048]],
  '2:3': [['fast', 512, 768], ['1k', 768, 1152], ['2k', 1344, 2016]],
  '9:16': [['1k', 576, 1024], ['720p', 720, 1280], ['2k', 1152, 2048]],
  '4:5': [['fast', 640, 800], ['1k', 1024, 1280], ['2k', 1536, 1920]],
  '5:4': [['fast', 800, 640], ['1k', 1280, 1024], ['2k', 1920, 1536]]
}

const gcd = (a, b) => b ? gcd(b, a % b) : a

export function isValidSize(width, height) {
  return [width, height].every(value => Number.isInteger(value) && value >= MIN_SIDE && value <= MAX_SIDE && value % STEP === 0)
}

export function pickPreset(ratio, previousRatio, tier) {
  const presets = SIZES[ratio]
  const sameWideTiers = presets[0][0] === '1k' && SIZES[previousRatio]?.[0][0] === '1k'
  const keepTier = tier !== '2k' || previousRatio === ratio || sameWideTiers
  return (keepTier && presets.find(([key]) => key === tier))
    || presets.find(([key]) => key === 'standard')
    || presets.find(([key]) => key === '1k')
    || presets[0]
}

// The reduced ratio multiplied by 16 is the smallest exactly aligned pair.
export function resizeSide(value, side, other, locked) {
  if (!Number.isFinite(value)) return [side, other]
  const unit = locked ? side / gcd(side, other) * STEP : STEP
  const companion = locked ? other / gcd(side, other) * STEP : 0
  const min = Math.ceil(MIN_SIDE / (locked ? Math.min(unit, companion) : unit))
  const max = Math.floor(MAX_SIDE / Math.max(unit, companion))
  const scale = Math.max(min, Math.min(max, Math.round(value / unit)))
  return [unit * scale, locked ? companion * scale : other]
}

export function setupSizes(onEdit) {
  const select = document.querySelector('#size')
  const buttons = document.querySelectorAll('#ratios button')
  const editor = document.querySelector('#custom-size')
  const widthInput = document.querySelector('#size-width')
  const heightInput = document.querySelector('#size-height')
  const lock = document.querySelector('#size-lock')
  const note = document.querySelector('#size-note')
  let width, height, currentRatio
  let locked = false

  function display(w, h, custom, message = '') {
    width = w
    height = h
    const value = w + 'x' + h
    const label = w + ' × ' + h
    document.querySelector('#pixels').textContent = label
    for (const button of buttons) {
      button.setAttribute('aria-pressed', String(button.dataset.ratio === (custom ? CUSTOM_RATIO : currentRatio)))
    }
    editor.hidden = !custom
    if (!custom) locked = false
    widthInput.value = w
    heightInput.value = h
    lock.setAttribute('aria-pressed', String(locked))
    lock.textContent = locked ? '已锁定' : '锁定比例'
    const divisor = gcd(w, h)
    note.textContent = message || (locked ? '已锁定 ' + w / divisor + ':' + h / divisor + '，自动对齐至最近的合法尺寸。'
      : '宽高各 512–2048 像素，自动对齐到 16 的倍数。')
    const options = SIZES[currentRatio].map(([tier, x, y]) => {
      const title = SIZE_LABELS[Math.max(x, y) === 1024 ? '1k' : tier]
      const option = new Option(title + ' ' + x + '×' + y, x + 'x' + y)
      option.dataset.tier = tier
      return option
    })
    if (custom && !options.some(option => option.value === value)) {
      options.unshift(new Option('自定义 ' + label, value))
    }
    select.replaceChildren(...options)
    select.value = value
  }

  function setSize(w, h) {
    if (!isValidSize(w, h)) throw new Error('图片尺寸超出范围或未按 16 像素对齐。')
    const ratio = Object.keys(SIZES).find(key => SIZES[key].some(([, x, y]) => x === w && y === h))
    currentRatio = ratio || '3:4'
    locked = false
    display(w, h, !ratio)
  }
  for (const button of buttons) {
    button.onclick = () => {
      const ratio = button.dataset.ratio
      if (ratio === CUSTOM_RATIO) {
        display(width, height, true)
        widthInput.select()
        return
      }
      const [, w, h] = pickPreset(ratio, currentRatio, select.selectedOptions[0]?.dataset.tier)
      currentRatio = ratio
      display(w, h, false)
      onEdit()
    }
  }
  select.onchange = () => {
    setSize(...select.value.split('x').map(Number))
    onEdit()
  }
  function commit(input) {
    const value = input.valueAsNumber
    const editingWidth = input === widthInput
    const [side, other] = editingWidth ? [width, height] : [height, width]
    const [next, companion] = resizeSide(value, side, other, locked)
    const message = value === next ? '' : '已按' + (locked ? '锁定比例和' : '') + '尺寸限制调整为 ' + next + ' 像素。'
    if (editingWidth) display(next, companion, true, message)
    else display(companion, next, true, message)
    if (side !== next) onEdit()
  }
  for (const input of [widthInput, heightInput]) {
    input.onchange = () => commit(input)
    input.onkeydown = event => {
      if (event.key === 'Enter') {
        event.preventDefault()
        commit(input)
      }
    }
  }
  lock.onclick = () => {
    locked = !locked
    display(width, height, true)
  }
  document.querySelector('#size-swap').onclick = () => {
    display(height, width, true)
    onEdit()
  }
  setSize(1024, 576)
  return setSize
}
