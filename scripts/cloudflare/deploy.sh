#!/usr/bin/env bash
# Build, audit and deploy the site to Cloudflare Pages.
#
#   deploy.sh --dry-run      build and audit only, upload nothing
#   deploy.sh                deploy HEAD as a preview (*.pages.dev)
#   deploy.sh --production   deploy to the live site, then audit it
#
# The project has no Git integration: pushing does not deploy, this script does.
# Needs either `wrangler login` or CLOUDFLARE_API_TOKEN with only the "Cloudflare Pages: Edit" permission.
set -euo pipefail

PRODUCTION_BRANCH=main
SITE_URL=https://noamlewis.com
CF_PAGES_PROJECT=${CF_PAGES_PROJECT:-home}
WRANGLER_VERSION=${WRANGLER_VERSION:-4.172.1}

die() { echo "error: $*" >&2; exit 1; }

mode=preview
case "${1:-}" in
  "") ;;
  --production) mode=production ;;
  --dry-run) mode=dry-run ;;
  -h|--help) sed -n '2,9s/^# \{0,1\}//p' "$0"; exit 0 ;;
  *) die "unknown option: $1" ;;
esac
[ $# -le 1 ] || die "expected at most one option"

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
commit=$(git rev-parse HEAD)
branch=$(git rev-parse --abbrev-ref HEAD)

if [ "$mode" != dry-run ]; then
  # build.py reads commits, so uncommitted edits would silently be left out.
  git diff --quiet HEAD -- || die "commit or stash your changes first"
fi
if [ "$mode" = production ]; then
  [ "$branch" = "$PRODUCTION_BRANCH" ] || die "production deploys run from $PRODUCTION_BRANCH, not $branch"
  git fetch --quiet origin "$PRODUCTION_BRANCH"
  [ "$commit" = "$(git rev-parse FETCH_HEAD)" ] || die "HEAD differs from origin/$PRODUCTION_BRANCH; pull or push first"
  target=$PRODUCTION_BRANCH
else
  # Never the production branch name: Pages would treat that as a live deploy.
  target=preview-$(printf %s "$branch" | tr -c 'A-Za-z0-9' '-')
fi

python3 scripts/cloudflare/build.py --ref "$commit"
python3 scripts/cloudflare/audit.py --dist dist
[ "$mode" != dry-run ] || { echo "Dry run: nothing uploaded."; exit 0; }

echo "Deploying ${commit:0:10} to $CF_PAGES_PROJECT ($mode)"
npx --yes "wrangler@$WRANGLER_VERSION" pages deploy dist \
  --project-name "$CF_PAGES_PROJECT" --branch "$target" --commit-hash "$commit"

if [ "$mode" = production ]; then
  sleep 10  # let the new deployment reach the edge
  python3 scripts/cloudflare/audit.py --url "$SITE_URL"
fi
