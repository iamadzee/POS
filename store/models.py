from datetime import date
from decimal import Decimal
from django.db import models
from django.contrib.auth.models import AbstractUser
from django.utils import timezone

class User(AbstractUser):
    is_admin = models.BooleanField(default=False)

    @property
    def is_admin_user(self):
        return bool(self.is_admin or self.is_superuser or self.is_staff)

    @property
    def is_clerk_user(self):
        return not self.is_admin_user

    @property
    def role_display(self):
        return "Admin" if self.is_admin_user else "Clerk / Salesman"


class Item(models.Model):
    name = models.CharField(max_length=100)
    gtin = models.CharField(max_length=32, blank=True, default="", db_index=True)
    description = models.TextField(blank=True)
    cost_price = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    selling_price = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    created_at = models.DateTimeField(default=timezone.now)
    is_archived = models.BooleanField(default=False)
    archived_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.name

    def total_quantity(self):
        return sum(batch.quantity for batch in self.batches.filter(is_archived=False))

    def unexpired_quantity(self):
        return sum(batch.quantity for batch in self.batches.filter(is_archived=False, expiry_date__gte=date.today()))

    def expired_quantity(self):
        return sum(batch.quantity for batch in self.batches.filter(is_archived=False, expiry_date__lt=date.today()))

    def archive(self):
        now = timezone.now()
        self.is_archived = True
        self.archived_at = now
        self.save()
        self.batches.filter(is_archived=False).update(is_archived=True, archived_at=now)

    def restore(self):
        self.is_archived = False
        self.archived_at = None
        self.save()
        self.batches.update(is_archived=False, archived_at=None)

    @property
    def quantity(self):
        return self.total_quantity()

    @property
    def amount(self):
        return self.total_quantity()

    @property
    def profit(self):
        return self.selling_price - self.cost_price

    @property
    def total_cost(self):
        return self.cost_price * self.total_quantity()

    @property
    def total_selling(self):
        return self.selling_price * self.total_quantity()

    @property
    def total_profit(self):
        return self.profit * self.total_quantity()


class Batch(models.Model):
    batch_number = models.CharField(max_length=64, blank=True, default="", db_index=True)
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name="batches")
    quantity = models.IntegerField()
    initial_quantity = models.IntegerField(null=True, blank=True)
    expiry_date = models.DateField()
    created_at = models.DateTimeField(default=timezone.now)
    is_archived = models.BooleanField(default=False)
    archived_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["expiry_date"]

    def save(self, *args, **kwargs):
        if self.initial_quantity is None:
            self.initial_quantity = self.quantity
        if self.batch_number:
            self.batch_number = self.batch_number.strip()
        super().save(*args, **kwargs)

    @property
    def display_batch_number(self):
        return self.batch_number or f"BATCH-{self.id}"

    @property
    def gtin(self):
        return self.item.gtin if self.item else ""

    @property
    def stocked_quantity(self):
        return self.initial_quantity if self.initial_quantity is not None else self.quantity

    def __str__(self):
        label = self.batch_number or f"#{self.id}"
        return f"{self.item.name} [{label}] - Exp: {self.expiry_date} ({self.quantity})"

    def archive(self):
        self.is_archived = True
        self.archived_at = timezone.now()
        self.save()

    def restore(self):
        self.is_archived = False
        self.archived_at = None
        self.save()
        if self.item.is_archived:
            self.item.is_archived = False
            self.item.archived_at = None
            self.item.save()

    @property
    def name(self):
        return self.item.name if self.item else ""

    @property
    def amount(self):
        return self.quantity

    @amount.setter
    def amount(self, value):
        self.quantity = value

    @property
    def is_expired(self):
        return self.expiry_date < date.today()

    @property
    def cost_price(self):
        return self.item.cost_price if self.item else Decimal("0.00")

    @property
    def selling_price(self):
        return self.item.selling_price if self.item else Decimal("0.00")

    @property
    def profit(self):
        if self.item:
            return self.selling_price - self.cost_price
        return Decimal("0.00")

    @property
    def total_cost(self):
        return self.cost_price * self.quantity

    @property
    def total_selling(self):
        return self.selling_price * self.quantity

    @property
    def total_profit(self):
        return self.profit * self.quantity


