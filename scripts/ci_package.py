"""Build reproducible CI distributions from committed inputs and the fresh Vite output."""
import hashlib
import json
import os
import posixpath
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from urllib.parse import unquote, urlsplit
import zipfile

from package_release import ALLOWED_FILES, ALLOWED_ROOTS, EXCLUDED, private_or_runtime

VERSION = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
if not __debug__ or not re.fullmatch(r"\d+\.\d+\.\d+", VERSION):
    raise RuntimeError("CI requires assertions and a numeric release version.")
STEM = f"photo-migration-checker-{VERSION}"
DIST = f"photo_migration_checker-{VERSION}"
WHEEL, SOURCE = DIST + "-py3-none-any.whl", STEM + "-source.zip"
RECEIPT = STEM + "-verification.json"
PREFIX = "photo-migration-checker/"


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def clean_checkout():
    assert output("git", "rev-parse", "HEAD") == os.environ["GITHUB_SHA"]
    assert not output("git", "status", "--porcelain")


def check_links(files):
    """Resolve documentation and repository blob links against the actual archive inputs."""
    for name, data in files.items():
        if not (name.endswith(".md") or name.startswith("docs/") and name.endswith(".html")):
            continue
        for href in re.findall(r"""(?:\]\(|(?:href|src)=["'])([^\s"')]+)""", data.decode()):
            link = urlsplit(href)
            if link.scheme or link.netloc:
                blob = re.fullmatch(r"/agammann/photo-migration-checker/blob/[^/]+/(.+)", link.path)
                if link.netloc != "github.com" or not blob:
                    continue
                target = unquote(blob[1])
            else:
                relative = posixpath.join(posixpath.dirname(name), unquote(link.path))
                target = posixpath.normpath(relative) if link.path else name
            assert target in files
            if link.fragment:
                text = files[target].decode()
                lines = re.fullmatch(r"L(\d+)-L(\d+)", link.fragment)
                if lines:
                    assert 1 <= int(lines[1]) <= int(lines[2]) <= len(text.splitlines())
                else:
                    headings = re.findall(r"^#+ (.+)$", text, re.M)
                    assert link.fragment in {h.strip().lower().replace(" ", "-") for h in headings}


def inputs():
    # Account for the full tracked tree. Historical live evidence and capture
    # directories are separate from the static documentation and examples.
    tracked = set(output("git", "ls-files", "-z").split("\0")) - {""}
    names = {p for p in tracked if not p.startswith(("docs/test-evidence/", "docs/screenshots/real-immich/"))}
    required = {".gitattributes", "docs/RELEASE.md", "docs/TESTING.md", "docs/try-it.html",
                "docs/sample-report.html", "docs/sample-report.json", "frontend/package.json",
                "frontend/pnpm-lock.yaml", "pmc/__init__.py"}
    assert ALLOWED_FILES | required <= names
    for name in names - ALLOWED_FILES - required:
        parts = Path(name).parts
        assert parts[0] in ALLOWED_ROOTS and not EXCLUDED.intersection(parts)
        assert not any(part.endswith(".egg-info") for part in parts)
        assert re.fullmatch(
            r"docs/(?:[\w-]+\.md|(?:design|screenshots)/[\w-]+\.png)|"
            r"\.github/(?:workflows/)?[\w-]+\.yml|pmc/\w+\.py|scripts/[\w-]+\.(?:py|ps1|mjs)|"
            r"tests/(?:fixtures/)?\w+\.py|tests/fixtures/expected\.json|(?:frontend/public|pmc/web)/(?:INTER-LICENSE|THIRD-PARTY-NOTICES)\.txt|"
            r"frontend/(?:src/[\w.-]+\.(?:tsx?|css)|index\.html|vite\.config\.ts|tsconfig\.json|pnpm-workspace\.yaml)", name)
    for notice, marker in (("INTER-LICENSE.txt", b"SIL OPEN FONT LICENSE"),
                           ("THIRD-PARTY-NOTICES.txt", b"Copyright (c) Meta Platforms")):
        public, bundled = "frontend/public/" + notice, "pmc/web/" + notice
        assert {public, bundled} <= tracked and marker in Path(public).read_bytes()
        assert Path(public).read_bytes() == Path(bundled).read_bytes()
    assert b"MIT License" in Path("LICENSE").read_bytes()
    web = Path("pmc/web")
    assets = {p.as_posix() for p in web.rglob("*") if p.is_file() or p.is_symlink()}
    generated = assets - names
    # Reject even valid-looking extra assets that the bundle never references.
    index = (web / "index.html").read_text()
    js, = re.findall(r'src="/(assets/index-[\w-]+\.js)"', index)
    css, = re.findall(r'href="/(assets/index-[\w-]+\.css)"', index)
    fonts = re.findall(r"url\(/(assets/inter-[\w-]+\.woff2)\)", (web / css).read_text())
    assert fonts and generated == {(web / p).as_posix() for p in ("index.html", js, css, *fonts)}
    assert all(not private_or_runtime(Path(p)) and Path(p).resolve() == Path(p).absolute()
               for p in names | generated)
    return {p: Path(p).read_bytes() for p in sorted(names | generated)}


