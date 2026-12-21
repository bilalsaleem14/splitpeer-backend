from django.db import transaction

from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from django_filters.rest_framework import DjangoFilterBackend

from api.core.filters import ExpenseFilter
from api.core.mixin import DotsModelViewSet
from api.core.permissions import IsApprovedGroupMember, IsOwner

from api.core.utils import DotsValidationError

from api.expenses.models import Expense, Settlement

from api.expenses.serializers import ExpenseSerializer, ExpenseCreateSerializer, ExpenseUpdateSerializer, SettleExpenseSerializer
from api.expenses.utils import settle_split
from api.groups.utils import filter_by_approved_group_member, lock_active_group


class ExpenseViewSet(DotsModelViewSet):
    serializer_class = ExpenseSerializer
    serializer_create_class = ExpenseCreateSerializer
    queryset = Expense.objects.all().select_related("group", "paid_by__user", "category", "created_by").prefetch_related("expense_splits__participant__user", "expense_splits__settlements__settled_by").order_by("-created_at")
    permission_classes = [IsAuthenticated, IsOwner, IsApprovedGroupMember]
    filter_backends = [DjangoFilterBackend]
    filterset_class = ExpenseFilter
    action_serializers = {
        "partial_update": ExpenseUpdateSerializer,
        "settle": SettleExpenseSerializer,
    }
    
    def get_queryset(self):
        return filter_by_approved_group_member(super().get_queryset(), self.request, self.action)
    
    def get_serializer_create_class(self):
        if self.action in self.action_serializers:
            return self.action_serializers[self.action]
        return super().get_serializer_create_class()
    
    def get_serializer_class(self):
        return self.serializer_class

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        # Permissions first, then lock; the parent re-reads the expense once the group is locked.
        expense = self.get_object()
        lock_active_group(expense.group_id)
        if Settlement.objects.filter(split__expense=expense).exists():
            raise DotsValidationError({"error": "This expense can no longer be edited because a member has already settled an amount on it."})
        return super().update(request, *args, **kwargs)

    @transaction.atomic
    def perform_destroy(self, instance):
        lock_active_group(instance.group_id)
        super().perform_destroy(instance)

    @action(detail=True, methods=["POST"], url_path="settle", permission_classes=[IsAuthenticated, IsApprovedGroupMember])
    def settle(self, request, pk=None):
        expense = self.get_object()
        serializer = self.get_serializer_create(data=request.data)
        serializer.is_valid(raise_exception=True)
        settle_split(expense, request.user, serializer.validated_data["amount"], serializer.validated_data.get("participant"))
        return Response({"data": self.get_serializer(self.get_object()).data}, status=status.HTTP_200_OK)
