from decimal import Decimal

from django.db import transaction

from api.activities.models import Activity
from api.core.utils import DotsValidationError
from api.expenses.models import ExpenseSplit, Settlement
from api.groups.utils import lock_active_group

from api.activities.services import notification_service


def create_expense_activity(expense, member_amount_map, triggered_by, is_update=False):
    activity_list = []

    for gm_id, amount in member_amount_map.items():
        gm = expense.group.members.get(id=gm_id)

        if is_update:
            title = "Expense Updated"
            content = f"Expense updated by {triggered_by.fullname if triggered_by != gm.user else 'you'} in the group '{expense.group.name}', '{expense.title}'. Your share has changed to ${amount}."
            activity_type = Activity.Types.EXPENSE_UPDATE
        else:
            title = "New Expense Added"
            content = f"New expense added by {triggered_by.fullname if triggered_by != gm.user else 'you'} in the group '{expense.group.name}', '{expense.title}'. Your share is ${amount}."
            activity_type = Activity.Types.EXPENSE_CREATE

        activity_list.append(Activity(sender=triggered_by, receiver=gm.user, type=activity_type, title=title, content=content, target=expense))

    # Activity.objects.bulk_create(activity_list)
    notification_service.bulk_create(activity_list, create_activity=True)


def split_equally(amount, count):
    """Return `count` shares that add up to exactly `amount`; the first share absorbs the rounding difference."""
    share = (amount / count).quantize(Decimal("0.01"))
    return [share + (amount - share * count)] + [share] * (count - 1)


def create_settlement_activity(split, amount, triggered_by):
    expense = split.expense
    receivers = {s.participant.user for s in expense.expense_splits.filter(is_included=True).select_related("participant__user")}
    receivers.add(expense.paid_by.user)
    receivers.discard(triggered_by)

    payment = f"{amount} of {split.amount} {expense.group.currency.code}"
    activities = []
    for receiver in receivers:
        on_behalf = ""
        if split.participant.user != triggered_by:
            on_behalf = f" on behalf of {'you' if receiver == split.participant.user else split.participant.user.fullname}"
        content = f"{triggered_by.fullname} settled {payment}{on_behalf} for '{expense.title}' in the group '{expense.group.name}'."
        activities.append(Activity(sender=triggered_by, receiver=receiver, type=Activity.Types.EXPENSE_SETTLE, title="Expense Settled", content=content, target=expense))

    created = Activity.objects.bulk_create(activities)
    # Push only after the payment is committed, so a slow push never holds the group lock.
    transaction.on_commit(lambda: notification_service.bulk_create(created, create_activity=False))


@transaction.atomic
def settle_split(expense, user, amount, participant_id=None):
    """Record a payment towards a share: the user's own, or anyone's when the user created the group."""
    lock_active_group(expense.group_id)

    splits = ExpenseSplit.objects.filter(expense=expense).select_related("expense__group__currency", "expense__paid_by__user", "participant__user")
    split = splits.filter(participant_id=participant_id).first() if participant_id else splits.filter(participant__user=user).first()

    if split is None or not split.is_included:
        raise DotsValidationError({"error": "This member does not have a share in this expense."})
    if split.participant.user_id != user.id and split.expense.group.created_by_id != user.id:
        raise DotsValidationError({"error": "Only the group creator can settle another member's share."})
    if split.participant_id == split.expense.paid_by_id:
        raise DotsValidationError({"error": "The member who paid does not owe anything on this expense."})
    if split.is_settled:
        raise DotsValidationError({"error": "This share is already fully settled."})
    if amount > split.remaining_amount:
        raise DotsValidationError({"error": f"Amount cannot be more than the remaining {split.remaining_amount}."})

    settlement = Settlement.objects.create(split=split, amount=amount, settled_by=user)
    split.settled_amount += amount
    split.save(update_fields=["settled_amount", "updated_at"])
    create_settlement_activity(split, amount, user)
    return settlement
