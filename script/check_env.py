"""Read-only Studio readiness check. Run with .venv/bin/python -B -m script.check_env."""
import asyncio
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]


def check_dependencies():
    issues = []
    for line in (ROOT / 'requirements.txt').read_text().splitlines():
        if '==' not in line:
            continue
        package, expected = line.split('==')
        try:
            actual = version(package)
        except PackageNotFoundError:
            actual = '缺失'
        if actual != expected:
            issues.append(f'{package} 需要 {expected}，实际 {actual}')
    return issues


def check_base(folder):
    for component in ('vae', 'text_encoder', 'transformer'):
        directory = folder / component
        index = json.loads((directory / 'model.safetensors.index.json').read_text())
        shards = set(index['weight_map'].values())
        if not shards or any(not (directory / name).is_file() for name in shards):
            raise FileNotFoundError(component)


async def main():
    issues = check_dependencies()
    if issues:
        print(*issues, sep='\n')
        print('请核对主环境的 requirements.txt。')
        return 1
    import server

    print('Studio 依赖正常')
    ready = True
    if not os.access(Path(sys.executable).parent / server.MODEL['cli'], os.X_OK):
        print('缺少 mflux 生图命令')
        ready = False
    try:
        check_base(server.BASE_WEIGHTS)
        server.prompt_budget.measure(server.BASE_WEIGHTS, '帆船')
        print('BF16 权重分片与分词器就绪')
    except Exception as exc:
        print(f'请检查 {server.BASE_WEIGHTS.name} 分片和分词器（{type(exc).__name__}）')
        ready = False
    if server.krea_available():
        try:
            server.prompt_budget.measure_krea(server.KREA_WEIGHTS, '帆船')
            print('Krea 2 Turbo Q4（可选）权重分片与分词器就绪')
        except Exception as exc:
            print(f'请检查 Krea 2 Turbo 分词器（{type(exc).__name__}）')
            ready = False
    else:
        print('Krea 2 Turbo Q4（可选）命令或权重缺失')
    try:
        async with server.omlx_client(3) as client:
            await server.guarded_pool_status(client)
            status = await server.omlx_status(client)
            server.check_splash_config(status['default_model'])
        print('oMLX 交接协议与启动器就绪')
    except server.httpx.ConnectError:
        if await server.splash_process_absent() and await server.omlx_server_process_absent():
            print('本机 oMLX 未运行（将使用独立生图锁，无需本地 LLM 交接）')
        else:
            print('检测到本机 oMLX 或 Splash 进程，但 127.0.0.1:8000 无法连接，请检查 oMLX 配置')
            ready = False
    except Exception as exc:
        print(f'请检查本机 oMLX 服务与交接配置（{type(exc).__name__}）')
        ready = False
    for label, installed in [('Canny', server.canny_available()), ('视觉复核', server.vision.installed())]:
        print(f'{label}（可选）' + ('已安装' if installed else '缺失'))
    available = sum(item['available'] for item in server.lora_status_entries())
    print(f'LoRA（可选）可用 {available}/{len(server.LORA_IDS)}')
    return 0 if ready else 1


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
