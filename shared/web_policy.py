"""Shared browser policy for API responses and independently served pages."""


REFERENCE_IMAGE_SOURCES = ("https://*.hdslb.com",)


def content_security_policy(boss_origin):
    """Build policy with the caller's validated public object-store origin."""
    image_sources = " ".join(REFERENCE_IMAGE_SOURCES)
    return (
        f"default-src 'self'; connect-src 'self' {boss_origin}; script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' {boss_origin} {image_sources} data: blob:; "
        f"media-src 'self' {boss_origin} blob: data:; font-src 'self' data:; "
        "object-src 'none'; frame-ancestors 'none'"
    )
