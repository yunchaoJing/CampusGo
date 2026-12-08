from datetime import timedelta
from typing import Protocol
from uuid import uuid4, uuid5

from pydantic import ValidationError

from ..schemas.route import RouteQuery, RouteResult
from ..schemas.trips import LOCAL_TIME, TripAlert, TripDraftInput, TripLeg, TripSnapshot, TripStop
from .base import ServiceError


class RouteProvider(Protocol):
    def __call__(self, query: RouteQuery, /) -> RouteResult:
        """Resolve one explicitly requested transport mode through the route service."""
        ...


def _stop_index(stops, stop_id):
    for index, stop in enumerate(stops):
        if stop.id == stop_id:
            return index
    raise ServiceError(422, "INVALID_INPUT", "指定地点不存在于当前方案")


def apply_operations(snapshot, operations):
    fields = snapshot.model_dump(exclude={"stops", "legs", "alerts"})
    stops = list(snapshot.stops)
    for operation in operations:
        match operation.op:
            case "add_stop":
                index = _stop_index(stops, operation.after_stop_id) + 1 if operation.after_stop_id else 0
                stops.insert(index, TripStop(id=uuid4(), sequence=1, **operation.stop.model_dump()))
            case "replace_stop":
                index = _stop_index(stops, operation.stop_id)
                stops[index] = TripStop(id=operation.stop_id, sequence=1, **operation.stop.model_dump())
            case "remove_stop":
                stops.pop(_stop_index(stops, operation.stop_id))
            case "move_stop":
                item = stops.pop(_stop_index(stops, operation.stop_id))
                index = _stop_index(stops, operation.after_stop_id) + 1 if operation.after_stop_id else 0
                stops.insert(index, item)
            case "rename":
                fields["title"] = operation.title
            case "set_preferences":
                fields["preferences"] = operation.preferences
            case "update_time_window":
                fields.update(start_at=operation.start_at, end_at=operation.end_at)
                if "travel_date" in operation.model_fields_set:
                    fields["travel_date"] = operation.travel_date
                elif operation.start_at:
                    fields["travel_date"] = operation.start_at.astimezone(LOCAL_TIME).date()
    return fields, stops


def _resolve_leg(leg, origin, destination, provider):
    if provider is None or leg.requested_mode is None or not origin.coordinates or not destination.coordinates:
        return leg
    query = RouteQuery(
        origin=origin.coordinates.model_dump(),
        destination=destination.coordinates.model_dump(),
        mode=leg.requested_mode,
    )
    try:
        result = RouteResult.model_validate(provider(query))
    except ServiceError as exc:
        return leg.model_copy(update={"route_status": "unavailable", "route_error_code": exc.error.code})
    except ValidationError:
        return leg.model_copy(update={"route_status": "unavailable", "route_error_code": "INVALID_PROVIDER_RESPONSE"})
    if result.mode != query.mode:
        return leg.model_copy(update={"route_status": "unavailable", "route_error_code": "INVALID_PROVIDER_RESPONSE"})
    route = result.routes[0]
    if origin.departure_at and destination.arrival_at:
        if destination.arrival_at - origin.departure_at < timedelta(seconds=route.duration_s):
            return leg.model_copy(update={"route_status": "unavailable", "route_error_code": "INSUFFICIENT_TRAVEL_TIME"})
    return TripLeg(
        id=leg.id, from_stop_id=origin.id, to_stop_id=destination.id,
        route_status="available", requested_mode=leg.requested_mode, transport_mode=result.mode, route=route,
    )


def _route_input(stop):
    return (stop.name, stop.coordinates, stop.arrival_at, stop.departure_at)


