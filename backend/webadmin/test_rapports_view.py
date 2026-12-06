from datetime import time

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import ControllerVisit, User
from sites.models import Site


class RapportsViewTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="admin_rapports",
            password="secret123",
            role="admin_societe",
            is_staff=True,
        )
        self.client = Client()
        self.client.login(username="admin_rapports", password="secret123")

    def test_rapports_page_renders_for_admin(self):
        url = reverse("webadmin-rapports")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Rapports")
        self.assertContains(resp, "Rapport détaillé des passages")

    def test_controller_visits_csv_export(self):
        controller = User.objects.create_user(
            username="ctrl_csv",
            password="x",
            role=User.Role.CONTROLEUR,
            first_name="Awa",
            last_name="Koné",
        )
        site = Site.objects.create(
            name="SITE CSV",
            address="Abidjan",
            expected_start_time=time(6, 0),
            expected_end_time=time(18, 0),
            latitude=1,
            longitude=1,
        )
        ControllerVisit.objects.create(
            controller=controller,
            site=site,
            face_score=0.81,
            device_id="pix-9",
            visited_at=timezone.now(),
        )
        resp = self.client.get(reverse("webadmin-controller-visits-export-csv"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp["Content-Type"])
        body = resp.content.decode("utf-8-sig")
        self.assertIn("controleur", body)
        self.assertIn("SITE CSV", body)
        self.assertIn("Awa", body)
