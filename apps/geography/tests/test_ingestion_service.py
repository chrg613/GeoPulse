"""Integration tests for OSMIngestionService and import_osm management command."""

import json
import shutil
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from apps.geography.ingestion.client import OverpassClient
from apps.geography.ingestion.exceptions import (
    IngestionDatabaseError,
    IngestionError,
    OverpassResponseInvalidError,
    OverpassTransientError,
    StudyAreaNotFoundError,
)
from apps.geography.ingestion.service import OSMIngestionService
from apps.geography.models import (
    ImportBatch,
    OSMFeature,
    OSMRelationMember,
    StudyArea,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class OSMIngestionServiceTests(TestCase):
    def setUp(self):
        self.temp_data_dir = Path(tempfile.mkdtemp())
        # Create a test study area in Noida Sector 62
        ring = Polygon(
            (
                (77.35, 28.55),
                (77.38, 28.55),
                (77.38, 28.58),
                (77.35, 28.58),
                (77.35, 28.55),
            ),
            srid=4326,
        )
        self.study_area = StudyArea.objects.create(
            name="Noida Sector 62",
            slug="noida-sector-62",
            city="Noida",
            boundary=MultiPolygon(ring, srid=4326),
        )

    def tearDown(self):
        shutil.rmtree(self.temp_data_dir, ignore_errors=True)

    def test_import_from_nodes_fixture_end_to_end(self):
        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)
        nodes_file = FIXTURES_DIR / "overpass_nodes.json"

        result = service.run(
            study_area_slug=self.study_area.slug,
            from_file=nodes_file,
        )

        # Batch verification
        batch = result.batch
        self.assertEqual(batch.source_kind, ImportBatch.SourceKind.OVERPASS)
        # One node had missing coordinates, so status is partial
        self.assertEqual(batch.status, ImportBatch.Status.PARTIAL)
        self.assertEqual(result.elements_received, 7)
        self.assertEqual(result.parsed_count, 6)
        self.assertEqual(result.created_count, 6)
        self.assertEqual(result.skipped_count, 1)
        self.assertEqual(result.updated_count, 0)
        self.assertEqual(result.unchanged_count, 0)

        # Reconciled statistics checks
        self.assertEqual(
            result.elements_received,
            result.parsed_count + result.skipped_count,
        )
        self.assertEqual(
            result.parsed_count,
            result.created_count
            + result.updated_count
            + result.unchanged_count,
        )

        # Provenance verification
        self.assertTrue(Path(batch.raw_payload_path).exists())
        self.assertEqual(len(batch.raw_payload_sha256), 64)
        self.assertIsNotNone(batch.osm_timestamp)
        self.assertIn("OpenStreetMap", batch.attribution)
        self.assertEqual(batch.metadata["study_area_id"], self.study_area.id)
        self.assertEqual(
            batch.metadata["study_area_slug"], self.study_area.slug
        )

        # Features verification in database
        hospital = OSMFeature.objects.get(osm_type="node", osm_id=1001)
        self.assertEqual(hospital.category, OSMFeature.Category.HEALTHCARE)
        self.assertEqual(hospital.feature_class, "amenity=hospital")
        self.assertEqual(hospital.name, "Noida Community Hospital")
        self.assertEqual(hospital.geometry.srid, 4326)
        self.assertEqual(hospital.geometry.geom_type, "Point")
        # All raw tags preserved!
        self.assertEqual(hospital.tags["healthcare"], "hospital")
        self.assertEqual(hospital.tags["amenity"], "hospital")

    def test_live_query_provenance_metadata(self):
        payload = {
            "version": 0.6,
            "osm3s": {
                "timestamp_osm_base": "2026-11-05T00:00:00Z",
                "copyright": "© OpenStreetMap contributors",
            },
            "elements": [],
        }
        mock_client = MagicMock(spec=OverpassClient)
        mock_client.query.return_value = (
            payload,
            json.dumps(payload).encode("utf-8"),
        )

        service = OSMIngestionService(
            client=mock_client, raw_data_dir=self.temp_data_dir
        )
        result = service.run(study_area_slug=self.study_area.slug)

        batch = result.batch
        self.assertEqual(batch.status, ImportBatch.Status.SUCCEEDED)
        # Verify query_text and bbox are preserved in metadata
        self.assertIn("query_text", batch.metadata)
        self.assertIn("out geom;", batch.metadata["query_text"])
        self.assertIn("bbox", batch.metadata)
        self.assertEqual(len(batch.metadata["bbox"]), 4)
        self.assertEqual(batch.metadata["study_area_id"], self.study_area.id)

    def test_idempotent_reimport_preserves_first_seen_at_and_avoids_unnecessary_updates(
        self,
    ):
        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)
        nodes_file = FIXTURES_DIR / "overpass_nodes.json"

        # 1. First import
        res1 = service.run(
            study_area_slug=self.study_area.slug,
            from_file=nodes_file,
        )
        self.assertEqual(res1.created_count, 6)

        initial_feature = OSMFeature.objects.get(osm_type="node", osm_id=1001)
        initial_first_seen = initial_feature.first_seen_at
        initial_last_seen = initial_feature.last_seen_at
        initial_batch = initial_feature.source_batch

        # 2. Second import of exact same data
        res2 = service.run(
            study_area_slug=self.study_area.slug,
            from_file=nodes_file,
        )

        # No new features created, no duplicates
        self.assertEqual(OSMFeature.objects.count(), 6)
        self.assertEqual(res2.created_count, 0)
        self.assertEqual(res2.updated_count, 0)
        self.assertEqual(res2.unchanged_count, 6)
        self.assertEqual(
            res2.elements_received, res2.parsed_count + res2.skipped_count
        )

        # Re-fetch feature and verify state was preserved without write
        reimported_feature = OSMFeature.objects.get(
            osm_type="node", osm_id=1001
        )
        self.assertEqual(reimported_feature.first_seen_at, initial_first_seen)
        self.assertEqual(reimported_feature.last_seen_at, initial_last_seen)
        self.assertEqual(reimported_feature.source_batch, initial_batch)

    def test_reimport_with_modified_feature_updates_state_and_preserves_first_seen(
        self,
    ):
        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)
        nodes_file = FIXTURES_DIR / "overpass_nodes.json"

        # First import
        service.run(study_area_slug=self.study_area.slug, from_file=nodes_file)
        feat_before = OSMFeature.objects.get(osm_type="node", osm_id=1001)
        first_seen_original = feat_before.first_seen_at

        # Construct payload with modified tags and position for 1001
        data = json.loads(nodes_file.read_text())
        node1001 = next(el for el in data["elements"] if el.get("id") == 1001)
        node1001["tags"]["name"] = "Noida Multi-Speciality Hospital"
        node1001["lat"] = 28.5705  # slightly moved

        mod_file = self.temp_data_dir / "modified_nodes.json"
        mod_file.write_text(json.dumps(data))

        # Second import with modifications
        res = service.run(
            study_area_slug=self.study_area.slug, from_file=mod_file
        )
        self.assertEqual(res.updated_count, 1)
        self.assertEqual(res.unchanged_count, 5)

        feat_after = OSMFeature.objects.get(osm_type="node", osm_id=1001)
        self.assertEqual(feat_after.first_seen_at, first_seen_original)
        self.assertEqual(feat_after.name, "Noida Multi-Speciality Hospital")
        self.assertAlmostEqual(feat_after.geometry.y, 28.5705)
        self.assertEqual(feat_after.source_batch, res.batch)
        self.assertTrue(feat_after.last_seen_at >= feat_before.last_seen_at)

    def test_features_absent_from_single_import_are_not_deleted(self):
        # Pre-create an unrelated feature from another area or previous import
        pre_existing = OSMFeature.objects.create(
            osm_type="node",
            osm_id=9999,
            feature_class="amenity=clinic",
            category=OSMFeature.Category.HEALTHCARE,
            name="Independent Clinic",
            tags={"amenity": "clinic"},
            geometry=Point(77.36, 28.56, srid=4326),
        )

        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)
        service.run(
            study_area_slug=self.study_area.slug,
            from_file=FIXTURES_DIR / "overpass_empty.json",
        )

        # Pre-existing feature must NOT be deleted
        self.assertTrue(OSMFeature.objects.filter(pk=pre_existing.pk).exists())

    def test_duplicate_identities_in_payload_reconciles_statistics(self):
        payload = {
            "version": 0.6,
            "elements": [
                {
                    "type": "node",
                    "id": 8001,
                    "lat": 28.55,
                    "lon": 77.35,
                    "tags": {"amenity": "hospital", "name": "Primary Entry"},
                },
                {
                    "type": "node",
                    "id": 8001,
                    "lat": 28.55,
                    "lon": 77.35,
                    "tags": {"amenity": "hospital", "name": "Duplicate Entry"},
                },
            ],
        }
        dup_file = self.temp_data_dir / "duplicate_nodes.json"
        dup_file.write_text(json.dumps(payload))

        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)
        res = service.run(
            study_area_slug=self.study_area.slug, from_file=dup_file
        )

        self.assertEqual(res.elements_received, 2)
        self.assertEqual(res.parsed_count, 1)
        self.assertEqual(res.skipped_count, 1)
        self.assertEqual(res.created_count, 1)
        self.assertEqual(res.skipped_elements[0].osm_id, 8001)
        self.assertEqual(
            res.skipped_elements[0].reason, "duplicate_osm_identity_in_payload"
        )
        self.assertEqual(
            res.elements_received, res.parsed_count + res.skipped_count
        )
        self.assertEqual(
            res.parsed_count,
            res.created_count + res.updated_count + res.unchanged_count,
        )

    def test_malformed_response_missing_elements_raises_and_marks_failed(self):
        malformed_file = self.temp_data_dir / "missing_elements.json"
        malformed_file.write_text(json.dumps({"version": 0.6, "osm3s": {}}))

        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)
        with self.assertRaises(OverpassResponseInvalidError):
            service.run(
                study_area_slug=self.study_area.slug, from_file=malformed_file
            )

        failed_batch = ImportBatch.objects.latest("retrieved_at")
        self.assertEqual(failed_batch.status, ImportBatch.Status.FAILED)
        self.assertIn("missing required 'elements'", failed_batch.error_message)

    def test_provenance_preserved_when_database_upsert_fails(self):
        nodes_file = FIXTURES_DIR / "overpass_nodes.json"
        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)

        # Force a database failure during transaction
        with patch(
            "apps.geography.models.OSMFeature.objects.create",
            side_effect=Exception("Simulated DB Disk Crash"),
        ):
            with self.assertRaises(IngestionDatabaseError) as ctx:
                service.run(
                    study_area_slug=self.study_area.slug, from_file=nodes_file
                )

            self.assertIn("Simulated DB Disk Crash", str(ctx.exception))

        failed_batch = ImportBatch.objects.latest("retrieved_at")
        self.assertEqual(failed_batch.status, ImportBatch.Status.FAILED)
        self.assertIn("Simulated DB Disk Crash", failed_batch.error_message)
        # Verify provenance was ALREADY persisted before the failure occurred!
        self.assertTrue(len(failed_batch.raw_payload_sha256) == 64)
        self.assertTrue(Path(failed_batch.raw_payload_path).exists())
        self.assertIsNotNone(failed_batch.osm_timestamp)
        self.assertEqual(
            failed_batch.metadata["study_area_id"], self.study_area.id
        )

    def test_file_write_failure_marks_batch_failed(self):
        nodes_file = FIXTURES_DIR / "overpass_nodes.json"
        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)

        with patch.object(
            Path, "write_bytes", side_effect=OSError("Read-only filesystem")
        ):
            with self.assertRaises(IngestionError) as ctx:
                service.run(
                    study_area_slug=self.study_area.slug, from_file=nodes_file
                )

            self.assertIn("Failed to persist raw payload", str(ctx.exception))

        failed_batch = ImportBatch.objects.latest("retrieved_at")
        self.assertEqual(failed_batch.status, ImportBatch.Status.FAILED)
        self.assertIn("Read-only filesystem", failed_batch.error_message)

    def test_invalid_study_area_slug_raises_not_found(self):
        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)
        with self.assertRaises(StudyAreaNotFoundError):
            service.run(
                study_area_slug="non-existent-slug",
                from_file=FIXTURES_DIR / "overpass_empty.json",
            )

    def test_mocked_network_failure_marks_batch_failed(self):
        mock_client = MagicMock(spec=OverpassClient)
        mock_client.query.side_effect = OverpassTransientError(
            "Rate limit exceeded"
        )

        service = OSMIngestionService(
            client=mock_client, raw_data_dir=self.temp_data_dir
        )

        with self.assertRaises(OverpassTransientError):
            service.run(study_area_slug=self.study_area.slug)

        failed_batch = ImportBatch.objects.latest("retrieved_at")
        self.assertEqual(failed_batch.status, ImportBatch.Status.FAILED)
        self.assertIn("Rate limit exceeded", failed_batch.error_message)

    def test_management_command_cli_with_from_file(self):
        nodes_file = str(FIXTURES_DIR / "overpass_nodes.json")

        call_command(
            "import_osm",
            "--study-area",
            self.study_area.slug,
            "--from-file",
            nodes_file,
        )

        self.assertEqual(OSMFeature.objects.count(), 6)
        latest_batch = ImportBatch.objects.latest("retrieved_at")
        self.assertEqual(latest_batch.status, ImportBatch.Status.PARTIAL)

    def test_management_command_cli_missing_file_raises_command_error(self):
        with self.assertRaises(CommandError) as ctx:
            call_command(
                "import_osm",
                "--study-area",
                self.study_area.slug,
                "--from-file",
                "/non/existent/path.json",
            )
        self.assertIn("does not exist", str(ctx.exception))

    def test_import_stop_area_relation_persists_members_and_resolves_member_features(self):
        # Create a payload containing both an independent node and a relation referencing it
        payload = {
            "version": 0.6,
            "osm3s": {"timestamp_osm_base": "2026-11-05T12:00:00Z"},
            "elements": [
                # Node 6539894863 (Noida Sector 62 station centroid)
                {
                    "type": "node",
                    "id": 6539894863,
                    "lat": 28.6169878,
                    "lon": 77.3735554,
                    "tags": {
                        "name": "Noida Sector 62",
                        "public_transport": "station",
                        "railway": "station",
                    },
                },
                # Relation 9679125 (Noida Sector 62 stop_area)
                {
                    "type": "relation",
                    "id": 9679125,
                    "tags": {
                        "name": "Noida Sector 62",
                        "public_transport": "stop_area",
                        "type": "public_transport",
                    },
                    "members": [
                        {
                            "type": "node",
                            "ref": 6539894863,
                            "role": "",
                            "lat": 28.6169878,
                            "lon": 77.3735554,
                        },
                        {
                            "type": "node",
                            "ref": 4267878882,
                            "role": "stop",
                            "lat": 28.6169878,
                            "lon": 77.3735554,
                        },
                    ],
                },
            ],
        }

        temp_file = self.temp_data_dir / "stop_area_test.json"
        temp_file.write_text(json.dumps(payload))

        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)
        result = service.run(study_area_slug=self.study_area.slug, from_file=temp_file)

        self.assertEqual(result.batch.status, ImportBatch.Status.SUCCEEDED)
        self.assertEqual(result.created_count, 2)

        # Verify parent relation feature
        rel_feat = OSMFeature.objects.get(osm_type="relation", osm_id=9679125)
        self.assertEqual(rel_feat.category, OSMFeature.Category.TRANSIT)
        self.assertEqual(rel_feat.feature_class, "public_transport=stop_area")
        self.assertIsNone(rel_feat.geometry)

        # Verify relation members
        members = list(rel_feat.members.all().order_by("sequence"))
        self.assertEqual(len(members), 2)

        m0 = members[0]
        self.assertEqual(m0.member_type, "node")
        self.assertEqual(m0.member_ref, 6539894863)
        self.assertEqual(m0.role, "")
        self.assertEqual(m0.sequence, 0)
        self.assertIsNotNone(m0.geometry)
        # Verify resolved member_feature FK!
        self.assertIsNotNone(m0.member_feature)
        self.assertEqual(m0.member_feature.osm_id, 6539894863)

        m1 = members[1]
        self.assertEqual(m1.member_ref, 4267878882)
        self.assertEqual(m1.role, "stop")
        self.assertEqual(m1.sequence, 1)
        # 4267878882 was not ingested as independent feature in this payload
        self.assertIsNone(m1.member_feature)

    def test_idempotent_reimport_preserves_member_primary_keys(self):
        payload = {
            "version": 0.6,
            "elements": [
                {
                    "type": "relation",
                    "id": 9679125,
                    "tags": {
                        "name": "Noida Sector 62",
                        "public_transport": "stop_area",
                        "type": "public_transport",
                    },
                    "members": [
                        {"type": "node", "ref": 1001, "role": "platform"},
                        {"type": "node", "ref": 1002, "role": "stop"},
                    ],
                }
            ],
        }
        temp_file = self.temp_data_dir / "idempotent_test.json"
        temp_file.write_text(json.dumps(payload))

        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)
        res1 = service.run(study_area_slug=self.study_area.slug, from_file=temp_file)
        self.assertEqual(res1.created_count, 1)

        rel = OSMFeature.objects.get(osm_type="relation", osm_id=9679125)
        initial_members = list(rel.members.all().order_by("sequence"))
        initial_pks = [m.pk for m in initial_members]
        self.assertEqual(len(initial_pks), 2)

        # Run re-import
        res2 = service.run(study_area_slug=self.study_area.slug, from_file=temp_file)
        self.assertEqual(res2.created_count, 0)
        self.assertEqual(res2.unchanged_count, 1)

        # Verify members are preserved exactly with unchanged primary keys
        reimported_members = list(rel.members.all().order_by("sequence"))
        reimported_pks = [m.pk for m in reimported_members]
        self.assertEqual(initial_pks, reimported_pks)

    def test_reconcile_member_modifications_atomically(self):
        payload_initial = {
            "version": 0.6,
            "elements": [
                {
                    "type": "relation",
                    "id": 9679125,
                    "tags": {"public_transport": "stop_area", "type": "public_transport"},
                    "members": [
                        {"type": "node", "ref": 1001, "role": "stop"},
                        {"type": "node", "ref": 1002, "role": "platform"},
                    ],
                }
            ],
        }
        temp_file = self.temp_data_dir / "mod_test.json"
        temp_file.write_text(json.dumps(payload_initial))

        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)
        service.run(study_area_slug=self.study_area.slug, from_file=temp_file)

        rel = OSMFeature.objects.get(osm_type="relation", osm_id=9679125)
        initial_pks = [m.pk for m in rel.members.all().order_by("sequence")]

        # Updated payload: member 1 role updated, member 2 added
        payload_updated = {
            "version": 0.6,
            "elements": [
                {
                    "type": "relation",
                    "id": 9679125,
                    "tags": {"public_transport": "stop_area", "type": "public_transport"},
                    "members": [
                        {"type": "node", "ref": 1001, "role": "stop"},
                        {"type": "node", "ref": 1002, "role": "stop_position"},  # Changed role
                        {"type": "node", "ref": 1003, "role": "entrance"},       # Added member
                    ],
                }
            ],
        }
        temp_file.write_text(json.dumps(payload_updated))
        service.run(study_area_slug=self.study_area.slug, from_file=temp_file)

        updated_members = list(rel.members.all().order_by("sequence"))
        self.assertEqual(len(updated_members), 3)

        # Primary keys of existing members in-place preserved
        self.assertEqual(updated_members[0].pk, initial_pks[0])
        self.assertEqual(updated_members[1].pk, initial_pks[1])
        self.assertEqual(updated_members[1].role, "stop_position")
        self.assertEqual(updated_members[2].role, "entrance")

    def test_transaction_failure_rollback_on_member_error(self):
        payload = {
            "version": 0.6,
            "elements": [
                {
                    "type": "relation",
                    "id": 9679999,
                    "tags": {"public_transport": "stop_area", "type": "public_transport"},
                    "members": [{"type": "node", "ref": 1001, "role": "stop"}],
                }
            ],
        }
        temp_file = self.temp_data_dir / "rollback_test.json"
        temp_file.write_text(json.dumps(payload))

        service = OSMIngestionService(raw_data_dir=self.temp_data_dir)

        with patch.object(
            OSMRelationMember.objects,
            "create",
            side_effect=RuntimeError("Simulated database constraint failure"),
        ):
            with self.assertRaises(IngestionDatabaseError):
                service.run(study_area_slug=self.study_area.slug, from_file=temp_file)

        # Atomic transaction guarantee: Neither the relation feature nor members were persisted
        self.assertFalse(OSMFeature.objects.filter(osm_type="relation", osm_id=9679999).exists())
        self.assertFalse(OSMRelationMember.objects.filter(member_ref=1001).exists())
        latest_batch = ImportBatch.objects.latest("retrieved_at")
        self.assertEqual(latest_batch.status, ImportBatch.Status.FAILED)
