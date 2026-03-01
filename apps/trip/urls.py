from django.urls import path
from apps.trip.endpoints import PlanTripEndpoint

urlpatterns = [
    path("plan/", PlanTripEndpoint.as_view(), name="plan-trip"),
]
