"""Tests for the OSM Import Data Quality Audit command and service."""

import hashlib
import json
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile

from django.contrib.gis.geos import LineString, MultiPolygon, Point, Polygon
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from apps.geography.audit import OSMImportAuditor, ImportBatchNotFoundError
from apps.geography.models import ImportBatch, OSMFeature, OSMRelationMember, StudyArea


class OSMImportAuditTests(TestCase):
    """Test suite for the OSM import data quality audit command and auditor."""

    def setUp(self):
        # Create a sample study area: bounding box (77.30, 28.60) to (77.40, 28.70)
        boundary_polygon = Polygon(
            (
                (77.30, 28.60),
                (77.40, 28.60),
                (77.40, 28.70),
                (77.30, 28.70),
                (77.30, 28.60),
            ),
            srid=4326,
        )
        self.study_area = StudyArea.objects.create(
            name="Audit Test Study Area (pilot window)",
            slug="audit-test-area",
            boundary=MultiPolygon(boundary_polygon, srid=4326),
        )

        self.batch = ImportBatch.objects.create(
            status=ImportBatch.Status.SUCCEEDED,
            source_kind=ImportBatch.SourceKind.OVERPASS,
            source_url="https://overpass-api.de/api/interpreter",
            osm_timestamp=timezone.now(),
            retrieved_at=timezone.now(),
            raw_payload_sha256="abcdef1234567890" * 4,
            raw_payload_path="/tmp/test_audit_payload.json",
            attribution="OpenStreetMap contributors",
            metadata={
                "study_area_id": self.study_area.id,
                "study_area_slug": self.study_area.slug,
                "query": "[out:json];node(bbox);out body;",
                "bbox": [28.60, 77.30, 28.70, 77.40],
                "elements_received": 10,
                "skipped_reasons": {
                    "unsupported_relation": [
                        {"osm_type": "relation", "osm_id": 99901, "role": "route"}
                    ],
                    "duplicate_in_payload": [
                        {"osm_type": "node", "osm_id": 10001}
                    ],
                },
            },
        )

    def test_audit_missing_batch_raises_not_found(self):
        auditor = OSMImportAuditor(batch_id=999999)
        with self.assertRaises(ImportBatchNotFoundError):
            auditor.run()

        with self.assertRaises(CommandError) as ctx:
            call_command("audit_osm_import", "--batch", "999999")
        self.assertIn("ImportBatch with ID 999999 does not exist", str(ctx.exception))

    def test_audit_command_requires_batch_argument(self):
        with self.assertRaises(CommandError) as ctx:
            call_command("audit_osm_import")
        self.assertIn("Please specify a batch ID", str(ctx.exception))

    def test_audit_full_feature_breakdown(self):
        # 1. Inside StudyArea: Named park polygon
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.WAY,
            osm_id=101,
            feature_class="leisure",
            category=OSMFeature.Category.PARKS,
            name="Green Valley Park",
            geometry=Polygon(
                (
                    (77.32, 28.62),
                    (77.34, 28.62),
                    (77.34, 28.64),
                    (77.32, 28.64),
                    (77.32, 28.62),
                ),
                srid=4326,
            ),
            source_batch=self.batch,
            tags={"leisure": "park", "name": "Green Valley Park"},
        )

        # 2. Inside StudyArea: Unnamed transit node with suspicious tag (fixme)
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=102,
            feature_class="highway",
            category=OSMFeature.Category.TRANSIT,
            name="",
            geometry=Point(77.35, 28.65, srid=4326),
            source_batch=self.batch,
            tags={"highway": "bus_stop", "fixme": "verify coordinates"},
        )

        # 3. Inside StudyArea: Unnamed park node with lifecycle tag (disused:leisure)
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=103,
            feature_class="leisure",
            category=OSMFeature.Category.PARKS,
            name="",
            geometry=Point(77.36, 28.66, srid=4326),
            source_batch=self.batch,
            tags={"disused:leisure": "pitch", "note": "community ground"},
        )

        # 4. Crossing boundary: Education line string
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.WAY,
            osm_id=104,
            feature_class="amenity",
            category=OSMFeature.Category.EDUCATION,
            name="School Access Road",
            geometry=LineString(
                ((77.29, 28.65), (77.35, 28.65)),
                srid=4326,
            ),
            source_batch=self.batch,
            tags={"highway": "service", "name": "School Access Road"},
        )

        # 5. Outside StudyArea: Healthcare node
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=105,
            feature_class="amenity",
            category=OSMFeature.Category.HEALTHCARE,
            name="Remote Clinic",
            geometry=Point(77.50, 28.80, srid=4326),
            source_batch=self.batch,
            tags={"amenity": "clinic", "name": "Remote Clinic"},
        )

        # 6. Invalid Geometry: Self-intersecting bowtie polygon
        # (PostGIS ST_IsValid will return False with Self-intersection reason)
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.WAY,
            osm_id=106,
            feature_class="amenity",
            category=OSMFeature.Category.CIVIC,
            name="Invalid Geometry Building",
            geometry=Polygon(
                (
                    (77.31, 28.61),
                    (77.33, 28.63),
                    (77.31, 28.63),
                    (77.33, 28.61),
                    (77.31, 28.61),
                ),
                srid=4326,
            ),
            source_batch=self.batch,
            tags={"amenity": "townhall", "name": "Invalid Geometry Building"},
        )

        auditor = OSMImportAuditor(batch_id=self.batch.id)
        report = auditor.run()

        # Check total count
        self.assertEqual(report.total_features, 6)

        # Check category counts
        self.assertEqual(report.category_counts.get("parks"), 2)
        self.assertEqual(report.category_counts.get("transit"), 1)
        self.assertEqual(report.category_counts.get("education"), 1)
        self.assertEqual(report.category_counts.get("healthcare"), 1)
        self.assertEqual(report.category_counts.get("civic"), 1)

        # Check OSM type counts
        self.assertEqual(report.osm_type_counts.get("node"), 3)
        self.assertEqual(report.osm_type_counts.get("way"), 3)

        # Check geometry distribution
        self.assertEqual(report.geometry_type_counts.get("Point"), 3)
        self.assertEqual(report.geometry_type_counts.get("Polygon"), 2)
        self.assertEqual(report.geometry_type_counts.get("LineString"), 1)

        # Check invalid geometries
        self.assertEqual(report.invalid_geometry_count, 1)
        self.assertEqual(report.invalid_geometries[0]["osm_id"], 106)
        self.assertIn("Self-intersection", report.invalid_geometries[0]["reason"])

        # Check unnamed features
        self.assertEqual(report.unnamed_count, 2)
        self.assertEqual(report.unnamed_by_category.get("transit"), 1)
        self.assertEqual(report.unnamed_by_category.get("parks"), 1)

        # Check spatial counts
        self.assertTrue(report.spatial_audit_available)
        self.assertEqual(report.strictly_within_count, 4)  # 101, 102, 103, 106
        self.assertEqual(report.boundary_intersecting_count, 1)  # 104 crosses boundary
        self.assertEqual(report.inside_count, 5)  # strictly within + boundary
        self.assertEqual(report.outside_count, 1)  # 105 is completely outside
        self.assertEqual(report.outside_sample[0]["osm_id"], 105)

        # Check query envelope distinction
        self.assertTrue(report.is_query_bounding_box)
        self.assertIsNotNone(report.spatial_advisory)

        # Check suspicious tags
        self.assertEqual(report.suspicious_tags_count, 2)  # 102 (fixme) and 103 (disused + note)

        # Check skipped elements in metadata
        self.assertEqual(len(report.skipped_elements_from_metadata), 2)
        self.assertEqual(report.skipped_duplicates_count, 1)

        # Check verdict
        self.assertEqual(report.verdict_status, "FAIL")
        self.assertIn("1 invalid geometry", report.verdict_summary)

    def test_audit_study_area_resolution_modes(self):
        # 1. Resolution via metadata study_area_slug
        batch_slug = ImportBatch.objects.create(
            status=ImportBatch.Status.SUCCEEDED,
            source_kind=ImportBatch.SourceKind.OVERPASS,
            metadata={"study_area_slug": self.study_area.slug},
        )
        report_slug = OSMImportAuditor(batch_id=batch_slug.id).run()
        self.assertEqual(report_slug.study_area, self.study_area)
        self.assertEqual(report_slug.study_area_resolution_method, "metadata.study_area_slug")

        # 2. Batch without any study area reference
        batch_none = ImportBatch.objects.create(
            status=ImportBatch.Status.SUCCEEDED,
            source_kind=ImportBatch.SourceKind.OVERPASS,
            metadata={},
        )
        report_none = OSMImportAuditor(batch_id=batch_none.id).run()
        self.assertIsNone(report_none.study_area)
        self.assertFalse(report_none.spatial_audit_available)

    def test_audit_payload_file_verification_and_checksum_match(self):
        content = b'{"elements": [{"id": 1, "type": "node"}]}'
        expected_hash = hashlib.sha256(content).hexdigest()

        with NamedTemporaryFile(suffix=".json") as tmp:
            tmp.write(content)
            tmp.flush()

            batch = ImportBatch.objects.create(
                status=ImportBatch.Status.SUCCEEDED,
                source_kind=ImportBatch.SourceKind.OVERPASS,
                raw_payload_path=tmp.name,
                raw_payload_sha256=expected_hash,
                metadata={},
            )

            report = OSMImportAuditor(batch_id=batch.id).run()
            self.assertTrue(report.raw_payload_file_exists)
            self.assertEqual(report.raw_payload_file_size, len(content))
            self.assertEqual(report.calculated_payload_sha256, expected_hash)
            self.assertTrue(report.raw_payload_sha256_match)

    def test_tampered_payload_detected(self):
        original_hash = "0" * 64
        with NamedTemporaryFile(suffix=".json") as tmp:
            tmp.write(b'{"elements": ["tampered"]}')
            tmp.flush()

            batch = ImportBatch.objects.create(
                status=ImportBatch.Status.SUCCEEDED,
                source_kind=ImportBatch.SourceKind.OVERPASS,
                raw_payload_path=tmp.name,
                raw_payload_sha256=original_hash,
                metadata={},
            )

            report = OSMImportAuditor(batch_id=batch.id).run()
            self.assertTrue(report.raw_payload_file_exists)
            self.assertFalse(report.raw_payload_sha256_match)
            self.assertEqual(report.verdict_status, "FAIL")
            self.assertTrue(any("MISMATCH" in issue for issue in report.verdict_issues))

    def test_batch_audit_scope_includes_unchanged_features_from_prior_batches(self):
        """
        Regression test:
        Batch A creates features 1001 and 1002.
        Batch B contains features 1001, 1002 (unchanged), and new feature 1003.
        Unchanged features 1001 and 1002 retain source_batch = Batch A.
        Auditing Batch B evaluates all 3 persisted features in the payload.
        """
        batch_a = ImportBatch.objects.create(
            status=ImportBatch.Status.SUCCEEDED,
            source_kind=ImportBatch.SourceKind.OVERPASS,
            metadata={"study_area_slug": self.study_area.slug},
        )
        # Create features belonging to Batch A
        f1 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=1001,
            feature_class="amenity",
            category=OSMFeature.Category.PARKS,
            name="Park A1",
            geometry=Point(77.32, 28.62, srid=4326),
            source_batch=batch_a,
        )
        f2 = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=1002,
            feature_class="amenity",
            category=OSMFeature.Category.HEALTHCARE,
            name="Clinic A2",
            geometry=Point(77.34, 28.64, srid=4326),
            source_batch=batch_a,
        )

        # Batch B payload has 1001, 1002, and 1003
        payload_b = {
            "elements": [
                {"type": "node", "id": 1001, "tags": {"amenity": "park"}},
                {"type": "node", "id": 1002, "tags": {"amenity": "clinic"}},
                {"type": "node", "id": 1003, "tags": {"amenity": "school"}},
            ]
        }
        content_b = json.dumps(payload_b).encode("utf-8")
        hash_b = hashlib.sha256(content_b).hexdigest()

        with NamedTemporaryFile(suffix=".json") as tmp:
            tmp.write(content_b)
            tmp.flush()

            batch_b = ImportBatch.objects.create(
                status=ImportBatch.Status.SUCCEEDED,
                source_kind=ImportBatch.SourceKind.OVERPASS,
                raw_payload_path=tmp.name,
                raw_payload_sha256=hash_b,
                metadata={
                    "study_area_slug": self.study_area.slug,
                    "elements_received": 3,
                    "parsed_count": 3,
                    "created_count": 1,
                    "unchanged_count": 2,
                },
            )

            # Feature 1003 is created under Batch B
            f3 = OSMFeature.objects.create(
                osm_type=OSMFeature.OSMType.NODE,
                osm_id=1003,
                feature_class="amenity",
                category=OSMFeature.Category.EDUCATION,
                name="School B3",
                geometry=Point(77.35, 28.65, srid=4326),
                source_batch=batch_b,
            )

            auditor = OSMImportAuditor(batch_id=batch_b.id)
            report = auditor.run()

            # Must evaluate ALL 3 features
            self.assertEqual(report.audit_scope, "complete_payload")
            self.assertEqual(report.total_features, 3)
            self.assertEqual(report.persisted_features_count, 3)
            self.assertEqual(report.modified_in_batch_count, 1)  # only 1003 has source_batch=batch_b
            self.assertEqual(report.unchanged_persisted_count, 2)  # 1001, 1002 retain source_batch=batch_a
            self.assertEqual(report.missing_from_database_count, 0)

            # Categories reflect all 3 features
            self.assertEqual(report.category_counts.get("parks"), 1)
            self.assertEqual(report.category_counts.get("healthcare"), 1)
            self.assertEqual(report.category_counts.get("education"), 1)

            # All 3 are within the study area
            self.assertEqual(report.inside_count, 3)

    def test_batch_audit_distinguishes_skipped_vs_missing_from_database(self):
        """Intentionally skipped elements in metadata are not flagged as missing from DB."""
        payload = {
            "elements": [
                {"type": "node", "id": 2001, "tags": {"amenity": "park"}},
                {"type": "relation", "id": 2002, "tags": {"type": "route"}},
                {"type": "node", "id": 2003, "tags": {"amenity": "bank"}},
            ]
        }
        content = json.dumps(payload).encode("utf-8")
        hash_val = hashlib.sha256(content).hexdigest()

        with NamedTemporaryFile(suffix=".json") as tmp:
            tmp.write(content)
            tmp.flush()

            batch = ImportBatch.objects.create(
                status=ImportBatch.Status.PARTIAL,
                source_kind=ImportBatch.SourceKind.OVERPASS,
                raw_payload_path=tmp.name,
                raw_payload_sha256=hash_val,
                metadata={
                    "study_area_slug": self.study_area.slug,
                    "skipped_reasons": [
                        {
                            "osm_type": "relation",
                            "osm_id": 2002,
                            "reason": "unsupported_relation_type: route",
                        }
                    ],
                },
            )

            # Only 2001 is persisted in the database
            OSMFeature.objects.create(
                osm_type=OSMFeature.OSMType.NODE,
                osm_id=2001,
                feature_class="amenity",
                category=OSMFeature.Category.PARKS,
                name="Persisted Park",
                geometry=Point(77.35, 28.65, srid=4326),
                source_batch=batch,
            )

            auditor = OSMImportAuditor(batch_id=batch.id)
            report = auditor.run()

            # 2001 is persisted
            self.assertEqual(report.persisted_features_count, 1)
            # 2002 was intentionally skipped
            self.assertEqual(len(report.skipped_elements_from_metadata), 1)
            # 2003 was not persisted and not in skipped_reasons -> missing from DB!
            self.assertEqual(report.missing_from_database_count, 1)
            self.assertEqual(report.missing_from_database_sample[0]["osm_id"], 2003)
            # Verdict marks FAIL due to unexpected missing feature
            self.assertEqual(report.verdict_status, "FAIL")

    def test_batch_audit_missing_raw_payload_file_falls_back_gracefully(self):
        """When raw payload file is missing from disk, audit falls back to source_batch."""
        batch = ImportBatch.objects.create(
            status=ImportBatch.Status.SUCCEEDED,
            source_kind=ImportBatch.SourceKind.OVERPASS,
            raw_payload_path="/nonexistent/missing_payload_123.json",
            metadata={"study_area_slug": self.study_area.slug},
        )
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=3001,
            feature_class="amenity",
            category=OSMFeature.Category.PARKS,
            name="Batch Feature",
            geometry=Point(77.35, 28.65, srid=4326),
            source_batch=batch,
        )

        auditor = OSMImportAuditor(batch_id=batch.id)
        report = auditor.run()

        self.assertEqual(report.audit_scope, "source_batch_records_only")
        self.assertFalse(report.raw_payload_file_exists)
        self.assertEqual(report.total_features, 1)
        self.assertEqual(report.modified_in_batch_count, 1)
        self.assertEqual(report.unchanged_persisted_count, 0)
        self.assertTrue(any("source_batch" in adv for adv in report.verdict_advisories))

    def test_missing_geometry_accounting_in_spatial_alignment(self):
        """Features with NULL geometry are tracked and not miscounted as inside or outside."""
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=701,
            feature_class="amenity",
            category=OSMFeature.Category.PARKS,
            geometry=Point(77.35, 28.65, srid=4326),
            source_batch=self.batch,
        )
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=702,
            feature_class="amenity",
            category=OSMFeature.Category.PARKS,
            geometry=Point(77.50, 28.80, srid=4326),
            source_batch=self.batch,
        )
        auditor = OSMImportAuditor(batch_id=self.batch.id)
        report = auditor.run()

        self.assertEqual(
            report.total_features,
            report.inside_count + report.outside_count + report.missing_geometry_count,
        )

    def test_none_batch_metadata_does_not_raise(self):
        """Batch with in-memory metadata=None does not raise AttributeError."""
        from unittest.mock import patch
        self.batch.metadata = None
        with patch.object(ImportBatch.objects, "filter") as mock_filter:
            mock_filter.return_value.first.return_value = self.batch
            auditor = OSMImportAuditor(batch_id=self.batch.id)
            report = auditor.run()
            self.assertIsNone(report.batch.metadata)

    def test_audit_command_json_output(self):
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=501,
            feature_class="amenity",
            category=OSMFeature.Category.PARKS,
            name="Sector Park",
            geometry=Point(77.35, 28.65, srid=4326),
            source_batch=self.batch,
        )

        out = StringIO()
        call_command("audit_osm_import", "--batch", str(self.batch.id), "--json", stdout=out)
        data = json.loads(out.getvalue())

        self.assertIn("verdict", data)
        self.assertIn("status", data["verdict"])
        self.assertIn("summary", data["verdict"])
        self.assertIn("scope", data)
        self.assertEqual(data["batch"]["id"], self.batch.id)
        self.assertEqual(data["counts"]["total_features"], 1)
        self.assertEqual(data["counts"]["by_category"]["parks"], 1)
        self.assertEqual(data["counts"]["by_geometry_type"]["Point"], 1)
        self.assertEqual(data["data_quality"]["invalid_geometries"]["count"], 0)
        self.assertEqual(data["data_quality"]["missing_geometries"], 0)
        self.assertIn("is_query_bounding_box", data["spatial_alignment"])

    def test_valid_geometryless_stop_area_with_members_passes(self):
        """A public_transport=stop_area relation with geometry=None and valid members passes audit."""
        rel = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=9001,
            feature_class="public_transport=stop_area",
            category=OSMFeature.Category.TRANSIT,
            name="Test Metro Station",
            geometry=None,
            source_batch=self.batch,
            tags={"type": "public_transport", "public_transport": "stop_area", "name": "Test Metro Station"},
        )
        member_node = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=9002,
            feature_class="railway=subway_entrance",
            category=OSMFeature.Category.TRANSIT,
            name="Gate 1",
            geometry=Point(77.35, 28.65, srid=4326),
            source_batch=self.batch,
        )
        OSMRelationMember.objects.create(
            relation=rel,
            member_type="node",
            member_ref=9002,
            role="entrance",
            sequence=1,
            geometry=Point(77.35, 28.65, srid=4326),
            member_feature=member_node,
        )

        auditor = OSMImportAuditor(batch_id=self.batch.id)
        report = auditor.run()

        self.assertEqual(report.missing_geometry_count, 0)
        self.assertEqual(report.member_backed_relations_count, 1)
        self.assertEqual(report.empty_relations_count, 0)
        self.assertEqual(report.unresolved_relation_members_count, 0)
        self.assertNotIn("missing geometry entirely", report.verdict_summary)
        self.assertIn("PASS", report.verdict_status)

    def test_geometryless_ordinary_feature_fails(self):
        """An ordinary feature (e.g. node or non-station relation) missing geometry causes FAIL."""
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.NODE,
            osm_id=9003,
            feature_class="amenity=hospital",
            category=OSMFeature.Category.HEALTHCARE,
            name="Geometryless Hospital",
            geometry=None,
            source_batch=self.batch,
            tags={"amenity": "hospital", "name": "Geometryless Hospital"},
        )

        auditor = OSMImportAuditor(batch_id=self.batch.id)
        report = auditor.run()

        self.assertEqual(report.missing_geometry_count, 1)
        self.assertEqual(report.verdict_status, "FAIL")
        self.assertTrue(any("missing geometry" in issue for issue in report.verdict_issues))

    def test_geometryless_stop_area_without_members_fails(self):
        """A stop_area relation with geometry=None but 0 persisted members causes FAIL."""
        OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=9004,
            feature_class="public_transport=stop_area",
            category=OSMFeature.Category.TRANSIT,
            name="Empty Stop Area",
            geometry=None,
            source_batch=self.batch,
            tags={"type": "public_transport", "public_transport": "stop_area", "name": "Empty Stop Area"},
        )

        auditor = OSMImportAuditor(batch_id=self.batch.id)
        report = auditor.run()

        self.assertEqual(report.empty_relations_count, 1)
        self.assertEqual(report.verdict_status, "FAIL")
        self.assertTrue(any("missing member records" in issue for issue in report.verdict_issues))

    def test_stop_area_with_unresolved_member_reference_produces_advisory(self):
        """A stop_area relation with member_feature=None produces an advisory."""
        rel = OSMFeature.objects.create(
            osm_type=OSMFeature.OSMType.RELATION,
            osm_id=9005,
            feature_class="public_transport=stop_area",
            category=OSMFeature.Category.TRANSIT,
            name="Station With External Member",
            geometry=None,
            source_batch=self.batch,
            tags={"type": "public_transport", "public_transport": "stop_area", "name": "Station With External Member"},
        )
        OSMRelationMember.objects.create(
            relation=rel,
            member_type="node",
            member_ref=99999,
            role="platform",
            sequence=1,
            geometry=Point(77.35, 28.65, srid=4326),
            member_feature=None,  # Unresolved to local DB feature
        )

        auditor = OSMImportAuditor(batch_id=self.batch.id)
        report = auditor.run()

        self.assertEqual(report.unresolved_relation_members_count, 1)
        self.assertTrue(any("unresolved to database features" in adv for adv in report.verdict_advisories))
