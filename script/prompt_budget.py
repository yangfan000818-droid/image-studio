"""Count the single user turn passed to mflux without loading MLX or any model."""
from functools import lru_cache
from threading import Lock

from jinja2.sandbox import ImmutableSandboxedEnvironment
from tokenizers import Tokenizer

LIMIT = 512
_load_lock = Lock()


@lru_cache(maxsize=2)
def _load(token_file, template_file, signature):
    tokenizer = Tokenizer.from_file(str(token_file))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    template = ImmutableSandboxedEnvironment(trim_blocks=True, lstrip_blocks=True).from_string(
        template_file.read_text(encoding='utf-8'))
    return tokenizer, template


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
    encoded = tokenizer.encode(formatted)
    count = len(encoded.ids)
    result = {'tokens': count, 'limit': LIMIT, 'remaining': LIMIT - count}
    if count > LIMIT:
        # Reserve the suffix of the chat template as well as the user prefix.
        end = formatted.index(prompt) + len(prompt)
        suffix = sum(start >= end for start, _ in encoded.offsets)
        offset = encoded.offsets[max(0, LIMIT - suffix)][0] - formatted.index(prompt)
        result['overflow'] = prompt[max(0, offset):][:64]
    return result
