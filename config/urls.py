from django.conf import settings
from django.contrib import admin
from django.http import HttpResponse
from django.urls import include, path, re_path
from django.views.static import serve


def pwa_manifest(request):
    manifest_json = """{
  "name": "S_talk",
  "short_name": "S_talk",
  "start_url": "/",
  "display": "standalone",
  "background_color": "#f5f6f8",
  "theme_color": "#1e3a8a",
  "icons": [
    {
      "src": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 128 128'%3E%3Crect width='128' height='128' rx='28' fill='%231e3a8a'/%3E%3Ctext x='64' y='84' font-size='64' text-anchor='middle' fill='white' font-family='Arial'%3ES%3C/text%3E%3C/svg%3E",
      "sizes": "128x128",
      "type": "image/svg+xml"
    }
  ]
}"""
    return HttpResponse(manifest_json, content_type="application/manifest+json")


def service_worker(request):
    sw_js = """
const CACHE_NAME = 'stalk-pwa-v1';
self.addEventListener('install', event => {
  self.skipWaiting();
});
self.addEventListener('activate', event => {
  event.waitUntil(self.clients.claim());
});
self.addEventListener('fetch', event => {
  if (event.request.method !== 'GET') return;
});
"""
    return HttpResponse(sw_js, content_type="application/javascript")


urlpatterns = [
    path('admin/', admin.site.urls),
    path('manifest.json', pwa_manifest, name='pwa_manifest'),
    path('sw.js', service_worker, name='service_worker'),
    re_path(r'^media/(?P<path>.*)$', serve, {'document_root': settings.MEDIA_ROOT}),
    path('', include('chat.urls')),
]
