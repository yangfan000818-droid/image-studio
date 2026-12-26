import tempfile
import unittest
from pathlib import Path

from tokenizers import Tokenizer, models, pre_tokenizers

from script import prompt_budget


class PromptBudgetTests(unittest.TestCase):
    def test_budget_counts_both_template_ends_and_reports_exact_overflow(self):
        with tempfile.TemporaryDirectory() as directory:
            model = Path(directory)
            folder = model / 'tokenizer'
            folder.mkdir()
            tokens = Tokenizer(models.WordLevel({'?': 0}, unk_token='?'))
            tokens.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
            tokens.enable_truncation(512)
            tokens.save(str(folder / 'tokenizer.json'))
            template = folder / 'chat_template.jinja'
            template.write_text("user {{ messages[0].content }} assistant")
            prompt = ' '.join(['帆船'] * 510)
            usage = prompt_budget.measure(model, prompt)
            self.assertEqual(usage, {'tokens': 512, 'limit': 512, 'remaining': 0})
            overflow = prompt_budget.measure(model, prompt + ' 红帆')
            self.assertEqual(overflow['remaining'], -1)
            self.assertEqual(overflow['overflow'], '红帆')
            template.write_text("user {{ messages[0].content }} assistant start")
            self.assertEqual(prompt_budget.measure(model, prompt)['remaining'], -1)
