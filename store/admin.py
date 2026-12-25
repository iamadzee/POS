from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DefaultUserAdmin
from store.models import User, Item, Batch, Invoice, Sale, SaleReturn


class CustomUserAdmin(DefaultUserAdmin):
    list_display = ('username', 'email', 'is_admin', 'is_staff', 'is_superuser')
    list_filter = ('is_admin', 'is_staff', 'is_superuser')
    fieldsets = DefaultUserAdmin.fieldsets + (
        ('Store Role', {'fields': ('is_admin',)}),
    )


class BatchInline(admin.TabularInline):
    model = Batch
    extra = 1
    fields = ('batch_number', 'quantity', 'initial_quantity', 'expiry_date', 'is_archived')


class ItemAdmin(admin.ModelAdmin):
    list_display = ('name', 'gtin', 'cost_price', 'selling_price', 'total_quantity_display', 'unexpired_quantity_display', 'profit_display', 'created_at', 'is_archived')
    list_filter = ('is_archived', 'created_at')
    search_fields = ('name', 'gtin', 'description')
    inlines = [BatchInline]

    @admin.display(description="Active Stock")
    def total_quantity_display(self, obj):
        return obj.total_quantity()

    @admin.display(description="Sellable (Unexpired)")
    def unexpired_quantity_display(self, obj):
        return obj.unexpired_quantity()

    @admin.display(description="Unit Profit")
    def profit_display(self, obj):
        return f"{obj.profit:.2f}"


class BatchAdmin(admin.ModelAdmin):
    list_display = ('id', 'batch_number', 'item', 'quantity', 'initial_quantity', 'expiry_date', 'created_at', 'cost_price_display', 'selling_price_display', 'profit_display', 'is_expired_display', 'is_archived')
    list_filter = ('is_archived', 'expiry_date', 'created_at', 'item')
    search_fields = ('batch_number', 'item__name', 'item__gtin')

    @admin.display(description="Cost Price")
    def cost_price_display(self, obj):
        return f"{obj.cost_price:.2f}"

    @admin.display(description="Selling Price")
    def selling_price_display(self, obj):
        return f"{obj.selling_price:.2f}"

    @admin.display(description="Unit Profit")
    def profit_display(self, obj):
        return f"{obj.profit:.2f}"

    @admin.display(description="Expired?", boolean=True)
    def is_expired_display(self, obj):
        return obj.is_expired


class SaleInline(admin.TabularInline):
    model = Sale
    extra = 0
    fields = ('item_name', 'batch_number', 'quantity', 'selling_price', 'discount_amount', 'total_price', 'profit')
    readonly_fields = ('item_name', 'batch_number', 'quantity', 'selling_price', 'discount_amount', 'total_price', 'profit')


class InvoiceAdmin(admin.ModelAdmin):
    list_display = ('invoice_number', 'receipt_id', 'customer_name', 'total_units', 'subtotal_amount', 'discount_amount', 'total_amount', 'receipt_generated', 'printer_name', 'sold_by', 'created_at')
    list_filter = ('receipt_generated', 'discount_type', 'created_at', 'sold_by')
    search_fields = ('invoice_number', 'receipt_id', 'customer_name', 'customer_phone')
    readonly_fields = ('created_at',)
    inlines = [SaleInline]


class SaleAdmin(admin.ModelAdmin):
    list_display = ('id', 'invoice', 'receipt_id', 'timestamp', 'item_name', 'gtin', 'batch_number', 'quantity', 'selling_price', 'discount_amount', 'total_price', 'profit', 'sold_by')
    list_filter = ('timestamp', 'sold_by', 'item')
    search_fields = ('item_name', 'gtin', 'batch_number', 'receipt_id')
    readonly_fields = ('timestamp',)


class SaleReturnAdmin(admin.ModelAdmin):
    list_display = ('return_number', 'invoice', 'item_name', 'batch_number', 'quantity_returned', 'refund_amount', 'restocked', 'reason', 'processed_by', 'timestamp')
    list_filter = ('restocked', 'timestamp', 'processed_by')
    search_fields = ('return_number', 'item_name', 'batch_number', 'reason')
    readonly_fields = ('timestamp',)


admin.site.register(User, CustomUserAdmin)
admin.site.register(Item, ItemAdmin)
admin.site.register(Batch, BatchAdmin)
admin.site.register(Invoice, InvoiceAdmin)
admin.site.register(Sale, SaleAdmin)
admin.site.register(SaleReturn, SaleReturnAdmin)
