"""Adapt the installed real Rust-backed G2P wrapper without replacing inference."""
from sea_g2p import G2P, Normalizer, SEAPipeline as _InstalledPipeline
try:
    from sea_g2p import punc_norm
except ImportError:
    from sea_g2p.sea_g2p_rs import punc_norm


class SEAPipeline(_InstalledPipeline):
    def run(self, text, punc_norm=True):
        result = super().run(text, punc_norm=punc_norm)
        if isinstance(result, dict):
            result = result["phonemes"]
        if not isinstance(result, str):
            raise TypeError("The installed G2P pipeline did not return phoneme text")
        return result
