"""Publish an immutable public frontend directory before switching Nginx to it."""
import argparse
from pathlib import Path
import shutil
from shared.storage_budget import require_data_path

ASSETS=('auth-notice.js','index.html','studio.css','studio.js','backend.js','interactions.js','agent-settings.js','login.html','login.css','login.js',
        'credits.js','library.html','library.css','library.js','library-exports.css','library-exports.js',
        'vendor/markdown-it.min.js','vendor/markdown-it.LICENSE')


def publish(output):
    source=Path(__file__).resolve().parents[1]/'frontend'
    output=output.resolve()
    require_data_path(output)
    output.mkdir(parents=True,exist_ok=False,mode=0o755)
    output.chmod(0o755)
    for asset in ASSETS:
        target=output/asset
        target.parent.mkdir(parents=True,exist_ok=True,mode=0o755)
        target.parent.chmod(0o755)
        shutil.copyfile(source/asset,target)
        target.chmod(0o644)
    print(f'Published {len(ASSETS)} frontend assets to {output}; set XIAOBAI_INGRESS_FRONTEND_ROOT and render/reload Nginx')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    publish(parser.parse_args().output)
