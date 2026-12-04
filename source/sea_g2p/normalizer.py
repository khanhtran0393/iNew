from pathlib import Path
from typing import List, Optional

try:
    from . import sea_g2p_rs
    NormalizerRS = getattr(sea_g2p_rs, "Normalizer", None)
    _import_error: Optional[Exception] = None
except ImportError as exc:
    sea_g2p_rs = None
    NormalizerRS = None
    _import_error = exc

SUPPORTED_LANGS = ["vi", "id", "th"]


class Normalizer:
    def __init__(self, lang: str = "vi", db_path: Optional[str] = None):
        if lang not in SUPPORTED_LANGS:
            raise ValueError(f"lang must be one of {SUPPORTED_LANGS}, got {lang}")
        if NormalizerRS is None:
            raise RuntimeError(f"sea_g2p_rs Normalizer is unavailable: {_import_error}")

        self.lang = lang
        if db_path is not None:
            if not Path(db_path).is_file():
                raise FileNotFoundError(f"sea_g2p dictionary file not found: {db_path}")
            self.db_path: Optional[str] = str(db_path)
            self._rs_normalizer = NormalizerRS(lang, self.db_path)
        else:
            default_db = Path(__file__).resolve().parent / "sea_g2p.bin"
            self.db_path = str(default_db) if default_db.is_file() else None
            self._rs_normalizer = NormalizerRS(lang, self.db_path) if self.db_path else NormalizerRS(lang)

    def normalize(self, text: str, punc_norm: bool = True) -> str:
        if not text:
            return ""
        return self._rs_normalizer.normalize(text, punc_norm)

    def normalize_batch(self, texts: List[str], punc_norm: bool = True) -> List[str]:
        if not texts:
            return []
        return list(self._rs_normalizer.normalize_batch(texts, punc_norm))

    def audit(self, text: str) -> dict:
        if hasattr(self._rs_normalizer, "audit"):
            return self._rs_normalizer.audit(text)
        return {"text": text, "lang": self.lang}
