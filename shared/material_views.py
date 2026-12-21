"""Bounded presentation of the default character view, independent of index versions."""
import re

# Keep the SQL projection small even for malformed manifests. Never truncate
# an unsafe link to a plausible URL. No application-side remote requests.
_CLOUD = "JSON_EXTRACT(metadata,'$.views[0].cloud_asset_id')"
CLOUD_FIELD = (
    f"CASE WHEN kind='character' AND JSON_TYPE({_CLOUD})='STRING' "
    f"AND OCTET_LENGTH(JSON_UNQUOTE({_CLOUD}))<=2048 THEN JSON_UNQUOTE({_CLOUD}) END AS cloud_view"
)
_PATH = "JSON_EXTRACT(metadata,'$.views[0].path')"
VIEW_FIELDS = (
    CLOUD_FIELD + ",CASE WHEN kind='character' AND JSON_TYPE(metadata->'$.views')='ARRAY' "
    "THEN JSON_LENGTH(metadata,'$.views') ELSE 0 END AS view_count,"
    f"CASE WHEN kind='character' AND JSON_TYPE({_PATH})='STRING' AND JSON_UNQUOTE({_PATH})<>'' "
    f"THEN JSON_CONTAINS(file_index,JSON_OBJECT('path',JSON_UNQUOTE({_PATH}))) ELSE 0 END AS local_view"
)
_PUBLIC_IMAGE = re.compile(
    r"https://i[0-9]+\.hdslb\.com/bfs/(?:[A-Za-z0-9_-]+/)+[A-Za-z0-9_-]+\.(?:png|jpe?g|webp)"
)


def cloud_preview(url):
    """Only public, unsigned static CDN images allowed by the browser policy."""
    if isinstance(url, str) and len(url) <= 2048 and _PUBLIC_IMAGE.fullmatch(url):
        return url
    return None


def preview_url(item_key, has_preview, cloud_view):
    if has_preview:
        return './api/library/items/' + item_key + '/preview'
    return cloud_preview(cloud_view)


def media_flags(view_count, local_view, cloud_view):
    local = bool(local_view)
    cloud = bool(view_count and cloud_preview(cloud_view))
    return dict(views_count=view_count, has_local_media=local,
                has_cloud_media=cloud, has_ready_media=local or cloud)


def descriptor_flags(descriptor):
    """Use the pinned package's own files and metadata, never the latest version."""
    views = (descriptor.get('metadata') or {}).get('views')
    if not isinstance(views, list) or not views or not isinstance(views[0], dict):
        return media_flags(0, False, None)
    path = views[0].get('path')
    local = isinstance(path, str) and path and any(
        entry.get('path') == path for entry in descriptor.get('file_index') or ())
    return media_flags(len(views), local, views[0].get('cloud_asset_id'))
