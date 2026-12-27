"""Rankings, read from bancho."""

from fastapi import APIRouter
from fastapi import Query

from app.services import bancho_data as data

router = APIRouter()

PAGE_SIZE = 50


@router.get("/rankings/{mode}/{ranking_type}")
@router.get("/rankings/{mode}/{ranking_type}/", include_in_schema=False)
async def get_rankings(
    mode: str,
    ranking_type: str,
    country: str | None = Query(None, min_length=2, max_length=2),
    page: int = Query(1, ge=1, le=10_000),
    season: int | None = Query(None, ge=0, le=100_000),
    cursor_page: int | None = Query(None, alias="cursor[page]", ge=1, le=10_000),
) -> dict:
    ruleset = data.ruleset_id(mode)
    if ranking_type == "country":
        ranking = await data.countries(ruleset)
        return {"ranking": ranking, "cursor": None, "total": len(ranking)}
    if ranking_type == "autopilot":
        ruleset = 0  # osu! only
    if ranking_type in ("relax", "autopilot", *data.CHEAT_MODES):
        mode_id = data.variant_mode(ruleset, ranking_type)
        if mode_id is None:
            return {"ranking": [], "cursor": None, "total": 0}
        ruleset = mode_id
    sort = "rscore" if ranking_type == "score" else "pp"
    return await data.rankings(ruleset, sort, cursor_page or page, PAGE_SIZE, country, season)
