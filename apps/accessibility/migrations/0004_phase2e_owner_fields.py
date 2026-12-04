"""Phase 2E: add owner fields to AnalysisRun and AnalysisProfile.

Data migration policy
---------------------
Existing AnalysisRun and AnalysisProfile records (created before Phase 2E)
are assigned owner=None (null).  Null owner means the record is a **shared
demo record** accessible to all authenticated users in read-only mode.

This avoids assigning existing data to an arbitrary user account.  The
configured GEOPULSE_DEMO_ADMIN user (default: 'demo_admin') is created by
Phase 2E management commands, NOT by this migration.

A NULL owner is intentional and permanent for demo/shared records.
"""

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("accessibility", "0003_phase2d_placement_scenarios"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # Add nullable owner to AnalysisRun
        migrations.AddField(
            model_name="analysisrun",
            name="owner",
            field=models.ForeignKey(
                blank=True,
                help_text=(
                    "User that created this run. Null means a shared demo record "
                    "accessible to all authenticated users in read-only mode."
                ),
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="owned_analysis_runs",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        # Add nullable owner + is_public to AnalysisProfile
        migrations.AddField(
            model_name="analysisprofile",
            name="owner",
            field=models.ForeignKey(
                blank=True,
                help_text=(
                    "User that created this profile. Null means a built-in system profile "
                    "available to all users."
                ),
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="owned_profiles",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        # Add owner + is_public to FacilityPlacementScenario
        migrations.AddField(
            model_name="facilityplacementscenario",
            name="owner",
            field=models.ForeignKey(
                blank=True,
                help_text="User that created this scenario. Null means a shared demo scenario.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="owned_scenarios",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
