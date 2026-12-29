# Pi 本地生图与 Qwen4 内存交接

在仓库根目录运行 `./start.command`，打开 [Studio](http://127.0.0.1:7860/)。已有服务由 launchctl 管理。只启动服务可用 `./start.command --serve-only`。改动服务端后，先确认 Studio 没有运行中的任务，再重启 7860 服务。

在本项目中启动 Pi 并允许加载项目扩展，或在启动时显式指定 `pi -e .pi/extensions/z-image.ts`。已打开的会话可用 `/reload` 重新加载扩展。工具只调用本机 7860。可以直接向 Pi 说「画一艘红帆船驶过雪山下的湖面，512 × 512，9 步」，然后说「用上一张图做参考，改成晚霞，原图保留度 0.5」。

| 工具 | 用法 |
| --- | --- |
| `z_image_generate` | 传入 `prompt`，可选 `width`、`height`、`steps`、`seed`。返回任务 ID 和 PNG。 |
| `z_image_edit` | 传入 `prompt`，从当前消息图片序号 `attachment`、项目内的 `image_path` 与历史图 `image_id` 中选一个。可传 `image_strength`，范围 0 到 1，默认 0.75，越高越接近参考图。 |
| `z_image_canny` | 同样选一张原图。不传 `prompt` 则用 Qwen3-VL 按可选的 `instruction` 反推，再用同一张图做 Canny 生图。已有定稿可直接传 `prompt`。默认 `control_strength=0.85`、20 步，不使用原图保留度和 LoRA。 |
| `z_image_vision` | 看图、识字、分析构图或反推提示词。图片来源同图生图，另传 `question`。当前消息第一张图片用 `attachment=1`。 |
| `z_image_review` | 传入 `image_id`，返回历史 PNG 和视觉报告。可用 `review_prompt` 指定验收要求，省略时沿用原验收要求或原提示词。 |
| `z_image_status` | 查看当前任务、模型能力、可用 LoRA 和最近十条历史摘要。传 `image_id` 查完整参数，传 `show_hidden=true` 可包含隐藏图。 |
| `z_image_cancel` | 用 `id` 取消指定的活动任务。Pi 中断也会请求取消。 |

项目技能 [z-image](../.pi/skills/z-image/SKILL.md) 支持从一句灵感写成完整提示词，也可精简旧稿、设计系列画面、按参考图改绘和复核成图。Pi 可自动选用技能，也可用 `/skill:z-image` 显式调用。说“只写提示词”时直接得到可粘贴的正文。说“画出来”时由扩展提交到 Studio。

参考图出图时，**明确要求保留原貌或细节**（例如「只换衣服颜色，刘海和五官别动」），Pi 先用 `z_image_vision` 反推，再用同一张原图做普通图生图 `z_image_edit`。**没提保留原貌**则默认用 `z_image_canny` 反推加 Canny。用户明确指定模式时以指定为准；有定稿可跳过反推，要求先确认提示词时不生图。

- `/skill:z-image 只写两版横幅插画提示词，天空邮局与白色信鸽，木刻版画和黏土定格各一版。`
- `/skill:z-image 写一条竖版海报提示词，画面只有两行字“潮汐档案”和“TIDE / 07”，深色剪纸风格。`
- `/skill:z-image 用上一张图改绘，保留拱桥和小船的位置，改成雪夜水墨，直接出图。`
- `/skill:z-image 把上一张图的剑身改成宝蓝色，保留粉色花瓣。`
- 附图后说「帮我看第一张图，分别判断剑刃和背景的颜色，再写一份还原画面的提示词」。
- 附图后说「用 Canny 保留这张图的轮廓，让 Qwen3-VL 反推提示词，改成蓝色剪纸，512×512，直接出图」。若要先确认提示词，说「只反推提示词，先不要画」。

同一条用户消息里，独立看图对同一来源只提交一次，换个问法也不重跑；重复提交相同生图参数，或用同一标准复核同一张历史图，也会被拦截。不同图片、不同参数和「看图 → 生图 → 复核」可以连续执行。每条消息最多尝试 8 项不同图片任务，重复任务、查询状态和取消不计入。在首次重复时留一次继续机会；再次重复或超限、且一批调用只剩被拦截的图片任务和状态查询时，Pi 尝试结束本轮循环。取消和其他工具不受影响。要重新看图或出图，另发一条消息。

Pi 按实际默认值识别同一消息中的重复生图请求。显式指定默认尺寸、默认步数、默认强度或默认复核要求会命中同一次请求。补画失败或在 Studio 取消补画时，Pi 返回首图链接、首图复核结论和中止原因。

## 主环境与自检

本机使用 Apple Silicon 和 Python 3.12。在新工作区的项目根目录安装主环境，首次下载 BF16 模型时使用空的目标目录。已有环境可直接执行最后两条自检命令。

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/mflux-save --model z-image-turbo --quantize bf16 --path models/z-image-turbo-mflux-bf16
.venv/bin/python -m pip check
.venv/bin/python -B -m script.check_env
```

自检核对主环境版本、命令、权重分片和分词器，读取本机 oMLX 交接状态，并列出可选的 Canny、视觉复核和 LoRA 安装情况。oMLX 交接和独立视觉环境按下文配置。

回归测试使用本机安装的 Pi 加载扩展，模拟 Studio 出图和对话响应。Python 用例覆盖服务端、模型交接和图库，Node 用例覆盖 Pi、工作流、画幅和对比。

```sh
.venv/bin/python -B -m unittest discover -s tests -p 'test_*.py'
PI_PACKAGE="$(npm root -g)/@earendil-works/pi-coding-agent" node --test tests/*.mjs
```

## 原生分辨率

Studio 的画幅按钮按横屏、1:1、竖屏排列，默认选 16:9 的 1024 × 576。各画幅分辨率下拉框都有 1K / 2K，按画幅选择实际生成尺寸，不是生成后放大。

| 画幅 | 1K（宽 × 高） | 2K（宽 × 高） |
| --- | --- | --- |
| 1:1 | 1024 × 1024 | 2048 × 2048 |
| 4:5 / 5:4 | 1024 × 1280 / 1280 × 1024 | 1536 × 1920 / 1920 × 1536 |
| 3:4 / 4:3 | 768 × 1024 / 1024 × 768 | 1536 × 2048 / 2048 × 1536 |
| 2:3 / 3:2 | 768 × 1152 / 1152 × 768 | 1344 × 2016 / 2016 × 1344 |
| 9:16 / 16:9 | 576 × 1024 / 1024 × 576 | 1152 × 2048 / 2048 × 1152 |

2:3 / 3:2 只保留「快速、1K、2K」三档，合并时保留像素较多的尺寸。4:5 另有 640 × 800 快速档，9:16 另有 720 × 1280 档，横幅对调宽高。Studio 点「自定义」可分别输入宽高、互换方向或锁定比例。每边为 512–2048 之间的 16 的倍数，输入结束后自动就近对齐，锁定时保持精确比例。Pi 和 API 使用相同的尺寸范围。2K 方图的像素最多，建议先用 1K 试稿。

## 本地 LoRA

Studio 的「画面风格」默认选原始模型。文生图和图生图每次可选一项 LoRA，选中后可调强度。复用历史参数会恢复风格、强度与原始描述。原风格已移除时会提示并选回原始模型。Pi 会话用 `/reload` 刷新后可以直接说「用国风仙侠 LoRA 画一柄蓝水晶飞剑，粉色花瓣从剑旁飘过，横幅」，或「用细节增强 LoRA 重绘上一张，强度 0.45，原图保留度 0.6」。

| 风格 | ID | 初始强度 | 适用范围 |
| --- | --- | --- | --- |
| 国风仙侠 | `xianxia` | 0.70 | 光影古风，适合古装人物。武器和特效另写进描述 |
| 写意水墨 | `ink-style` | 0.90 | zyd232 Ink Style Z-Image v1.2，适合写意水墨山水、人物与夸张笔触，自动添加 `水墨风` |
| 唯美动漫插画 | `anime` | 0.80 | Niji 风格插画，适合动漫人物与场景 |
| Impasto · 2.5D 厚涂动漫 | `impasto` | 0.80 | Impasto 2.5D Anime Style v0.1 HO，适合带绘画质感的动漫场景与材质，无需固定触发词；作者注明仅限个人非商用 |
| 动漫人物 | `lyara` | 0.80 | Lyara LoRA，适合风格化动漫人物，自动添加 `lyara` |
| 唯美CG建模 | `cg-portrait` | 0.70 | 人像写真 CG 人偶动漫，适合半写实 3D 数字人。人偶感过强时降低强度 |
| 暗黑哥特 | `dark-gothic` | 0.70 | 高反差暗景与金属装饰，自动添加 `darkGothic` |
| 哥特幻想线稿 | `gothic-lines` | 0.80 | Velvet's Mythic Fantasy Gothic Lines，适合繁复哥特幻想与黑金装饰，自动添加 `G0thicL1nes` |
| 真实人像写真 | `aw-portrait` | 0.70 | AWPortrait-Z，适合真实摄影人像、自然棚拍光和皮肤质感，不含触发词 |
| OB 半写实肖像画 | `ob-portrait` | 0.70 | OB 半写实肖像画 v2.0 Turbo，适合带绘画感的角色肖像，自动添加 `OBxiaoxiang` |
| 复古像素画 | `pixel-art` | 0.70 | 像素画与游戏像素美术，自动添加 `Pixel art style.`（句点是触发词的一部分） |
| 细节增强 | `detail` | 0.40 | Detailer，突出毛发、织物和表面纹理 |
| 角色一致性 | `character` | 0.90 | Character Design Sheet，方图分三栏画同一人物的正、侧、背面。跨场景可用单人参考图辅助，仍需核对身份 |

Pi 的两个出图工具和 `POST /api/generate` 接收 `lora` ID 与可选 `lora_scale`，强度大于 0 且最大为 1.5。省略两项即可关闭。服务按清单自动添加触发词，保存原始描述和变化后的 `effective_prompt`。补画沿用风格设置。查看 `GET /api/status` 的 `loras` 可知文件是否就位，生成时再核对完整 SHA-256。校验失败会中止该请求。

十三份权重约 2.56 GB，保存在 `models/loras/`。[清单](../script/loras.json) 固定来源版本、大小与校验值。在项目根目录运行 `.venv/bin/python -B -m script.install_loras --check` 可离线核验。新环境用 `.venv/bin/python -B -m script.install_loras` 安装全部，末尾加 ID 如 `ink-style anime` 可仅安装指定项。已有文件只校验，损坏时先将该文件移出目录再补装。

安装工具按区间下载，传输中断时在本次运行内重试，完整校验后才发布文件。收到生成请求时服务先预检，并在校验期间保留该请求的取消状态。取得生图排他锁后，服务用 macOS 的 `cp -cP` 在任务私有目录创建独立快照，核对快照的 SHA-256，再由 mflux 子进程以 `--low-ram --no-bake-lora` 按任务加载。子进程退出后清理快照。Qwen4 和 DFlash2 按下文的整组交接规则运行。

## 出图模板

调好的成图参数和提示词存成模板，供后续换场景或换表情时复用。模板按风格分目录，每个模板一个文件，放在 `script/<目录>/<模板 ID>.json`。Studio 点「模板」可套用工程模板的基准参数。`GET /api/templates` 从这些文件读取名称、提示词和生成参数。Pi 直接读取 JSON，还可按 `style_recipe` 组合变体。

「保存当前参数」把提示词、模式、尺寸、步数、种子、强度、风格和复核要求保存在当前浏览器的本地存储中。套用图生图模板后重新选择源图。自建模板可在弹窗中删除，工程模板由项目文件管理。

| 目录 | 模板 | 尺寸 | 说明 |
| --- | --- | --- | --- |
| `aurora` | [`aurora-dream`](../script/aurora/aurora-dream.json) | 顶层默认 1024 × 1024（1:1 方幅）；基准样张 1536 × 1920 | 极光旧梦 · 厚涂逆光光效，顶层及 `semi_real`/`anime` 默认 `impasto` 0.8，`photo_real` 轴级默认不启用 LoRA（可选 `aw-portrait` 0.7）；`style_recipe.auto_select` 由 Pi 按题材语义在 `medium` × `light_mood` × `shot`（含 `palette`/`flavor`）中选轴（`wide` 默认 `1536 × 864` 对齐 16:9）；仅保留 `cool-backlight`（冷色逆光）、`warm-backlight`（暖金逆光）2 个 1:1 轻量 `presets`（`1536 × 1920` 已实测可用）；用户显式指定的预设、轴、比例、尺寸或 LoRA 优先，无明确线索时回落 `cool-backlight`（1:1 方幅、不写极光；模板名与否定要求不触发 `aurora-night`） |

模板记录成图时的 `lora`、`lora_scale`、`width`、`height`、`steps`、`prompt` 和 `review_prompt`（可选 `seed`，不选 LoRA 时 `lora`、`lora_scale` 为 `null`），`prompt` 逐字来自该次成图的 `params.json`，成图带 `review_prompt` 时一并照录，否则按画面描述补写。`swap_hints` 写明改哪一段可以换场景、表情、气质和画幅，`lessons` 记录本次调参得到的措辞结论，`verified` 记录已稳定项，`unstable` 记录逐次波动项，二者均可省略。同一目录或不同目录可以放任意多个模板。

模板分两类。主体/构图模板锁定难调的姿势、比例和表情：改稿时只替换 `swap_hints` 指名的那一段，其余原文保留，同时追加多条硬约束会让成图整体退化，已经拿到的比例和脸型会一起丢失。`aurora` 是风格/光效模板，多出 `kind: "style"` 和 `style_recipe`：`axes` 按 `medium`（`semi_real` 半写实 2.5D、`anime` 二次元、`photo_real` 写实摄影）× `light_mood`（7 种互斥光色）× `shot`（方幅 `1024 × 1024` / 竖幅 `1024 × 1280` / 横幅大场景 `1536 × 864`，默认 1:1 方幅）定义可拼接词块，`presets` 仅保留 `cool-backlight` 与 `warm-backlight` 两个 1:1 轻量预设。LoRA 遵循「用户显式指定的任意本机可用 LoRA ID/强度或显式关闭（不受 `lora_options` 5 项限制，互斥时先说明冲突） > 自动选择时在 `lora_options` 单选（可选变体 > `medium.default_lora_option` > `defaults` 的 `impasto` 0.8）」优先级：`semi_real`（含 `flavor=oil`/`cg`，其中 `oil` 不配 `clean_line`/细腻线稿）与厚涂 `anime` 默认 `impasto` 0.8，干净线稿向 `anime` 可选 `clean_line`（`anime` 0.8），繁复黑金哥特线稿可选 `ornate_gothic`（`gothic-lines` 0.8），`photo_real` 默认 `none`（不启用 LoRA，避免沿用 `impasto` 0.8），需更强人像摄影质感时可选 `photo_portrait`（`aw-portrait` 0.7）。用户只说「极光旧梦」并描述新题材时，由 Pi 按 `style_recipe.auto_select` 语义选轴（优先级：用户显式要求 > 题材主体本质与具体场景 > 氛围修饰；无线索或无法确定时回落 `cool-backlight` 1:1 方幅、不写极光）：显式指定的预设、轴、比例、尺寸或 LoRA 优先，覆盖预设或任一轴后按两条独立规则重算：无论是否显式指定 LoRA，均始终重算不兼容的 `palette`/`flavor`（光调改变须从新光调 `palette_hints` 重选或清空，切离 `semi_real` 须丢弃 `flavor`）；仅在未显式指定 LoRA 时自动重算轴级默认 LoRA（显式指定的 LoRA ID/强度或关闭状态保持不变），遇显式互斥要求先说明冲突而非强行拼词；`semi_real` 非 `wide` 保留立体五官与自然明暗体积锚点以防滑向纯二次元 CG；`overcast-cool` 与 `photo_real` 仅用于有独立明确雪景环境（雪原、雪地、降雪等）的写实雪景/阴天雪景，正向词块强化厚重灰白阴云铺满天空、无直射阳光、雪地无清晰方向性树影/硬阴影及低反差柔和过渡，非 `wide` 人像保留真实皮肤 `opening` 与中焦浅景深 `portrait_suffix`，`wide` 改用不含人体词的 `wide_opening`/`wide_finish`/`wide_review_clause` 与阴天漫射/薄雪雾 `wide_lighting`/`wide_review_clause`（不附加体积光柱或大场景光晕），复核含可判伪项（灰白阴天而非晴朗蓝天、无直射日光、无清晰方向性树影或硬阴影），且不得仅凭「雪纺/雪白」等材质或颜色词推断雪景（如室内雪白服饰不套用，真实雪地里的雪白服饰仍可正常选用；半写实/二次元语境优先于字面「写实」误判）；模板名「极光旧梦」本身不是极光线索，仅题材语义明确要极光夜空或用户明确要求极光时用 `aurora-night`（使用专属 `极光夜空冷调柔光` 而非「冷色电影感逆光」，强调头顶极光柔光与发梢、肩头、水面/雪地的绿紫冷蓝环境反光，发梢与衣料边缘优先染上柔和翠绿淡紫反光、高光柔和克制，复核排除刺眼纯白强逆光柱与纯白过曝），否定极光/暖金时排除对应光调；不要选出 `forbid`/`review_clause`/`wide_review_clause` 会否定用户必需主体的光调（如雪山/宫殿主体不落入 `cool-cinematic`）；显式像素尺寸最优先，显式比例（如 `3:4`、`2:3`、`9:16`、`16:9`）按 [本机执行说明](../.pi/skills/z-image/references/local.md) 比例尺寸表同时确定 `shot` 与合法宽高（如 `960×1280`、`1024×1536`、`864×1536`、`1536×864`，勿沿用 `1024×1280`），显式竖幅/横幅方向优先于头像等默认方幅线索。复用模板时按 `assembly_rule` 拼接：`shot=wide` 优先用 `wide_opening`（若存在，含 `anime`、`photo_real`）、`wide_lighting` 与 `wide_finish`（光效按各光调 `wide_lighting` 区分，不把体积光柱/大场景光晕写成所有广角通用要求，也不塞发丝/露珠/圆形光斑或无人空镜的人体人像词）；胶片颗粒由各轴词块统一提供，不重复追加；复核常规用 `medium.review_clause + light_mood.review_clause`，`wide` 改用 `medium.wide_review_clause + light_mood.wide_review_clause + shot.wide.review_note`（不再拼入含圆形光斑或人像词的原 `review_clause`），整段替换题材与画内光源出处，不带入基准样张旧道具；`source_image` 只用于回查原图，不作为参考图传入。

## 独立看图和成图复核

图生图可参考[本机执行说明](../.pi/skills/z-image/references/local.md)选择保留度。大幅改色时可试 0.25–0.4，构图可能变化。

本机 Splash 上的 Qwen4 处理文本。Pi 把用户消息里的图片替换成带序号的文字说明发给 Qwen4，原始附件可供视觉工具和终端使用。独立的 Qwen3-VL 每次看一张图，最长边缩至 896 像素以内。小字、细小物件和复杂数量可能误判。图生图复核读取成图，比较改动时可另行查看原图。

Pi 文生图和图生图默认看图，`review_prompt` 描述验收标准，省略时采用生成提示词。传 `vision=false` 可跳过视觉模型。Studio 默认关闭「生成后视觉复核」，勾选后按原始画面描述验收，生成后在预览下方展开报告。视觉模型检查主体、数量、姿态、位置、颜色归属和文字等，报告包含 `verdict`、可见证据 `evidence` 和修正建议 `fix`。判定为 `pass`、`fail` 或 `uncertain`，模型缺失、超时或输出无效时，服务标为 `unavailable` 并保留成图。

如果本条消息中的出图或 `z_image_review` 已返回有效复核报告，Pi 会按成图 ID 拦截后续 `z_image_vision`，以及按已检查标准的重复复核（包括出图时已检查的默认标准），并提示复用报告，不请求 Studio。显式给出新标准的 `z_image_review`、未完成复核的图片、下一条用户消息中的重新检查不受影响。Pi 不再请求独立色相统计，也不按色相占比补画；Studio 的既有 API 字段不变。

仅用户允许补画且开启视觉复核时，Pi 随首次请求提交不同的完整 `retry_prompt`。视觉明确判为 `fail` 时，服务用备用提示词补画一次，沿用原始参考图、LoRA、尺寸、步数和指定种子，随机种子则重新抽取。两次都按同一标准复核。视觉结果为 `uncertain` 或 `unavailable` 时停止补画。Studio 的复选框只启用复核。

直接调用 `POST /api/generate` 时传入 `review_prompt` 启用视觉复核，按需传入 `retry_prompt`、`check_color` 和 `check_box`。独立看图用 `POST /api/vision`，传 `question` 和 `image_id` 或 `image_data`，可选 `client_id`。默认返回问答，传 `review=true` 可按问题中的要求做结构化审核。模型缺失时独立看图返回 503。两个接口均返回 202 和任务 ID，用 `GET /api/jobs/{id}` 跟踪，视觉阶段为 `reviewing`，完成后从 `vision.answer` 或 `vision.verdict` 读取结果。独立看图只在任务中返回答案，跳过图库写入。

Studio 和 Pi 共用一个任务。额外的生图或看图请求返回 409。Studio 可以查看等待状态、采样进度和结果，或取消正在等待或运行的任务。图生图会跳过部分采样步骤，进度条按实际采样步数显示。结果保存在 `~/Pictures/Z-Image/<图片 ID>/`。首图的 `id` 用于全程查询与取消。补画成功后 `first` 存首图摘要，`result_id` 指向补画图，两张图分别进入历史，补画失败或取消时仍可查看首图。复用参数会清空当前参考图并恢复保留度，若要继续图生图需重新选择图片。

服务只接收 PNG、JPEG、WebP 的 data URL，原始文件最多 12 MiB，解码后最多 16,777,216 像素。原始 JPEG 可达 33,554,432 像素，超过解码上限时先在 JPEG 解码器内缩小；不会修改原文件。参考图经校验后转为任务私有临时目录中的 PNG。生成成功时先删除源图再发布结果，失败或取消时清理目录。取消会等待解码、子进程创建和进程组退出。提交中断按 `client_id` 补偿取消，提前到达的取消标记保留 30 秒，最多 256 条。已取消及失败的任务可按 ID 短期查询，缓存上限 256 条、有效期 10 分钟。

## Studio 网页：参考图、反推、生图与复核

网页顶部的「参考图 → 提示词 → 生成 → 复核 → 结果」会标出正在运行、已完成、跳过或未完成的步骤。生成按钮与任务状态条随滚动保留。只有采样阶段显示实际步数；等待内存、加载模型和视觉分析只显示当前状态。网页也能查看和取消 Studio 与 Pi 共用的活动任务。

1. 上传参考图，选「Canny 控轮廓」或「普通图生图」。Canny 可用时默认选择 Canny；明确选过的模式优先。Canny 控制轮廓，不使用原图保留度或 LoRA；想保留原图像素细节时选普通图生图。只用提示词则选文生图。
2. 在 Canny 模式下，「预览画布」可切换未裁切的「原图」、实际使用的黑底白线「轮廓」和带青色边缘的裁切图「叠加」，也可随时切回「成图」。改画幅或分辨率会按新的目标尺寸居中裁切并提取轮廓；控制强度只影响生成，不改变轮廓图。预览在本机用 OpenCV 处理，不加载模型、不写入图库。
3. 可填「想改哪些地方？」并点「反推提示词」。本地 Qwen3-VL 的结果填入提示词框，先检查或修改，再点生成，不会自动接着跑。已有定稿可直接写入；反推不用将图片送到外部。源图与草稿仅在当前页面保留，刷新后需要重新选择。
4. 按需勾选「生成后视觉复核」，可单独填写验收标准，留空时按画面描述检查。成图可放大、下载或复用参数。复用参考图生成记录会恢复模式与强度，但仍需重新选择源图。

输入描述后，Studio 通过 `POST /api/tokens` 使用对应模型的本地分词器，计算含聊天模板及自动添加的 LoRA 触发词在内的 Token 数量。上限为 512，超出时提示需精简的数量与大致位置。`POST /api/generate` 在创建任务之前复查主提示词和补画提示词，超限返回 422。

运行时显示已用时间。采样阶段参考当前图库页中模式、尺寸、步数、风格开关和复核设置相近的记录，以耗时中位数估算剩余时间。缺少样本或对照不同步数时省略预估。历史记录中的 `timings` 包含每张图的阶段耗时，加载、采样和输出的分界按 mflux 的进度信息估算。任务结束后 `elapsed_seconds` 记录整轮用时。

## 批量对照与图片对比

在「批量对照」中选一项，输入 2–8 个不同数值，用中文或英文逗号分隔。支持种子、步数、LoRA 强度、普通图生图保留度和 Canny 轮廓强度。比较保留度时选择不同的实际重绘起点，例如 9 步下选 0.3、0.5、0.75。除种子对照外，整批固定同一颗种子，留空时只随机一次。

API 在原生成请求中增加一个字段，例如 `"batch": {"field":"seed","values":[12,34,56]}`。可选字段为 `seed`、`steps`、`lora_scale`、`image_strength`、`control_strength`。批量和自动补画分开提交。整轮持有同一把渲染锁，复用任务私有的参考图及已校验的 LoRA 或 Canny 快照。每张独立保存，取消或失败时保留已完成图片。`batch_ids` 按生成顺序列出已保存图片，单张记录含 `batch_id` 和从 1 开始的 `batch_index`。

完成后自动对比首尾两张，也可在画布选本批任意两张。图库里点「选择」，勾选两张再点「对比」。可拖动分割线、并排查看、联动缩放平移，用 A/B 键单看一侧。下方显示提示词增删、参数差别和复核报告，可复用任意一侧继续调整。

## 图库分组与隐藏

图库每页最多 48 张，切换分组和翻页都会清空勾选。`GET /api/gallery` 返回分组索引，`POST /api/history/page` 按 `ids` 顺序返回当前页记录。`GET /api/history` 保留完整列表接口，可用 `limit` 限定条数。

生成前可填「图库分组」；同名图片放在一起，留空则不分组。「本轮从图库隐藏」只作用于这次生成，图片仍会保存，本页生成结果仍可预览。Pi 的三个生图工具对应使用 `group` 和 `hidden`，例如「继续归入海报候选组，这一轮从图库隐藏」。已打开的 Pi 会话用 `/reload` 更新工具。

已有图片可在图库点「选择」，选中后用「归组」或「隐藏」。普通地址不列隐藏图片；打开 `http://127.0.0.1:7860/?show=1` 后可看见标有「已隐藏」的图片，选中它们可取消隐藏。这只是图库过滤，不是访问控制：知道图片 ID 仍可直接查看、改图或复核。

## Studio API：Qwen3-VL 反推提示词，再用 Canny 生图

在 Pi 里由 `z_image_canny` 串行执行下列两个 API 调用；已启动的会话用 `/reload` 加载新工具。Studio 网页和 Pi 均复用现有 API，不需要 ComfyUI。

1. 用参考图的 `image_data` 调 `POST /api/vision`（不要传 `review=true`）。`question` 可用：「只根据可见内容，写一段可直接用于生图的正向提示词，描述主体、材质、相对位置、构图、光线与色调。只输出提示词。」轮询 `GET /api/jobs/{id}`，任务 `done` 后读取 `vision.answer`，核对或改写提示词。
2. 用同一张原图和确认后的提示词调 `POST /api/generate`。例如 `{"prompt":"蓝色剪纸帆船，暖白色背景","image_data":"<原图 data URL>","control":"canny","control_strength":0.85,"width":768,"height":1024,"seed":42}`。不传 `image_strength` 或 LoRA。服务将参考图居中裁切到目标比例，mflux 从原图提取边缘；不是上传预先提取的边缘图。
3. 等待成图并查看 `/images/{id}/image.png`。`control_strength` 默认为 `0.85`，范围 0–1；`0` 仍走同一 Union 模型，但不施加边缘约束，适合固定提示词、种子、尺寸和步数做对照。Canny 默认 20 步，普通 Turbo 仍是 9 步。成图参数记录模式、权重名与强度，不保留上传的参考图。

查看 `GET /api/status` 的 `capabilities.controlnet_canny`。Canny 需要 mflux 0.25.0 的 `mflux-generate-z-image-controlnet`、OpenCV 和约 8.2 GB 的 Union 2.1 Q4 模型。在项目根目录执行下面的命令，将固定版本下载到新目录，完整校验后才移入 `models/`；不会覆盖已有权重目录。

```sh
stage=$(mktemp -d "${TMPDIR:-/tmp}/studio-union-q4.XXXXXXXX") &&
  HF_HUB_DISABLE_TELEMETRY=1 .venv/bin/python -B - "$stage" <<'PY'
import sys
from pathlib import Path
from huggingface_hub import snapshot_download
from script.controlnet import FILES, MODEL, REVISION, check_weights

stage = Path(sys.argv[1])
local = Path('models') / MODEL
if local.exists() or local.is_symlink() or local.parent.is_symlink() or not local.parent.is_dir():
    raise SystemExit('本地模型目录已存在，或 models/ 不是普通目录')
snapshot_download(repo_id=f'mflux-community/{MODEL}', revision=REVISION,
                  local_dir=stage, allow_patterns=list(FILES), token=False, max_workers=3)
check_weights(stage)
if local.exists() or local.is_symlink():
    raise SystemExit('本地模型目录已存在，不覆盖')
stage.rename(local)
PY
```

服务在提交时拒绝未安装的 Canny 模式（503），生成前创建 APFS 权重快照并核对 SHA-256，不回退到普通图生图，也不在线下载权重。看图和生成仍分别使用 Studio 的任务与内存锁；Pi 中断时取消当前阶段。若要人工确认，先调用独立看图，确认后以 `prompt` 调用 `z_image_canny`；确认期间不占锁。

## 安装独立视觉模型

在项目根目录用独立环境安装。权重约 3.09 GB，模型目录放在项目的 `models/` 中。运行时从本地读取，模型由 Studio 启动，oMLX 模型池仅管理 Qwen4 和配套草稿。

```sh
.venv/bin/python -B -m venv .venv/vision
.venv/vision/bin/python -m pip install 'mlx-vlm==0.8.6' 'mlx==0.32.5'
.venv/bin/hf download mlx-community/Qwen3-VL-4B-Instruct-4bit --revision 2fd8dacbdb8f1e54b8c005f081ec5bf79c56376b --local-dir models/Qwen3-VL-4B-Instruct-4bit
.venv/bin/python -B -c 'from script.vision import check_weights; check_weights()'
```

`GET /api/status` 的 `capabilities.vision` 检查环境入口和基本文件。每次视觉推理前重新校验权重 SHA-256 和 macOS 内存压力。MLX 缓存上限为 256 MiB，内存指导值为 6 GiB，单次视觉子进程超时为 90 秒。

## Qwen4 和 DFlash2 共用一个 Splash 实例

本机 Qwen4 经 oMLX 的 `external_engine=splash` 启动。SplashEngine 把匹配的 `Inco-Qwen4-35B-A3B-DFlash2` 作为 `--draft-model` 传给同一次 `serve`。同一原生进程加载主权重和辅助草稿权重，执行推测解码，二者作为一组与 Z-Image 互斥。oMLX 的 `dflash_enabled` 控制内置引擎，Splash 有独立的草稿加载路径。oMLX 状态显示一个已加载的主模型，内存预算需要覆盖整组权重、缓存及运行开销。

1. 7860 收到请求后先取得 `~/.omlx/render-ttl.lock` 排他锁，校验 8000 的 `/v1/models/status` 返回整数 `render_admission=1`，再等已有推理和加载完成。此时新到的引擎请求排队。只剩空闲的默认 Qwen4 时，7860 通过 oMLX 管理接口把该模型的空闲卸载时间临时缩短到 **10 秒**。仅对未固定且原空闲时间超过 10 秒的模型生效。oMLX 根据最后一次使用时间和自己的检查周期执行卸载。生图最多等待 360 秒，期间可取消，超时或状态无法确认时终止。
2. 7860 取得 `~/.omlx/render.lock` 的排他锁（EX）后再查一次 oMLX，核对单模型模式、Splash 启动器路径、默认主模型、配套草稿、模型池及原生 Splash 进程。发现其他模型条目、配置异常或状态冲突时阻止启动。mflux 和 Qwen3-VL 分别在独立进程组中继承 EX。服务在首图、视觉复核、可选补画和再次复核期间一直持锁，每个进程组完全退出后才启动下一组。独立看图走同一套交接，取消时也等进程组退出再释放锁。
3. 8000 通过 `EnginePool.get_engine` 接受推理、手动加载和预加载。进入模型池前按顺序尝试取得这两把锁的共享锁（SH）。任一忙时释放已拿的锁，异步重试，最多等 360 秒。等待期间不占用模型池锁，状态接口可用。客户端断开时取消其排队。生图结束后，多条请求依次取得同一个引擎，推理仍由 oMLX 管理。
4. 冷启动时每 250 毫秒读取 oMLX 内存守卫给出的动态目标。连续四次波动不超过 256 MiB 且均达到 18 GiB 即可继续。5 秒后仍在 16 至 18 GiB 之间时，须满足同样的稳定条件。低于 16 GiB 或持续波动时拒绝本次加载，释放内存后可重试。热请求直接复用可用的引擎。若进程故障或运行参数变化触发重载，等旧引擎卸载完成后重新采样。
5. oMLX 取得引擎后释放本次请求的两把锁。原有的 `~/.omlx/bin/splash-guard` 在 `serve` 时独立取得 `render.lock` 共享锁，由 Splash 服务进程持续持有。父进程异常退出时，7860 还会检查原生 `splash` 进程。

内存守卫需使用 `safe`、`balanced` 或 `aggressive` 档并显式设置 Splash 上限。启动前复核实际预算，服从 oMLX 动态限制和 21 GiB 上限。若启动中清空上限或将上限降到本次预算以下，oMLX 会停止该次启动。就绪超时或子进程提前退出后可重新请求。日志 `~/.omlx/logs/server.log` 中的 `Render admission budget` 记录启动预算，`~/.omlx/logs/splash/` 下的 `Routed experts` 记录对应的专家槽数。

## 安装、升级与撤销

本机菜单栏应用通过 `OMLX_DEV_SERVER_SCRIPT` 使用自带 Python 启动服务。启动脚本仅适用于已核对的 macOS oMLX 0.8.8、`~/.omlx`、`127.0.0.1:8000`。保留应用签名和原有启动器。更新脚本前，确认 7860 没有活动任务，8000 没有推理、排队或加载，然后退出菜单栏应用。在项目根目录运行以下命令。

```sh
install -d -m 700 "$HOME/.omlx/bin/z-image"
install -m 400 script/omlx_handoff.py script/render_admission.py "$HOME/.omlx/bin/z-image/"
launchctl setenv OMLX_DEV_SERVER_SCRIPT "$HOME/.omlx/bin/z-image/omlx_handoff.py"
open -gj --env OMLX_DEV_SERVER_SCRIPT="$HOME/.omlx/bin/z-image/omlx_handoff.py" "$HOME/Applications/oMLX.app"
```

本机已安装用户级 `~/Library/LaunchAgents/local.yfan.omlx-handoff.plist`，登录时以 `RunAtLoad` 执行上面的 `/bin/launchctl setenv` 命令，脚本路径使用绝对路径。可用 `launchctl getenv OMLX_DEV_SERVER_SCRIPT` 核对。如果登录时应用比该任务启动得早，7860 会拒绝生图。等 8000 空闲后退出并重新打开应用。改过 `server.py` 时在 Studio 空闲后运行 `launchctl kill SIGTERM "gui/$(id -u)/local.yfan.z-image-turbo"`，由现有任务重启服务。

在项目根目录核对当前运行的保护协议。

```sh
.venv/bin/python -B - <<'PY'
import asyncio
import server

async def check():
    async with server.omlx_client(3) as client:
        print((await server.guarded_pool_status(client))['render_admission'])

asyncio.run(check())
PY
```

升级 oMLX 后，启动脚本会校验版本和关键源码的 SHA-256。若校验失败，先核对上游的引擎加载、异常恢复、内存预算和启动逻辑，更新脚本与测试后再安装。需要先恢复原版 oMLX 时，在空闲后退出菜单栏应用，将登录任务移到 LaunchAgents 目录外，清除本次会话的变量并重新打开应用。

```sh
agent="$HOME/Library/LaunchAgents/local.yfan.omlx-handoff.plist"
launchctl bootout "gui/$(id -u)" "$agent"
mv -n "$agent" "$HOME/.omlx/bin/z-image/"
launchctl unsetenv OMLX_DEV_SERVER_SCRIPT
open -gj "$HOME/Applications/oMLX.app"
```

撤销后，7860 因缺少保护协议会暂停生图。

## 恢复平时的空闲时间

7860 在交接期间独占 `~/.omlx/render-ttl.lock`。另一个实例启动时，若发现这把锁仍被占用，会跳过恢复。持锁进程退出后系统自动释放锁，后续实例可以接管未完成的恢复。

管理接口会持久化模型设置。7860 在修改前先将模型 ID 和原空闲时间写入 `~/.omlx/render-ttl.json`。取得排他锁后、启动 mflux 前恢复原值（本机 300 秒），取消和失败时也会恢复。如果检测到用户已改成其他值，则以用户的值为准。写入超时后若仍读到原值，服务会在接下来 5 秒内反复核对，以便恢复延迟生效的设置。若这次仍无法确认写入结果或恢复失败，则保留记录，在服务重启及下次生图前重试。整个过程中使用 oMLX 自身的空闲回收逻辑，避免手动卸载中断刚到达的推理。

## 保护范围

这些检查覆盖 7860 和经上述启动脚本进入本机 oMLX 模型池的请求。模型池只允许 Qwen4 主模型与配套的 Inco-Qwen4-35B-A3B-DFlash2 共用 Splash，拒绝单独加载辅助模型或切换到其他引擎。文件锁需要启动方配合。直接运行独立的 MLX、Splash、mflux 或其他推理服务可能绕过协调。新增模型需要先接入同一套锁并更新允许的模型组合。

当本机 oMLX 未运行（例如 Pi 仅使用云端模型）时，7860 在确认 `127.0.0.1:8000` 无法连接且没有运行中的 oMLX 服务进程或原生 `splash` 进程后，直接独占 `~/.omlx/render.lock` 执行生图和视觉任务，跳过 LLM 内存交接，并保留未恢复的 `render-ttl.json` 供下次 oMLX 启动时恢复。若检测到本机 oMLX 正在运行但未启用交接保护或端口无法连接，仍会拒绝生图。
