# The Duckstring container image — a Duck (or Catchment) runtime for serverless/container launchers.
#
# A Fargate Duck runs `python -m duckstring.duck <args>`: the FargateLauncher supplies the args as the
# task's container command override (--pond/--major/--version/--catchment/--token/--root/--source-path/
# --data-root), so the Duck fetches its source artifact over the duck channel and boots — the same
# remote-boot path the EC2 launcher uses, just in a container instead of on an instance.
#
# Build (needs both wheels in ./dist, Duckstring's and the Trickle engine's; CI downloads the release
# artifacts):
#   python -m build && python -m build packages/trickle --outdir dist && docker build -t duckstring .
# One image per cloud (plans/azure-gcp.md): EXTRAS picks the cloud's extra (aws, the default; azure or gcp once
# their compute lands), so an image carries only its own cloud's packages:
#   docker build --build-arg EXTRAS=aws -t duckstring:0.8.0-aws .
# The ENTRYPOINT is `python -m` under tini, so `docker run duckstring duckstring.duck --help` works, and Fargate's
# command override is just `["duckstring.duck", "--pond", ...]`. tini is PID 1 so the process it starts isn't: the
# kernel never ends PID 1 on a signal it has no handler for, so a container's SIGTERM did nothing to a process
# without one (an App's server at an Edge), and it ran until the platform's force-kill.

FROM python:3.13-slim

ARG EXTRAS=aws
# The PostgreSQL major for Records (plans/records-and-media.md), which a Catchment run from this image starts
# itself; empty leaves PostgreSQL out (a Duck never runs it).
ARG POSTGRES=18

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DUCKSTRING_STATE_ROOT=/var/lib/duckstring \
    UV_CACHE_DIR=/var/lib/duckstring/uv-cache \
    UV_LINK_MODE=hardlink

# A non-root runtime user with a writable hot-state root (data lives in the object store, not here).
RUN useradd --create-home --uid 10001 duck

# The prebuilt wheels: Duckstring's (bundles the schema + web UI) and the Trickle engine's
# (duckstring-trickle, which Duckstring depends on). Installed rather than `pip install duckstring` so the
# image always matches the release being built, not whatever PyPI has. The cloud's extra is included
# ([aws]: s3fs + boto3): a Duck launched on a cloud reads/writes the data plane there. The wheels are KEPT:
# a Duck whose Pond declares its own environment installs this same Duckstring and Trickle into it, from
# these files (duckstring.environments.duckstring_requirement), so it works for an unreleased build too.
COPY dist/*.whl /opt/duckstring/

# packages.txt lists what the image installed (name==version): an Edge's operator puts it in Edge storage as
# images/{version}/packages.txt, so an App's environment overlay leaves those out (plans/edge-storage.md).
# Installed with uv, hardlinked from a uv cache kept in the image (plans/pond-environments.md). The
# installed files ARE the cache's files, so the cache adds almost nothing to the image, and a Pond
# environment built when a Duck starts links Duckstring's dependencies from it instead of downloading them
# again (measured: 12.7 s -> 3.5 s). One layer, so the chown (uv needs a writable cache) copies nothing.
RUN pip install uv \
    && uv pip install --system /opt/duckstring/duckstring_trickle-*.whl \
        "$(ls /opt/duckstring/duckstring-[0-9]*.whl)[${EXTRAS}]" \
    && uv pip list --system --format freeze > /opt/duckstring/packages.txt \
    && mkdir -p /var/lib/duckstring \
    && chown -R duck:duck /var/lib/duckstring

RUN apt-get update && apt-get install -y --no-install-recommends tini && rm -rf /var/lib/apt/lists/*

# PostgreSQL from the PostgreSQL project's apt repository (PGDG), installed by `duckstring install`, which
# also turns off Debian's default cluster (the Catchment runs its own, as the duck user).
RUN if [ -n "${POSTGRES}" ]; then \
        duckstring install postgres --postgres-version "${POSTGRES}" --yes && rm -rf /var/lib/apt/lists/*; \
    fi
USER duck
WORKDIR /var/lib/duckstring

# DuckDB's extensions for this cloud's storage (httpfs for S3 and GCS, azure for Azure), for DuckLake Spouts
# and for reading Records, placed in the duck user's extension directory, where INSTALL finds them and LOAD
# reads them. Otherwise every new container downloads them at its first read (1-1.6 s and 18-43 MB each,
# measured), and a Duck in a network with no internet access can't. `duckstring install` fetches the files
# without importing DuckDB, which doesn't finish importing under the other architecture's emulation.
# The default set: httpfs, ducklake, postgres, and azure when the azure extra is installed.
RUN duckstring install extensions --yes

ENTRYPOINT ["/usr/bin/tini", "--", "python", "-m"]
CMD ["duckstring.duck", "--help"]
