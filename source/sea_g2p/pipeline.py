from typing import Dict, Any
from .normalizer import Normalizer
from .g2p import G2P


class SEAPipeline:
    def __init__(self, lang: str = "vi", db_path: str = None):
        self.lang = lang
        self.normalizer = Normalizer(lang=lang, db_path=db_path)
        self.g2p = G2P(lang=lang, db_path=db_path)

    def run(self, text: str, punc_norm: bool = True) -> Dict[str, Any]:
        normalized = self.normalizer.normalize(text, punc_norm=False)
        phonemes = self.g2p.phonemize(normalized, punc_norm=punc_norm)
        return {
            "normalized_text": normalized,
            "phonemes": phonemes,
        }
