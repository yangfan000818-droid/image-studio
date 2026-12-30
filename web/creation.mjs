import { recordModel, renderMode } from './workflow.mjs?v=16'

const ranges = {
  seed: [0, 4294967295, '例如 42, 43, 44'],
  steps: [1, 20, '例如 6, 9, 12'],
  lora_scale: [0, 1.5, '例如 0.4, 0.55, 0.7, 0.85'],
  image_strength: [0, 1, '例如 0.35, 0.5, 0.75'],
  control_strength: [0, 1, '例如 0.5, 0.7, 0.85']
}

export function parseBatch(field, input, steps) {
  if (!field) return
  const [min, max] = ranges[field]
  const values = input.split(/[,，]/).map(value => value.trim() ? Number(value.trim()) : NaN)
  if (values.length < 2 || values.length > 8) throw new Error('请输入 2 至 8 个数值，用逗号分隔。')
  for (const value of values) {
    if (field === 'lora_scale' && value === 0) throw new Error('LoRA 强度需大于 0。')
    if (!Number.isFinite(value) || value < min || value > max) throw new Error(`数值范围为 ${min} 至 ${max}。`)
    if (['seed', 'steps'].includes(field) && !Number.isInteger(value)) throw new Error('种子和步数需要整数。')
  }
  if (new Set(values).size !== values.length) throw new Error('每个对照值只能使用一次。')
  if (field === 'image_strength' && Number.isInteger(steps)) {
    const starts = values.map(value => value > 0 ? Math.max(1, Math.floor(value * steps)) : 0)
    if (new Set(starts).size !== starts.length) throw new Error('部分保留度对应相同的重绘起点，请拉开数值或提高步数。')
  }
  return { field, values }
}

export function syncBatch(mode, hasLora) {
  const select = document.querySelector('#batch-field')
  const input = document.querySelector('#batch-values')
  const hint = document.querySelector('#batch-hint')
  const allowed = { lora_scale: hasLora && mode !== 'canny', image_strength: mode === 'edit', control_strength: mode === 'canny' }
  for (const option of select.options) {
    option.disabled = option.hidden = allowed[option.value] === false
  }
  if (allowed[select.value] === false) select.value = ''
  const field = select.value
  input.hidden = input.disabled = hint.hidden = !field
  if (input.dataset.field !== field) {
    input.dataset.field = field
    input.value = ''
    input.placeholder = ranges[field]?.[2] || ''
  }
  input.setCustomValidity('')
  if (!field) return
  hint.textContent = '用逗号分隔 2–8 个值，按顺序逐张保存。' +
    (field === 'seed' ? '' : '本批共用同一个种子。')
  try {
    return parseBatch(field, input.value, document.querySelector('#steps').valueAsNumber)
  } catch (error) {
    input.setCustomValidity(error.message)
    if (input.value) hint.textContent = error.message
  }
}

export function promptMeter(api, onChange) {
  const field = document.querySelector('#prompt')
  const container = document.querySelector('#budget')
  const count = document.querySelector('#budget-count')
  const detail = document.querySelector('#budget-detail')
  const meter = document.querySelector('#budget-bar')
  let lastKey, timer
  return (prompt, mode, lora, model, lora2) => {
    const body = { model, prompt: prompt.trim() }
    if (mode === 'canny') body.control = 'canny'
    else if (lora) {
      body.lora = lora
      if (lora2) body.lora2 = lora2
    }
    const key = JSON.stringify(body)
    if (lastKey === key) return
    lastKey = key
    field.setCustomValidity('')
    clearTimeout(timer)
    container.hidden = !body.prompt
    if (container.hidden) return
    count.textContent = '计算中…'
    detail.hidden = meter.hidden = true
    container.classList.remove('over-limit')
    timer = setTimeout(async () => {
      try {
        const result = await api('tokens', body)
        if (lastKey !== key) return
        const { tokens, limit, remaining, overflow, trigger_added } = result
        meter.hidden = false
        meter.max = limit
        meter.value = tokens
        container.classList.toggle('over-limit', remaining < 0)
        count.textContent = `${tokens} / ${limit} Token · ${remaining < 0 ? '超出 ' + -remaining : '剩余 ' + remaining}`
        detail.textContent = [
          trigger_added && '已计入 LoRA 触发词',
          overflow && `请精简提示词，超出部分从「${overflow}」附近开始。`
        ].filter(Boolean).join(' · ')
        detail.hidden = !detail.textContent
        if (remaining < 0) {
          field.setCustomValidity('提示词超过 ' + limit + ' Token，请精简后再生成。')
          onChange()
        }
      } catch {
        if (lastKey === key) {
          count.textContent = '暂时无法计数，提交时再检查'
          lastKey = undefined
        }
      }
    }, 280)
  }
}

const phases = {
  source: '参考图', wait: '等待内存', weights: '权重准备', load: '加载', sample: '采样',
  decode: '输出', render: '生成', review: '复核', save: '保存', total: '合计'
}

export function timingText(record) {
  if (!record.timings) return ''
  return Object.entries(phases).filter(([key]) => Number.isFinite(record.timings[key]))
    .map(([key, name]) => name + ' ' + record.timings[key].toFixed(1) + 's').join(' · ')
}

// Use comparable local samples only. Older records contain mflux time in seconds.
export function estimatedSeconds(job, records) {
  const values = []
  for (const item of records) {
    if (recordModel(item) !== recordModel(job) || renderMode(item) !== renderMode(job) ||
        item.width !== job.width || item.height !== job.height ||
        item.steps !== job.steps || Boolean(item.lora) !== Boolean(job.lora) ||
        Boolean(item.lora2) !== Boolean(job.lora2) ||
        Boolean(item.review_prompt) !== Boolean(job.review_prompt) ||
        (renderMode(job) === 'edit' && item.image_strength !== job.image_strength)) continue
    const duration = item.timings?.total ?? item.seconds
    if (duration > 0 && Number.isFinite(duration)) values.push(duration)
  }
  if (!values.length) return
  values.sort((a, b) => a - b)
  const mid = Math.floor(values.length / 2)
  return Math.round((values[mid] + values[values.length - 1 - mid]) / 2)
}
