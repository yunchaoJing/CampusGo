from ..schemas.route import RouteQuery, RouteResult
from .base import Service
from .route_provider import AmapRouteProvider


class RouteService(Service[RouteQuery, RouteResult]):
    module = "route"
    result_model = RouteResult

    @property
    def capability(self):
        if isinstance(self.provider, AmapRouteProvider) and not self.provider.configured:
            return "unavailable"
        return super().capability

    def get_route(self, request: RouteQuery):
        return self.run(request)
