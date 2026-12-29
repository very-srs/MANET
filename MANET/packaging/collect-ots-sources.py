#!/usr/bin/env python3
"""Collect the source code for the software in an OTS bundle into one archive.

The bundle's container images and Debian packages contain programs under the
GPL, LGPL and MPL. This reads the package lists out of the bundle itself, then
downloads:

- the Debian source package of every Debian package, from snapshot.debian.org
- the Alpine recipe, patches and upstream archives of every Alpine package
  under a copyleft license
- the upstream source of the copyleft Python packages, and of the programs the
  images build or install outside a package manager

Every file with a published checksum is verified. MANET's own patches and
build files for the bundle are included too. Needs docker, git and curl.
"""

import argparse
import concurrent.futures
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
OTS = ROOT / "MANET/share/manet/ots"
APORTS = "https://github.com/alpinelinux/aports.git"
DISTFILES = "https://distfiles.alpinelinux.org/distfiles/v{release}/{name}"
COPYLEFT = re.compile(r"GPL|MPL|General Public|Mozilla", re.I)
# Upstream sources the images use outside a package manager. {VAR} comes from
# the image's own environment, sha names the variable with its checksum.
IMAGE_SOURCES = {
    "manet-ots": [
        ("https://www.python.org/ftp/python/{PYTHON_VERSION}/Python-{PYTHON_VERSION}.tar.xz", "PYTHON_SHA256"),
        ("https://github.com/libgeos/geos/archive/refs/tags/{geos}.tar.gz", None)],
    "manet-ots-postgis": [
        ("https://github.com/postgis/postgis/archive/{POSTGIS_VERSION}.tar.gz", "POSTGIS_SHA256"),
        ("https://ftp.postgresql.org/pub/source/v{PG_VERSION}/postgresql-{PG_VERSION}.tar.bz2", "PG_SHA256"),
        ("https://github.com/tianon/gosu/archive/refs/tags/{GOSU_VERSION}.tar.gz", None)],
    "manet-ots-rabbitmq": [
        ("https://github.com/rabbitmq/rabbitmq-server/releases/download/v{RABBITMQ_VERSION}/"
         "rabbitmq-server-{RABBITMQ_VERSION}.tar.xz", None)],
    "manet-ots-proxy": [
        ("https://nginx.org/download/nginx-{NGINX_VERSION}.tar.gz", None),
        ("https://github.com/brian7704/OpenTAKServer-UI/archive/refs/tags/v{ui}.tar.gz", None)],
}


def file_digest(path, algorithm="sha256"):
    value = hashlib.new(algorithm)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def fetch(url, target, checksum=None, algorithm="sha256"):
    """Download a file and check it. checksum is None when none is published."""
    if not target.exists():
        partial = target.with_name(target.name + ".partial")
        for attempt in range(4):
            result = subprocess.run(["curl", "--fail", "--silent", "--show-error", "--location",
                                     "--proto", "=https", "--proto-redir", "=https", "--connect-timeout", "20",
                                     "--max-time", "900", "--header", "User-Agent: manet-release",
                                     "--output", str(partial), url], capture_output=True, text=True)
            if result.returncode == 0:
                break
            time.sleep(5 * (attempt + 1))
        else:
            raise ValueError(f"Could not download {url}: {result.stderr.strip()}")
        partial.replace(target)
    if checksum and file_digest(target, algorithm) != checksum:
        target.unlink()
        raise ValueError(f"{url} does not match its checksum")


def fetch_json(url, scratch):
    target = scratch / hashlib.sha256(url.encode()).hexdigest()
    fetch(url, target)
    return json.loads(target.read_text())


def paragraphs(text, pattern):
    for block in text.split("\n\n"):
        fields = dict(re.findall(pattern, block, re.M))
        if fields:
            yield fields


def debian_sources(text):
    """The (source, version) pairs behind a dpkg status or Packages file."""
    found = set()
    for fields in paragraphs(text, r"^([A-Za-z-]+): (.*)$"):
        if "Package" in fields and "installed" in fields.get("Status", "installed"):
            match = re.fullmatch(r"(\S+)(?: \((.*)\))?", fields.get("Source", fields["Package"]))
            found.add((match[1], match[2] or re.sub(r"\+b\d+$", "", fields["Version"])))
    return found


