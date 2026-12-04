import logging
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger("sea_g2p")

try:
    from . import sea_g2p_rs
    _RustG2P = getattr(sea_g2p_rs, "G2P", None)
    _import_error: Optional[Exception] = None
except ImportError as exc:
    sea_g2p_rs = None
    _RustG2P = None
    _import_error = exc

SUPPORTED_LANGS = ["vi", "id", "th"]


class G2P:
    def __init__(self, lang: str = "vi", db_path: Optional[str] = None, **kwargs):
        if lang not in SUPPORTED_LANGS:
            raise ValueError(f"lang must be one of {SUPPORTED_LANGS}, got {lang}")
        if _RustG2P is None:
            raise RuntimeError(f"sea_g2p_rs native module is unavailable: {_import_error}")

        resolved_db = str(db_path) if db_path else str(Path(__file__).resolve().parent / "sea_g2p.bin")
        if not Path(resolved_db).is_file():
            raise FileNotFoundError(f"sea_g2p dictionary file not found: {resolved_db}")

        self.lang = lang
        self.db_path = resolved_db
        self._rust_engine = _RustG2P(self.db_path)
        logger.debug("Initialized Rust G2P engine for lang=%s with %s", lang, self.db_path)

    def convert(self, text: str, punc_norm: bool = True) -> str:
        if not text:
            return ""
        if self.lang == "vi":
            return self._rust_engine.phonemize(text, punc_norm)
        t = sea_g2p_rs.punc_norm(text) if (punc_norm and hasattr(sea_g2p_rs, "punc_norm")) else text
        if self.lang == "th":
            return self._rust_engine.phonemize_th(t)
        if self.lang == "id":
            return self._rust_engine.phonemize_id(t)
        raise ValueError(f"Unsupported lang: {self.lang}")

    def phonemize(self, text: str, punc_norm: bool = True) -> str:
        return self.convert(text, punc_norm=punc_norm)

    def phonemize_batch(self, texts: List[str], punc_norm: bool = True) -> List[str]:
        if not texts:
            return []
        if self.lang == "vi":
            return list(self._rust_engine.phonemize_batch(texts, punc_norm))
        prepared = [
            sea_g2p_rs.punc_norm(t) if (punc_norm and hasattr(sea_g2p_rs, "punc_norm")) else t
            for t in texts
        ]
        if self.lang == "th":
            return list(self._rust_engine.phonemize_th_batch(prepared))
        if self.lang == "id":
            return list(self._rust_engine.phonemize_id_batch(prepared))
        raise ValueError(f"Unsupported lang: {self.lang}")
