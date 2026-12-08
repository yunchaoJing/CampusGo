from .agent import AgentService
from .location import LocationService
from .nearby import NearbyService
from .nearby_provider import AmapNearbyProvider
from .recommendation import RecommendationService
from .route import RouteService
from .route_provider import AmapRouteProvider
from .weather import WeatherService

location = LocationService()
weather = WeatherService()
route = RouteService(AmapRouteProvider())
nearby = NearbyService(AmapNearbyProvider())
recommendation = RecommendationService()
agent = AgentService()


def capabilities():
    services = (location, weather, route, nearby, recommendation, agent)
    return {service.module: service.capability for service in services}
