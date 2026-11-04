import django.contrib.gis.db.models.fields
import django.contrib.postgres.indexes
import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []

    operations = [
        migrations.CreateModel(
            name="ImportBatch",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("source_kind", models.CharField(choices=[("overpass", "Overpass API"), ("pbf", "OSM PBF extract")], max_length=16)),
                ("source_url", models.URLField(max_length=500)),
                ("query_hash", models.CharField(blank=True, max_length=64)),
                ("osm_timestamp", models.DateTimeField(blank=True, null=True)),
                ("retrieved_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("status", models.CharField(choices=[("started", "Started"), ("succeeded", "Succeeded"), ("partial", "Partial"), ("failed", "Failed")], db_index=True, default="started", max_length=12)),
                ("feature_count", models.PositiveIntegerField(default=0)),
                ("raw_payload_sha256", models.CharField(blank=True, max_length=64)),
                ("raw_payload_path", models.CharField(blank=True, max_length=500)),
                ("attribution", models.CharField(default="© OpenStreetMap contributors", max_length=255)),
                ("metadata", models.JSONField(blank=True, default=dict)),
                ("error_message", models.TextField(blank=True)),
            ],
            options={"ordering": ["-retrieved_at"]},
        ),
        migrations.CreateModel(
            name="StudyArea",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=160)),
                ("slug", models.SlugField(max_length=180, unique=True)),
                ("city", models.CharField(default="Noida", max_length=100)),
                ("state", models.CharField(default="Uttar Pradesh", max_length=100)),
                ("country_code", models.CharField(default="IN", max_length=2)),
                ("boundary", django.contrib.gis.db.models.fields.MultiPolygonField(srid=4326)),
                ("metadata", models.JSONField(blank=True, default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("source_batch", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="study_areas", to="geography.importbatch")),
            ],
            options={"ordering": ["name"]},
        ),
        migrations.CreateModel(
            name="OSMFeature",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("osm_type", models.CharField(choices=[("node", "Node"), ("way", "Way"), ("relation", "Relation")], max_length=8)),
                ("osm_id", models.PositiveBigIntegerField()),
                ("feature_class", models.CharField(max_length=40)),
                ("category", models.CharField(choices=[("parks", "Parks and green space"), ("education", "Education"), ("healthcare", "Healthcare"), ("transit", "Public transport"), ("civic", "Civic and community"), ("other", "Other mapped facility")], db_index=True, max_length=20)),
                ("name", models.CharField(blank=True, max_length=240)),
                ("tags", models.JSONField(blank=True, default=dict)),
                ("geometry", django.contrib.gis.db.models.fields.GeometryField(srid=4326)),
                ("first_seen_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("last_seen_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("source_batch", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="features", to="geography.importbatch")),
            ],
            options={"ordering": ["category", "name", "osm_id"]},
        ),
        migrations.AddIndex(
            model_name="studyarea",
            index=django.contrib.postgres.indexes.GistIndex(fields=["boundary"], name="study_boundary_gist_idx"),
        ),
        migrations.AddIndex(
            model_name="osmfeature",
            index=django.contrib.postgres.indexes.GistIndex(fields=["geometry"], name="osm_geom_gist_idx"),
        ),
        migrations.AddConstraint(
            model_name="osmfeature",
            constraint=models.UniqueConstraint(fields=("osm_type", "osm_id"), name="unique_osm_element"),
        ),
    ]
