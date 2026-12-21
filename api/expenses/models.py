from decimal import Decimal

from django.db import models
from django.core.validators import MinValueValidator, MaxValueValidator
from django.contrib.auth import get_user_model

from api.core.models import BaseModel, CharFieldSizes
from api.groups.models import Group, GroupMember
from api.categories.models import Category


User = get_user_model()


class Expense(BaseModel):

    class SplitType(models.TextChoices):
        EQUAL = "equal", "equal" 
        PERCENTAGE = "percentage", "percentage"
        ITEMIZED = "itemized", "itemized"

    client_id = models.CharField(max_length=100, unique=True, null=True, blank=True) 
    group = models.ForeignKey(Group, related_name="group_expenses", on_delete=models.CASCADE)
    title = models.CharField(max_length=CharFieldSizes.SMALL)
    amount = models.DecimalField(max_digits=9, decimal_places=2, validators=[MinValueValidator(Decimal("0.50"))])
    paid_by = models.ForeignKey(GroupMember, related_name="expenses_paid_by", on_delete=models.CASCADE)
    category = models.ForeignKey(Category, related_name="expense_category", on_delete=models.SET_NULL, null=True, blank=True)
    notes = models.TextField(null=True, blank=True)
    split_type = models.CharField(max_length=CharFieldSizes.SMALL, choices=SplitType)
    created_by = models.ForeignKey(User, related_name="expenses_created_by", on_delete=models.CASCADE)
    amount_usd = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    exchange_rate = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    currency = models.CharField(max_length=3, null=True, blank=True)
    
    def __str__(self):
        return f"{self.title} - {self.amount} ({self.group.name})"

    @property
    def has_payments(self):
        return any(split.settled_amount > 0 for split in self.expense_splits.all())

    @property
    def is_settled(self):
        return all(split.is_settled for split in self.expense_splits.all())


class ExpenseSplitQuerySet(models.QuerySet):

    def outstanding(self):
        """Shares that still owe money. The payer never owes anything on their own expense."""
        return self.filter(is_included=True, amount__gt=models.F("settled_amount")).exclude(participant_id=models.F("expense__paid_by_id"))


class ExpenseSplit(BaseModel):
    expense = models.ForeignKey(Expense, related_name="expense_splits", on_delete=models.CASCADE)
    participant = models.ForeignKey(GroupMember, related_name="expense_splits_member", on_delete=models.CASCADE)
    amount = models.DecimalField(max_digits=9, decimal_places=2, validators=[MinValueValidator(Decimal("0.50"))], null=True, blank=True)
    percentage = models.DecimalField(max_digits=5, decimal_places=2, validators=[MinValueValidator(Decimal("0.10")), MaxValueValidator(Decimal("100.00"))], null=True, blank=True)
    is_included = models.BooleanField(default=True)
    settled_amount = models.DecimalField(max_digits=9, decimal_places=2, default=Decimal("0.00"))

    objects = ExpenseSplitQuerySet.as_manager()

    class Meta:
        unique_together = ("expense", "participant")
    
    def __str__(self):
        return f"{self.expense.title} - {self.participant.user.get_full_name()} ({self.get_display_value()})"
    
    @property
    def remaining_amount(self):
        if not self.is_included or self.amount is None or self.participant_id == self.expense.paid_by_id:
            return Decimal("0.00")
        return max(self.amount - self.settled_amount, Decimal("0.00"))

    @property
    def is_settled(self):
        return self.remaining_amount == 0

    def get_display_value(self):
        if self.expense.split_type == Expense.SplitType.PERCENTAGE and self.percentage:
            return f"{self.percentage}%"
        elif self.amount:
            return f"${self.amount}"
        return "N/A"


class Settlement(BaseModel):
    """A single payment towards a participant's share, in the group's currency."""
    split = models.ForeignKey(ExpenseSplit, related_name="settlements", on_delete=models.CASCADE)
    amount = models.DecimalField(max_digits=9, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))])
    settled_by = models.ForeignKey(User, related_name="recorded_settlements", on_delete=models.SET_NULL, null=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.amount} for {self.split_id}"


class ExpenseItem(BaseModel):
    expense = models.ForeignKey(Expense, related_name="items", on_delete=models.CASCADE)
    title = models.CharField(max_length=CharFieldSizes.SMALL)
    amount = models.DecimalField(max_digits=9, decimal_places=2, validators=[MinValueValidator(Decimal("0.50"))])
    assignee = models.ForeignKey(GroupMember, related_name="expense_items", on_delete=models.CASCADE)

    def __str__(self):
        return f"{self.title} - {self.assignee.user.get_full_name()} (${self.amount})"