class Invoice(models.Model):
    invoice_number = models.CharField(max_length=40, unique=True)
    receipt_id = models.CharField(max_length=40, blank=True, default="")
    customer_name = models.CharField(max_length=120, blank=True, default="Walk-in Customer")
    customer_phone = models.CharField(max_length=30, blank=True, default="")
    subtotal_amount = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    discount_type = models.CharField(max_length=16, blank=True, default="none")
    discount_value = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    discount_amount = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    total_amount = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    total_profit = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    total_units = models.IntegerField(default=0)
    sold_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="invoices")
    receipt_generated = models.BooleanField(default=False)
    printer_name = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.invoice_number} ({self.total_amount})"

    @property
    def returned_amount(self):
        return sum((r.refund_amount for r in self.returns.all()), Decimal("0.00"))

    @property
    def returned_units(self):
        return sum(r.quantity_returned for r in self.returns.all())

    @property
    def net_amount(self):
        return max(Decimal("0.00"), self.total_amount - self.returned_amount)

    @property
    def return_status(self):
        ret = self.returned_units
        if ret <= 0:
            return ""
        if ret >= self.total_units and self.total_units > 0:
            return "Fully Returned"
        return "Partially Returned"


class Sale(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, blank=True, related_name="sales")
    receipt_id = models.CharField(max_length=32, blank=True, default="")
    item = models.ForeignKey(Item, on_delete=models.SET_NULL, null=True, blank=True, related_name="sales")
    item_name = models.CharField(max_length=100)
    gtin = models.CharField(max_length=32, blank=True, default="")
    batch = models.ForeignKey(Batch, on_delete=models.SET_NULL, null=True, blank=True, related_name="sales")
    batch_number = models.CharField(max_length=64, blank=True, default="")
    quantity = models.IntegerField()
    cost_price = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    selling_price = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    subtotal = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    discount_percent = models.DecimalField(default=0, max_digits=5, decimal_places=2)
    discount_amount = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    total_price = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    profit = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    sold_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="sales")
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-timestamp"]

    def save(self, *args, **kwargs):
        if self.subtotal == 0 and self.quantity and self.selling_price:
            self.subtotal = self.selling_price * self.quantity
        super().save(*args, **kwargs)

    @property
    def returned_quantity(self):
        return sum(r.quantity_returned for r in self.returns.all())

    @property
    def returnable_quantity(self):
        return max(0, self.quantity - self.returned_quantity)

    @property
    def effective_unit_price(self):
        if self.quantity > 0:
            return (self.total_price / Decimal(self.quantity)).quantize(Decimal("0.01"))
        return self.selling_price

    def __str__(self):
        return f"{self.item_name} x {self.quantity} ({self.total_price})"


class SaleReturn(models.Model):
    return_number = models.CharField(max_length=40, db_index=True)
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, blank=True, related_name="returns")
    sale = models.ForeignKey(Sale, on_delete=models.SET_NULL, null=True, blank=True, related_name="returns")
    item = models.ForeignKey(Item, on_delete=models.SET_NULL, null=True, blank=True, related_name="returns")
    item_name = models.CharField(max_length=100)
    batch = models.ForeignKey(Batch, on_delete=models.SET_NULL, null=True, blank=True, related_name="returns")
    batch_number = models.CharField(max_length=64, blank=True, default="")
    quantity_returned = models.IntegerField()
    unit_price = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    refund_amount = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    profit_reversed = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    reason = models.CharField(max_length=255, blank=True, default="")
    restocked = models.BooleanField(default=True)
    processed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="processed_returns")
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-timestamp"]

    def __str__(self):
        return f"{self.return_number} - {self.item_name} x {self.quantity_returned} ({self.refund_amount})"
