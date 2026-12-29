from django.urls import path

from . import pricing, views

urlpatterns = [
    path("overview/", views.OverviewView.as_view(), name="admin-panel-overview"),
    path("users/", views.UsersView.as_view(), name="admin-panel-users"),
    path("users/<int:user_id>/", views.UserDetailView.as_view(), name="admin-panel-user"),
    path("requests/", views.RequestsView.as_view(), name="admin-panel-requests"),
    path("api-keys/", views.ApiKeysView.as_view(), name="admin-panel-api-keys"),
    path("api-keys/<int:key_id>/", views.ApiKeyDetailView.as_view(), name="admin-panel-api-key"),
    path("webhooks/", views.WebhooksView.as_view(), name="admin-panel-webhooks"),
    path("billing/", views.BillingView.as_view(), name="admin-panel-billing"),
    path("pricing/", pricing.PricingView.as_view(), name="admin-panel-pricing"),
    path("pricing/settings/", pricing.PricingSettingsView.as_view(), name="admin-panel-pricing-settings"),
    path("pricing/modes/", pricing.PricingConfigView.as_view(), name="admin-panel-pricing-mode"),
    path("pricing/models/", pricing.ModelRatesView.as_view(), name="admin-panel-model-rates"),
    path("pricing/models/<int:rate_id>/", pricing.ModelRateDetailView.as_view(), name="admin-panel-model-rate"),
    path("usage/", pricing.UsageView.as_view(), name="admin-panel-usage"),
]
