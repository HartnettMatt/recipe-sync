# recipe-sync: two-way sync between a CookCLI recipe folder and GitHub.
#
# Python 3.13.18 on Debian 13 (trixie), pinned by digest so the base cannot
# change underneath a build. Trixie's git (2.47) has `merge-tree --write-tree`
# and `-X`, which the merge relies on.
FROM python:3.13.18-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

RUN apt-get update \
 && apt-get install -y --no-install-recommends git openssh-client \
 && rm -rf /var/lib/apt/lists/* \
 && git --version && ssh -V

# ssh refuses to run for a user id with no passwd entry, so give UID 568
# (TrueNAS's "apps" user) one. Its home is /tmp, the only writable place.
RUN groupadd --gid 568 recipesync \
 && useradd --uid 568 --gid 568 --home-dir /tmp --no-create-home --shell /usr/sbin/nologin recipesync

# GitHub's published SSH host keys (https://api.github.com/meta). Host key
# checking is strict: no other key is ever accepted. CI checks this file
# against GitHub's list on every push.
COPY github_known_hosts /etc/recipe-sync/github_known_hosts
COPY recipe_sync /app/recipe_sync
COPY tests /app/tests
COPY bin/recipe-sync /usr/local/bin/recipe-sync
RUN chmod 0444 /etc/recipe-sync/github_known_hosts \
 && chmod 0755 /usr/local/bin/recipe-sync \
 && python3 -m compileall -q /app

ENV PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    BRANCH=main \
    POLL_SECONDS=60 \
    QUIET_SECONDS=60

# /recipes, /state and /ssh are mounted at run time; /recipes is deliberately
# not created here, so a missing mount is noticed instead of filled.
USER 568:568
WORKDIR /tmp

HEALTHCHECK --interval=60s --timeout=20s --start-period=10m --retries=2 \
  CMD ["python3", "-m", "recipe_sync", "health"]

ENTRYPOINT ["python3", "-m", "recipe_sync"]
CMD ["run"]
