"""Request shapes for the rain-rig blind validation of drip curves."""
from typing import Annotated

from pydantic import Field

from domain.contracts import Code, Input


class BlindSessionCreate(Input):
    code: Code
    tile_id: int = Field(gt=0)
    calibration_ids: Annotated[list[int], Field(min_length=1, max_length=10)]


class BlindPredictionsSubmit(Input):
    predictions: Annotated[
        list["BlindPredictionItem"], Field(min_length=1, max_length=200)
    ]


class BlindPredictionItem(Input):
    condition_id: int = Field(gt=0)
    calibration_id: int = Field(gt=0)
