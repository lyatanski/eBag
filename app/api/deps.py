from typing import Annotated

from fastapi import Depends, Path, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.db import get_db
from app.schemas import MAX_ID, Limit, Offset

DbSession = Annotated[Session, Depends(get_db)]
# Path ids share the bounds of the INTEGER primary keys; anything else is a 422, not a DB error.
ResourceId = Annotated[int, Path(gt=0, le=MAX_ID)]


class PageParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: Limit = 20
    offset: Offset = 0


Pagination = Annotated[PageParams, Query()]
