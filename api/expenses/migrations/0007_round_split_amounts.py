from decimal import Decimal

from django.db import migrations


def round_split_amounts(apps, schema_editor):
    """SQLite kept extra digits on older shares (533.3333...), so they could never be paid off exactly."""
    ExpenseSplit = apps.get_model("expenses", "ExpenseSplit")
    for split in ExpenseSplit.objects.filter(amount__isnull=False).only("amount").iterator():
        ExpenseSplit.objects.filter(pk=split.pk).update(amount=split.amount.quantize(Decimal("0.01")))


class Migration(migrations.Migration):

    dependencies = [
        ("expenses", "0006_expense_settlements"),
    ]

    operations = [
        migrations.RunPython(round_split_amounts, migrations.RunPython.noop),
    ]
