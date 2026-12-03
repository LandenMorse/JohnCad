from .models import Job
from .services import jobs_visible_to


def review_waiting(request):
    """How many jobs wait for this teacher's review, for the nav bar."""
    user = getattr(request, 'user', None)
    if not (user and user.is_authenticated and user.is_staff):
        return {}
    return {'review_waiting': jobs_visible_to(user).filter(status=Job.Status.PENDING).count()}
