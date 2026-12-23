"""Start the stock macOS oMLX server with the local render admission policy."""
import argparse
import hashlib
import sys
from pathlib import Path


# Check the hooks before importing the model stack on an updated installation.
SOURCES = {
    'cli.py': '522b221101a631080963d560bf221809e45b0c3fe80456987ecef0a24ac7dbbf',
    'engine_pool.py': '8a729657e1c2f8c9677766aadb253014d5c73b4ef7a698d327271dff51aa8f76',
    'engine/splash.py': 'e5635baf2f3c586f5923f74031e39e6c27062515f003c7efd442320b559a6add',
    'process_memory_enforcer.py': '2fe9f2ef726b8dbeb024704f8e949a9560e0043ca1005046e9d2c2dd8a432464',
    'server.py': 'f3ac1faea8419ab5f1e3b469359af6ad36f44da714f626c9cd20faec2ce12db2',
}


def check_runtime():
    import omlx
    from omlx.settings import resolve_default_base_path

    if omlx.__version__ != '0.8.8' or resolve_default_base_path() != Path.home() / '.omlx':
        raise RuntimeError('Unsupported oMLX version or base directory for Z-Image')
    root = Path(omlx.__file__).parent
    for name, expected in SOURCES.items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
            raise RuntimeError(f'Check Z-Image compatibility with the updated oMLX {name}')


def install_policy():
    from omlx import server
    from render_admission import RequestContext, install

    install()
    server.app.add_middleware(RequestContext)


def main():
    check_runtime()
    from omlx import cli

    # Validate the menu bar's arguments without saving CLI overrides to disk.
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    if (args.host, args.port) != ('127.0.0.1', 8000):
        parser.error('Expected the local oMLX service on 127.0.0.1:8000')

    # Keep oMLX's normal MLX runtime selection and socket binding order.
    original_bind = cli._bind_socket

    def bind(config):
        cli._bind_socket = original_bind
        if (config.host, config.port) != (args.host, args.port):
            raise RuntimeError('Saved oMLX address differs from the local endpoint')
        listener = original_bind(config)
        try:
            install_policy()
        except BaseException:
            listener.close()
            raise
        return listener

    cli._bind_socket = bind
    sys.argv[1:] = ['serve']
    cli.main()


if __name__ == '__main__':
    main()
