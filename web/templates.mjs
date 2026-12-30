import { modelName, recordLoras } from './workflow.mjs?v=16'

const storageKey = 'z-image.studio.templates.v1'

function readTemplates() {
  const items = JSON.parse(localStorage.getItem(storageKey) || '[]')
  if (!Array.isArray(items)) throw new Error('模板格式无效。')
  return items
}

export function setupTemplates(api, capture, restore) {
  const dialog = document.querySelector('#template-dialog')
  const list = document.querySelector('#template-list')
  const name = document.querySelector('#template-name')
  const feedback = document.querySelector('#template-feedback')
  let builtins = []

  function render() {
    list.replaceChildren()
    const saved = readTemplates()
    for (const item of [...saved, ...builtins]) {
      const local = saved.includes(item)
      const row = document.createElement('div')
      const use = document.createElement('button')
      use.type = 'button'
      use.className = 'template-choice'
      const title = document.createElement('strong')
      title.textContent = item.name
      const info = document.createElement('span')
      info.className = 'hint'
      info.textContent = [local ? '我的模板' : '工程模板', modelName(item), item.width + ' × ' + item.height,
        item.steps + ' 步', recordLoras(item).map(style => style.id).join(' + ')].filter(Boolean).join(' · ')
      use.append(title, info)
      use.onclick = () => {
        if (document.querySelector('#draft-fields').disabled) {
          feedback.textContent = '任务结束后可套用模板。'
          return
        }
        dialog.close()
        restore(item)
      }
      row.append(use)
      if (local) {
        const remove = document.createElement('button')
        remove.type = 'button'
        remove.className = 'flat'
        remove.textContent = '删除'
        remove.onclick = () => {
          if (remove.textContent === '删除') {
            remove.textContent = '确认删除'
            remove.onblur = () => { remove.textContent = '删除' }
            return
          }
          try {
            const current = readTemplates().filter(entry => entry.id !== item.id)
            localStorage.setItem(storageKey, JSON.stringify(current))
            feedback.textContent = '模板已删除。'
            render()
          } catch { feedback.textContent = '无法更新浏览器中的模板。' }
        }
        row.append(remove)
      }
      list.append(row)
    }
  }

  document.querySelector('#templates').onclick = async () => {
    name.value = ''
    feedback.textContent = ''
    dialog.showModal()
    try {
      render()
      builtins = await api('templates')
      if (dialog.open) render()
    } catch { feedback.textContent = '部分模板载入失败，请检查服务和浏览器存储。' }
  }
  document.querySelector('#template-close').onclick = () => dialog.close()
  document.querySelector('#template-save').onsubmit = event => {
    event.preventDefault()
    try {
      const title = name.value.trim()
      if (!title) throw new Error('请输入模板名称。')
      const saved = readTemplates()
      if (saved.some(item => item.name === title)) throw new Error('名称已使用，请换一个名称。')
      const item = capture()
      saved.unshift({ ...item, name: title, id: crypto.randomUUID() })
      localStorage.setItem(storageKey, JSON.stringify(saved))
      name.value = ''
      feedback.textContent = '已保存，点击模板即可套用。'
      render()
    } catch (error) {
      feedback.textContent = error instanceof DOMException ? '浏览器存储不可用或空间不足。' : error.message
    }
  }
}
