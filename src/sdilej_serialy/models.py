from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class Episode:
    episode_id: int
    series_id: int
    series_title: str
    series_original_title: str | None
    season: int
    number: int
    title: str | None = None
    runtime_min: int | None = None
    description: str = ""
    priority_rank: int | None = None
    priority_score: float = 0.0
    original_language: str | None = None
    # Catalog layout: seasons of the series and episodes of this season. They
    # let a single-season series match "E06" or a bare "06" safely.
    season_count: int | None = None
    season_size: int | None = None
    # Series names approved in rules/fastshare-lookup.json (reviewed PR only).
    # They count as series titles for search and identity, nothing else.
    lookup_aliases: tuple[str, ...] = ()
    # Verified naming patterns of this series' uploads (series_patterns):
    # (shape, template, season or 0, ((season, size), ...)). Hashable.
    lookup_patterns: tuple[tuple, ...] = ()

    @property
    def code(self) -> str:
        return f"S{self.season:02d}E{self.number:02d}"

    @property
    def identity(self) -> str:
        return f"{self.series_id}:{self.season}:{self.number}"

    @classmethod
    def from_dict(cls, row: dict[str, Any]) -> "Episode":
        return cls(
            episode_id=int(row["episode_id"]),
            series_id=int(row["series_id"]),
            series_title=str(row["series_title"]),
            series_original_title=row.get("series_original_title"),
            season=int(row["season"]),
            number=int(row["episode"]),
            title=row.get("episode_title") or row.get("episode_name") or row.get("title"),
            runtime_min=row.get("runtime_min") or row.get("runtime"),
            description=row.get("description") or row.get("series_description") or "",
            priority_rank=row.get("priority_rank"),
            priority_score=float(row.get("priority_score") or 0),
            original_language=row.get("original_language") or row.get("series_original_language"),
            season_count=row.get("season_count"),
            season_size=row.get("season_size"),
            lookup_aliases=tuple(str(a) for a in row.get("lookup_aliases") or ()),
            lookup_patterns=tuple(
                (str(p[0]), str(p[1]), int(p[2] or 0), tuple((int(s), int(n)) for s, n in p[3]))
                for p in row.get("lookup_patterns") or ()),
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["episode"] = data.pop("number")
        for key in ("season_count", "season_size"):
            if data[key] is None:
                del data[key]
        if data["lookup_aliases"]:
            data["lookup_aliases"] = list(data["lookup_aliases"])
        else:
            del data["lookup_aliases"]
        if data["lookup_patterns"]:
            data["lookup_patterns"] = [[p[0], p[1], p[2], [list(x) for x in p[3]]] for p in data["lookup_patterns"]]
        else:
            del data["lookup_patterns"]
        data["episode_code"] = self.code
        return data
