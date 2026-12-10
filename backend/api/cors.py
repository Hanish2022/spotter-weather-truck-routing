"""Minimal CORS for the split deploy (Vercel/Netlify frontend -> Render API).
Origins come from CORS_ALLOWED_ORIGINS (comma-separated); default '*' is fine
for this public, unauthenticated assessment API."""
import os

ALLOWED = os.environ.get("CORS_ALLOWED_ORIGINS", "*")

class CorsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method == "OPTIONS":
            from django.http import HttpResponse
            response = HttpResponse(status=204)
        else:
            response = self.get_response(request)
        origin = request.headers.get("Origin", "")
        allow = "*" if ALLOWED == "*" else (origin if origin in ALLOWED.split(",") else "")
        if allow:
            response["Access-Control-Allow-Origin"] = allow
            response["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            response["Access-Control-Allow-Headers"] = "Content-Type"
        return response