def verify(path, expected, metadata=()):
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        assert sorted(archive.namelist()) == sorted([*expected, *metadata])
        for name, data in expected.items():
            assert archive.read(name) == data


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(private):
    clean_checkout()
    files = inputs()
    check_links(files)
    assert json.loads(files["frontend/package.json"])["version"] == VERSION
    epoch = output("git", "show", "-s", "--format=%ct", "HEAD")
    source = {PREFIX + p: data for p, data in files.items()}
    with zipfile.ZipFile(private / SOURCE, "x", zipfile.ZIP_DEFLATED) as archive:
        for name, data in source.items():
            archive.writestr(zipfile.ZipInfo(name), data, zipfile.ZIP_DEFLATED)
    verify(private / SOURCE, source)
    with zipfile.ZipFile(private / SOURCE) as archive:
        archive.extractall(private)
    # Build the exact wheel from the distributed source in isolation.
    env = dict(os.environ, SOURCE_DATE_EPOCH=epoch)
    env.pop("PYTHONPATH", None)
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", private, private / PREFIX],
                   env=env, cwd=private, check=True)
    app = {p: data for p, data in files.items() if p.startswith("pmc/")}
    info = DIST + ".dist-info/"
    verify(private / WHEEL, {**app, info + "licenses/LICENSE": files["LICENSE"]},
           [info + p for p in ("METADATA", "RECORD", "WHEEL", "entry_points.txt", "top_level.txt")])

    python = private / "venv/bin/python"
    subprocess.run([sys.executable, "-m", "venv", private / "venv"], check=True)
    cwd = private / "app"
    cwd.mkdir()

    def installed(*args):
        return subprocess.check_output([python, "-I", *args], cwd=cwd, env=env, text=True).strip()

    installed("-m", "pip", "install", "-c", Path("requirements.txt").resolve(), private / WHEEL)
    installed("-m", "pip", "check")
    installed("-m", "pmc", "--help")
    package = Path(installed("-c", """
import pmc, sys, importlib.metadata as md
assert pmc.__version__ == md.version('photo-migration-checker') == sys.argv[1]
print(pmc.__file__)
""", VERSION)).resolve()
    assert package.is_relative_to(private / "venv") and "site-packages" in package.parts
    assert all((package.parents[1] / p).read_bytes() == data for p, data in app.items())
    hashes = {p: digest(private / p) for p in (WHEEL, SOURCE)}
    (private / "hashes.json").write_text(json.dumps(hashes))
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        print(f"version={VERSION}", file=stream)


def stage(private, receipt):
    clean_checkout()
    hashes = {p: digest(private / p) for p in (WHEEL, SOURCE)}
    assert hashes == json.loads((private / "hashes.json").read_bytes())
    receipt.update(version=VERSION, commit=os.environ["GITHUB_SHA"], sha256=hashes,
                   scope="CI validation only. Synthetic fixtures on disposable Immich 3.3.3.",
                   package="Archive integrity, licenses, source, wheel and installed application bytes verified.")
    public = private.parent / "pmc-public"
    public.mkdir()
    for name in hashes:
        (private / name).rename(public / name)
    (public / RECEIPT).write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    for name in (*hashes, RECEIPT):
        value = digest(public / name)
        assert name == RECEIPT or value == hashes[name]
        (public / (name + ".sha256")).write_text(f"{value}  {name}\n")
    subprocess.run(["sha256sum", "--check", *(p + ".sha256" for p in (*hashes, RECEIPT))],
                   cwd=public, check=True)
