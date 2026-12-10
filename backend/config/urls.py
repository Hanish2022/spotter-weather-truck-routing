from django.http import FileResponse, Http404
from django.urls import path, re_path
from django.conf import settings
from api import views

def spa_index(_request):
    index = settings.FRONTEND_DIST / "index.html"
    if not index.exists():
        raise Http404("Frontend not built. Run: cd frontend && npm run build")
    return FileResponse(open(index, "rb"), content_type="text/html")

urlpatterns = [
    path("api/health", views.health),
    path("api/plan", views.plan),
    re_path(r"^(?!api/).*$", spa_index),
]
