"""Recognized attachment labels. Verify bytes independently before use."""

# Keep persisted labels independent of the host's mime.types (notably TS,
# M2TS, 3GP and AMR). A label never substitutes for decoding before use.
MEDIA_SUFFIXES = {
    'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'jpe': 'image/jpeg', 'jfif': 'image/jpeg',
    'png': 'image/png', 'gif': 'image/gif', 'webp': 'image/webp', 'bmp': 'image/bmp',
    'tiff': 'image/tiff', 'tif': 'image/tiff', 'heic': 'image/heic', 'heif': 'image/heif',
    'avif': 'image/avif',
    'mov': 'video/quicktime', 'mkv': 'video/x-matroska', 'mp4': 'video/mp4', 'm4v': 'video/mp4',
    'avi': 'video/x-msvideo', 'flv': 'video/x-flv', 'wmv': 'video/x-ms-wmv', 'webm': 'video/webm',
    'ts': 'video/mp2t', 'mts': 'video/mp2t', 'm2ts': 'video/mp2t', '3gp': 'video/3gpp',
    '3gpp': 'video/3gpp', 'mpg': 'video/mpeg', 'mpeg': 'video/mpeg',
    'mp3': 'audio/mpeg', 'aac': 'audio/aac', 'm4a': 'audio/mp4', 'flac': 'audio/flac',
    'wav': 'audio/wav', 'ogg': 'audio/ogg', 'opus': 'audio/ogg', 'oga': 'audio/ogg',
    'wma': 'audio/x-ms-wma', 'aiff': 'audio/aiff', 'aif': 'audio/aiff', 'amr': 'audio/amr',
    'weba': 'audio/webm',
}
