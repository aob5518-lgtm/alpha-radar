from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from alpha_radar.event_reviews.models import PaperReviewModel


class StoredReviewModel(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    configured: bool
    automatic: bool
    encrypted_config: str = Field(min_length=40, max_length=12000, pattern=r"^[A-Za-z0-9_-]+$")


async def get_model(db: AsyncSession) -> PaperReviewModel | None:
    return await db.get(PaperReviewModel, 1)


async def store_model(db: AsyncSession, payload: StoredReviewModel) -> None:
    values = payload.model_dump()
    await db.execute(
        insert(PaperReviewModel)
        .values(id=1, **values)
        .on_conflict_do_update(index_elements=[PaperReviewModel.id], set_=values)
    )
    await db.commit()