def build_snapshot(fields, stops, provider: RouteProvider | None, base=None):
    # Validate the entire requested schedule before calling any provider.
    draft = TripDraftInput.model_validate({
        **fields, "stops": [stop.model_dump(exclude={"id", "sequence"}) for stop in stops],
    })
    if draft.travel_date is None and draft.start_at:
        draft.travel_date = draft.start_at.astimezone(LOCAL_TIME).date()
    stops = [stop.model_copy(update={"sequence": i}) for i, stop in enumerate(stops, 1)]
    old_legs = {(leg.from_stop_id, leg.to_stop_id): leg for leg in base.legs} if base else {}
    old_stops = {stop.id: _route_input(stop) for stop in base.stops} if base else {}
    pairs = list(zip(stops, stops[1:]))
    modes = draft.preferences.allowed_modes
    default_mode = modes[0] if len(modes) == 1 else None
    legs = []
    for origin, destination in pairs:
        old = old_legs.get((origin.id, destination.id))
        legs.append(TripLeg(id=old.id if old else uuid4(), from_stop_id=origin.id,
                            to_stop_id=destination.id, route_status="pending",
                            requested_mode=origin.outbound_mode or default_mode))
    snapshot = TripSnapshot(**draft.model_dump(exclude={"stops"}), stops=stops, legs=legs, alerts=[])
    reuse = (base is not None and modes == base.preferences.allowed_modes
             and draft.start_at == base.start_at and draft.end_at == base.end_at
             and draft.travel_date == base.travel_date)
    for index, (origin, destination) in enumerate(pairs):
        old = old_legs.get((origin.id, destination.id))
        if (old and old.route_status == "available" and reuse
                and old.transport_mode == legs[index].requested_mode
                and old_stops.get(origin.id) == _route_input(origin)
                and old_stops.get(destination.id) == _route_input(destination)):
            legs[index] = old.model_copy(update={"requested_mode": legs[index].requested_mode})
        else:
            legs[index] = _resolve_leg(legs[index], origin, destination, provider)
    descriptions = {"pending": "路线信息待补充", "unavailable": "暂未取得路线信息"}
    alerts = [
        TripAlert(id=uuid5(leg.id, "route-data-gap"), leg_id=leg.id, alert_type="data_gap", severity="info",
                  description="预估路线耗时超过已安排的段间时间" if leg.route_error_code == "INSUFFICIENT_TRAVEL_TIME"
                  else descriptions[leg.route_status])
        for leg in legs if leg.route_status != "available"
    ]
    return TripSnapshot.model_validate({**snapshot.model_dump(), "legs": legs, "alerts": alerts})


def new_stops(draft):
    return [TripStop(id=uuid4(), sequence=index, **stop.model_dump())
            for index, stop in enumerate(draft.stops, 1)]


def snapshot_view(snapshot):
    view = snapshot.model_dump(mode="json")
    for leg in view["legs"]:
        route = leg["route"] or {}
        leg.update(distance_m=route.get("distance_m"), duration_s=route.get("duration_s"))
    return view


def _change(operation, entity, before, after, entity_id=None, field=None):
    return dict(operation=operation, entity=entity, before=before, after=after,
                entity_id=entity_id, field=field)


def diff_snapshots(base, candidate):
    before = snapshot_view(base) if base else {}
    after = snapshot_view(candidate)
    changes = []
    for field in ("title", "timezone", "travel_date", "start_at", "end_at", "budget", "preferences"):
        old, new = before.get(field), after[field]
        if old != new:
            changes.append(_change("update" if base else "add", "plan", old, new, field=field))
    for section, entity in (("stops", "stop"), ("legs", "leg"), ("alerts", "alert")):
        old_items = {item["id"]: item for item in before.get(section, [])}
        new_items = {item["id"]: item for item in after[section]}
        for item_id, old in old_items.items():
            if item_id not in new_items:
                changes.append(_change("remove", entity, old, None, item_id))
        for item_id, new in new_items.items():
            old = old_items.get(item_id)
            if old is None:
                changes.append(_change("add", entity, None, new, item_id))
                continue
            for field, value in new.items():
                if old[field] != value:
                    changes.append(_change("move" if field == "sequence" else "update",
                                           entity, old[field], value, item_id, field))
    return changes
