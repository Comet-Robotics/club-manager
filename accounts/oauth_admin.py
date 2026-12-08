"""Admin registration for confidential authorization-code clients."""

from django import forms
from django.conf import settings
from django.contrib import admin
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from oauth2_provider.models import Application

from accounts.models import OAuthClientScopeAllowance
from accounts.oauth import redirect_scheme


class OAuthApplicationForm(forms.ModelForm):
    name = forms.CharField(max_length=255)
    redirect_uris = forms.CharField(
        label="Redirect URI",
        help_text="The exact callback URL. Use HTTPS; local debug allows HTTP on 127.0.0.1.",
    )
    new_secret = forms.RegexField(
        regex=r"\A[A-Za-z0-9_-]+\Z",
        min_length=43,
        max_length=128,
        required=False,
        widget=forms.PasswordInput,
        label="Client secret",
        help_text="Click Generate to create one, or paste your own. "
        "Store it with the external app. Leave blank when editing to keep the current secret.",
    )

    class Media:
        js = ("accounts/js/generate_secret.js",)

    class Meta:
        model = Application
        fields = ("name", "redirect_uris")

    def clean_redirect_uris(self):
        uri = self.cleaned_data["redirect_uris"]
        redirect_scheme(uri)
        return uri

    def clean(self):
        cleaned = super().clean() or {}
        if self.instance._state.adding and not cleaned.get("new_secret") and "new_secret" not in self.errors:
            self.add_error("new_secret", "Set a client secret for this application.")
        return cleaned


class OAuthScopeAllowanceInline(admin.TabularInline):
    model = OAuthClientScopeAllowance
    fields = ("allow_officer_status", "allow_memberships")
    verbose_name = "optional OAuth scope allowance"
    verbose_name_plural = "optional OAuth scope allowances"
    extra = 0
    can_delete = False

    def has_module_permission(self, request):
        return settings.FEATURE_FLAGS["OAUTH_PROVIDER"] and request.user.is_superuser


class OAuthApplicationAdmin(admin.ModelAdmin):
    form = OAuthApplicationForm
    inlines = (OAuthScopeAllowanceInline,)
    fields = ("name", "redirect_uris", "client_id", "new_secret")
    readonly_fields = ("client_id",)
    list_display = ("name", "redirect_uris", "client_id", "allows_officer_status", "allows_memberships")
    search_fields = ("name",)

    def allows_officer_status(self, obj):
        return bool(
            getattr(obj, "oauthclientscopeallowance", None) and obj.oauthclientscopeallowance.allow_officer_status
        )

    allows_officer_status.boolean = True  # type: ignore[attr-defined]
    allows_officer_status.short_description = "officer_status scope"  # type: ignore[attr-defined]

    def allows_memberships(self, obj):
        return bool(getattr(obj, "oauthclientscopeallowance", None) and obj.oauthclientscopeallowance.allow_memberships)

    allows_memberships.boolean = True  # type: ignore[attr-defined]
    allows_memberships.short_description = "memberships scope"  # type: ignore[attr-defined]

    def has_module_permission(self, request):
        return settings.FEATURE_FLAGS["OAUTH_PROVIDER"] and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return self.has_module_permission(request)

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return self.has_module_permission(request)

    @method_decorator(sensitive_post_parameters("new_secret"))
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        return super().changeform_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        obj.client_type = Application.CLIENT_CONFIDENTIAL
        obj.authorization_grant_type = Application.GRANT_AUTHORIZATION_CODE
        obj.hash_client_secret = True
        obj.skip_authorization = False
        if form.cleaned_data["new_secret"]:
            obj.client_secret = form.cleaned_data["new_secret"]
        super().save_model(request, obj, form, change)