def read_images(archive, scratch):
    """Package lists and settings of each image in a docker save archive."""
    with tarfile.open(archive, "r:gz") as stream:
        stream.extractall(scratch, filter="data")
    for entry in json.loads((scratch / "manifest.json").read_text()):
        name = entry["RepoTags"][0].split(":")[0]
        config = json.loads((scratch / entry["Config"]).read_text())
        image = {"name": name, "tag": entry["RepoTags"][0], "python": [], "wheel_libs": set(),
                 "env": dict(e.split("=", 1) for e in config["config"].get("Env", []))}
        for layer in entry["Layers"]:
            with tarfile.open(scratch / layer) as stream:
                for member in stream:
                    path = member.name.removeprefix("./")
                    if re.search(r"\.libs/[^/]+$", path):
                        image["wheel_libs"].add(path.split("site-packages/")[-1])
                    if not member.isfile():
                        continue
                    if path in ("lib/apk/db/installed", "usr/lib/apk/db/installed"):
                        image["apk"] = stream.extractfile(member).read().decode()
                    elif path == "etc/alpine-release":
                        image["alpine"] = ".".join(stream.extractfile(member).read().decode().split(".")[:2])
                    elif path == "var/lib/dpkg/status":
                        image["dpkg"] = stream.extractfile(member).read().decode()
                    elif re.search(r"/libSFCGAL\.so\.[0-9.]+$", path):
                        # CGAL is a set of headers under the GPL. No package
                        # list names it, but this library is built from it.
                        image["cgal"] = re.search(rb"SFCGAL [0-9.]+, CGAL ([0-9.]+),",
                                                  stream.extractfile(member).read())[1].decode()
                    elif path.endswith(".dist-info/METADATA"):
                        head = stream.extractfile(member).read().decode(errors="replace").split("\n\n")[0]
                        image["python"].append({key: "; ".join(re.findall(rf"^{key}: (.*)$", head, re.M))
                                                for key in ("Name", "Version", "License", "License-Expression",
                                                            "Classifier")})
        yield image


def alpine_origins(image):
    """Copyleft Alpine recipes as (origin, version, aports commit, release)."""
    for fields in paragraphs(image.get("apk", ""), r"^([A-Za-z]):(.*)$"):
        if fields.get("c") and fields.get("o") and COPYLEFT.search(fields.get("L", "")):
            yield fields["o"], fields["V"], fields["c"], image["alpine"]
            if fields["o"] == "sfcgal":
                yield "cgal", image["cgal"], fields["c"], image["alpine"]


def collect_alpine(items, output, scratch):
    """Export each recipe at the commit it was built from, then its archives."""
    aports = scratch / "aports"
    subprocess.run(["git", "init", "-q", "--bare", str(aports)], check=True)
    subprocess.run(["git", "-C", str(aports), "remote", "add", "origin", APORTS], check=True)
    subprocess.run(["git", "-C", str(aports), "config", "remote.origin.promisor", "true"], check=True)
    subprocess.run(["git", "-C", str(aports), "config", "remote.origin.partialclonefilter", "blob:none"], check=True)
    commits = sorted({commit for _, _, commit, _ in items})
    subprocess.run(["git", "-C", str(aports), "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", *commits],
                   check=True)
    downloads = []
    for origin, version, commit, release in sorted(items):
        folder = output / "alpine" / f"{origin}-{version}"
        folder.mkdir(parents=True, exist_ok=True)
        for repository in ("main", "community"):
            listed = subprocess.run(["git", "-C", str(aports), "ls-tree", "--name-only", commit,
                                     f"{repository}/{origin}/"], check=True, capture_output=True, text=True).stdout
            if listed:
                break
        else:
            raise ValueError(f"aports has no {origin} at {commit}")
        export = subprocess.run(["git", "-C", str(aports), "archive", commit, f"{repository}/{origin}"],
                                check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "--strip-components=2", "-C", str(folder)], input=export, check=True)
        # An APKBUILD is a shell script, so its source list is read in a
        # container without a network.
        listing = subprocess.run(
            ["docker", "run", "--rm", "--network", "none", "-e", "CARCH=aarch64", "-e", "CBUILD=x", "-e", "CHOST=x",
             "-e", "CTARGET=x", "-v", f"{folder}:/recipe:ro", "-w", "/recipe", "alpine:latest", "sh", "-c",
             '. ./APKBUILD >/dev/null 2>&1; echo "$source"; echo ==; echo "$sha512sums"'],
            check=True, capture_output=True, text=True).stdout
        sources, sums = listing.split("==\n", 1)
        sums = {name: value for value, name in re.findall(r"^([0-9a-f]{128})\s+(\S+)$", sums, re.M)}
        for source in sources.split():
            if "://" not in source:
                continue
            name = source.split("::")[0] if "::" in source else source.rsplit("/", 1)[-1]
            if name not in sums:
                raise ValueError(f"{origin} has no checksum for {name}")
            if origin == "cgal" and version not in name:
                raise ValueError(f"SFCGAL was built with CGAL {version}, not {name}")
            downloads.append((DISTFILES.format(release=release, name=name), folder / name, sums[name], "sha512"))
    return downloads


