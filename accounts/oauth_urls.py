from django.urls import path

from accounts.oauth_views import (
    AuthorizeView,
    ExchangeTokenView,
    IdentityView,
    MemberView,
    provider_endpoint,
)


app_name = "club_oauth"

urlpatterns = [
    path("authorize/", provider_endpoint(AuthorizeView.as_view()), name="authorize"),
    path("token/", provider_endpoint(ExchangeTokenView.as_view()), name="token"),
    path("identity/", provider_endpoint(IdentityView.as_view()), name="identity"),
    path("member/", provider_endpoint(MemberView.as_view()), name="member"),
]
