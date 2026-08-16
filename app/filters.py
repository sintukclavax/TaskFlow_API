import django_filters

from .models import Task


class TaskFilter(django_filters.FilterSet):
    status = django_filters.ChoiceFilter(choices=Task.STATUS_CHOICES)
    assignee = django_filters.NumberFilter(field_name="assignee_id")
    due_date_after = django_filters.IsoDateTimeFilter(field_name="due_date", lookup_expr="gte")
    due_date_before = django_filters.IsoDateTimeFilter(field_name="due_date", lookup_expr="lte")

    class Meta:
        model = Task
        fields = ["status", "assignee", "due_date_after", "due_date_before", "project"]