def main():
    parser = argparse.ArgumentParser(description="Collect the source code for the software in an OTS bundle")
    parser.add_argument("bundle", type=Path, help="folder made by build-bundle.sh")
    parser.add_argument("work", type=Path, help="folder for the downloads; a rerun continues there")
    parser.add_argument("output", type=Path, help="source archive to write, ending in .tar")
    args = parser.parse_args()
    version = (args.bundle / "VERSION").read_text().split(":")[0].strip()
    ui = re.search(r"OpenTAKServer-UI-v([0-9.]+)\.zip", (OTS / "Dockerfile").read_text())[1]
    args.work = args.work.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    listing = [f"Source code for the software in the MANET OpenTAKServer bundle {version}\n"]
    with tempfile.TemporaryDirectory(prefix="manet-ots-sources-", dir=args.work.parent) as name:
        scratch = Path(name)
        (scratch / "images").mkdir()
        (scratch / "json").mkdir()
        images = list(read_images(args.bundle / "images.tar.gz", scratch / "images"))
        debian = debian_sources((args.bundle / "debs/Packages").read_text())
        alpine, downloads = set(), []
        for image in images:
            debian |= debian_sources(image.get("dpkg", ""))
            alpine |= set(alpine_origins(image))
            values = dict(image["env"], ui=ui, geos="")
            for library in image["wheel_libs"]:
                match = re.match(r"shapely\.libs/libgeos-[0-9a-f]+\.so\.([0-9.]+)", library)
                if match:
                    values["geos"] = match[1]
            folder = args.work / "upstream"
            folder.mkdir(exist_ok=True)
            for template, checksum in IMAGE_SOURCES[image["name"]]:
                url = template.format(**values)
                stem = "-".join(url.split("/")[4:5]) if "/archive/" in url else ""
                target = folder / "-".join(filter(None, (stem, url.rsplit("/", 1)[-1])))
                downloads.append((url, target, values[checksum] if checksum else None, "sha256"))
            for package in image["python"]:
                if not COPYLEFT.search(" ".join((package["License"], package["License-Expression"],
                                                 package["Classifier"]))):
                    continue
                record = fetch_json(f"https://pypi.org/pypi/{package['Name']}/{package['Version']}/json",
                                    scratch / "json")
                files = [f for f in record["urls"] if f["packagetype"] == "sdist"] or \
                        [f for f in record["urls"] if f["filename"].endswith("-none-any.whl")]
                if not files:
                    raise ValueError(f"PyPI has no source for {package['Name']} {package['Version']}")
                (args.work / "python").mkdir(exist_ok=True)
                downloads.append((files[0]["url"], args.work / "python" / files[0]["filename"],
                                  files[0]["digests"]["sha256"], "sha256"))
        print(f"{len(debian)} Debian, {len(alpine)} Alpine source packages, {len(downloads)} other files", flush=True)
        for source, release in sorted(debian):
            record = fetch_json(f"https://snapshot.debian.org/mr/package/{source}/{release}/srcfiles?fileinfo=1",
                                scratch / "json")
            folder = args.work / "debian" / f"{source}_{release.replace(':', '%3a')}"
            folder.mkdir(parents=True, exist_ok=True)
            for item in record["result"]:
                filename = record["fileinfo"][item["hash"]][0]["name"]
                downloads.append((f"https://snapshot.debian.org/file/{item['hash']}", folder / filename,
                                  item["hash"], "sha1"))
        downloads += collect_alpine(alpine, args.work, scratch)
        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            for task in [pool.submit(fetch, *entry) for entry in downloads]:
                task.result()
    build = args.work / "manet-build"
    shutil.rmtree(build, ignore_errors=True)
    shutil.copytree(OTS, build, ignore=shutil.ignore_patterns("__pycache__"))
    for path in sorted(p for p in args.work.rglob("*") if p.is_file() and p != args.work / "SOURCES.txt"):
        listing.append(f"{file_digest(path)}  {path.relative_to(args.work)}")
    (args.work / "SOURCES.txt").write_text("\n".join(listing) + "\n")
    subprocess.run(["tar", "--sort=name", "--owner=0", "--group=0", "--numeric-owner", "--mtime=@0",
                    f"--transform=s,^\\.,manet-ots-{version}-sources,", "-C", str(args.work), "-cf", str(args.output), "."],
                   check=True)
    print(f"{args.output}: {args.output.stat().st_size / 2**20:.0f} MiB, {len(listing) - 1} files")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as error:
        print(f"Could not collect the sources: {error}", file=sys.stderr)
        sys.exit(1)
