"""Admin panel: access control, overview numbers, filters, per-user activity and role changes."""
import json
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from api_keys.models import DeveloperApp, WebhookJob
from translation.models import ImageTranslation, SpeechTranslation, TextTranslation
from wallet.models import Transaction, Wallet

User = get_user_model()
BASE = "/api/v1/admin-panel"


def person(email, role="customer"):
    user = User.objects.create_user(email=email, password="Pass-12345678")
    user.user_type = role
    user.is_active = True
    user.is_verified = True
    user.save()
    return user


def backdate(obj, days):
    type(obj).objects.filter(pk=obj.pk).update(date_created=timezone.now() - timedelta(days=days))


class AdminPanelTests(APITestCase):
    def setUp(self):
        self.admin = person("admin@example.com", "admin")
        self.ada = person("ada@example.com")
        self.bob = person("bob@example.com")
        # Ada: 2 text, 1 document, 1 voice, 1 speech-to-text, 1 image (1 failed), 1 via API
        TextTranslation.objects.create(user=self.ada, original_language="en", target_language="yo", status="COMPLETED",
                                       billing_cost_deducted=Decimal("0.5"), billing_currency_used="CREDITS")
        TextTranslation.objects.create(user=self.ada, original_language="en", target_language="ha", status="COMPLETED",
                                       channel="API", billing_cost_deducted=Decimal("0.2"), billing_currency_used="USD")
        TextTranslation.objects.create(user=self.ada, original_language="en", target_language="sw", mode="LARGE",
                                       status="COMPLETED", title="book.epub")
        SpeechTranslation.objects.create(user=self.ada, original_language="en", target_language="yo", status="COMPLETED",
                                         speech_service="STS")
        SpeechTranslation.objects.create(user=self.ada, original_language="en", target_language="ig", status="FAILED",
                                         speech_service="STT", error_message="ASR failed")
        ImageTranslation.objects.create(user=self.ada, original_language="en", target_language="ig", status="COMPLETED")
        # Bob: one text request 60 days ago (outside the default 30-day window)
        old = TextTranslation.objects.create(user=self.bob, original_language="en", target_language="yo", status="COMPLETED")
        backdate(old, 60)
        wallet = Wallet.fetch_for_user(self.ada)
        Transaction.objects.create(wallet=wallet, amount=Decimal("10"), type="TOPUP", flow="CREDIT")
        self.app = DeveloperApp.objects.create(user=self.ada, name="shop")
        WebhookJob.objects.create(developer_app=self.app, translation_id="t1", kind="t2t",
                                  last_result=json.dumps({"https://a.example/hook": 200}))
        WebhookJob.objects.create(developer_app=self.app, translation_id="t2", kind="t2t",
                                  last_result=json.dumps({"https://a.example/hook": 500}))
        self.client.force_authenticate(self.admin)

    # access ------------------------------------------------------------------
    def test_customers_and_anonymous_are_refused(self):
        self.client.force_authenticate(self.ada)
        self.assertEqual(self.client.get(f"{BASE}/overview/").status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(f"{BASE}/overview/").status_code, 401)

    def test_operator_and_super_admin_can_open_the_panel(self):
        for role in ("operator", "super_admin"):
            self.client.force_authenticate(person(f"{role}@example.com", role))
            self.assertEqual(self.client.get(f"{BASE}/overview/").status_code, 200)

    # overview ----------------------------------------------------------------
    def test_overview_numbers(self):
        r = self.client.get(f"{BASE}/overview/")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertEqual(d["range"]["days"], 30)
        self.assertEqual(d["requests"]["total"], 6)  # Bob's old request is outside the range
        self.assertEqual(d["requests"]["by_mode"]["text"]["total"], 2)
        self.assertEqual(d["requests"]["by_mode"]["document"]["total"], 1)
        self.assertEqual(d["requests"]["by_mode"]["speech_to_text"]["failed"], 1)
        self.assertEqual(d["requests"]["by_channel"], {"UI": 5, "API": 1})
        self.assertEqual(d["requests"]["success_rate"], 83.3)
        self.assertEqual(d["users"]["total"], 3)
        self.assertEqual(d["users"]["active"], 1)
        self.assertEqual(d["users"]["admins"], 1)
        self.assertEqual(d["api_keys"]["total"], 1)
        self.assertEqual(d["api_keys"]["api_requests"], 1)
        self.assertEqual((d["webhooks"]["delivered"], d["webhooks"]["failed"]), (1, 1))
        self.assertEqual(d["billing"]["topups_total"], "10.0000")
        self.assertEqual(d["billing"]["usage_charged"], {"CREDITS": "0.5000", "USD": "0.2000"})
        self.assertEqual(len(d["series"]), 30)
        self.assertEqual(sum(day["requests"] for day in d["series"]), 6)
        self.assertEqual(d["top_users"][0]["email"], "ada@example.com")

    def test_custom_date_range(self):
        today = timezone.localdate()
        r = self.client.get(f"{BASE}/overview/", {"from": (today - timedelta(days=90)).isoformat(),
                                                  "to": today.isoformat()})
        self.assertEqual(r.json()["requests"]["total"], 7)
        self.assertEqual(self.client.get(f"{BASE}/overview/", {"from": "2026-13-01"}).status_code, 400)
        self.assertEqual(self.client.get(f"{BASE}/overview/", {"from": "2026-05-02", "to": "2026-05-01"}).status_code, 400)

    # users -------------------------------------------------------------------
    def test_user_list_filters_and_ordering(self):
        r = self.client.get(f"{BASE}/users/", {"ordering": "most_requests"})
        self.assertEqual(r.status_code, 200, r.content)
        rows = r.json()["results"]
        self.assertEqual(rows[0]["email"], "ada@example.com")
        self.assertEqual(rows[0]["requests"], 6)
        self.assertEqual(rows[0]["api_keys"], 1)
        self.assertEqual([u["email"] for u in self.client.get(f"{BASE}/users/", {"role": "staff"}).json()["results"]],
                         ["admin@example.com"])
        self.assertEqual(self.client.get(f"{BASE}/users/", {"search": "bob"}).json()["total"], 1)
        self.assertEqual(self.client.get(f"{BASE}/users/", {"role": "wizard"}).status_code, 400)

    def test_user_detail_counts_per_mode(self):
        r = self.client.get(f"{BASE}/users/{self.ada.id}/")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        counts = {mode: v["range"]["total"] for mode, v in d["requests_by_mode"].items()}
        self.assertEqual(counts, {"text": 2, "document": 1, "speech": 1, "speech_to_text": 1,
                                  "text_to_speech": 0, "image": 1})
        self.assertEqual(d["requests_total"], {"range": 6, "all_time": 6})
        self.assertEqual(d["billing"]["topups_all_time"], "10.0000")
        self.assertEqual(d["api_keys"][0]["name"], "shop")
        self.assertEqual(len(d["recent_requests"]), 6)
        bob = self.client.get(f"{BASE}/users/{self.bob.id}/").json()
        self.assertEqual(bob["requests_total"], {"range": 0, "all_time": 1})

    def test_make_and_remove_admin(self):
        r = self.client.patch(f"{BASE}/users/{self.bob.id}/", {"user_type": "admin"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.bob.refresh_from_db()
        self.assertEqual(self.bob.user_type, "admin")
        self.client.force_authenticate(self.bob)
        self.assertEqual(self.client.get(f"{BASE}/overview/").status_code, 200)  # now has access
        self.client.force_authenticate(self.admin)
        self.client.patch(f"{BASE}/users/{self.bob.id}/", {"user_type": "customer"}, format="json")
        self.bob.refresh_from_db()
        self.client.force_authenticate(self.bob)
        self.assertEqual(self.client.get(f"{BASE}/overview/").status_code, 403)

    def test_grant_and_remove_is_admin(self):
        """`is_admin` alone (customer role) opens the panel and lets them manage others."""
        r = self.client.patch(f"{BASE}/users/{self.bob.id}/", {"is_admin": True}, format="json")
        self.assertEqual((r.status_code, r.json()["changed"]), (200, ["is_admin"]))
        self.bob.refresh_from_db()
        self.assertEqual((self.bob.is_admin, self.bob.user_type), (True, "customer"))
        self.client.force_authenticate(self.bob)
        self.assertEqual(self.client.get(f"{BASE}/overview/").status_code, 200)
        self.assertTrue(self.client.get("/api/v1/user/users/me/").json()["is_admin"])
        carol = person("carol@example.com")
        self.assertEqual(self.client.patch(f"{BASE}/users/{carol.id}/", {"is_admin": True}, format="json").status_code, 200)
        staff = self.client.get(f"{BASE}/users/", {"is_admin": "true"}).json()["results"]
        self.assertEqual(sorted(u["email"] for u in staff), ["bob@example.com", "carol@example.com"])
        # remove it again
        self.client.force_authenticate(self.admin)
        self.client.patch(f"{BASE}/users/{self.bob.id}/", {"is_admin": False}, format="json")
        self.bob.refresh_from_db()
        self.client.force_authenticate(self.bob)
        self.assertEqual(self.client.get(f"{BASE}/overview/").status_code, 403)

    def test_customer_with_admin_access_stays_a_customer(self):
        """is_admin adds the panel on top of a normal customer account; nothing else changes."""
        from billing.services import is_billing_exempt
        self.bob.is_admin = True
        self.bob.save(update_fields=["is_admin"])
        self.assertEqual(self.bob.user_type, "customer")
        self.assertFalse(is_billing_exempt(self.bob))  # still pays for translations
        self.client.force_authenticate(self.bob)
        self.assertEqual(self.client.get(f"{BASE}/overview/").status_code, 200)
        # their own wallet history shows only their own transactions
        mine = Transaction.objects.create(wallet=Wallet.fetch_for_user(self.bob), amount=Decimal("3"), type="TOPUP", flow="CREDIT")
        r = self.client.get("/api/v1/wallet/transactions/")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        rows = body.get("results", body) if isinstance(body, dict) else body
        own = {str(t.id) for t in Transaction.objects.filter(wallet__user=self.bob)}
        self.assertIn(str(mine.id), own)
        self.assertEqual({str(t["id"]) for t in rows}, own)
        self.assertLess(len(own), Transaction.objects.count())  # others exist but are hidden

    def test_users_cannot_promote_themselves_via_profile_update(self):
        self.client.force_authenticate(self.bob)
        r = self.client.patch(f"/api/v1/user/users/{self.bob.id}/", {
            "first_name": "Robert", "user_type": "super_admin", "is_admin": True, "is_active": True,
            "is_verified": True, "email": "takeover@example.com", "login_attempts": 0,
        }, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.bob.refresh_from_db()
        self.assertEqual(self.bob.first_name, "Robert")  # normal profile edits still work
        self.assertEqual((self.bob.user_type, self.bob.is_admin, self.bob.email),
                         ("customer", False, "bob@example.com"))
        self.assertEqual(self.client.get(f"{BASE}/overview/").status_code, 403)

    def test_role_rules(self):
        super_admin = person("root@example.com", "super_admin")
        operator = person("ops@example.com", "operator")
        # nobody changes their own role
        self.assertEqual(self.client.patch(f"{BASE}/users/{self.admin.id}/", {"user_type": "customer"},
                                           format="json").status_code, 400)
        # admins can't touch super admins or hand out senior roles
        self.assertEqual(self.client.patch(f"{BASE}/users/{super_admin.id}/", {"is_active": False},
                                           format="json").status_code, 403)
        self.assertEqual(self.client.patch(f"{BASE}/users/{self.bob.id}/", {"user_type": "super_admin"},
                                           format="json").status_code, 403)
        # operators can view but not change roles
        self.client.force_authenticate(operator)
        self.assertEqual(self.client.patch(f"{BASE}/users/{self.bob.id}/", {"user_type": "admin"},
                                           format="json").status_code, 403)
        # a super admin can do all of it
        self.client.force_authenticate(super_admin)
        self.assertEqual(self.client.patch(f"{BASE}/users/{self.bob.id}/", {"user_type": "operator"},
                                           format="json").status_code, 200)
        self.assertEqual(self.client.patch(f"{BASE}/users/{self.bob.id}/", {"user_type": "pirate"},
                                           format="json").status_code, 400)

    def test_deactivate_user(self):
        r = self.client.patch(f"{BASE}/users/{self.bob.id}/", {"is_active": False}, format="json")
        self.assertEqual(r.json()["changed"], ["is_active"])
        self.bob.refresh_from_db()
        self.assertFalse(self.bob.is_active)

    # requests, keys, webhooks, billing ---------------------------------------
    def test_requests_list_and_filters(self):
        r = self.client.get(f"{BASE}/requests/")
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertEqual(d["total"], 6)
        dates = [row["date_created"] for row in d["results"]]
        self.assertEqual(dates, sorted(dates, reverse=True))
        self.assertEqual(self.client.get(f"{BASE}/requests/", {"mode": "text,image"}).json()["total"], 3)
        failed = self.client.get(f"{BASE}/requests/", {"status": "failed"}).json()["results"]
        self.assertEqual([(x["mode"], x["error_message"]) for x in failed], [("speech_to_text", "ASR failed")])
        self.assertEqual(self.client.get(f"{BASE}/requests/", {"channel": "API"}).json()["total"], 1)
        self.assertEqual(self.client.get(f"{BASE}/requests/", {"search": "bob@"}).json()["total"], 0)
        paged = self.client.get(f"{BASE}/requests/", {"page_size": 4, "page": 2}).json()
        self.assertEqual((len(paged["results"]), paged["pages"]), (2, 2))
        self.assertEqual(self.client.get(f"{BASE}/requests/", {"mode": "fax"}).status_code, 400)

    def test_api_keys_list_and_revoke(self):
        d = self.client.get(f"{BASE}/api-keys/").json()
        self.assertEqual(d["results"][0]["owner_email"], "ada@example.com")
        self.assertEqual(d["results"][0]["owner_api_requests"], 1)
        r = self.client.patch(f"{BASE}/api-keys/{self.app.id}/", {"is_active": False}, format="json")
        self.assertEqual(r.status_code, 200)
        self.app.refresh_from_db()
        self.assertFalse(self.app.is_active)
        self.assertEqual(self.client.get(f"{BASE}/api-keys/", {"is_active": "true"}).json()["total"], 0)

    def test_webhooks_list(self):
        d = self.client.get(f"{BASE}/webhooks/", {"status": "failed"}).json()
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["results"][0]["results"], {"https://a.example/hook": 500})
        self.assertEqual(d["summary"]["delivery_rate"], 50.0)

    def test_billing_list(self):
        d = self.client.get(f"{BASE}/billing/").json()
        # 3 free signup bonuses (one per new user) + Ada's paid top-up
        self.assertEqual(d["total"], 4)
        self.assertEqual(sorted(r["source"] for r in d["results"]), ["paid", "signup_bonus", "signup_bonus", "signup_bonus"])
        paid = self.client.get(f"{BASE}/billing/", {"source": "paid"}).json()["results"]
        self.assertEqual([(r["user_email"], r["amount"]) for r in paid], [("ada@example.com", "10.0000")])
        self.assertEqual(d["summary"]["topups_total"], "10.0000")  # free credits are not revenue
        self.assertEqual(Decimal(d["summary"]["signup_credits"]) > 0, True)
        self.assertEqual(d["usage_by_mode"]["text"]["CREDITS"]["amount"], "0.5000")
        self.assertEqual(d["usage_by_mode"]["text"]["USD"]["amount"], "0.2000")
