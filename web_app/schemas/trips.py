from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints, model_validator

from .common import ToolError
from .route import RouteOption, TravelMode

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
RevisionNumber = Annotated[int, Field(ge=1, le=2**63 - 1, strict=True)]
RouteStatus = Literal["pending", "available", "unavailable"]
# Shenzhen trip planning uses current local time (UTC+08:00).
LOCAL_TIME = timezone(timedelta(hours=8))


def to_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


Instant = Annotated[AwareDatetime, AfterValidator(to_utc)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TripResponseMeta(Model):
    api_version: Literal["3"]
    request_id: UUID


class TripFailure(Model):
    success: Literal[False]
    data: None
    error: ToolError
    meta: TripResponseMeta


class Point(Model):
    latitude: FiniteFloat = Field(ge=-90, le=90, strict=True)
    longitude: FiniteFloat = Field(ge=-180, le=180, strict=True)
    coordinate_system: Literal["GCJ-02", "WGS84"]


class TimeConstraint(Model):
    earliest_arrival_at: Instant | None = None
    latest_departure_at: Instant | None = None

    @model_validator(mode="after")
    def check_order(self) -> Self:
        if self.earliest_arrival_at and self.latest_departure_at:
            if self.earliest_arrival_at > self.latest_departure_at:
                raise ValueError("最早到达时间不能晚于最迟离开时间")
        return self


class StopInput(Model):
    name: Name
    address: Text | None = None
    coordinates: Point | None = None
    source_poi_id: Text | None = None
    arrival_at: Instant | None = None
    departure_at: Instant | None = None
    stay_duration_s: int | None = Field(default=None, ge=0, le=604800, strict=True)
    time_constraint: TimeConstraint | None = None
    notes: Text | None = None
    outbound_mode: TravelMode | None = None

    @model_validator(mode="after")
    def check_times(self) -> Self:
        if self.arrival_at is not None and self.departure_at is not None:
            stay = self.departure_at - self.arrival_at
            if stay < timedelta() or (self.stay_duration_s is not None and stay != timedelta(seconds=self.stay_duration_s)):
                raise ValueError("到达、离开与停留时间不一致")
        if self.time_constraint:
            earliest = self.time_constraint.earliest_arrival_at
            latest = self.time_constraint.latest_departure_at
            if ((self.arrival_at and earliest and self.arrival_at < earliest)
                    or (self.departure_at and latest and self.departure_at > latest)):
                raise ValueError("停靠时间超出地点约束")
        return self


class TripStop(StopInput):
    id: UUID
    sequence: int = Field(ge=1, le=20)


class TripLeg(Model):
    id: UUID
    from_stop_id: UUID
    to_stop_id: UUID
    route_status: RouteStatus
    requested_mode: TravelMode | None = None
    transport_mode: TravelMode | None = None
    route: RouteOption | None = None
    route_error_code: str | None = None
    notes: Text | None = None

    @model_validator(mode="after")
    def check_route(self) -> Self:
        if self.route_status == "available":
            if self.route is None or self.transport_mode is None:
                raise ValueError("可用路段必须包含路线和交通方式")
        elif self.route is not None or self.transport_mode is not None:
            raise ValueError("暂缺路线不能附带路线或交通方式")
        if self.route_error_code is not None and self.route_status != "unavailable":
            raise ValueError("仅不可用路段可附带路线错误码")
        return self


class TripAlert(Model):
    id: UUID
    leg_id: UUID
    alert_type: Literal["data_gap"]
    severity: Literal["info"]
    description: Text


class TripPreference(Model):
    purpose: Text | None = None
    allowed_modes: list[TravelMode] = Field(default_factory=list, max_length=3)
    max_walk_m: FiniteFloat | None = Field(default=None, ge=0)
    party_size: int | None = Field(default=None, ge=1, le=10000, strict=True)
    accessibility_notes: Text | None = None
    outdoor_preference: Literal["any", "prefer_indoor", "prefer_outdoor"] = "any"

    @model_validator(mode="after")
    def check_modes(self) -> Self:
        if len(set(self.allowed_modes)) != len(self.allowed_modes):
            raise ValueError("交通方式不能重复")
        return self


class TripFields(Model):
    title: Name
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    travel_date: date | None = None
    start_at: Instant | None = None
    end_at: Instant | None = None
    budget: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    preferences: TripPreference = Field(default_factory=TripPreference)

    @model_validator(mode="after")
    def check_window(self) -> Self:
        if self.start_at and self.end_at and self.start_at > self.end_at:
            raise ValueError("行程开始时间不能晚于结束时间")
        if self.travel_date and self.start_at and self.start_at.astimezone(LOCAL_TIME).date() != self.travel_date:
            raise ValueError("出行日期必须与深圳当地的行程开始日期一致")
        return self


class TripDraftInput(TripFields):
    stops: list[StopInput] = Field(min_length=1, max_length=20)


class TripSnapshot(TripFields):
    stops: list[TripStop] = Field(min_length=1, max_length=20)
    legs: list[TripLeg] = Field(max_length=19)
    alerts: list[TripAlert] = Field(max_length=19)

    @model_validator(mode="after")
    def check_itinerary(self) -> Self:
        modes = self.preferences.allowed_modes
        if modes and any(stop.outbound_mode is not None and stop.outbound_mode not in modes for stop in self.stops[:-1]):
            raise ValueError("路段交通方式不在行程偏好允许范围内")
        ids = [stop.id for stop in self.stops]
        if len(set(ids)) != len(ids) or any(i != stop.sequence for i, stop in enumerate(self.stops, 1)):
            raise ValueError("站点 ID 和顺序必须唯一")
        if list(zip(ids, ids[1:])) != [(leg.from_stop_id, leg.to_stop_id) for leg in self.legs]:
            raise ValueError("每对相邻地点必须有一个路段")
        leg_ids = {leg.id for leg in self.legs}
        if len(leg_ids) != len(self.legs) or any(alert.leg_id not in leg_ids for alert in self.alerts):
            raise ValueError("路线 ID 或提醒关联无效")
        latest = self.start_at
        for stop in self.stops:
            for point in (stop.arrival_at, stop.departure_at):
                if point is None:
                    continue
                if (latest and point < latest) or (self.end_at and point > self.end_at):
                    raise ValueError("停靠时间必须按行程顺序排列且位于行程时间窗口内")
                latest = point
        for origin, destination, leg in zip(self.stops, self.stops[1:], self.legs):
            if origin.departure_at and destination.arrival_at and leg.route:
                if destination.arrival_at - origin.departure_at < timedelta(seconds=leg.route.duration_s):
                    raise ValueError("相邻地点之间的时间不足以覆盖路线耗时")
        return self


class TripPlan(Model):
    id: UUID
    user_id: int
    current_revision: RevisionNumber
    status: Literal["active", "deleted"]
    created_at: AwareDatetime
    updated_at: AwareDatetime


class PlanRevision(Model):
    id: UUID
    plan_id: UUID
    revision_number: RevisionNumber
    parent_revision_no: RevisionNumber | None
    restored_from_revision_no: RevisionNumber | None
    reason: Literal["create", "edit", "restore"]
    created_at: AwareDatetime
    change_summary: str


class PlanProposal(Model):
    id: UUID
    trip_id: UUID | None
    user_id: int
    kind: Literal["create", "edit", "restore"]
    base_revision_no: RevisionNumber | None
    restored_from_revision_no: RevisionNumber | None
    status: Literal["pending", "applied", "discarded", "expired"]
    created_at: AwareDatetime
    expires_at: AwareDatetime
    decided_at: AwareDatetime | None
    applied_trip_id: UUID | None
    applied_revision_no: RevisionNumber | None


class AddStop(Model):
    op: Literal["add_stop"]
    stop: StopInput
    after_stop_id: UUID | None = None


class MoveStop(Model):
    op: Literal["move_stop"]
    stop_id: UUID
    after_stop_id: UUID | None = None


class RemoveStop(Model):
    op: Literal["remove_stop"]
    stop_id: UUID


class ReplaceStop(RemoveStop):
    op: Literal["replace_stop"]
    stop: StopInput


class Rename(Model):
    op: Literal["rename"]
    title: Name


class SetPreferences(Model):
    op: Literal["set_preferences"]
    preferences: TripPreference


class UpdateTimeWindow(Model):
    op: Literal["update_time_window"]
    start_at: Instant | None
    end_at: Instant | None
    travel_date: date | None = None


Operation = Annotated[
    AddStop | MoveStop | RemoveStop | ReplaceStop | Rename | SetPreferences | UpdateTimeWindow,
    Field(discriminator="op"),
]


class RestoreInput(Model):
    base_revision_no: RevisionNumber


class EditInput(RestoreInput):
    operations: list[Operation] = Field(min_length=1, max_length=20)


class ConfirmInput(Model):
    expected_base_revision_no: RevisionNumber | None
    preview_token: str = Field(pattern=r"^[0-9a-f]{64}$")
