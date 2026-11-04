from django.test import SimpleTestCase, TestCase
from django.urls import reverse


class LivenessTests(SimpleTestCase):
    def test_liveness_is_independent_of_database(self):
        response = self.client.get(reverse("health-live"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "alive")


class ReadinessTests(TestCase):
    def test_readiness_confirms_postgis(self):
        response = self.client.get(reverse("health-ready"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("POSTGIS", response.json()["postgis"].upper())
