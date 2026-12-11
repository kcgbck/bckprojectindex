"""Download the small, explicitly approved Release assets for an integrity check."""
import argparse
from pathlib import Path
import re
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from law_release_package import read_json, require


RELEASE_PATH = re.compile(r"/kcgbck/bckprojectindex/releases/download/[a-z0-9-]+/[a-z0-9.-]+")
REDIRECT_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}


class AssetRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        require(target.scheme == "https" and target.netloc in REDIRECT_HOSTS, "Untrusted Release redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_assets(registry, output):
    output.mkdir()
    opener = build_opener(AssetRedirect())
    for key, limit in (("zip_url", 64 * 1024 * 1024), ("sha256_url", 1024)):
        url = registry["assets"][key]
        target = urlsplit(url)
        require(target.scheme == "https" and target.netloc == "github.com" and not target.query
                and not target.fragment and RELEASE_PATH.fullmatch(target.path), "Invalid approved asset URL")
        with opener.open(url, timeout=25) as response:
            content = response.read(limit + 1)
        require(0 < len(content) <= limit, "Approved asset download has an invalid size")
        with (output / target.path.rsplit("/", 1)[1]).open("xb") as file:
            file.write(content)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, default=Path(__file__).with_name("config") / "law_attachment_releases.json")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        fetch_assets(read_json(args.registry), args.output)
    except OSError as exc:
        raise SystemExit(f"Cannot download approved Release asset ({type(exc).__name__}).") from None
