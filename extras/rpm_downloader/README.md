# RPM Downloader

RPM Downloader is a small Python 3 command-line tool for scanning the Netlabs RPM repository, listing available RPM packages, downloading selected packages, optionally resolving dependencies, and extracting RPM contents into a local directory.

The tool is primarily intended for working with the Netlabs RPM repository structure used for OS/2 and ArcaOS packages.

## Features

- Scan RPM repository directory trees recursively
- List available RPM packages
- Download selected packages by exact name/filename or glob pattern (e.g. `zlib*`, `*-devel`)
- Download all packages if required
- Support Netlabs platform directories:
  - `pentium4`
  - `i686`
- Support binary RPMs and source RPMs
- Optional recursive dependency download, resolved via the repository metadata (`repodata/`)
- Interactive selection when dependency resolution is ambiguous
- Downloaded RPMs are verified against the checksums (SHA-256) in the repository metadata;
  corrupt or incomplete files, including ones left over from earlier runs, are downloaded again
  (`--no-verify` skips this)
- Optional RPM extraction after download
- Optionally keep downloaded RPM files
- `-v`/`--verbose` for details, `-q`/`--quiet` for script-friendly output; warnings and errors go to stderr
- Runs on Linux and macOS

## Requirements

### Python

Python 3.9 or newer, standard library only. `pip install -r requirements.txt`
installs nothing; the file only documents the optional package below.

Dependency resolution reads `primary.xml` from the repository metadata. The Netlabs
repository compresses it with zstd, which Python supports from 3.14 on. Older Pythons
automatically fall back to the SQLite variant (`primary.sqlite.bz2`) with the same
result; it needs the `sqlite3` and `bz2` modules. These are part of every
distribution Python; only self-compiled Pythons (e.g. pyenv on Linux) may lack them
if `libsqlite3-dev`/`libbz2-dev` were missing at build time.

Optional: with Python < 3.14, the package
[`zstandard`](https://pypi.org/project/zstandard/) lets the script read
`primary.xml.zst` directly (e.g. if `sqlite3`/`bz2` are not available):

```sh
pip install zstandard
```

On macOS with the python.org installer, run `Install Certificates.command` once,
otherwise HTTPS requests fail with `CERTIFICATE_VERIFY_FAILED`.

### Extraction tools

Extracting RPMs (i.e. not using `--no-extract`) needs one of:

- **`bsdtar`** (preferred): preinstalled on macOS; on Linux install `libarchive-tools` (Debian/Ubuntu) or `bsdtar` (Fedora/RHEL/Arch)
- **`rpm2cpio` + `cpio`** (fallback): on macOS `brew install rpm2cpio`; on Linux `rpm2cpio` is part of the `rpm` package (Debian/Ubuntu: `rpm2cpio`)

Archives with absolute paths, `..` components or entries placed below symlinks are refused,
so a malicious RPM cannot write outside the output directory.

## Tests

The tests run offline and need no extra packages:

```sh
python3 -m unittest discover -s tests
```
