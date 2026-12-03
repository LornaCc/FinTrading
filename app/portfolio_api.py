"""Account inputs are explicitly saved by the user, never edited by the model."""
from typing import Literal
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from .config import get_settings
from .db import db_conn
from .portfolio_store import save_account, PortfolioConflict
from .portfolio_service import account_snapshot, refresh_review, make_market, ReviewBusy
from .providers import ProviderError

router = APIRouter(prefix='/api/portfolio', tags=['portfolio'])


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: StrictInt = Field(ge=0)


@router.get('')
def read_account():
    return account_snapshot(get_settings())


@router.put('')
def update_account(payload: dict):
    settings = get_settings()
    try:
        with db_conn(settings.db_path) as conn:
            save_account(conn, payload)
    except PortfolioConflict as error:
        raise HTTPException(409, str(error)) from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    return account_snapshot(settings)


@router.post('/review')
def review_account(payload: ReviewRequest):
    try:
        return refresh_review(get_settings(), payload.expected_revision)
    except (PortfolioConflict, ReviewBusy) as error:
        raise HTTPException(409, str(error)) from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None


@router.get('/instruments')
def find_instrument(q: str = Query(min_length=1, max_length=100),
                    asset_type: Literal['fund', 'index'] = 'fund'):
    try:
        return make_market(get_settings()).search_instruments(q, asset_type=asset_type, limit=8)
    except ProviderError as error:
        raise HTTPException(502, error.message) from None
