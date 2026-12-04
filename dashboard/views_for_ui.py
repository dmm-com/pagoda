from django.http import HttpRequest, HttpResponse

from airone.lib.http import http_get, render
from entity.models import Entity


@http_get
def index(request: HttpRequest) -> HttpResponse:
    readonly_ids = list(Entity.bulk_readonly_models().order_by("id").values_list("id", flat=True))
    return render(request, "frontend/index.html", {"bulk_readonly_entity_ids": readonly_ids})
