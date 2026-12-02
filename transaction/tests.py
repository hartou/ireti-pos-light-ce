from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase

from inventory.models import deposit, department, product, tax
from payments.models import PaymentTransaction
from transaction.models import productTransaction, transaction
from transaction.views import addTransaction


class TransactionTestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="cashier", password="pass1234")
        self.product = product.objects.create(
            barcode="111",
            name="Milk",
            sales_price=Decimal("2.50"),
            qty=10,
            department=department.objects.create(department_name="Dairy"),
            tax_category=tax.objects.create(tax_category="Standard", tax_percentage=Decimal("13.000")),
            deposit_category=deposit.objects.create(deposit_category="None", deposit_value=Decimal("0.00")),
        )
        self.cart = {
            "111": {
                "barcode": "111",
                "name": "Milk",
                "price": "2.50",
                "quantity": 2,
                "tax_value": "0.65",
                "deposit_value": "0.00",
                "line_total": "5.65",
            }
        }


class TransactionSaveTestCase(TransactionTestBase):
    def test_create_records_product_lines_and_stock_once(self):
        addTransaction(self.user, "CASH", 5.65, self.cart, 10.0)

        self.assertEqual(productTransaction.objects.count(), 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.qty, 8)

    def test_resaving_existing_transaction_does_not_fail_or_duplicate(self):
        created = addTransaction(self.user, "CASH", 5.65, self.cart, 10.0)

        obj = transaction.objects.get(pk=created.pk)
        obj.receipt = "updated receipt"
        obj.save()

        obj.refresh_from_db()
        self.assertEqual(obj.receipt, "updated receipt")
        self.assertEqual(obj.transaction_dt, created.transaction_dt)
        self.assertEqual(productTransaction.objects.filter(transaction=obj).count(), 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.qty, 8)


class CompleteStripePaymentTestCase(TransactionTestBase):
    def _start_stripe_checkout(self, status="pending"):
        session = self.client.session
        session[settings.CART_SESSION_ID] = self.cart
        session.save()
        self.client.force_login(self.user)

        created = addTransaction(self.user, "STRIPE", 5.65, self.cart, 5.65)
        PaymentTransaction.objects.create(
            transaction=created,
            amount=Decimal("5.65"),
            status=status,
            stripe_payment_intent_id="pi_test_resave",
        )
        return created

    @patch("payments.services.StripePaymentService.retrieve_payment_intent")
    def test_complete_stripe_payment_updates_receipt(self, mock_retrieve):
        created = self._start_stripe_checkout(status="succeeded")

        response = self.client.get(f"/complete-stripe-payment/{created.transaction_id}/")

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "endTransaction.html")
        mock_retrieve.assert_not_called()
        created.refresh_from_db()
        self.assertIn("STATUS: PAID", created.receipt)
        self.assertEqual(self.client.session[settings.CART_SESSION_ID], {})
        self.assertEqual(productTransaction.objects.filter(transaction=created).count(), 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.qty, 8)

    @patch("payments.services.StripePaymentService.retrieve_payment_intent")
    def test_complete_stripe_payment_before_webhook_checks_stripe(self, mock_retrieve):
        mock_retrieve.return_value = {"id": "pi_test_resave", "status": "succeeded"}
        created = self._start_stripe_checkout(status="pending")

        response = self.client.get(f"/complete-stripe-payment/{created.transaction_id}/")

        mock_retrieve.assert_called_once_with("pi_test_resave")
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "endTransaction.html")
        payment = PaymentTransaction.objects.get(transaction=created)
        self.assertEqual(payment.status, "succeeded")
        self.assertEqual(payment.stripe_status, "succeeded")
        self.assertIsNotNone(payment.processed_at)
        created.refresh_from_db()
        self.assertIn("STATUS: PAID", created.receipt)
        self.product.refresh_from_db()
        self.assertEqual(self.product.qty, 8)

    @patch("payments.services.StripePaymentService.retrieve_payment_intent")
    def test_complete_stripe_payment_shows_failure_when_unpaid(self, mock_retrieve):
        mock_retrieve.return_value = {
            "id": "pi_test_resave",
            "status": "requires_payment_method",
            "last_payment_error": {"code": "card_declined", "message": "Your card was declined."},
        }
        created = self._start_stripe_checkout(status="pending")

        response = self.client.get(f"/complete-stripe-payment/{created.transaction_id}/")

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "stripe_payment_failed.html")
        payment = PaymentTransaction.objects.get(transaction=created)
        self.assertEqual(payment.status, "pending")
        self.assertEqual(payment.failure_reason, "Your card was declined.")
        created.refresh_from_db()
        self.assertNotIn("STATUS: PAID", created.receipt)
        self.assertEqual(self.client.session[settings.CART_SESSION_ID], self.cart)
