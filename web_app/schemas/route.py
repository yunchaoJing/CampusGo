from typing import Literal, Self

from pydantic import BaseModel, Field, FiniteFloat, field_validator, model_validator

from .common import CoordinateSystem, Coordinates, NonBlank

TravelMode = Literal["walking", "transit", "driving"]


class RouteQuery(BaseModel):
    origin: Coordinates
    destination: Coordinates
    mode: TravelMode = "walking"
    city: NonBlank = Field(default="深圳", max_length=40)

    @field_validator("origin", "destination", mode="before")
    @classmethod
    def numeric_coordinates(cls, value):
        if isinstance(value, dict) and any(isinstance(value.get(field), bool) for field in ("latitude", "longitude")):
            raise ValueError("经纬度必须是数字")
        return value


class TransitStep(BaseModel):
    line_type: NonBlank | None = None
    departure_stop: NonBlank | None = None
    arrival_stop: NonBlank | None = None


class RouteStep(BaseModel):
    instruction: NonBlank
    distance_m: FiniteFloat = Field(ge=0)
    duration_s: int = Field(ge=0)
    transit: TransitStep | None = None


class RouteOption(BaseModel):
    distance_m: FiniteFloat = Field(ge=0)
    duration_s: int = Field(ge=0)
    steps: list[RouteStep] = Field(min_length=1)
    geometry: list[Coordinates] = Field(min_length=2)
    coordinate_system: CoordinateSystem
    cost_cny: FiniteFloat | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def check_geometry(self) -> Self:
        if any(point.coordinate_system != self.coordinate_system for point in self.geometry):
            raise ValueError("路线点与整条路线的坐标系必须一致")
        return self


class RouteResult(BaseModel):
    mode: TravelMode
    routes: list[RouteOption] = Field(min_length=1)
