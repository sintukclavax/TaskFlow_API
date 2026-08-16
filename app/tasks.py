import logging

from celery import shared_task
from django.utils import timezone

from .models import Notification, Task

logger = logging.getLogger('app.notifications')


@shared_task
def notify_reassignment(task_id, old_assignee_id, new_assignee_id):
    try:
        task = Task.objects.select_related('project').get(id=task_id)
    except Task.DoesNotExist:
        return

    if not new_assignee_id or new_assignee_id == old_assignee_id:
        return

    notification = Notification.objects.create(
        user_id=new_assignee_id,
        task=task,
        notification_type='reassigned',
        message=f'You have been assigned to task "{task.title}".',
    )
    logger.info(
        "Notification #%s: reassigned task %s to user %s",
        notification.id, task.id, new_assignee_id,
    )


@shared_task
def check_overdue_tasks():
    """Runs periodically (Celery beat) - never called synchronously from a request."""
    now = timezone.now()
    overdue_tasks = Task.objects.filter(
        due_date__lt=now,
    ).exclude(status='done').exclude(
        notifications__notification_type='overdue',
    ).select_related('assignee')

    created = 0
    for task in overdue_tasks:
        if not task.assignee_id:
            continue
        notification = Notification.objects.create(
            user_id=task.assignee_id,
            task=task,
            notification_type='overdue',
            message=f'Task "{task.title}" is past its due date ({task.due_date}).',
        )
        logger.info(
            "Notification #%s: task %s is overdue for user %s",
            notification.id, task.id, task.assignee_id,
        )
        created += 1
    return created
