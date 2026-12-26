"""Vinted catalog index (for Discord autocomplete) and reusable exclusion presets."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from vinted_sniper.core.filters import normalize_text

logger = logging.getLogger(__name__)

EXCLUDE_PRESETS: dict[str, tuple[str, ...]] = {
    "none": (),
    "laptops": (
        "capa",
        "housse",
        "funda",
        "coque",
        "etui",
        "bolsa",
        "mala",
        "mochila",
        "sacoche",
        "sleeve",
        "dock",
        "docking",
        "suporte",
        "stand",
        "autocolante",
        "sticker",
        "skin",
        "pelicula",
        "carcaca",
        "chassis",
        "palmrest",
        "bezel",
        "topcase",
        "bottom case",
        "motherboard",
        "placa mae",
        "placa base",
        "carte mere",
        "dalle",
        "dobradica",
        "charniere",
        "bisagra",
        "dc jack",
        "torre",
        "desktop",
        "pc fixe",
        "sobremesa",
        "monitor",
        "moniteur",
        "so carregador",
        "apenas carregador",
        "chargeur seul",
        "charger only",
        "solo cargador",
        "carregador para",
        "chargeur pour",
        "cargador para",
        "charger for",
        "bateria para",
        "batterie pour",
        "battery for",
        "ecra para",
        "ecran pour",
        "pantalla para",
        "screen for",
        "teclado para",
        "clavier pour",
        "keyboard for",
        "chromebook",
    ),
    "hardware_pc": (
        "caixa vazia",
        "box only",
        "cooler only",
        "so cooler",
        "fan only",
        "waterblock",
        "backplate",
        "cabo",
        "cable",
        "adaptador",
        "adapter",
        "suporte",
        "bracket",
        "riser",
    ),
    "sneakers_fashion": (
        "atacadores",
        "laces",
        "palmilhas",
        "insoles",
        "caixa vazia",
        "box only",
        "dust bag",
        "saco",
        "protetor",
        "crease protector",
    ),
}


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """Single Vinted.pt catalog entry indexed for fast autocomplete search."""

    id: int
    title: str
    title_norm: str
    path: str
    slug: str
    is_leaf: bool
    search_blob: str

    def format_choice_name(self) -> str:
        """Format a compact Discord autocomplete label (<= 100 chars)."""
        label = f"{self.id} — {self.title}"
        if self.path and self.path != self.title:
            parts = [p.strip() for p in self.path.split(">")]
            parent = parts[-2] if len(parts) >= 2 else ""
            if parent:
                label = f"{self.id} — {self.title} ({parent})"
        return label[:100]


class CatalogIndex:
    """In-memory index over `data/vinted_catalogs.json` for fast search & validation."""

    def __init__(self, entries: list[CatalogEntry] | None = None) -> None:
        self._entries: list[CatalogEntry] = list(entries or [])
        self._by_id: dict[int, CatalogEntry] = {e.id: e for e in self._entries}

    @classmethod
    def from_file(cls, path: Path) -> CatalogIndex:
        if not path.is_file():
            logger.warning("Vinted catalogs file not found at %s; autocomplete disabled.", path)
            return cls([])
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load Vinted catalogs from %s: %s", path, exc)
            return cls([])

        if not isinstance(raw, list):
            return cls([])

        entries: list[CatalogEntry] = []
        for item in raw:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            try:
                cid = int(item["id"])
            except (TypeError, ValueError):
                continue
            title = str(item.get("titulo") or item.get("title") or "").strip()
            path_str = str(item.get("caminho") or item.get("path") or title).strip()
            slug = str(item.get("slug") or "").strip()
            is_leaf = bool(item.get("folha", False))
            title_clean = title or str(cid)
            blob = normalize_text(f"{cid} {title_clean} {path_str} {slug.replace('-', ' ')}")
            entries.append(
                CatalogEntry(
                    id=cid,
                    title=title_clean,
                    title_norm=normalize_text(title_clean),
                    path=path_str,
                    slug=slug,
                    is_leaf=is_leaf,
                    search_blob=blob,
                )
            )
        return cls(entries)

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, catalog_id: int) -> CatalogEntry | None:
        return self._by_id.get(catalog_id)

    def search(self, query: str, *, limit: int = 25) -> list[CatalogEntry]:
        """Search catalogs by numeric ID, Portuguese title/path, or English slug."""
        q = normalize_text(query).strip()
        if not q:
            # Show popular tech/fashion leaf categories first when empty
            preferred_ids = (3580, 3602, 3620, 3650, 1242, 2050, 1206)
            seeded = [self._by_id[cid] for cid in preferred_ids if cid in self._by_id]
            if len(seeded) >= limit:
                return seeded[:limit]
            seen = {e.id for e in seeded}
            for e in self._entries:
                if e.id not in seen:
                    seeded.append(e)
                    if len(seeded) >= limit:
                        break
            return seeded

        tokens = [tok for tok in q.split() if tok]
        scored: list[tuple[int, int, CatalogEntry]] = []
        for entry in self._entries:
            if not all(tok in entry.search_blob for tok in tokens):
                continue
            score = 0
            if str(entry.id) == q:
                score += 100
            elif str(entry.id).startswith(q):
                score += 50
            if entry.title_norm == q:
                score += 40
            elif q in entry.title_norm:
                score += 20
            if entry.is_leaf:
                score += 5
            scored.append((score, -len(entry.path), entry))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [entry for _, _, entry in scored[:limit]]
