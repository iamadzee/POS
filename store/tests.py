from datetime import date, timedelta
from decimal import Decimal
import io
import sqlite3
import tempfile
import zipfile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client
from django.urls import reverse
from store.models import User, Item, Batch, Sale
from store.views import _replace_sqlite_database

class ModelTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_user(
            username="admin_test",
            password="pass",
            is_admin=True,
            is_staff=True,
            is_superuser=True
        )
        self.clerk_user = User.objects.create_user(
            username="clerk_test",
            password="pass",
            is_admin=False,
            is_staff=False,
            is_superuser=False
        )
        self.item = Item.objects.create(
            name="Paracetamol 500mg",
            description="Pain relief",
            cost_price=Decimal("10.00"),
            selling_price=Decimal("15.00"),
        )
        self.batch1 = Batch.objects.create(
            item=self.item,
            quantity=20,
            expiry_date=date.today() + timedelta(days=30),
        )
        self.batch2 = Batch.objects.create(
            item=self.item,
            quantity=30,
            expiry_date=date.today() + timedelta(days=60),
        )
        self.expired_batch = Batch.objects.create(
            item=self.item,
            quantity=5,
            expiry_date=date.today() - timedelta(days=5),
        )

    def test_user_roles(self):
        self.assertTrue(self.admin_user.is_admin_user)
        self.assertFalse(self.admin_user.is_clerk_user)
        self.assertEqual(self.admin_user.role_display, "Admin")

        self.assertFalse(self.clerk_user.is_admin_user)
        self.assertTrue(self.clerk_user.is_clerk_user)
        self.assertEqual(self.clerk_user.role_display, "Clerk / Salesman")

    def test_item_properties(self):
        self.assertEqual(self.item.total_quantity(), 55)
        self.assertEqual(self.item.unexpired_quantity(), 50)
        self.assertEqual(self.item.expired_quantity(), 5)
        self.assertEqual(self.item.profit, Decimal("5.00"))

    def test_archiving_item_and_batch(self):
        # Archiving batch
        self.batch1.archive()
        self.assertTrue(self.batch1.is_archived)
        self.assertIsNotNone(self.batch1.archived_at)
        # Active quantity should now exclude batch1 (55 - 20 = 35)
        self.assertEqual(self.item.total_quantity(), 35)

        # Restoring batch
        self.batch1.restore()
        self.assertFalse(self.batch1.is_archived)
        self.assertEqual(self.item.total_quantity(), 55)

        # Archiving entire item
        self.item.archive()
        self.batch1.refresh_from_db()
        self.batch2.refresh_from_db()
        self.assertTrue(self.item.is_archived)
        self.assertTrue(self.batch1.is_archived)
        self.assertTrue(self.batch2.is_archived)

        # Restoring entire item
        self.item.restore()
        self.batch1.refresh_from_db()
        self.batch2.refresh_from_db()
        self.assertFalse(self.item.is_archived)
        self.assertFalse(self.batch1.is_archived)
        self.assertFalse(self.batch2.is_archived)


class RoleAndArchiveViewTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_user(
            username="admin",
            password="admin123",
            is_admin=True,
            is_staff=True,
            is_superuser=True
        )
        self.clerk_user = User.objects.create_user(
            username="clerk",
            password="clerk123",
            is_admin=False,
            is_staff=False,
            is_superuser=False
        )
        self.item = Item.objects.create(
            name="Amoxicillin 250mg",
            description="Antibiotic",
            cost_price=Decimal("20.00"),
            selling_price=Decimal("30.00"),
        )
        self.batch1 = Batch.objects.create(
            item=self.item,
            quantity=10,
            expiry_date=date.today() + timedelta(days=10),
        )
        self.batch2 = Batch.objects.create(
            item=self.item,
            quantity=15,
            expiry_date=date.today() + timedelta(days=50),
        )

    def test_unauthenticated_redirects_to_login(self):
        response = self.client.get(reverse('home'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login/', response.url)

    def test_login_redirect_preserves_safe_next_url(self):
        next_url = reverse('inventory')
        response = self.client.post(
            reverse('login'),
            {
                'username': 'clerk',
                'password': 'clerk123',
                'next': next_url,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, next_url)

    def test_login_rejects_external_next_url(self):
        response = self.client.post(
            reverse('login'),
            {
                'username': 'clerk',
                'password': 'clerk123',
                'next': 'https://example.com/steal',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse('home'))

    def test_demo_login_buttons(self):
        # Demo login as clerk
        res = self.client.post(reverse('login'), {'demo_role': 'clerk'}, follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.context['user'].is_authenticated)
        self.assertTrue(res.context['user'].is_clerk_user)

        # Logout
        self.client.get(reverse('logout'), follow=True)

        # Demo login as admin
        res = self.client.post(reverse('login'), {'demo_role': 'admin'}, follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.context['user'].is_authenticated)
        self.assertTrue(res.context['user'].is_admin_user)

    def test_admin_can_download_backup(self):
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse('create_backup'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Create and Download Backup")

        response = self.client.post(reverse('create_backup'), {'action': 'download'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/zip')
        self.assertIn('attachment;', response['Content-Disposition'])
        self.assertIn('backup_', response['Content-Disposition'])
        self.assertTrue(response.streaming)

    def test_admin_can_reset_storage(self):
        self.client.force_login(self.admin_user)

        response = self.client.post(reverse('create_backup'), {
            'action': 'reset',
            'confirm_reset': 'RESET',
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Item.objects.exists())
        self.assertFalse(Batch.objects.exists())
        self.assertTrue(User.objects.filter(id=self.admin_user.id).exists())

    def test_admin_cannot_upload_invalid_backup_zip(self):
        self.client.force_login(self.admin_user)
        backup = SimpleUploadedFile(
            'backup.zip',
            b'not a zip archive',
            content_type='application/zip',
        )

        response = self.client.post(reverse('create_backup'), {
            'action': 'upload',
            'backup_file': backup,
        }, follow=True)

        self.assertContains(response, "not a valid ZIP backup")

    def test_restore_database_replacement_stays_on_database_filesystem(self):
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as database_dir:
            source_path = f"{source_dir}/db.sqlite3"
            database_path = f"{database_dir}/db.sqlite3"

            source_db = sqlite3.connect(source_path)
            source_db.execute("CREATE TABLE restored_marker (value TEXT)")
            source_db.execute("INSERT INTO restored_marker VALUES ('restored')")
            source_db.commit()
            source_db.close()

            original_db = sqlite3.connect(database_path)
            original_db.execute("CREATE TABLE original_marker (value TEXT)")
            original_db.commit()
            original_db.close()

            _replace_sqlite_database(source_path, database_path)

            restored_db = sqlite3.connect(database_path)
            marker = restored_db.execute(
                "SELECT value FROM restored_marker"
            ).fetchone()
            restored_db.close()
            self.assertEqual(marker, ('restored',))

    def test_clerk_access_allowed_and_denied_views(self):
        self.client.login(username="clerk", password="clerk123")

        # Clerk CAN access home, inventory, history
        res = self.client.get(reverse('home'))
        self.assertEqual(res.status_code, 200)

        res = self.client.get(reverse('inventory'))
        self.assertEqual(res.status_code, 200)
        # Clerk should not see Cost Price column
        self.assertNotContains(res, "Sellable Cost Value")

        res = self.client.get(reverse('history'))
        self.assertEqual(res.status_code, 200)

        # Clerk is DENIED access to new, add, archives
        res = self.client.get(reverse('new'), follow=True)
        self.assertContains(res, "Access restricted: Administrator privileges required.")

        res = self.client.get(reverse('add'), follow=True)
        self.assertContains(res, "Access restricted: Administrator privileges required.")

        res = self.client.get(reverse('archives'), follow=True)
        self.assertContains(res, "Access restricted: Administrator privileges required.")

    def test_admin_has_full_access(self):
        self.client.login(username="admin", password="admin123")

        for url_name in ['home', 'new', 'add', 'inventory', 'history', 'archives']:
            res = self.client.get(reverse(url_name))
            self.assertEqual(res.status_code, 200)

    def test_expired_inventory_batch_is_highlighted(self):
        expired_batch = Batch.objects.create(
            item=self.item,
            quantity=3,
            expiry_date=date.today() - timedelta(days=1),
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse('inventory'))

        self.assertContains(response, '<tr class="inventory-row-expired">', html=False)
        self.assertContains(response, f'Batch #{expired_batch.id}', html=False)
        self.assertNotContains(response, "Expired Stock Alert")

    def test_admin_can_archive_and_restore_batch(self):
        self.client.login(username="admin", password="admin123")

        # Archive batch 1
        res = self.client.post(reverse('archive_batch', args=[self.batch1.id]), follow=True)
        self.assertEqual(res.status_code, 200)
        self.batch1.refresh_from_db()
        self.assertTrue(self.batch1.is_archived)

        # Archived batch should not appear in active inventory
        res = self.client.get(reverse('inventory'))
        self.assertNotContains(res, f"Batch #{self.batch1.id}")

        # Archived batch MUST appear in Archives Vault
        res = self.client.get(reverse('archives'))
        self.assertContains(res, f"#{self.batch1.id}")
        self.assertContains(res, "Amoxicillin 250mg")

        # Restore batch
        res = self.client.post(reverse('restore_batch', args=[self.batch1.id]), follow=True)
        self.assertEqual(res.status_code, 200)
        self.batch1.refresh_from_db()
        self.assertFalse(self.batch1.is_archived)

    def test_admin_can_archive_and_restore_item(self):
        self.client.login(username="admin", password="admin123")

        # Archive item
        res = self.client.post(reverse('archive_item', args=[self.item.id]), follow=True)
        self.assertEqual(res.status_code, 200)
        self.item.refresh_from_db()
        self.assertTrue(self.item.is_archived)

        # Item should vanish from active inventory
        res = self.client.get(reverse('inventory'))
        self.assertNotContains(res, "Amoxicillin 250mg")

        # Item should vanish from Checkout search
        res = self.client.get(reverse('home'))
        self.assertNotContains(res, "Amoxicillin 250mg")

        # Item should be in Archives Vault
        res = self.client.get(reverse('archives'))
        self.assertContains(res, "Amoxicillin 250mg")

        # Restore item
        res = self.client.post(reverse('restore_item', args=[self.item.id]), follow=True)
        self.assertEqual(res.status_code, 200)
        self.item.refresh_from_db()
        self.assertFalse(self.item.is_archived)

        # Item is back in active inventory
        res = self.client.get(reverse('inventory'))
        self.assertContains(res, "Amoxicillin 250mg")

    def test_permanent_delete_removes_from_database(self):
        self.client.login(username="admin", password="admin123")

        # First archive
        self.item.archive()

        # Permanent delete
        res = self.client.post(reverse('delete_item_permanent', args=[self.item.id]), follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Item.objects.filter(id=self.item.id).exists())

    def test_clerk_cannot_archive_or_restore(self):
        self.client.login(username="clerk", password="clerk123")

        # Clerk attempts to archive
        res = self.client.post(reverse('archive_batch', args=[self.batch1.id]), follow=True)
        self.assertContains(res, "Access restricted: Administrator privileges required.")
        self.batch1.refresh_from_db()
        self.assertFalse(self.batch1.is_archived)

    def test_sell_and_history_logging(self):
        self.client.login(username="clerk", password="clerk123")

        # Clerk sells 5 units
        res = self.client.post(reverse('home'), {
            'item_id': str(self.item.id),
            'quantity': '5',
        }, follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Sale.objects.count(), 1)
        sale = Sale.objects.first()
        self.assertEqual(sale.quantity, 5)
        self.assertEqual(sale.total_price, Decimal("150.00"))


class MultiCheckoutAndPeriodicRecordsTests(TestCase):
    def setUp(self):
        from datetime import datetime
        from django.utils import timezone
        self.client = Client()
        self.admin_user = User.objects.create_user(
            username="admin_multi",
            password="admin123",
            is_admin=True,
            is_staff=True,
            is_superuser=True,
        )
        self.clerk_user = User.objects.create_user(
            username="clerk_multi",
            password="clerk123",
            is_admin=False,
        )
        self.item_a = Item.objects.create(
            name="Paracetamol 500mg",
            description="Fever & pain",
            cost_price=Decimal("10.00"),
            selling_price=Decimal("15.00"),
        )
        self.item_b = Item.objects.create(
            name="Cetirizine 10mg",
            description="Allergy",
            cost_price=Decimal("5.00"),
            selling_price=Decimal("10.00"),
        )
        self.batch_a1 = Batch.objects.create(
            item=self.item_a,
            quantity=6,
            expiry_date=date.today() + timedelta(days=20),
        )
        self.batch_a2 = Batch.objects.create(
            item=self.item_a,
            quantity=10,
            expiry_date=date.today() + timedelta(days=90),
        )
        self.batch_b1 = Batch.objects.create(
            item=self.item_b,
            quantity=8,
            expiry_date=date.today() + timedelta(days=45),
        )
        self.expired_b = Batch.objects.create(
            item=self.item_b,
            quantity=5,
            expiry_date=date.today() - timedelta(days=3),
        )
        self.make_dt = lambda y, m, d: timezone.make_aware(datetime(y, m, d, 12, 0, 0))

    def test_multi_item_checkout_success_and_shared_receipt(self):
        import json
        self.client.login(username="clerk_multi", password="clerk123")

        payload = json.dumps([
            {"item_id": self.item_a.id, "quantity": 8},  # spans batch_a1 (6) + batch_a2 (2)
            {"item_id": self.item_b.id, "quantity": 3},  # uses batch_b1 (3)
        ])
        res = self.client.post(reverse('home'), {'cart_items': payload}, follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Checkout complete")

        self.batch_a1.refresh_from_db()
        self.batch_a2.refresh_from_db()
        self.batch_b1.refresh_from_db()
        self.expired_b.refresh_from_db()

        self.assertEqual(self.batch_a1.quantity, 0)
        self.assertEqual(self.batch_a2.quantity, 8)
        self.assertEqual(self.batch_b1.quantity, 5)
        self.assertEqual(self.expired_b.quantity, 5)  # expired untouched

        sales = list(Sale.objects.all())
        self.assertEqual(len(sales), 2)
        self.assertTrue(sales[0].receipt_id)
        self.assertEqual(sales[0].receipt_id, sales[1].receipt_id)
        self.assertEqual(sales[0].sold_by, self.clerk_user)

        total_cash = sum(s.total_price for s in sales)
        total_profit = sum(s.profit for s in sales)
        # 8*15 + 3*10 = 120 + 30 = 150.00; profit = 8*5 + 3*5 = 55.00
        self.assertEqual(total_cash, Decimal("150.00"))
        self.assertEqual(total_profit, Decimal("55.00"))

    def test_multi_item_checkout_rolls_back_atomically_on_stock_error(self):
        import json
        self.client.login(username="clerk_multi", password="clerk123")

        # item_a (5) is valid, but item_b (10) exceeds unexpired stock (8) because 5 units are expired
        payload = json.dumps([
            {"item_id": self.item_a.id, "quantity": 5},
            {"item_id": self.item_b.id, "quantity": 10},
        ])
        res = self.client.post(reverse('home'), {'cart_items': payload}, follow=True)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Blocked sale")

        # Neither item should be modified
        self.batch_a1.refresh_from_db()
        self.batch_b1.refresh_from_db()
        self.assertEqual(self.batch_a1.quantity, 6)
        self.assertEqual(self.batch_b1.quantity, 8)
        self.assertEqual(Sale.objects.count(), 0)

    def test_history_monthly_and_annual_records_and_filters(self):
        self.client.login(username="admin_multi", password="admin123")

        s1 = Sale.objects.create(
            receipt_id="TXN-1",
            item=self.item_a,
            item_name=self.item_a.name,
            quantity=2,
            cost_price=Decimal("10.00"),
            selling_price=Decimal("15.00"),
            total_price=Decimal("30.00"),
            profit=Decimal("10.00"),
        )
        Sale.objects.filter(id=s1.id).update(timestamp=self.make_dt(2025, 11, 15))

        s2 = Sale.objects.create(
            receipt_id="TXN-2",
            item=self.item_b,
            item_name=self.item_b.name,
            quantity=4,
            cost_price=Decimal("5.00"),
            selling_price=Decimal("10.00"),
            total_price=Decimal("40.00"),
            profit=Decimal("20.00"),
        )
        Sale.objects.filter(id=s2.id).update(timestamp=self.make_dt(2026, 3, 10))

        s3 = Sale.objects.create(
            receipt_id="TXN-2",
            item=self.item_a,
            item_name=self.item_a.name,
            quantity=1,
            cost_price=Decimal("10.00"),
            selling_price=Decimal("15.00"),
            total_price=Decimal("15.00"),
            profit=Decimal("5.00"),
        )
        Sale.objects.filter(id=s3.id).update(timestamp=self.make_dt(2026, 3, 10))

        res = self.client.get(reverse('history'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.context['monthly_records']), 2)
        self.assertEqual(len(res.context['annual_records']), 2)

        # Most recent month is March 2026: cash 55.00, profit 25.00, 1 receipt (TXN-2), 2 lines, 5 units
        mar_2026 = res.context['monthly_records'][0]
        self.assertEqual(mar_2026['key'], '2026-03')
        self.assertEqual(mar_2026['cash_total'], '55.00')
        self.assertEqual(mar_2026['profit_total'], '25.00')
        self.assertEqual(mar_2026['receipts_count'], 1)
        self.assertEqual(mar_2026['units_sold'], 5)

        # Filter by month
        res_m = self.client.get(reverse('history') + '?month=2025-11')
        self.assertEqual(len(res_m.context['sales']), 1)
        self.assertEqual(res_m.context['filtered_cash_total'], '30.00')

        # Filter by year
        res_y = self.client.get(reverse('history') + '?year=2026')
        self.assertEqual(len(res_y.context['sales']), 2)
        self.assertEqual(res_y.context['filtered_cash_total'], '55.00')

    def test_inventory_monthly_and_annual_records(self):
        self.client.login(username="admin_multi", password="admin123")

        Batch.objects.filter(id=self.batch_a1.id).update(created_at=self.make_dt(2025, 10, 5))
        Batch.objects.filter(id=self.batch_a2.id).update(created_at=self.make_dt(2026, 12, 1))

        res = self.client.get(reverse('inventory'))
        self.assertEqual(res.status_code, 200)
        self.assertTrue(len(res.context['monthly_inventory_records']) >= 2)
        self.assertTrue(len(res.context['annual_inventory_records']) >= 2)

        years = {r['year']: r for r in res.context['annual_inventory_records']}
        self.assertIn(2025, years)
        self.assertEqual(years[2025]['batches_added'], 1)
        self.assertEqual(years[2025]['units_stocked'], 6)

        # Filter inventory by year
        res_y = self.client.get(reverse('inventory') + '?year=2025')
        self.assertEqual(res_y.status_code, 200)
        self.assertContains(res_y, "Year 2025")

    def test_archives_monthly_and_annual_records(self):
        self.client.login(username="admin_multi", password="admin123")

        self.batch_a1.archive()
        Batch.objects.filter(id=self.batch_a1.id).update(archived_at=self.make_dt(2025, 8, 12))

        self.item_b.archive()
        Item.objects.filter(id=self.item_b.id).update(archived_at=self.make_dt(2026, 4, 20))
        Batch.objects.filter(item=self.item_b).update(archived_at=self.make_dt(2026, 4, 20))

        res = self.client.get(reverse('archives'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.context['monthly_archive_records']), 2)
        self.assertEqual(len(res.context['annual_archive_records']), 2)

        months = {r['key']: r for r in res.context['monthly_archive_records']}
        self.assertEqual(months['2025-08']['batches_count'], 1)
        self.assertEqual(months['2025-08']['units_archived'], 6)
        self.assertEqual(months['2026-04']['items_count'], 1)
        self.assertEqual(months['2026-04']['batches_count'], 2)
        self.assertEqual(months['2026-04']['units_archived'], 13)

        # Filter archives by month
        res_m = self.client.get(reverse('archives') + '?month=2025-08')
        self.assertEqual(res_m.context['archived_batches_count'], 1)
        self.assertEqual(res_m.context['archived_items_count'], 0)

    def test_checkout_creates_invoice_without_printer(self):
        import json
        from unittest.mock import patch
        from store.models import Invoice
        self.client.login(username="clerk_multi", password="clerk123")

        payload = json.dumps([
            {"item_id": self.item_a.id, "quantity": 2},
            {"item_id": self.item_b.id, "quantity": 3},
        ])
        disconnected = {"connected": False, "printer_name": "", "method": "none", "device": "", "printers": []}
        with patch("store.views.detect_connected_printer", return_value=disconnected):
            res = self.client.post(reverse('home'), {
                'cart_items': payload,
                'customer_name': 'Ali Khan',
                'customer_phone': '0300-1234567',
            }, follow=True)

        self.assertEqual(res.status_code, 200)
        self.assertEqual(Invoice.objects.count(), 1)
        inv = Invoice.objects.first()
        self.assertEqual(inv.customer_name, 'Ali Khan')
        self.assertEqual(inv.customer_phone, '0300-1234567')
        self.assertEqual(inv.total_amount, Decimal("60.00"))  # 2*15 + 3*10
        self.assertEqual(inv.total_units, 5)
        self.assertFalse(inv.receipt_generated)
        self.assertContains(res, inv.invoice_number)
        self.assertContains(res, "Ali Khan")

        # Receipt HTML and plain text endpoints work even without a local printer
        rec_res = self.client.get(reverse('receipt_detail', args=[inv.invoice_number]))
        self.assertEqual(rec_res.status_code, 200)
        self.assertContains(rec_res, "TIMES MEDICAL")
        self.assertContains(rec_res, "Paracetamol 500mg")

        txt_res = self.client.get(reverse('receipt_detail', args=[inv.invoice_number]) + '?format=txt')
        self.assertEqual(txt_res.status_code, 200)
        self.assertIn("GRAND TOTAL:", txt_res.content.decode())

    def test_checkout_generates_and_prints_receipt_when_printer_connected(self):
        import json
        from unittest.mock import patch
        from store.models import Invoice
        self.client.login(username="clerk_multi", password="clerk123")

        payload = json.dumps([
            {"item_id": self.item_a.id, "quantity": 1},
            {"item_id": self.item_b.id, "quantity": 2},
        ])
        connected = {
            "connected": True,
            "printer_name": "Epson_TM_T88",
            "method": "cups",
            "device": "",
            "printers": ["Epson_TM_T88"],
        }
        printed_ok = {
            "printed": True,
            "printer_name": "Epson_TM_T88",
            "method": "cups",
            "reason": "",
        }

        with patch("store.views.detect_connected_printer", return_value=connected), \
             patch("store.views.send_receipt_to_printer", return_value=printed_ok) as mock_print:
            res = self.client.post(reverse('home'), {
                'cart_items': payload,
                'auto_print_receipt': '1',
            }, follow=True)

        self.assertEqual(res.status_code, 200)
        mock_print.assert_called_once()
        inv = Invoice.objects.first()
        self.assertTrue(inv.receipt_generated)
        self.assertEqual(inv.printer_name, "Epson_TM_T88")
        self.assertContains(res, "Receipt generated")
        self.assertContains(res, "Epson_TM_T88")

    def test_printer_status_api_and_manual_print_endpoint(self):
        from unittest.mock import patch
        self.client.login(username="clerk_multi", password="clerk123")

        connected = {
            "connected": True,
            "printer_name": "USB_Receipt_80mm",
            "method": "usb",
            "device": "/dev/usb/lp0",
            "printers": ["lp0"],
        }
        with patch("store.views.detect_connected_printer", return_value=connected):
            api_res = self.client.get(reverse('printer_status_api'))
        self.assertEqual(api_res.status_code, 200)
        self.assertEqual(api_res.json()['connected'], True)
        self.assertEqual(api_res.json()['printer_name'], "USB_Receipt_80mm")

        # Legacy sale without Invoice still resolves invoice & receipt views
        legacy_sale = Sale.objects.create(
            receipt_id="TXN-LEGACY-99",
            item=self.item_a,
            item_name=self.item_a.name,
            quantity=2,
            cost_price=Decimal("10.00"),
            selling_price=Decimal("15.00"),
            total_price=Decimal("30.00"),
            profit=Decimal("10.00"),
        )
        inv_res = self.client.get(reverse('invoice_detail', args=[legacy_sale.receipt_id]))
        self.assertEqual(inv_res.status_code, 200)
        self.assertContains(inv_res, "TXN-LEGACY-99")


class AdvancedFeaturesTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin_user = User.objects.create_user(
            username="admin_adv",
            password="admin123",
            is_admin=True,
            is_staff=True,
            is_superuser=True,
        )
        self.clerk_user = User.objects.create_user(
            username="clerk_adv",
            password="clerk123",
            is_admin=False,
        )
        self.item = Item.objects.create(
            name="Azithromycin 500mg",
            gtin="08901234567893",
            description="Antibiotic",
            cost_price=Decimal("40.00"),
            selling_price=Decimal("100.00"),
        )
        self.batch1 = Batch.objects.create(
            item=self.item,
            batch_number="LOT-AZ-01",
            quantity=10,
            expiry_date=date.today() + timedelta(days=30),
        )
        self.batch2 = Batch.objects.create(
            item=self.item,
            batch_number="LOT-AZ-02",
            quantity=15,
            expiry_date=date.today() + timedelta(days=180),
        )
        self.expired_batch = Batch.objects.create(
            item=self.item,
            batch_number="LOT-AZ-OLD",
            quantity=4,
            expiry_date=date.today() - timedelta(days=10),
        )

    def test_customizable_batch_number_and_gtin_on_create_add_and_edit(self):
        self.client.login(username="admin_adv", password="admin123")

        # Create item with GTIN & custom batch number
        res = self.client.post(reverse('new'), {
            'name': 'Omeprazole 20mg',
            'gtin': '8901234567893',
            'batch_number': 'CUSTOM-OMP-99',
            'description': 'Antacid',
            'quantity': '20',
            'cost_price': '12.00',
            'sale_price': '25.00',
            'expiry_date': (date.today() + timedelta(days=120)).isoformat(),
        }, follow=True)
        self.assertEqual(res.status_code, 200)
        created = Item.objects.get(name='Omeprazole 20mg')
        self.assertEqual(created.gtin, '8901234567893')
        batch = created.batches.first()
        self.assertEqual(batch.batch_number, 'CUSTOM-OMP-99')

        # Add second batch with custom batch number
        res_add = self.client.post(reverse('add'), {
            'item_id': str(created.id),
            'batch_number': 'CUSTOM-OMP-100',
            'quantity': '15',
            'expiry_date': (date.today() + timedelta(days=200)).isoformat(),
        }, follow=True)
        self.assertEqual(res_add.status_code, 200)
        self.assertTrue(Batch.objects.filter(item=created, batch_number='CUSTOM-OMP-100').exists())

        # Customize / rename existing batch number
        res_edit = self.client.post(reverse('edit_batch_number', args=[batch.id]), {
            'batch_number': 'RENAMED-LOT-77',
        }, follow=True)
        self.assertEqual(res_edit.status_code, 200)
        batch.refresh_from_db()
        self.assertEqual(batch.batch_number, 'RENAMED-LOT-77')

    def test_gs1_2d_datamatrix_qr_and_1d_barcode_parsing_and_lookup(self):
        from store.scanner import parse_scan_code, gtin_variants, validate_gtin_check_digit

        # Parenthesized GS1 2D DataMatrix (with day=00 -> last day of June 2027)
        p1 = parse_scan_code("(01)08901234567893(17)270600(10)LOT-AZ-02(21)SN998")
        self.assertEqual(p1['format'], 'gs1_2d')
        self.assertEqual(p1['gtin'], '08901234567893')
        self.assertEqual(p1['expiry_date'], '2027-06-30')
        self.assertEqual(p1['batch_number'], 'LOT-AZ-02')
        self.assertEqual(p1['serial_number'], 'SN998')

        # Raw FNC1 (\x1d) 2D DataMatrix with ]d2 symbology identifier
        p2 = parse_scan_code("]d201089012345678931727123110LOT-AZ-01\x1d21SER1")
        self.assertEqual(p2['format'], 'gs1_2d')
        self.assertEqual(p2['gtin'], '08901234567893')
        self.assertEqual(p2['expiry_date'], '2027-12-31')
        self.assertEqual(p2['batch_number'], 'LOT-AZ-01')
        self.assertEqual(p2['serial_number'], 'SER1')

        # JSON QR & Key-Value QR
        p3 = parse_scan_code('{"gtin":"8901234567893","batch":"LOT-AZ-01","expiry":"2027-05-15"}')
        self.assertEqual(p3['format'], 'qr_json')
        self.assertEqual(p3['gtin'], '8901234567893')
        self.assertEqual(p3['batch_number'], 'LOT-AZ-01')

        p4 = parse_scan_code("GTIN:8901234567893|BATCH:LOT-AZ-02|EXP:2027-08-01")
        self.assertEqual(p4['format'], 'qr_kv')
        self.assertEqual(p4['batch_number'], 'LOT-AZ-02')

        # 1D EAN-13 <-> GTIN-14 variants & check digit
        self.assertIn('08901234567893', gtin_variants('8901234567893'))
        self.assertTrue(validate_gtin_check_digit('4006381333931'))  # valid EAN-13

        # Live API scan lookup with EAN-13 matching 14-digit GTIN on Item
        self.client.login(username="clerk_adv", password="clerk123")
        r_ean = self.client.get(reverse('scan_lookup_api') + '?code=8901234567893')
        self.assertEqual(r_ean.status_code, 200)
        self.assertEqual(r_ean.json()['matched_type'], 'item')
        self.assertEqual(r_ean.json()['item']['name'], 'Azithromycin 500mg')

        # Live API scan lookup with 2D GS1 DataMatrix targeting batch2 specifically
        r_2d = self.client.get(
            reverse('scan_lookup_api'),
            {'code': '(01)08901234567893(17)271231(10)LOT-AZ-02'},
        )
        self.assertEqual(r_2d.status_code, 200)
        body = r_2d.json()
        self.assertEqual(body['batch']['batch_number'], 'LOT-AZ-02')
        self.assertFalse(body['batch']['is_expired'])

        # Scanning an expired batch warns clearly
        r_exp = self.client.get(
            reverse('scan_lookup_api'),
            {'code': '(01)08901234567893(10)LOT-AZ-OLD'},
        )
        self.assertTrue(r_exp.json()['batch']['is_expired'])
        self.assertIn('EXPIRED', r_exp.json()['message'])

        # 2D hardware scanner status endpoint
        r_hw = self.client.get(reverse('scanner_status_api'))
        self.assertEqual(r_hw.status_code, 200)
        self.assertTrue(r_hw.json()['hid_wedge_ready'])
        self.assertIn('GS1 DataMatrix (2D Pharma)', r_hw.json()['supported_symbologies'])

    def test_discounts_and_scanned_batch_checkout(self):
        import json
        from store.models import Invoice
        self.client.login(username="clerk_adv", password="clerk123")

        # Sell 2 units specifically from batch2 (scanned via 2D code) with 10% item discount + 20.00 fixed bill discount
        # Subtotal = 2 * 100 = 200.00
        # After 10% item disc = 180.00 (item disc = 20.00)
        # After 20.00 fixed bill disc = 160.00 (total disc = 40.00)
        # Cost = 2 * 40 = 80.00 -> Profit = 160.00 - 80.00 = 80.00
        payload = json.dumps([{
            "item_id": self.item.id,
            "quantity": 2,
            "batch_id": self.batch2.id,
            "discount_percent": 10,
        }])
        res = self.client.post(reverse('home'), {
            'cart_items': payload,
            'bill_discount_type': 'fixed',
            'bill_discount_value': '20.00',
        }, follow=True)
        self.assertEqual(res.status_code, 200)

        self.batch1.refresh_from_db()
        self.batch2.refresh_from_db()
        # Scanned batch2 should be deducted first instead of batch1
        self.assertEqual(self.batch1.quantity, 10)
        self.assertEqual(self.batch2.quantity, 13)

        inv = Invoice.objects.first()
        self.assertEqual(inv.subtotal_amount, Decimal("200.00"))
        self.assertEqual(inv.discount_amount, Decimal("40.00"))
        self.assertEqual(inv.total_amount, Decimal("160.00"))
        self.assertEqual(inv.total_profit, Decimal("80.00"))

        sale = inv.sales.first()
        self.assertEqual(sale.batch_number, "LOT-AZ-02")
        self.assertEqual(sale.discount_amount, Decimal("40.00"))
        self.assertEqual(sale.total_price, Decimal("160.00"))

        # Receipt .TXT includes Subtotal & Discount lines
        txt_res = self.client.get(reverse('receipt_detail', args=[inv.invoice_number]) + '?format=txt')
        txt = txt_res.content.decode()
        self.assertIn("Subtotal:", txt)
        self.assertIn("Discount:", txt)
        self.assertIn("-40.00", txt)
        self.assertIn("LOT-AZ-02", txt)

    def test_returns_restock_no_double_return_and_history_net_cash(self):
        import json
        from store.models import Invoice, SaleReturn
        self.client.login(username="clerk_adv", password="clerk123")

        # Sell 4 units at 100.00 each with 10% bill discount -> 360.00 total (90.00 effective unit price)
        payload = json.dumps([{"item_id": self.item.id, "quantity": 4}])
        self.client.post(reverse('home'), {
            'cart_items': payload,
            'bill_discount_type': 'percent',
            'bill_discount_value': '10',
        })
        inv = Invoice.objects.first()
        sale = inv.sales.first()
        self.batch1.refresh_from_db()
        self.assertEqual(self.batch1.quantity, 6)  # 10 - 4

        # Return 2 units with restock=1 -> proportional refund = 180.00, batch1 restored to 8
        ret_res = self.client.post(reverse('process_return', args=[inv.invoice_number]), {
            f'return_qty_{sale.id}': '2',
            'reason': 'Doctor changed prescription',
            'restock': '1',
        }, follow=True)
        self.assertEqual(ret_res.status_code, 200)
        self.assertContains(ret_res, "RETURN / REFUND SLIP")
        self.assertContains(ret_res, "180.00")

        self.batch1.refresh_from_db()
        self.assertEqual(self.batch1.quantity, 8)
        self.assertEqual(SaleReturn.objects.count(), 1)
        self.assertEqual(inv.return_status, "Partially Returned")
        self.assertEqual(inv.net_amount, Decimal("180.00"))

        # Attempting to return 3 more (only 2 left returnable) should be blocked!
        bad_res = self.client.post(reverse('process_return', args=[inv.invoice_number]), {
            f'return_qty_{sale.id}': '3',
            'reason': 'Excessive return',
            'restock': '1',
        }, follow=True)
        self.assertContains(bad_res, "only 2 unit(s) remaining returnable")
        self.assertEqual(SaleReturn.objects.count(), 1)

        # Return remaining 2 units with restock=0 (damaged) -> batch1 stays at 8, invoice Fully Returned
        ret_res2 = self.client.post(reverse('process_return', args=[inv.invoice_number]), {
            f'return_qty_{sale.id}': '2',
            'reason': 'Damaged packaging',
            'restock': '0',
        }, follow=True)
        self.assertEqual(ret_res2.status_code, 200)
        self.batch1.refresh_from_db()
        self.assertEqual(self.batch1.quantity, 8)  # NOT restocked!
        self.assertEqual(inv.return_status, "Fully Returned")
        self.assertEqual(inv.net_amount, Decimal("0.00"))

        # History net cash today reflects full refund (360 - 360 = 0.00)
        hist_res = self.client.get(reverse('history'))
        self.assertEqual(hist_res.context['today_cash_total'], "0.00")
        self.assertEqual(hist_res.context['today_refunds'], "360.00")

        # Returns list & monthly/annual records work
        returns_res = self.client.get(reverse('returns_list'))
        self.assertEqual(returns_res.status_code, 200)
        self.assertEqual(returns_res.context['today_refunds'], "360.00")
        self.assertEqual(len(returns_res.context['monthly_return_records']), 1)
        self.assertEqual(len(returns_res.context['annual_return_records']), 1)

    def test_manual_refund_latest_to_oldest_and_closest_item_matching(self):
        from datetime import datetime
        from django.utils import timezone
        from store.models import Invoice, SaleReturn
        self.client.login(username="clerk_adv", password="clerk123")

        def make_invoice(inv_no, dt_tuple, items_list, customer="Walk-in Customer"):
            inv = Invoice.objects.create(
                invoice_number=inv_no,
                receipt_id=inv_no.replace("INV", "TXN"),
                customer_name=customer,
                total_amount=Decimal("100.00"),
                total_units=len(items_list),
                sold_by=self.clerk_user,
            )
            Invoice.objects.filter(id=inv.id).update(
                created_at=timezone.make_aware(datetime(*dt_tuple, 12, 0, 0))
            )
            inv.refresh_from_db()
            for name in items_list:
                Sale.objects.create(
                    invoice=inv,
                    receipt_id=inv.receipt_id,
                    item_name=name,
                    quantity=1,
                    cost_price=Decimal("10.00"),
                    selling_price=Decimal("20.00"),
                    total_price=Decimal("20.00"),
                    profit=Decimal("10.00"),
                    sold_by=self.clerk_user,
                )
            return inv

        inv_old = make_invoice("INV-OLD-1", (2026, 12, 1), ["Ibuprofen 400mg"])
        inv_partial = make_invoice("INV-PARTIAL-2", (2026, 12, 10), ["Paracetamol 500mg"])
        inv_superset = make_invoice(
            "INV-SUPER-3",
            (2026, 12, 15),
            ["Paracetamol 500mg", "Cetirizine 10mg", "Omeprazole 20mg"],
        )
        inv_exact = make_invoice(
            "INV-EXACT-4",
            (2026, 12, 12),
            ["Paracetamol 500mg", "Cetirizine 10mg"],
        )

        # 1. Default view lists latest to oldest
        res_all = self.client.get(reverse('manual_refund'))
        self.assertEqual(res_all.status_code, 200)
        ordered_nos = [e['invoice'].invoice_number for e in res_all.context['entries']]
        self.assertEqual(ordered_nos, ["INV-SUPER-3", "INV-EXACT-4", "INV-PARTIAL-2", "INV-OLD-1"])

        # 2. Multi-item search ranks exact purchase match first, then superset, then partial, excluding unrelated
        res_search = self.client.get(reverse('manual_refund'), {'items': 'Paracetamol, Cetirizine'})
        self.assertEqual(res_search.status_code, 200)
        matched_nos = [e['invoice'].invoice_number for e in res_search.context['entries']]
        self.assertEqual(matched_nos, ["INV-EXACT-4", "INV-SUPER-3", "INV-PARTIAL-2"])
        self.assertIn("Exact Purchase Match", res_search.context['entries'][0]['match_label'])

        # 3. Typo-tolerant fuzzy search still finds closest matches
        res_fuzzy = self.client.get(reverse('manual_refund'), {'items': 'paracetmol, cetrizin'})
        fuzzy_nos = [e['invoice'].invoice_number for e in res_fuzzy.context['entries']]
        self.assertEqual(fuzzy_nos[0], "INV-EXACT-4")
        self.assertIn("INV-SUPER-3", fuzzy_nos)

        # 4. Space-separated abbreviations match multiple items in purchase
        res_space = self.client.get(reverse('manual_refund'), {'items': 'para cetiriz'})
        space_nos = [e['invoice'].invoice_number for e in res_space.context['entries']]
        self.assertEqual(space_nos[0], "INV-EXACT-4")

        # 5. Hide fully returned invoices filter
        sale_old = inv_old.sales.first()
        SaleReturn.objects.create(
            return_number="RET-FULL-1",
            invoice=inv_old,
            sale=sale_old,
            item_name=sale_old.item_name,
            quantity_returned=1,
            unit_price=Decimal("20.00"),
            refund_amount=Decimal("20.00"),
            profit_reversed=Decimal("10.00"),
            reason="Test full return",
            restocked=False,
            processed_by=self.clerk_user,
        )
        res_hide = self.client.get(reverse('manual_refund'), {'hide_returned': '1'})
        hide_nos = [e['invoice'].invoice_number for e in res_hide.context['entries']]
        self.assertNotIn("INV-OLD-1", hide_nos)
        self.assertIn("INV-EXACT-4", hide_nos)

        # 6. Typing medicine names into /returns/?q=... forwards to manual refund closest match
        res_fwd = self.client.get(reverse('returns_list'), {'q': 'Paracetamol, Cetirizine'}, follow=True)
        self.assertEqual(res_fwd.status_code, 200)
        self.assertContains(res_fwd, "INV-EXACT-4")
