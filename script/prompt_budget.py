"""Count the single user turn passed to mflux without loading MLX or any model."""
from functools import lru_cache
from threading import Lock

from jinja2.sandbox import ImmutableSandboxedEnvironment
from tokenizers import Tokenizer

LIMIT = 512
# mflux 0.25.0 Krea2WeightDefinition uses a fixed template instead of chat_template.jinja.
KREA_TEMPLATE = (
    '<|im_start|>system\nDescribe the image by detailing the color, shape, size, texture, quantity, text, '
    'spatial relationships of the objects and background:<|im_end|>\n<|im_start|>user\n{}<|im_end|>\n'
    '<|im_start|>assistant\n'
)
_load_lock = Lock()


@lru_cache(maxsize=3)
def _load(token_file, template_file, signature):
    tokenizer = Tokenizer.from_file(str(token_file))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    if template_file is None:
        return tokenizer, None
    template = ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True).from_string(
        template_file.read_text(encoding='utf-8'))
    return tokenizer, template


def measure_krea(model, prompt):
    tokens = model / 'tokenizer' / 'tokenizer.json'
    info = tokens.stat()
    with _load_lock:
        tokenizer, _ = _load(tokens, None, (info.st_ino, info.st_mtime_ns, info.st_size))
    return _usage(tokenizer, KREA_TEMPLATE.format(prompt), prompt, 1024)


def measure(model, prompt):
    directory = model / 'tokenizer'
    tokens = directory / 'tokenizer.json'
    template = directory / 'chat_template.jinja'
    signature = tuple((stat.st_ino, stat.st_mtime_ns, stat.st_size)
                      for stat in (tokens.stat(), template.stat()))
    with _load_lock:
        tokenizer, chat = _load(tokens, template, signature)
    formatted = chat.render(messages=[{'role': 'user', 'content': prompt}],
                            add_generation_prompt=True, enable_thinking=True)
    return _usage(tokenizer, formatted, prompt, LIMIT)


def _usage(tokenizer, formatted, prompt, limit):
    encoded = tokenizer.encode(formatted)
    count = len(encoded.ids)
    result = {'tokens': count, 'limit': limit, 'remaining': limit - count}
    if count > limit:
        # Reserve the suffix of the chat template as well as the user prefix.
        end = formatted.index(prompt) + len(prompt)
        suffix = sum(start >= end for start, _ in encoded.offsets)
        offset = encoded.offsets[max(0, limit - suffix)][0] - formatted.index(prompt)
        result['overflow'] = prompt[max(0, offset):][:64]
    return result
