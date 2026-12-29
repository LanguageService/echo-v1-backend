from django.urls import path

from . import views

urlpatterns = [
    path("overview/", views.OverviewView.as_view(), name="admin-panel-overview"),
    path("users/", views.UsersView.as_view(), name="admin-panel-users"),
    path("users/<int:user_id>/", views.UserDetailView.as_view(), name="admin-panel-user"),
    path("requests/", views.RequestsView.as_view(), name="admin-panel-requests"),
    path("api-keys/", views.ApiKeysView.as_view(), name="admin-panel-api-keys"),
    path("api-keys/<int:key_id>/", views.ApiKeyDetailView.as_view(), name="admin-panel-api-key"),
    path("webhooks/", views.WebhooksView.as_view(), name="admin-panel-webhooks"),
    path("billing/", views.BillingView.as_view(), name="admin-panel-billing"),
]
