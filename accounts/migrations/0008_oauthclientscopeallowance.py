"""
Per-client allowance for optional OAuth scopes beyond ``identity``.

Existing clients keep one row with both flags disabled, so they remain
identity-only by default.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0007_userstub"),
        ("oauth2_provider", "0022_refreshtoken_token_family_index"),
    ]

    operations = [
        migrations.CreateModel(
            name="OAuthClientScopeAllowance",
            fields=[
                (
                    "application",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        serialize=False,
                        to="oauth2_provider.application",
                        verbose_name="application",
                    ),
                ),
                (
                    "allow_officer_status",
                    models.BooleanField(
                        default=False,
                        help_text="Allow this client to request the officer_status scope.",
                        verbose_name="allow officer status",
                    ),
                ),
                (
                    "allow_memberships",
                    models.BooleanField(
                        default=False,
                        help_text="Allow this client to request the memberships scope.",
                        verbose_name="allow memberships",
                    ),
                ),
            ],
            options={
                "verbose_name": "OAuth client scope allowance",
                "verbose_name_plural": "OAuth client scope allowances",
            },
        ),
    ]
