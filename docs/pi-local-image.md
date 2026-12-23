# Pi 本地生图与 Qwen4 内存交接

在仓库根目录运行 `./start.command`，打开 [Studio](http://127.0.0.1:7860/)。已有服务由 launchctl 管理。只启动服务可用 `./start.command --serve-only`。改动服务端后，先确认 Studio 没有运行中的任务，再重启 7860 服务。

在本项目中启动 Pi 并允许加载项目扩展，或在启动时显式指定 `pi -e .pi/extensions/z-image.ts`。已打开的会话可用 `/reload` 重新加载扩展。工具只调用本机 7860。可以直接向 Pi 说「画一艘红帆船驶过雪山下的湖面，512 × 512，9 步」，然后说「用上一张图做参考，改成晚霞，原图保留度 0.5」。

| 工具 | 用法 |
| --- | --- |
| `z_image_generate` | 传入 `prompt`，可选 `width`、`height`、`steps`、`seed`。返回任务 ID 和 PNG。 |
| `z_image_edit` | 传入 `prompt`，从项目内的 `image_path` 与 Studio 历史记录的 `image_id` 中选一个。可传 `image_strength`，范围 0 到 1，默认 0.75，越高越接近参考图。 |
| `z_image_status` | 查看当前任务和最近十条历史。 |
| `z_image_cancel` | 用 `id` 取消指定的活动任务。Pi 中断也会请求取消。 |

Studio 和 Pi 共用一个任务。额外的生成请求返回 409。Studio 可以查看等待状态、采样进度和结果，或取消正在等待或运行的任务。图生图会跳过部分采样步骤，进度条按实际采样步数显示。结果保存在 `~/Pictures/Z-Image/<任务 ID>/`。复用参数会清空当前参考图并恢复保留度，若要继续图生图需重新选择图片。

服务只接收 PNG、JPEG、WebP 的 data URL，限制原始文件 12 MiB、解码后 16,777,216 像素。参考图经校验后转为任务私有临时目录中的 PNG。生成成功时先删除源图再发布结果，失败或取消时清理目录。取消会等待解码、子进程创建和进程组退出。提交中断按 `client_id` 补偿取消，提前到达的取消标记保留 30 秒，最多 256 条。已取消及失败的任务可按 ID 短期查询，缓存上限 256 条、有效期 10 分钟。

## Qwen4 和 DFlash2 共用一个 Splash 实例

本机 Qwen4 经 oMLX 的 `external_engine=splash` 启动。SplashEngine 把匹配的 `Inco-Qwen4-35B-A3B-DFlash2` 作为 `--draft-model` 传给同一次 `serve`。同一原生进程加载主权重和辅助草稿权重，执行推测解码，二者作为一组与 Z-Image 互斥。oMLX 的 `dflash_enabled` 控制内置引擎，Splash 有独立的草稿加载路径。oMLX 状态显示一个已加载的主模型，内存预算需要覆盖整组权重、缓存及运行开销。

1. 7860 收到请求后先取得 `~/.omlx/render-ttl.lock` 排他锁，校验 8000 的 `/v1/models/status` 返回整数 `render_admission=1`，再等已有推理和加载完成。此时新到的引擎请求排队。只剩空闲的默认 Qwen4 时，7860 通过 oMLX 管理接口把该模型的空闲卸载时间临时缩短到 **10 秒**。仅对未固定且原空闲时间超过 10 秒的模型生效。oMLX 根据最后一次使用时间和自己的检查周期执行卸载。生图最多等待 360 秒，期间可取消，超时或状态无法确认时终止。
2. 7860 取得 `~/.omlx/render.lock` 的排他锁（EX）后再查一次 oMLX，核对单模型模式、Splash 启动器路径、默认主模型、配套草稿、模型池及原生 Splash 进程。发现其他模型条目、配置异常或状态冲突时阻止启动。mflux 在独立进程组中继承 EX，正常完成或取消时服务等进程组退出后再释放锁。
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
